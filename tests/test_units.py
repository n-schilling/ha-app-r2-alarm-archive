"""Options, the free tier guard, keys and summaries, the bucket rules' log line and the
queue in /data."""

from datetime import UTC, datetime
import json
import os
from pathlib import Path

import pytest

from conftest import BERLIN, make_config, options, unzip
from r2_archive import (
    archive as a,
    config as cfg_module,
    discovery as d,
    guard as guard_module,
    store,
)
from r2_archive.app import first_error, zone_of
from r2_archive.cloudflare import CloudflareError, Usage, parse_usage
from r2_archive.guard import LIMITS, Guard
from r2_archive.ha import HAError
from r2_archive.store import Queue, State, StateError

MONTH = (2026, 10)


# --- Options --------------------------------------------------------------------
def test_options(cfg):
    assert cfg.mqtt == {"host": "localhost", "port": 1883, "username": None, "password": None}
    assert cfg.free_tier_guard


@pytest.mark.parametrize(
    "extra, message",
    [
        ({"bucket": ""}, "set bucket"),
        ({"account_id": "xyz"}, "32 hex digits"),
        ({"bucket": "Alarm_Archive"}, "no R2 bucket name"),
        ({"log_entity": "Alarm Protokoll"}, "no entity ID"),
        ({"alarm_panel": "sensor.x"}, "alarm_control_panel"),
        ({"cameras": ["image.x"]}, "no camera entity"),
        ({"camera_states": ["armed_home"]}, "not in snapshot_states"),
        ({"api_token": ""}, "free_tier_guard needs api_token"),
    ],
)
def test_bad_options(tmp_path, extra, message):
    with pytest.raises(cfg_module.ConfigError, match=message):
        make_config(tmp_path, **extra)


def test_guard_off_needs_no_token(tmp_path):
    cfg = make_config(tmp_path, api_token="", free_tier_guard=False, alarm_panel="")
    assert cfg.api_token is None and cfg.alarm_panel is None


def test_options_not_readable(tmp_path):
    with pytest.raises(cfg_module.ConfigError, match="not readable"):
        cfg_module.load(tmp_path / "missing.json")


async def test_broker_from_the_supervisor_later(tmp_path, monkeypatch):
    """Without mqtt_host the options load anyway; the broker is asked for
    until the Supervisor knows one, archiving does not wait for it."""
    from r2_archive import __main__ as main

    monkeypatch.setattr(main, "BACKOFF", (0,))
    path = tmp_path / "o.json"
    path.write_text(json.dumps({**options(), "mqtt_host": ""}))
    cfg = cfg_module.load(path)
    assert cfg.mqtt is None
    answers = [
        cfg_module.BrokerUnavailable("no broker"),
        {"host": "core-mosquitto", "port": 1883, "username": "u", "password": "p"},
    ]

    def lookup():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert (await main.find_broker(cfg, lookup))["host"] == "core-mosquitto" and not answers


# --- Guard ----------------------------------------------------------------------
def test_guard_needs_a_recent_figure():
    guard = Guard(enabled=True)
    assert not guard.allows(0, MONTH, class_a=1)
    assert guard.limit_reached(0, MONTH) is None
    guard.update(Usage(0, 0, 0), now=100, month=MONTH)
    assert guard.allows(100, MONTH, class_a=1)
    assert not guard.allows(100 + 3601, MONTH, class_a=1)  # too old
    assert not guard.allows(100, (2026, 11), class_a=1)  # last month's figure


def test_guard_stays_ten_percent_below():
    guard = Guard(enabled=True)
    guard.update(Usage(LIMITS["class_a"] - 2, 0, 0), now=0, month=MONTH)
    assert LIMITS == {"class_a": 900_000, "class_b": 9_000_000, "storage": 9_000_000_000}
    assert guard.allows(0, MONTH, class_a=1)
    guard.count(class_a=1)
    assert not guard.allows(0, MONTH, class_a=1)
    assert guard.limit_reached(0, MONTH) is True
    guard.update(Usage(0, 0, LIMITS["storage"] - 10), now=0, month=MONTH)
    assert guard.allows(0, MONTH, storage=9) and not guard.allows(0, MONTH, storage=10)
    assert guard.percent()["storage"] == pytest.approx(90.0)


def test_guard_off_allows_everything():
    guard = Guard(enabled=False)
    assert guard.allows(0, MONTH, class_a=10**9) and guard.limit_reached(0, MONTH) is False


