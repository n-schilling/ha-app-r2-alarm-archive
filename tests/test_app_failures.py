"""The archive when things go wrong: Home Assistant away or answering oddly,
R2 refusing, Cloudflare not answering, the guard holding back, a camera
failing in the middle of a series, and the loops that stand still without
an api_token."""

import asyncio
from datetime import UTC, datetime, timedelta
import json
import logging

import pytest
from test_app import PANEL, build, panel_event, request_event, running

from conftest import unzip
from r2_archive import app as app_module
from r2_archive.cloudflare import CloudflareError, Usage
from r2_archive.guard import LIMITS
from r2_archive.ha import HAError
from r2_archive.r2 import R2AuthError, R2Error

WHEN = datetime(2026, 10, 31, 10, 17, 33, tzinfo=UTC)
FOLDER = "snapshots/2026/10/31/20261031T101733.000000Z_triggered/"
# The real one: some tests put a stand-in for asyncio.sleep in its place
REAL_SLEEP = asyncio.sleep


async def settle(condition, timeout=2.0):
    """Waits with the real asyncio.sleep, so the app's stand-in records only the app's sleeps."""
    async with asyncio.timeout(timeout):
        while not condition():
            await REAL_SLEEP(0.01)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(app_module, "BACKOFF", (0, 0, 0, 0))


def short_sleeps(monkeypatch, record=None):
    """asyncio.sleep of the app at most 10 ms; the seconds asked for go to `record`."""

    async def sleep(seconds):
        if record is not None:
            record.append(seconds)
        await REAL_SLEEP(min(seconds, 0.01))

    monkeypatch.setattr(app_module.asyncio, "sleep", sleep)


def connected_ha(ha, time_zone="Europe/Berlin"):
    """Home Assistant that accepts the connection and keeps it."""

    async def connect():
        pass

    async def config():
        return {"time_zone": time_zone, "language": "de"}

    async def wait_closed():
        await asyncio.Event().wait()

    async def close():
        pass

    ha.connect, ha.config, ha.wait_closed, ha.close = connect, config, wait_closed, close


def keys(archive):
    return sorted(i.key for i in archive.queue.items())


# --- Home Assistant ---------------------------------------------------------------
async def test_unknown_time_zone_means_utc(tmp_path, caplog):
    archive, ha, _, _, clock = build(tmp_path, alarm_panel="")
    archive.tz = None
    archive._ready.clear()
    connected_ha(ha, time_zone="Mars/Olympus_Mons")
    clock.moment = datetime(2026, 10, 31, 23, 30, tzinfo=UTC)  # already the 1st in Berlin
    async with running(archive.ha_loop()):
        await settle(lambda: archive.ha_connected)
    assert archive.tz.key == "UTC" and archive._ready.is_set() and archive.language == "de"
    # The install day in the time zone used, so in UTC
    assert archive.state.data["installed"] == "2026-10-31"
    assert "Unknown time zone Mars/Olympus_Mons; using UTC" in [
        r.getMessage() for r in caplog.records
    ]


async def test_the_time_zone_is_kept(tmp_path):
    """What Home Assistant said is in the state file and known at the next start;
    a zone it cannot mean does not replace it, a new one does."""
    for told, kept in (
        ("Europe/Berlin", "Europe/Berlin"),
        ("Mars/Olympus_Mons", "Europe/Berlin"),
        ("America/New_York", "America/New_York"),
    ):
        archive, ha, *_ = build(tmp_path, alarm_panel="")
        archive.tz = None
        connected_ha(ha, time_zone=told)
        async with running(archive.ha_loop()):
            await settle(lambda archive=archive: archive.ha_connected)
        following, *_ = build(tmp_path, alarm_panel="")
        following.tz = None
        assert following.shown_tz.key == kept


async def test_ha_loop_follows_the_panel(tmp_path):
    """With alarm_panel the connection also follows the panel: a change to a
    snapshot state is queued as a snapshot."""
    archive, ha, _, _, _ = build(tmp_path, camera_pictures=1)
    connected_ha(ha)
    ha.state_list = [
        {"entity_id": PANEL, "state": "triggered", "attributes": {}, "last_changed": "t"}
    ]
    async with running(archive.ha_loop()):
        await settle(lambda: archive.state.data["panel_cursor"] is not None)
        await ha.panel_events.put(panel_event("armed_night", "triggered", WHEN))
        await settle(lambda: len(archive.queue) == 3)
    assert keys(archive) == [
        FOLDER + n for n in ("kamera_front.jpg", "meta.json", "zustand.json.gz")
    ]