def test_first_error_of_nested_groups():
    error = HAError("closed", down=True)
    assert first_error(ExceptionGroup("one", [error, HAError("later")])) is error
    assert first_error(ExceptionGroup("outer", [ExceptionGroup("inner", [error])])) is error


@pytest.mark.parametrize("data", [{}, {"data": None}, {"data": {"viewer": {"accounts": []}}}])
def test_no_usage_in_the_answer(data):
    with pytest.raises(CloudflareError, match="no R2 usage in the answer"):
        parse_usage(data)


def test_parse_usage():
    data = {
        "data": {
            "viewer": {
                "accounts": [
                    {
                        "operations": [
                            {"sum": {"requests": 5}, "dimensions": {"actionType": "PutObject"}},
                            {"sum": {"requests": 2}, "dimensions": {"actionType": "ListObjects"}},
                            {"sum": {"requests": 7}, "dimensions": {"actionType": "GetObject"}},
                            {"sum": {"requests": 9}, "dimensions": {"actionType": "DeleteObject"}},
                        ],
                        "storage": [
                            {
                                "max": {"payloadSize": 100, "metadataSize": 1},
                                "dimensions": {"bucketName": "a"},
                            },
                            {
                                "max": {"payloadSize": 50, "metadataSize": 0},
                                "dimensions": {"bucketName": "b"},
                            },
                        ],
                    }
                ]
            }
        }
    }
    assert parse_usage(data) == Usage(7, 7, 151)
    for group in data["data"]["viewer"]["accounts"][0]["operations"]:
        group["dimensions"]["bucketName"] = (
            "eu_a" if group["dimensions"]["actionType"] == "PutObject" else "b"
        )
    assert parse_usage(data, {"a", "eu_a"}) == Usage(7, 7, 151, 5, 0, 101)


# --- Keys, objects, summaries ----------------------------------------------------
RAW = {
    "when": 1793403762.5,
    "name": "Alarm",
    "message": "Nacht scharf geschaltet",
    "entity_id": "input_boolean.alarm_log",
    "context_user_id": "u1",
}


def test_log_entry_filter():
    assert a.log_entry(RAW, "input_boolean.alarm_log")["message"].startswith("Nacht")
    assert a.log_entry({**RAW, "state": "on"}, "input_boolean.alarm_log") is None
    assert a.log_entry({**RAW, "entity_id": "light.x"}, "input_boolean.alarm_log") is None
    assert a.log_entry({**RAW, "message": ""}, "input_boolean.alarm_log") is None


def test_log_key_is_stable_and_local():
    entry = a.log_entry(RAW, "input_boolean.alarm_log")
    key, day, body = a.log_object(entry, BERLIN)
    assert (key, day) == a.log_object(entry, BERLIN)[:2]
    # 23:42 UTC on 30.10. is 00:42 on 31.10. in Berlin (winter time since 25.10.)
    assert datetime.fromtimestamp(RAW["when"], UTC).strftime("%d %H:%M") == "30 23:42"
    assert day == "2026-10-31"
    assert key.startswith("protokoll/2026/10/31/20261030T234242.500000Z_") and key.endswith(".json")
    assert json.loads(body) == {
        "time": "2026-10-30T23:42:42.500000+00:00",
        "name": "Alarm",
        "message": RAW["message"],
        "user_id": "u1",
    }
    other = a.log_object({**entry, "message": "anders"}, BERLIN)[0]
    assert other != key


def test_snapshot_bodies():
    moment = datetime(2026, 10, 31, 10, 17, 33, tzinfo=UTC)
    folder, day = a.snapshot_folder(moment, "triggered", BERLIN)
    assert (
        folder == "snapshots/2026/10/31/20261031T101733.000000Z_triggered/" and day == "2026-10-31"
    )
    assert a.camera_file("camera.front_medium") == "kamera_front_medium.jpg"
    states = unzip(a.states_body(moment, [{"entity_id": "x", "state": "on"}], True))
    assert states["reconstructed"] and states["states"][0]["entity_id"] == "x"
    meta = json.loads(
        a.meta_body(
            moment,
            "alarm_control_panel.z",
            "armed_night",
            "triggered",
            {},
            None,
            {"camera.a": "kamera_a.jpg", "camera.b": None},
            False,
        )
    )
    assert meta["cameras"] == {"camera.a": "kamera_a.jpg"} and meta["missing_cameras"] == [
        "camera.b"
    ]
    assert meta["reason"] is None
    folder, _ = a.snapshot_folder(moment, a.REQUEST, BERLIN)
    assert folder == "snapshots/2026/10/31/20261031T101733.000000Z_request/"
    meta = json.loads(
        a.meta_body(
            moment, None, None, a.REQUEST, {}, None, {}, False, reason="Guest opened the study"
        )
    )
    assert meta["to"] == "request" and meta["reason"] == "Guest opened the study"