async def test_panel_events_without_a_change_are_skipped(tmp_path):
    archive, ha, _, _, _ = build(tmp_path)
    archive.state.data["panel_cursor"] = None
    ha.state_list = [
        {"entity_id": PANEL, "state": "triggered", "attributes": {}, "last_changed": "t"}
    ]
    async with running(archive.follow_panel()):
        await settle(lambda: archive.state.data["panel_cursor"] is not None)
        cursor = archive.state.data["panel_cursor"]
        # Only an attribute changed, or the panel was removed: no snapshot, the cursor stays
        await ha.panel_events.put(panel_event("triggered", "triggered", WHEN + timedelta(hours=1)))
        await ha.panel_events.put(
            {"variables": {"trigger": {"from_state": {"state": "triggered"}, "to_state": None}}}
        )
        await ha.panel_events.put({"variables": None})
        # The same change twice (e.g. replayed after a reconnect) gives one snapshot
        await ha.panel_events.put(panel_event("armed_night", "triggered", WHEN))
        await ha.panel_events.put(panel_event("armed_night", "triggered", WHEN))
        await ha.panel_events.put(panel_event("triggered", "disarmed", WHEN + timedelta(minutes=2)))
        await settle(lambda: any(k.endswith("_disarmed/meta.json") for k in keys(archive)))
    assert [k for k in keys(archive) if k.endswith("meta.json")] == [
        FOLDER + "meta.json",
        "snapshots/2026/10/31/20261031T101933.000000Z_disarmed/meta.json",
    ]
    assert cursor < archive.state.data["panel_cursor"] == (WHEN + timedelta(minutes=2)).isoformat()


async def test_request_without_its_time_takes_now(tmp_path):
    archive, ha, _, _, clock = build(tmp_path, alarm_panel="", camera_pictures=1)
    ha.state_list = [
        {"entity_id": "binary_sensor.doors_and_windows", "state": "off", "attributes": {}}
    ]
    event = request_event(WHEN)
    del event["time_fired"]
    event["data"] = ["not", "a", "dict"]
    async with running(archive.follow_requests()):
        await ha.request_events.put(event)
        await settle(lambda: len(archive.queue) == 3)
    folder = "snapshots/2026/10/31/20261031T080000.000000Z_request/"  # the clock's 08:00
    assert folder + "meta.json" in keys(archive)
    meta = json.loads(
        archive.queue.body(next(i for i in archive.queue.items() if i.key.endswith("meta.json")))
    )
    assert meta["time"] == clock().isoformat() and meta.get("reason") is None


async def test_snapshot_of_all_entities(tmp_path):
    archive, ha, _, _, _ = build(tmp_path, snapshot_all_entities=True, camera_states=[])
    ha.state_list = [
        {"entity_id": e, "state": "on", "attributes": {}} for e in ("switch.b", PANEL, "light.a")
    ]
    await archive.snapshot(WHEN, "armed_night", "triggered", {}, None, reconstructed=False)
    item = next(i for i in archive.queue.items() if i.key.endswith("zustand.json.gz"))
    # Every entity, not only the panel and snapshot_entities
    assert sorted(s["entity_id"] for s in unzip(archive.queue.body(item))["states"]) == [
        PANEL,
        "light.a",
        "switch.b",
    ]


async def test_groups_count_each_member_once(tmp_path):
    """A member in two groups, or groups that contain each other, is in the snapshot once."""
    archive, _, _, _, _ = build(tmp_path, snapshot_entities=["group.ground", "group.upstairs"])
    states = [
        {
            "entity_id": "group.ground",
            "attributes": {"entity_id": ["binary_sensor.door", "group.upstairs"]},
        },
        {
            "entity_id": "group.upstairs",
            "attributes": {
                "entity_id": ["binary_sensor.door", "group.ground", "binary_sensor.window", 7]
            },
        },
    ]
    assert await archive._entities(states) == [
        PANEL,
        "group.ground",
        "group.upstairs",
        "binary_sensor.door",
        "binary_sensor.window",
    ]


async def test_snapshot_when_home_assistant_goes_away(tmp_path):
    """The states do not come: nothing is queued and the pictures already
    being taken are given up, not left running."""
    archive, ha, _, _, _ = build(tmp_path)
    started, cancelled = asyncio.Event(), []

    async def camera(entity_id):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(entity_id)
            raise

    async def states():
        await started.wait()
        raise HAError("closed the connection (restart or stop)", down=True)

    ha.camera, ha.states = camera, states
    with pytest.raises(HAError):
        await archive.snapshot(WHEN, "armed_night", "triggered", {}, None, reconstructed=False)
    await settle(lambda: cancelled == ["camera.front"])
    assert len(archive.queue) == 0


async def test_fault_of_a_camera_is_no_missing_picture(tmp_path):
    """Only Home Assistant's errors mean "no picture"; anything else is a fault
    that reaches the loop (which logs it and connects again)."""
    archive, ha, _, _, _ = build(tmp_path)
    ha.state_list = [{"entity_id": PANEL, "state": "triggered", "attributes": {}}]

    async def camera(entity_id):
        raise RuntimeError("bug")

    ha.camera = camera
    with pytest.raises(RuntimeError, match="bug"):
        await archive.snapshot(WHEN, "armed_night", "triggered", {}, None, reconstructed=False)
    assert len(archive.queue) == 0


async def test_camera_gone_in_the_middle_of_a_series(tmp_path, monkeypatch, caplog):
    archive, ha, _, _, _ = build(
        tmp_path, cameras=["camera.front", "camera.back"], camera_pictures=3, camera_interval=1
    )
    short_sleeps(monkeypatch)
    ha.pictures["camera.back"] = b"\xff\xd8back"
    ha.state_list = [{"entity_id": PANEL, "state": "triggered", "attributes": {}}]
    original = ha.camera
    taken = []

    async def camera(entity_id):
        taken.append(entity_id)
        if entity_id == "camera.back" and taken.count("camera.back") == 2:
            raise HAError("camera.back: HTTP 500")
        return await original(entity_id)

    ha.camera = camera
    await archive.snapshot(WHEN, "armed_night", "triggered", {}, None, reconstructed=False)
    await asyncio.gather(*archive._series)
    # The second picture of the back camera is missing, the third is there
    assert keys(archive) == [
        FOLDER + n
        for n in (
            "kamera_back.jpg",
            "kamera_back_3.jpg",
            "kamera_front.jpg",
            "kamera_front_2.jpg",
            "kamera_front_3.jpg",
            "meta.json",
            "zustand.json.gz",
        )
    ]
    assert "No picture 2 of the series: camera.back: HTTP 500" in [
        r.getMessage() for r in caplog.records
    ]


async def test_fault_in_a_series_is_logged(tmp_path, monkeypatch, caplog):
    archive, ha, _, _, _ = build(tmp_path, camera_pictures=2, camera_interval=1)
    short_sleeps(monkeypatch)
    ha.state_list = [{"entity_id": PANEL, "state": "triggered", "attributes": {}}]
    original = ha.camera
    calls = []

    async def camera(entity_id):
        calls.append(entity_id)
        if len(calls) > 1:
            raise RuntimeError("bug in the series")
        return await original(entity_id)

    ha.camera = camera
    await archive.snapshot(WHEN, "armed_night", "triggered", {}, None, reconstructed=False)
    await settle(lambda: not archive._series)
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert [r.getMessage() for r in errors] == ["Picture series failed"]
    assert str(errors[0].exc_info[1]) == "bug in the series"
    # The snapshot itself is complete
    assert FOLDER + "meta.json" in keys(archive)


# --- R2 ----------------------------------------------------------------------------
async def test_refused_key_is_an_error_at_once(tmp_path, monkeypatch, caplog):
    """A refused key needs the user: logged as an error from the first
    failure on, while a passing network failure starts as a warning."""
    archive, _, r2, _, _ = build(tmp_path)
    r2.fail = R2AuthError("PUT x: HTTP 403 InvalidAccessKeyId", 403, "InvalidAccessKeyId")
    archive._enqueue("protokoll/2026/10/31/x.json", "log", "2026-10-31", b"x", "application/json")
    async with running(archive.upload_loop()):
        await settle(lambda: archive.upload_error is not None)
        r2.fail = R2Error("PUT x: Cannot connect")
        await settle(lambda: archive.r2_connected is False)
    levels = [
        (r.levelname, r.getMessage().split(";")[0])
        for r in caplog.records
        if "Upload of" in r.getMessage()
    ]
    assert levels[0] == (
        "ERROR",
        "Upload of protokoll/2026/10/31/x.json failed: PUT x: HTTP 403 InvalidAccessKeyId",
    )
    assert (
        "WARNING",
        "Upload of protokoll/2026/10/31/x.json failed: PUT x: Cannot connect",
    ) in levels