def test_request_reason():
    assert a.request_reason(None) is None
    assert a.request_reason("   ") is None
    assert a.request_reason(" Guest\n opened  the study ") == "Guest opened the study"
    assert a.request_reason(42) == "42"
    assert a.request_reason("y" * 300) == "y" * 200


def test_summary_text():
    entries = [
        (
            "protokoll/2026/10/31/b.json",
            json.dumps(
                {"time": "2026-10-31T10:17:44+00:00", "message": "Manuell entschärft"}
            ).encode(),
        ),
        (
            "protokoll/2026/10/31/a.json",
            json.dumps(
                {"time": "2026-10-31T10:17:33+00:00", "message": "ALARM ausgelöst"}
            ).encode(),
        ),
    ]
    text = a.summary_text(
        "2026-10-31",
        entries,
        ["snapshots/2026/10/31/x/"],
        BERLIN,
        0,
        datetime(2026, 11, 1, 0, 5, tzinfo=UTC),
    ).decode()
    lines = text.splitlines()
    assert lines[0] == "Alarm-Protokoll 31.10.2026"
    assert lines[3:5] == [
        "31.10.2026 11:17:33 - ALARM ausgelöst",
        "31.10.2026 11:17:44 - Manuell entschärft",
    ]
    assert (
        "  snapshots/2026/10/31/x/" in lines
        and "2 Einträge, erstellt 2026-11-01T01:05:00+01:00" in text
    )
    assert a.summary_key("2026-10-31", 0) == "zusammenfassung/2026/10/2026-10-31.txt"
    assert a.summary_key("2026-10-31", 2) == "zusammenfassung/2026/10/2026-10-31-nachtrag-2.txt"
    empty = a.summary_text(
        "2026-10-30", [], [], BERLIN, 1, datetime(2026, 11, 1, tzinfo=UTC)
    ).decode()
    assert "Nachtrag 1" in empty and "(keine Einträge)" in empty


def test_summary_text_without_a_known_zone():
    """In UTC and marked so, whatever zone the container has."""
    body = json.dumps({"time": "2026-10-31T10:17:33+00:00", "message": "ALARM"}).encode()
    created = datetime(2026, 11, 1, 0, 5, tzinfo=UTC)
    text = a.summary_text("2026-10-31", [("k.json", body)], [], None, 0, created).decode()
    assert text.splitlines()[3].startswith("Alle Uhrzeiten in UTC")
    assert "31.10.2026 10:17:33 - ALARM" in text and "2026-11-01T00:05:00+00:00" in text
    known = a.summary_text("2026-10-31", [("k.json", body)], [], BERLIN, 0, created).decode()
    assert "UTC" not in known


@pytest.mark.parametrize("name", [None, "", "Mars/Olympus_Mons", "../../etc/passwd", "Europe", 5])
def test_a_damaged_zone_is_none(name):
    assert zone_of(name) is None


# --- Bucket rules ---------------------------------------------------------------
def lifecycle(prefix, days, enabled=True):
    return {
        "id": f"del-{prefix}",
        "enabled": enabled,
        "conditions": {"prefix": prefix},
        "deleteObjectsTransition": {"condition": {"type": "Age", "maxAge": days * 86400}},
    }


def lock(prefix, days=None):
    condition = (
        {"type": "Indefinite"} if days is None else {"type": "Age", "maxAgeSeconds": days * 86400}
    )
    return {"id": f"lock-{prefix}", "enabled": True, "prefix": prefix, "condition": condition}


def test_describe_rules():
    assert a.describe_rules([], []) == "lifecycle deletes nothing; lock holds nothing"
    assert a.describe_rules(
        [lifecycle("snapshots/", 365), lifecycle("protokoll/", 1, enabled=False)],
        [lock("protokoll/"), lock("", 30)],
    ) == (
        "lifecycle deletes snapshots/ after 365 days; lock holds protokoll/ indefinitely, whole bucket 30 days"
    )


# --- Queue and state ---------------------------------------------------------------
K1, K2, K3 = (f"protokoll/2026/10/31/20261031T10173{n}.250000Z_0a1b2c3{n}.json" for n in (1, 2, 3))
PICTURE = "snapshots/2026/10/30/20261030T101733.250000Z_armed_away/kamera_haustuer.jpg"


def test_queue_survives_a_restart(tmp_path):
    queue = Queue(tmp_path / "q")
    assert queue.add(K1, "log", "2026-10-31", b"one", "application/json")
    assert not queue.add(K1, "log", "2026-10-31", b"again", "application/json")
    queue.add(PICTURE, "snapshots", "2026-10-30", b"two", "image/jpeg")
    # A body without meta file: the crash came before the item existed
    (tmp_path / "q" / "0000000099.bin").write_bytes(b"half")
    (tmp_path / "q" / ".0000000100.json.tmp").write_bytes(b"{")
    again = Queue(tmp_path / "q")
    assert [i.key for i in again.items()] == [K1, PICTURE] and PICTURE in again
    assert again.body(again.items()[1]) == b"two" and again.days() == {"2026-10-31", "2026-10-30"}
    assert not (tmp_path / "q" / "0000000099.bin").exists()
    again.done(again.items()[0])
    assert [i.key for i in Queue(tmp_path / "q").items()] == [PICTURE]
    assert again.add(K3, "log", "2026-10-31", b"three", "application/json")
    assert [i.seq for i in again.items()] == [2, 3]
    assert again.oldest() == min(i.queued for i in again.items())
    assert Queue(tmp_path / "empty").oldest() is None


def test_state(tmp_path):
    state = State(tmp_path / "state.json")
    state.uploaded("2026-10-31", "k")
    state.uploaded("2026-10-31", "k")
    state.data["log_cursor"] = 1.5
    state.save()
    loaded = State(tmp_path / "state.json")
    assert loaded.data["uploaded"] == {"2026-10-31": ["k"]} and loaded.data["log_cursor"] == 1.5


GOOD_STATE = {
    "log_cursor": 1793441853.25,
    "panel_cursor": "2026-10-31T10:17:33.250000+00:00",
    "installed": "2026-10-30",
    "time_zone": "Europe/Berlin",
    "uploaded": {"2026-10-31": ["protokoll/a.json", "protokoll/b.json"]},
    "summaries": {"2026-10-30": {"covered": ["protokoll/c.json"], "files": 2}},
    "last_upload": "2026-10-31T10:17:34+00:00",
    "last_summary": "2026-10-31T00:05:00.123456+00:00",
    "storage_days": {"2026-10-31": [7_000_000, 0]},
}
# What the versions wrote: no storage_days before 0.4.0, no time_zone before 1.5.4
SINCE_0_4 = {k: v for k, v in GOOD_STATE.items() if k != "time_zone"}
SINCE_0_1 = {k: v for k, v in SINCE_0_4.items() if k != "storage_days"}
FIRST_START = {
    **dict.fromkeys(GOOD_STATE),
    **{"uploaded": {}, "summaries": {}, "storage_days": {}},
}


@pytest.mark.parametrize(
    "stored",
    [GOOD_STATE, SINCE_0_4, SINCE_0_1, FIRST_START, {}, {**GOOD_STATE, "later": [1]}],
    ids=["now", "0.4.0", "0.1.0", "first start", "empty", "unknown field"],
)
def test_state_of_every_version_is_kept(tmp_path, caplog, stored):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(stored))
    state = State(path)
    assert {k: v for k, v in state.data.items() if k in stored} == stored
    assert not caplog.records and [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_no_state_file_is_the_first_start(tmp_path, caplog):
    assert State(tmp_path / "state.json").data["uploaded"] == {}
    assert not caplog.records and not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "content, wrong",
    [
        (b"", "no valid JSON"),
        (b'{"uploaded": {"2026-10-31": ["pro', "no valid JSON"),
        (b"\xff\x00\x80", "no valid JSON"),
        (b"[]", "no JSON object"),
        (b"null", "no JSON object"),
        *(
            (json.dumps({**GOOD_STATE, field: value}).encode(), f"wrong content in {field}")
            for field, value in (
                ("log_cursor", "yesterday"),
                ("log_cursor", True),
                ("log_cursor", 1e300),
                ("log_cursor", float("nan")),
                ("panel_cursor", 5),
                ("panel_cursor", "2026-10-31T10:17:33"),
                ("panel_cursor", "soon"),
                ("installed", "31.10.2026"),
                ("installed", []),
                ("time_zone", 5),
                ("uploaded", 5),
                ("uploaded", None),
                ("uploaded", {"2026-10-31": 5}),
                ("uploaded", {"2026-10-31": ["a", 5]}),
                ("uploaded", {"someday": ["a"]}),
                ("summaries", []),
                ("summaries", {"2026-10-31": 5}),
                ("summaries", {"2026-10-31": {"files": 1}}),
                ("summaries", {"2026-10-31": {"covered": [], "files": "1"}}),
                ("summaries", {"2026-10-31": {"covered": 5, "files": 1}}),
                ("last_upload", 1.5),
                ("last_summary", "never"),
                ("storage_days", {"2026-10-31": [1]}),
                ("storage_days", {"2026-10-31": [1, "2"]}),
                ("storage_days", 5),
            )
        ),
    ],
)
def test_damaged_state_is_set_aside(tmp_path, caplog, content, wrong):
    path = tmp_path / "state.json"
    path.write_bytes(content)
    state = State(path)
    assert state.data == FIRST_START
    assert not path.exists() and (tmp_path / "state.json.broken").read_bytes() == content
    (record,) = caplog.records
    assert record.levelname == "WARNING"
    assert wrong in record.getMessage() and "state.json.broken" in record.getMessage()
    # From here on as after a first start
    state.uploaded("2026-10-31", "k")
    state.save()
    assert State(path).has("2026-10-31", "k") and len(caplog.records) == 1