async def test_long_batch_is_saved_on_the_way(tmp_path, monkeypatch):
    """A batch that keeps coming is written to the state file every SAVE_EVERY
    seconds, not only at its end: a crash then uploads less again."""
    monkeypatch.setattr(app_module, "SAVE_EVERY", 0)
    archive, _, r2, _, _ = build(tmp_path)
    saves = []
    original = archive.state.save
    monkeypatch.setattr(
        archive.state, "save", lambda: (saves.append(len(archive.queue)), original())
    )
    for n in range(3):
        archive._enqueue(
            f"protokoll/2026/10/31/{n}.json", "log", "2026-10-31", b"x", "application/json"
        )
    async with running(archive.upload_loop()):
        await settle(lambda: not len(archive.queue))
    assert len(r2.objects) == 3 and saves == [3, 2, 1]


async def test_restore_waits_for_the_guard(tmp_path, monkeypatch):
    archive, _, r2, _, _ = build(tmp_path, guard_usage=None)
    archive._restored.clear()
    sleeps = []
    short_sleeps(monkeypatch, sleeps)
    task = asyncio.create_task(archive.restore_index())
    await settle(lambda: len(sleeps) >= 2)
    assert sleeps[:2] == [60, 60] and r2.calls == []  # no figure: nothing listed
    archive.guard.update(Usage(0, 0, 0), asyncio.get_running_loop().time(), (2026, 10))
    await settle(archive._restored.is_set)
    await task
    assert [c[0] for c in r2.calls] == ["LIST", "LIST", "LIST"]


# --- Without api_token ----------------------------------------------------------------
async def test_without_api_token_the_cloudflare_loops_end(tmp_path):
    archive, _, _, _, _ = build(tmp_path, api_token="", free_tier_guard=False)
    archive.cloudflare = None
    async with asyncio.timeout(1):
        await archive.usage_loop()
        await archive.token_loop()
        await archive.rules_loop()
    assert archive.token_expiring() is None and archive.rules_logged is None


# --- Cloudflare --------------------------------------------------------------------
async def test_usage_loop(tmp_path, monkeypatch, caplog):
    archive, _, _, cf, _clock = build(tmp_path, guard_usage=None)
    sleeps = []
    short_sleeps(monkeypatch, sleeps)

    async def usage(now):
        if isinstance(cf.result, Exception):
            raise cf.result
        return cf.result

    cf.usage = usage
    cf.result = CloudflareError("GraphQL: HTTP 503")
    async with running(archive.usage_loop()):
        await settle(lambda: sleeps)
        # No figure: the guard holds everything back, the status shows why
        assert archive.guard.usage is None and archive.changed.is_set()
        assert "R2 usage not read: GraphQL: HTTP 503" in [r.getMessage() for r in caplog.records]
        cf.result = Usage(10, 100, 5_000, bucket_storage_bytes=4_000)
        await settle(lambda: archive.guard.usage is not None)
    assert archive.guard.usage.storage_bytes == 5_000
    assert archive.state.data["storage_days"] == {"2026-10-31": [5_000, 4_000]}
    assert sleeps[0] == 900


async def test_storage_samples_keep_the_highest_of_60_days(tmp_path, monkeypatch):
    archive, _, _, _, _clock = build(tmp_path)
    days = archive.state.data["storage_days"]
    start = datetime(2026, 8, 1, 12, tzinfo=UTC)
    for n in range(61):
        archive._storage_sample(
            start + timedelta(days=n), Usage(0, 0, 1_000 + n, bucket_storage_bytes=n)
        )
    assert len(days) == 60 and "2026-08-01" not in days and min(days) == "2026-08-02"
    # Lower figures later the same day change nothing, and nothing is saved
    saves = []
    monkeypatch.setattr(archive.state, "save", lambda: saves.append(1))
    last = start + timedelta(days=60)
    archive._storage_sample(last + timedelta(hours=3), Usage(0, 0, 10, bucket_storage_bytes=0))
    assert days[last.date().isoformat()] == [1_060, 60] and saves == []
    archive._storage_sample(last + timedelta(hours=4), Usage(0, 0, 10, bucket_storage_bytes=99))
    assert days[last.date().isoformat()] == [1_060, 99] and saves == [1]


async def test_token_not_verified_is_tried_hourly(tmp_path, monkeypatch, caplog):
    archive, _, _, cf, clock = build(tmp_path)
    sleeps = []
    short_sleeps(monkeypatch, sleeps)
    answers = [CloudflareError("token verify: HTTP 401"), clock() + timedelta(days=3)]

    async def token_expiry():
        answer = answers[0] if len(answers) == 1 else answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    cf.token_expiry = token_expiry
    async with running(archive.token_loop()):
        await settle(lambda: archive.token_checked)
        await settle(lambda: len(sleeps) >= 2)
    assert sleeps[:2] == [3600, 24 * 3600]
    messages = [(r.levelname, r.getMessage()) for r in caplog.records]
    assert ("WARNING", "api_token not verified: token verify: HTTP 401") in messages
    # Three days left: a warning to renew it
    assert (
        "WARNING",
        "api_token expires on 2026-11-03T08:00:00+00:00; renew it and set the new one",
    ) in messages
    assert archive.token_expiring() is True


async def test_rules_not_read(tmp_path, caplog):
    archive, _, _, cf, _ = build(tmp_path)
    caplog.set_level(logging.INFO, logger="r2_archive")

    async def lifecycle_rules():
        raise CloudflareError("rules: HTTP 403")

    cf.lifecycle_rules = lifecycle_rules
    async with running(archive.rules_loop()):
        await settle(lambda: archive.rules_logged is not None)
    assert archive.rules_logged == "not read (rules: HTTP 403)"
    assert archive.health() == ["Home Assistant not connected"]  # no problem of the app's


# --- Summaries ----------------------------------------------------------------------
async def test_summary_loop(tmp_path, monkeypatch, caplog):
    """Writes each day's summary once it is due, stops at an R2 failure and
    tries again a minute later."""
    archive, _, r2, _, clock = build(tmp_path)
    sleeps = []
    short_sleeps(monkeypatch, sleeps)
    archive.state.data["installed"] = "2026-10-29"
    archive.state.data["uploaded"] = {"2026-10-31": ["protokoll/2026/10/31/x.json"]}
    clock.moment = datetime(2026, 10, 31, 23, 2, tzinfo=UTC)  # 00:02 on the 1st in Berlin
    r2.fail = R2Error("LIST: Cannot connect")
    async with running(archive.summary_loop()):
        await settle(lambda: archive.r2_connected is False)
        assert not any(k.startswith("zusammenfassung/") for k in r2.objects)
        r2.fail = None
        await settle(lambda: archive.state.summary_complete("2026-10-30"))
        await REAL_SLEEP(0.05)
        # The 31st is due only at 00:05
        assert sorted(r2.objects) == [
            "zusammenfassung/2026/10/2026-10-29.txt",
            "zusammenfassung/2026/10/2026-10-30.txt",
        ]
        clock.moment = datetime(2026, 10, 31, 23, 6, tzinfo=UTC)
        await settle(lambda: archive.state.summary_complete("2026-10-31"))
    assert set(sleeps) == {60}
    # A failure ends the round: the later days wait for the next minute instead of failing too
    failed = {r.getMessage() for r in caplog.records if "not written" in r.getMessage()}
    assert failed == {"Summary of 2026-10-29 not written: LIST: Cannot connect"}


async def test_summary_with_nothing_new_writes_nothing(tmp_path):
    """Written already and nothing came since: the day counts as covered, no new file."""
    archive, _, r2, _, _ = build(tmp_path)
    log_key = "protokoll/2026/10/30/20261030T190000.000000Z_0123abcd.json"
    r2.objects[log_key] = b"{}"
    archive.state.set_summary("2026-10-30", [log_key], 1)
    archive.state.data["uploaded"] = {"2026-10-30": [log_key]}
    assert await archive.summarize("2026-10-30")
    assert not any(k.startswith("zusammenfassung/") for k in r2.objects)
    assert [c[0] for c in r2.calls] == ["LIST", "LIST"]
    assert archive.state.data["summaries"]["2026-10-30"] == {"covered": [log_key], "files": 1}


async def test_summary_waits_for_the_guard_to_read_entries(tmp_path):
    archive, _, r2, _, _ = build(tmp_path, guard_usage=Usage(0, LIMITS["class_b"] - 1, 0))
    for n in range(2):
        r2.objects[f"protokoll/2026/10/30/20261030T19000{n}.000000Z_0123abcd.json"] = b"{}"
    assert not await archive.summarize("2026-10-30")
    assert [c[0] for c in r2.calls] == ["LIST", "LIST"]  # listed, but nothing read
    assert archive.state.data["summaries"] == {}


async def test_summary_waits_for_the_guard_to_store_it(tmp_path):
    archive, _, r2, _, _ = build(tmp_path, guard_usage=Usage(0, 0, LIMITS["storage"] - 10))
    assert not await archive.summarize("2026-10-30")
    assert not any(c[0] == "PUT" for c in r2.calls)
    assert archive.state.data["summaries"] == {}
    assert archive.state.data["last_summary"] is None