def test_unreadable_state_is_left_alone(tmp_path, monkeypatch):
    """A disk error says nothing about the content: nothing may replace the file."""
    path = tmp_path / "state.json"
    path.write_text(json.dumps(GOOD_STATE))

    def fail(self, *args, **kwargs):
        raise OSError(5, "Input/output error")

    with monkeypatch.context() as broken_disk:
        broken_disk.setattr(type(path), "open", fail)
        broken_disk.setattr(type(path), "read_bytes", fail)
        broken_disk.setattr(type(path), "read_text", fail)
        with pytest.raises(StateError, match=r"cannot be read .*Input/output error"):
            State(path)
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]
    assert State(path).data == GOOD_STATE


def test_damaged_state_that_cannot_be_set_aside(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("[]")
    (tmp_path / "state.json.broken").mkdir()  # nothing can be renamed onto it
    with pytest.raises(StateError, match="cannot be set aside"):
        State(path)
    assert path.read_text() == "[]"


def test_discovery():
    payload = d.device_payload(d.Context("homeassistant", "0.1.0", None))
    assert d.device_topic("homeassistant") == "homeassistant/device/r2_alarm_archive/config"
    comps = payload["components"]
    assert set(comps) == {
        "archiving",
        "r2_connection",
        "queue",
        "last_upload",
        "last_summary",
        "free_tier_usage",
        "free_tier_limit",
        "bucket_rules",
        "token_expiring",
    }
    # The removed entity goes with its platform only, so Home Assistant deletes it
    assert comps.pop("bucket_rules") == {"platform": "binary_sensor"}
    assert all(c["unique_id"].startswith("r2_alarm_archive_") for c in comps.values())
    assert comps["r2_connection"]["device_class"] == "connectivity"
    assert comps["archiving"]["device_class"] == "running"
    assert payload["availability"] == [{"topic": "r2_alarm_archive/availability"}]


def test_unreadable_queue_entry_is_kept_aside(tmp_path):
    kept = tmp_path / "public" / "quarantine"
    queue = Queue(tmp_path / "q", kept)
    queue.add("k1", "log", "2026-10-31", b"one", "application/json")
    (tmp_path / "q" / "0000000001.json").write_text('{"key": "k1"}')
    again = Queue(tmp_path / "q", kept)
    assert len(again) == 0
    assert (kept / "0000000001.json").exists() and (kept / "0000000001.bin").read_bytes() == b"one"
    assert [q.name for q in again.quarantined()] == ["0000000001.bin", "0000000001.json"]
    # Deleted by hand: gone
    for path in kept.iterdir():
        path.unlink()
    assert again.quarantined() == []
    assert Queue(tmp_path / "q").quarantined() == []


def test_key_parts():
    assert a.key_day("protokoll/2026/10/31/x.json") == "2026-10-31"
    assert a.key_day("snapshots/2026/10/31/f/meta.json") == "2026-10-31"
    assert a.key_day("protokoll/kaputt") is None
    assert a.summary_part("zusammenfassung/2026/10/2026-10-31.txt") == ("2026-10-31", 0)
    assert a.summary_part("zusammenfassung/2026/10/2026-10-31-nachtrag-2.txt") == ("2026-10-31", 2)
    assert a.summary_part("zusammenfassung/2026/10/notiz.txt") is None
    assert a.camera_file("camera.front") == "kamera_front.jpg"
    assert a.camera_file("camera.front", 3) == "kamera_front_3.jpg"


@pytest.mark.parametrize(
    "extra, message",
    [({"camera_pictures": 0}, "camera_pictures"), ({"camera_interval": "x"}, "camera_interval")],
)
def test_series_options(tmp_path, extra, message):
    with pytest.raises(cfg_module.ConfigError, match=message):
        make_config(tmp_path, **extra)


# --- Review fixes -----------------------------------------------------------------
LOG_KEY = "protokoll/2026/10/31/20261031T101733.000000Z_0123abcd.json"
SNAP = "snapshots/2026/10/31/20261031T101733.000000Z_triggered"


@pytest.mark.parametrize(
    "key, valid",
    [
        (LOG_KEY, True),
        (f"{SNAP}/meta.json", True),
        (f"{SNAP}/zustand.json.gz", True),
        (f"{SNAP}/kamera_front_door_2.jpg", True),
        ("snapshots/2026/10/31/20261031T101733.000000Z_request/meta.json", True),
        ("zusammenfassung/2026/10/2026-10-31-nachtrag-2.txt", True),
        # What a bucket can hold beside the app's own keys
        ('snapshots/2026/10/31/20261031T000000.000000Z_x"><svg onload=alert(1)>/meta.json', False),
        ("snapshots/2026/10/31/../../../../etc/meta.json", False),
        ("snapshots/2026/10/31/20261031T101733.000000Z_triggered/../x/meta.json", False),
        (f"{SNAP}/notes.txt", False),
        (f"{SNAP}/kamera_Front.jpg", False),
        ("protokoll/2026/02/30/20260230T101733.000000Z_0123abcd.json", False),
        ("protokoll/2026/10/31/a.json", False),
        ("zusammenfassung/2026/10/2026-10-31-nachtrag-+1.txt", False),
        ("altbestand/history.txt", False),
    ],
)
def test_valid_key(key, valid):
    assert a.valid_key(key) is valid


def test_snapshot_keeps_no_access_tokens():
    attrs = {
        "friendly_name": "Front",
        "access_token": "secret",
        "entity_picture": "/api/camera_proxy/x?token=t",
    }
    assert a.without_secrets(attrs) == {"friendly_name": "Front"}


def test_guard_keeps_own_operations_until_the_analytics_show_them():
    guard = Guard(enabled=True)
    guard.update(Usage(0, 0, 0), now=1000, month=MONTH)
    guard.count(class_a=100, storage=5000, now=1000)  # just before the poll
    guard.count(class_a=1, now=100)  # long before it
    # The next figure lags: the recent uploads still count, the old ones are in it
    guard.update(Usage(1, 0, 0), now=1200, month=MONTH)
    assert guard.own == {"class_a": 100, "class_b": 0, "storage": 5000}
    assert guard.totals()["class_a"] == 101
    guard.update(Usage(101, 0, 5000), now=1000 + guard_module.LAG + 1, month=MONTH)
    assert guard.own == {"class_a": 0, "class_b": 0, "storage": 0}
    # A new month starts from zero
    guard.count(class_a=5, now=2000)
    guard.update(Usage(0, 0, 0), now=2001, month=(2026, 11))
    assert guard.own["class_a"] == 0


def test_queue_entry_without_body_is_set_aside(tmp_path):
    kept = tmp_path / "kept"
    queue = Queue(tmp_path / "q", kept)
    queue.add(K1, "log", "2026-10-31", b"one", "application/json")
    queue.add(K2, "log", "2026-10-31", b"two", "application/json")
    (tmp_path / "q" / "0000000001.bin").unlink()
    again = Queue(tmp_path / "q", kept)
    assert [i.key for i in again.items()] == [K2]
    assert [q.name for q in again.quarantined()] == ["0000000001.json"]
    # Gone while the app runs: set aside on the way to R2
    item = again.items()[0]
    (tmp_path / "q" / "0000000002.bin").unlink()
    with pytest.raises(OSError):
        again.body(item)
    again.set_aside(item, FileNotFoundError("gone"))
    assert len(again) == 0 and K2 not in again
    assert [q.name for q in again.quarantined()] == ["0000000001.json", "0000000002.json"]


def test_state_index(tmp_path):
    state = State(tmp_path / "s.json")
    state.uploaded("2026-10-31", "a")
    assert state.has("2026-10-31", "a") and not state.has("2026-10-31", "b")
    assert not state.summary_complete("2026-10-31")
    state.set_summary("2026-10-31", ["a"], 1)
    assert state.summary_complete("2026-10-31")
    state.uploaded("2026-10-31", "b")
    assert not state.summary_complete("2026-10-31")
    state.save()
    again = State(tmp_path / "s.json")
    assert again.has("2026-10-31", "b") and again.data["uploaded"]["2026-10-31"] == ["a", "b"]


# --- Damaged and unreadable queue entries ------------------------------------------
META = {
    "key": K1,
    "kind": "log",
    "day": "2026-10-31",
    "content_type": "application/json",
    "size": 3,
    "queued": 1793441853.25,
}
SNAPSHOT = {"kind": "snapshots", "day": "2026-10-30"}
FOLDER = PICTURE.rsplit("/", 1)[0]


def put_entry(folder, meta, name="0000000001", body=b"one"):
    folder.mkdir(exist_ok=True)
    (folder / f"{name}.bin").write_bytes(body)
    content = meta if isinstance(meta, bytes) else json.dumps(meta).encode()
    (folder / f"{name}.json").write_bytes(content)


@pytest.mark.parametrize(
    "meta",
    [
        META,
        {**META, "queued": 1793441853},
        {**META, **SNAPSHOT, "key": PICTURE, "content_type": "image/jpeg"},
        {**META, **SNAPSHOT, "key": f"{FOLDER}/kamera_a_2.jpg", "content_type": "image/jpeg"},
        {**META, **SNAPSHOT, "key": f"{FOLDER}/meta.json"},
        {
            **META,
            **SNAPSHOT,
            "key": f"{FOLDER.replace('armed_away', 'request')}/zustand.json.gz",
            "content_type": "application/gzip",
        },
    ],
)
def test_queue_entry_of_every_kind_is_kept(tmp_path, caplog, meta):
    put_entry(tmp_path / "q", meta)
    (item,) = Queue(tmp_path / "q").items()
    assert {name: getattr(item, name) for name in meta} == meta and item.seq == 1
    assert not caplog.records


def test_queue_entry_of_0_1_0_is_kept(tmp_path, caplog):
    """It has no `queued`: the time of the file takes its place."""
    put_entry(tmp_path / "q", {k: v for k, v in META.items() if k != "queued"})
    os.utime(tmp_path / "q" / "0000000001.json", (1000, 1000))
    queue = Queue(tmp_path / "q")
    assert [i.key for i in queue.items()] == [K1] and queue.oldest() == 1000
    assert not caplog.records


@pytest.mark.parametrize(
    "meta, wrong",
    [
        (b"", "no valid JSON"),
        (b"\xff\x00", "no valid JSON"),
        (b"[]", "no JSON object"),
        ({k: v for k, v in META.items() if k != "day"}, "day missing"),
        ({**META, "seq": 7}, "unknown fields seq"),
        *(
            ({**META, field: value}, f"wrong content in {field}")
            for field, value in (
                ("key", 5),
                ("key", None),
                ("key", ""),
                ("key", "../other-bucket/x.json"),
                ("key", "protokoll/2026/10/31/../../../../x.json"),
                ("key", "/etc/passwd"),
                ("key", K1 + "\n"),
                ("key", K1.replace("/10/31/", "/13/31/")),
                ("key", "zusammenfassung/2026/10/2026-10-31.txt/"),
                ("kind", "snapshots"),
                ("kind", "summaries"),
                ("kind", ["log"]),
                ("day", "2026-10-30"),
                ("day", "31.10.2026"),
                ("day", 20261031),
                ("day", None),
                ("content_type", "image/jpeg"),
                ("content_type", "application/json\r\nx-evil: 1"),
                ("content_type", None),
                ("size", "3"),
                ("size", -1),
                ("size", True),
                ("size", 3.0),
                ("queued", "yesterday"),
                ("queued", None),
                ("queued", True),
                ("queued", -1),
                ("queued", 1e300),
                ("queued", float("nan")),
            )
        ),
        ({**META, "size": 4}, "its body has 3 bytes, not 4"),
    ],
)
def test_damaged_queue_entry_goes_to_the_quarantine(tmp_path, caplog, meta, wrong):
    put_entry(tmp_path / "q", meta)
    put_entry(tmp_path / "q", {**META, "key": K2}, "0000000002")
    before = (tmp_path / "q" / "0000000001.json").read_bytes()
    queue = Queue(tmp_path / "q", tmp_path / "kept")
    assert [i.key for i in queue.items()] == [K2] and len(queue) == 1
    assert (tmp_path / "kept" / "0000000001.json").read_bytes() == before
    assert (tmp_path / "kept" / "0000000001.bin").read_bytes() == b"one"
    (record,) = caplog.records
    assert wrong in record.getMessage() and "0000000001" in record.getMessage()


@pytest.mark.parametrize("name", ["1", "0000000000", "-000000001", "00000000_1", "notes"])
def test_queue_entry_with_a_wrong_number_goes_to_the_quarantine(tmp_path, name):
    """The number names the files to read and to delete later."""
    put_entry(tmp_path / "q", META, name)
    queue = Queue(tmp_path / "q", tmp_path / "kept")
    assert len(queue) == 0
    assert [q.name for q in queue.quarantined()] == [f"{name}.bin", f"{name}.json"]


def test_quarantine_replaces_nothing(tmp_path):
    """The numbers start again once the queue is empty."""
    for body in (b"one", b"two", b"three"):
        put_entry(tmp_path / "q", b"{", body=body)
        queue = Queue(tmp_path / "q", tmp_path / "kept")
    kept = {p.name: p.read_bytes() for p in (tmp_path / "kept").glob("*.bin")}
    assert kept == {
        "0000000001.bin": b"one",
        "0000000001-2.bin": b"two",
        "0000000001-3.bin": b"three",
    }
    assert len(queue.quarantined()) == 6


def failing(monkeypatch, name, *paths):
    """Path.<name> of these files fails like a bad disk, whatever way it is called."""
    original = getattr(Path, name)

    def fail(self, *args, **kwargs):
        if self in paths:
            raise OSError(5, "Input/output error")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, name, fail)


@pytest.mark.parametrize("suffix, how", [(".json", "read"), (".bin", "stat")])
def test_unreadable_queue_entry_stays(tmp_path, monkeypatch, caplog, suffix, how):
    """A disk error says nothing about the content: the entry waits for a better day."""
    folder = tmp_path / "q"
    put_entry(folder, META, "0000000005")
    put_entry(folder, {**META, "key": K2}, "0000000002")
    bad = folder / f"0000000005{suffix}"
    with monkeypatch.context() as broken_disk:
        for name in ("read_text", "read_bytes") if how == "read" else ("stat",):
            failing(broken_disk, name, bad)
        queue = Queue(folder, tmp_path / "kept")
        assert [i.key for i in queue.items()] == [K2] and len(queue) == 2
        assert list(queue.unread()) == ["0000000005.json"]
        assert "cannot be read" in caplog.text and not (tmp_path / "kept").exists()
        # Its number stays taken: nothing new is written over it
        assert queue.add(K3, "log", "2026-10-31", b"new", "application/json")
        assert [i.seq for i in queue.items()] == [2, 6]
        since = queue.unread()["0000000005.json"]
        queue.retry()
        assert queue.unread() == {"0000000005.json": since}
        for item in queue.items():
            queue.done(item)
        assert queue.oldest() == since
    queue.retry()
    assert [i.key for i in queue.items()] == [K1] and queue.unread() == {}
    assert queue.body(queue.items()[0]) == b"one" and K1 in queue


@pytest.mark.parametrize("what", ["copy", "body"])
def test_damaged_queue_entry_that_cannot_be_moved_stays(tmp_path, monkeypatch, caplog, what):
    folder = tmp_path / "q"
    put_entry(folder, b"{")
    with monkeypatch.context() as broken_disk:
        if what == "copy":
            original = store.shutil.copy2

            def full(source, target):
                original(source, target)
                if source.suffix == ".bin":
                    raise OSError(28, "No space left on device")

            broken_disk.setattr(store.shutil, "copy2", full)
        else:
            failing(broken_disk, "stat", folder / "0000000001.bin")
        queue = Queue(folder, tmp_path / "kept")
        assert len(queue) == 1 and queue.items() == [] and queue.quarantined() == []
        assert "cannot be moved" in caplog.text
    assert sorted(p.name for p in folder.iterdir()) == ["0000000001.bin", "0000000001.json"]
    queue.retry()
    assert len(queue) == 0
    assert [q.name for q in queue.quarantined()] == ["0000000001.bin", "0000000001.json"]
