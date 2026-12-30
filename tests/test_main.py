"""The app's start and its MQTT side, with a stand-in broker and Supervisor:
the broker found through the Supervisor, the connection with its backoff,
discovery and "online" after every connect, "offline" at a regular stop."""

import asyncio
import contextlib
import io
import json
import logging
import os
import runpy
import signal
import sys
import urllib.error

import aiomqtt
import pytest

from conftest import make_config
from fakes import MqttBroker
from r2_archive import __main__ as main_module, config as cfg_module, discovery as d

CTX = d.Context(prefix="homeassistant", version="1.2.3", config_url=None)
# The real ones: the tests below put stand-ins in their place
REAL_SLEEP = asyncio.sleep
REAL_TIMEOUT = asyncio.timeout


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        await REAL_SLEEP(0)

    monkeypatch.setattr(main_module, "BACKOFF", (5, 15, 60, 300))
    monkeypatch.setattr(main_module.asyncio, "sleep", sleep)
    return sleeps


async def settle(condition, timeout=2.0):
    async with REAL_TIMEOUT(timeout):
        while not condition():
            await REAL_SLEEP(0.01)


# --- A broker -------------------------------------------------------------------
class Broker:
    """Stands in for the MQTT broker: refuses the next connects in `refuse`,
    keeps retained values and drops a session when told to."""

    def __init__(self):
        self.refuse = 0
        self.connects: list[dict] = []
        self.retained: dict[str, str] = {}
        self.published: list[tuple[str, str]] = []
        self.drop = asyncio.Event()  # set: the session's next publish fails
        self.down = False  # publishing fails until a new session

    def client(self, host, port, **kwargs):
        return Session(self, host, port, kwargs)


class Session:
    def __init__(self, broker, host, port, kwargs):
        self.broker, self.host, self.port, self.kwargs = broker, host, port, kwargs

    async def __aenter__(self):
        b = self.broker
        b.connects.append({"host": self.host, "port": self.port, **self.kwargs})
        if b.refuse:
            b.refuse -= 1
            raise aiomqtt.MqttError("Connection refused")
        b.down = False
        return self

    async def __aexit__(self, *exc):
        return False

    @property
    async def messages(self):
        await asyncio.Event().wait()  # none, and no break noticed before the next publish
        yield

    async def publish(self, topic, payload, qos=0, retain=False):
        b = self.broker
        if b.drop.is_set():
            b.drop.clear()
            b.down = True
        if b.down:
            raise aiomqtt.MqttError("Disconnected during message iteration")
        text = payload.decode() if isinstance(payload, bytes) else payload
        assert qos == 1 and retain
        b.published.append((topic, text))
        b.retained[topic] = text


class Status:
    """What mqtt_loop reads from the archive: its values and the change event."""

    def __init__(self, **values):
        self.values = {"archiving": True, "queue": 0, "last_upload": None, **values}
        self.changed = asyncio.Event()

    def status(self):
        return dict(self.values)

    def set(self, **values):
        self.values.update(values)
        self.changed.set()


@pytest.fixture
def broker(monkeypatch):
    b = Broker()
    monkeypatch.setattr(main_module.aiomqtt, "Client", b.client)
    return b


def session_starts(broker):
    """The index of each session's first publish: the discovery of the device."""
    return [
        i
        for i, (topic, _) in enumerate(broker.published)
        if topic == d.device_topic("homeassistant")
    ]


# --- Payloads --------------------------------------------------------------------
def test_payloads_as_home_assistant_reads_them():
    assert main_module.payload(None) == "None"  # unknown
    assert main_module.payload(True) == "ON"
    assert main_module.payload(False) == "OFF"
    assert main_module.payload(0) == "0"
    assert main_module.payload("2026-10-31T08:00:00+00:00") == "2026-10-31T08:00:00+00:00"


# --- The broker -------------------------------------------------------------------
async def test_broker_from_the_options_asks_no_supervisor(tmp_path):
    cfg = make_config(
        tmp_path, mqtt_host="mqtt.lan", mqtt_port=8883, mqtt_username="u", mqtt_password="p"
    )

    def lookup():
        raise AssertionError("the Supervisor was asked")

    assert await main_module.find_broker(cfg, lookup) == {
        "host": "mqtt.lan",
        "port": 8883,
        "username": "u",
        "password": "p",
    }


async def test_broker_is_asked_for_until_the_supervisor_knows_one(tmp_path, caplog, no_waiting):
    cfg = make_config(tmp_path, mqtt_host="")
    answers = [cfg_module.BrokerUnavailable("no MQTT broker available")] * 5 + [
        {"host": "core-mosquitto", "port": 1883, "username": "addons", "password": "x"}
    ]

    def lookup():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    broker = await main_module.find_broker(cfg, lookup)
    assert broker["host"] == "core-mosquitto"
    assert no_waiting == [5, 15, 60, 300, 300]
    # One warning, not one per attempt
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == [
        "no MQTT broker available; archiving goes on, the status entities wait for a broker"
    ]


class SupervisorAnswer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_supervisor_broker(monkeypatch):
    asked = []

    def urlopen(req, timeout):
        asked.append((req.full_url, req.get_header("Authorization"), timeout))
        return SupervisorAnswer(
            json.dumps(
                {
                    "result": "ok",
                    "data": {
                        "host": "core-mosquitto",
                        "port": 1883,
                        "ssl": False,
                        "protocol": "3.1.1",
                        "username": "addons",
                        "password": "secret",
                    },
                }
            ).encode()
        )

    monkeypatch.setenv("SUPERVISOR_TOKEN", "tok")
    monkeypatch.setattr(cfg_module.urllib.request, "urlopen", urlopen)
    assert cfg_module.supervisor_mqtt() == {
        "host": "core-mosquitto",
        "port": 1883,
        "username": "addons",
        "password": "secret",
    }
    assert asked == [("http://supervisor/services/mqtt", "Bearer tok", 10)]


def test_supervisor_broker_without_login_and_port(monkeypatch):
    monkeypatch.setenv("SUPERVISOR_TOKEN", "tok")
    monkeypatch.setattr(
        cfg_module.urllib.request,
        "urlopen",
        lambda req, timeout: SupervisorAnswer(
            json.dumps(
                {"data": {"host": "broker", "port": None, "username": "", "password": ""}}
            ).encode()
        ),
    )
    assert cfg_module.supervisor_mqtt() == {
        "host": "broker",
        "port": 1883,
        "username": None,
        "password": None,
    }


@pytest.mark.parametrize(
    "answer",
    [
        urllib.error.HTTPError(
            "http://supervisor/services/mqtt", 400, "service not available", {}, None
        ),
        urllib.error.URLError("Name or service not known"),
        b"<html>not json</html>",
        b'{"result": "error"}',
    ],
)
def test_supervisor_without_broker(monkeypatch, answer):
    def urlopen(req, timeout):
        if isinstance(answer, Exception):
            raise answer
        return SupervisorAnswer(answer)

    monkeypatch.setenv("SUPERVISOR_TOKEN", "tok")
    monkeypatch.setattr(cfg_module.urllib.request, "urlopen", urlopen)
    with pytest.raises(cfg_module.BrokerUnavailable, match="install the Mosquitto broker app"):
        cfg_module.supervisor_mqtt()


def test_no_supervisor_to_ask(monkeypatch):
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)

    def urlopen(req, timeout):
        raise AssertionError("asked without a token")

    monkeypatch.setattr(cfg_module.urllib.request, "urlopen", urlopen)
    with pytest.raises(cfg_module.BrokerUnavailable, match="no Supervisor"):
        cfg_module.supervisor_mqtt()


# --- The MQTT loop ------------------------------------------------------------------
@contextlib.asynccontextmanager
async def mqtt_running(cfg, status):
    task = asyncio.create_task(main_module.mqtt_loop(cfg, status, CTX, "abc123_r2_alarm_archive"))
    try:
        yield task
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_connect_discovery_and_status(tmp_path, broker):
    cfg = make_config(tmp_path, mqtt_host="mqtt.lan", mqtt_username="u", mqtt_password="p")
    broker.retained[d.topic("bucket_rules")] = "OFF"  # of a removed entity
    status = Status()
    async with mqtt_running(cfg, status):
        await settle(lambda: d.topic("queue") in broker.retained)
        connect = broker.connects[0]
        assert (connect["host"], connect["port"], connect["username"], connect["password"]) == (
            "mqtt.lan",
            1883,
            "u",
            "p",
        )
        assert connect["identifier"] == "abc123_r2_alarm_archive-archive"
        will = connect["will"]
        assert (will.topic, will.payload, will.qos, will.retain) == (
            d.AVAILABILITY,
            "offline",
            1,
            True,
        )
        # The device first, then online, then the removed entities emptied
        assert broker.published[:4] == [
            (d.device_topic("homeassistant"), json.dumps(d.device_payload(CTX))),
            (d.AVAILABILITY, "online"),
            (d.topic("bucket_rules"), ""),
            (d.topic("bucket_rules/attributes"), ""),
        ]
        assert broker.retained[d.topic("archiving")] == "ON"
        assert broker.retained[d.topic("last_upload")] == "None"

        # A change sends only the value that changed
        before = len(broker.published)
        status.set(queue=3)
        await settle(lambda: broker.retained[d.topic("queue")] == "3")
        await REAL_SLEEP(0.02)
        assert broker.published[before:] == [(d.topic("queue"), "3")]
    # A regular stop says offline itself; the last will only covers a dying app
    assert broker.published[-1] == (d.AVAILABILITY, "offline")
    assert broker.retained[d.AVAILABILITY] == "offline"


async def test_values_are_sent_again_every_minute(tmp_path, broker, monkeypatch):
    """Without an event the loop still looks every 60 s (the guard's figure ages)."""
    timeouts = []

    def short_timeout(seconds):
        timeouts.append(seconds)
        return REAL_TIMEOUT(0.01)

    monkeypatch.setattr(main_module.asyncio, "timeout", short_timeout)
    status = Status()
    reads = []
    original = status.status
    status.status = lambda: (reads.append(1), original())[1]
    async with mqtt_running(make_config(tmp_path), status):
        await settle(lambda: len(reads) >= 3)
    assert set(timeouts) == {60}
    # Unchanged values are not sent twice
    assert [t for t, _ in broker.published].count(d.topic("queue")) == 1


async def test_broker_not_there_then_backoff(tmp_path, broker, no_waiting, caplog):
    broker.refuse = 3
    async with mqtt_running(make_config(tmp_path), Status()):
        await settle(lambda: d.topic("queue") in broker.retained)
    assert len(broker.connects) == 4
    assert no_waiting[:3] == [5, 15, 60]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == [f"MQTT: Connection refused; connecting again in {s} s" for s in (5, 15, 60)]


async def test_lost_connection_reconnects_with_discovery_and_all_values(
    tmp_path, broker, no_waiting
):
    status = Status()
    async with mqtt_running(make_config(tmp_path), status):
        await settle(lambda: d.topic("queue") in broker.retained)
        # The broker restarts: the session dies at the next publish and refuses once
        broker.retained.clear()
        broker.refuse = 1
        broker.drop.set()
        status.set(queue=1)
        await settle(
            lambda: len(session_starts(broker)) == 2 and d.topic("last_upload") in broker.retained
        )
    assert len(broker.connects) == 3
    # The backoff starts over after a good connection: first failure 5 s, then 15 s
    assert no_waiting[:2] == [5, 15]
    second = broker.published[session_starts(broker)[1] :]
    assert second[1] == (d.AVAILABILITY, "online")
    # Everything again on the new connection, the value that changed meanwhile included
    sent = dict(second)
    assert sent[d.topic("queue")] == "1" and sent[d.topic("archiving")] == "ON"


async def test_broker_restart_is_noticed_without_a_change(tmp_path):
    """Against a real connection: no value changes, still the app is back with
    the restarted broker, which has forgotten everything."""
    mqtt = MqttBroker()
    await mqtt.start()
    cfg = make_config(tmp_path, mqtt_host="127.0.0.1", mqtt_port=mqtt.port)
    task = asyncio.create_task(main_module.mqtt_loop(cfg, Status(), CTX, "slug"))
    try:
        await settle(lambda: d.topic("last_upload") in mqtt.retained, 5)
        await mqtt.stop()
        mqtt.retained.clear()
        await mqtt.start()
        await settle(lambda: d.topic("last_upload") in mqtt.retained, 5)
        assert mqtt.connects == 2
        assert mqtt.retained[d.AVAILABILITY] == "online"
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await mqtt.stop()
    assert mqtt.retained[d.AVAILABILITY] == "offline"


async def test_backoff_starts_over_after_a_connection(tmp_path, broker, no_waiting):
    status = Status()
    broker.refuse = 2
    async with mqtt_running(make_config(tmp_path), status):
        await settle(lambda: len(session_starts(broker)) == 1)
        broker.refuse = 1
        broker.drop.set()
        status.set(queue=2)
        await settle(lambda: len(session_starts(broker)) == 2)
    assert no_waiting[:4] == [5, 15, 5, 15]


async def test_stop_on_a_dead_connection_raises_nothing(tmp_path, broker):
    """The offline message at the stop fails when the broker is gone already;
    the stop itself still goes through."""
    status = Status()
    task = asyncio.create_task(main_module.mqtt_loop(make_config(tmp_path), status, CTX, "slug"))
    await settle(lambda: d.topic("queue") in broker.retained)
    broker.down = True
    task.cancel()
    # A swallowed stop would connect again and run on: bounded, so that fails instead of hanging
    with pytest.raises(asyncio.CancelledError):
        async with REAL_TIMEOUT(2):
            await task
    assert broker.retained[d.AVAILABILITY] == "online"


# --- run and main ----------------------------------------------------------------------
async def test_run_needs_the_supervisor_token(tmp_path, monkeypatch):
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    with pytest.raises(cfg_module.ConfigError, match="homeassistant_api"):
        await main_module.run(make_config(tmp_path))


class Recorder:
    """Stands in for the archive and its clients; records what run starts."""

    def __init__(self):
        self.started: list[str] = []
        self.made: dict[str, tuple] = {}
        self.all_running = asyncio.Event()

    def part(self, name):
        recorder = self

        class Part:
            def __init__(self, *args, **kwargs):
                recorder.made[name] = (args, kwargs)
                self.queue = []

            def __getattr__(self, attr):
                if not attr.endswith("loop") and attr not in ("restore_index", "run"):
                    raise AttributeError(attr)

                async def loop():
                    recorder.started.append(f"{name}.{attr}")
                    if len(recorder.started) == 10:
                        recorder.all_running.set()
                    await asyncio.Event().wait()

                return loop

        return Part


@pytest.mark.parametrize("token", ["TOKEN", ""])
async def test_run_starts_every_part(tmp_path, monkeypatch, token):
    rec = Recorder()
    monkeypatch.setenv("SUPERVISOR_TOKEN", "sup")
    monkeypatch.setenv("APP_VERSION", "9.9.9")
    for name in ("HA", "R2", "Cloudflare", "Archive", "Web", "Queue", "State", "Cache"):
        monkeypatch.setattr(main_module, name, rec.part(name))
    monkeypatch.setattr(main_module, "DATA", tmp_path / "data")
    monkeypatch.setattr(main_module, "PUBLIC", tmp_path / "config")
    monkeypatch.setattr(main_module, "host_slug", lambda: "abc123_r2_alarm_archive")
    mqtt = []

    async def mqtt_loop(cfg, archive, ctx, slug):
        mqtt.append((ctx, slug))
        rec.started.append("mqtt_loop")
        await asyncio.Event().wait()

    monkeypatch.setattr(main_module, "mqtt_loop", mqtt_loop)
    cfg = make_config(tmp_path, api_token=token, free_tier_guard=bool(token))
    task = asyncio.create_task(main_module.run(cfg))
    await settle(rec.all_running.is_set)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(rec.started) == sorted(
        [
            "mqtt_loop",
            "Archive.restore_index",
            "Archive.ha_loop",
            "Archive.upload_loop",
            "Archive.check_loop",
            "Archive.usage_loop",
            "Archive.rules_loop",
            "Archive.token_loop",
            "Archive.summary_loop",
            "Web.run",
        ]
    )
    assert rec.made["HA"][0][1] == "sup"
    assert rec.made["Queue"][0] == (tmp_path / "data/queue", tmp_path / "config/quarantine")
    assert rec.made["State"][0] == (tmp_path / "data/state.json",)
    # Cloudflare only with an api_token; the archive gets None without one
    assert ("Cloudflare" in rec.made) is bool(token)
    assert (rec.made["Archive"][0][3] is None) is not bool(token)
    assert rec.made["Web"][1] == {"slug": "abc123_r2_alarm_archive", "version": "9.9.9"}
    ctx, slug = mqtt[0]
    assert slug == "abc123_r2_alarm_archive" and ctx.version == "9.9.9"
    assert ctx.config_url == "homeassistant://config/app/abc123_r2_alarm_archive/info"


async def test_run_outside_the_supervisor_uses_the_default_slug(tmp_path, monkeypatch):
    rec = Recorder()
    monkeypatch.setenv("SUPERVISOR_TOKEN", "sup")
    monkeypatch.delenv("APP_VERSION", raising=False)
    for name in ("HA", "R2", "Cloudflare", "Archive", "Web", "Queue", "State", "Cache"):
        monkeypatch.setattr(main_module, name, rec.part(name))
    monkeypatch.setattr(main_module, "host_slug", lambda: None)
    mqtt = []

    async def mqtt_loop(cfg, archive, ctx, slug):
        mqtt.append((ctx, slug))
        rec.started.append("mqtt_loop")
        await asyncio.Event().wait()

    monkeypatch.setattr(main_module, "mqtt_loop", mqtt_loop)
    task = asyncio.create_task(main_module.run(make_config(tmp_path)))
    await settle(rec.all_running.is_set)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    ctx, slug = mqtt[0]
    assert slug == "r2_alarm_archive" and ctx.version == "unknown"
    assert rec.made["Web"][1] == {"slug": None, "version": "unknown"}


def test_main_without_options_exits(monkeypatch, caplog):
    def load():
        raise cfg_module.ConfigError("/data/options.json not readable: gone")

    monkeypatch.setattr(cfg_module, "load", load)
    with pytest.raises(SystemExit) as stop:
        main_module.main()
    assert stop.value.code == 1
    assert caplog.records[-1].getMessage() == "/data/options.json not readable: gone"


def test_main_without_token_exits(tmp_path, monkeypatch, caplog):
    cfg = make_config(tmp_path)
    monkeypatch.setattr(cfg_module, "load", lambda: cfg)
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    with pytest.raises(SystemExit) as stop:
        main_module.main()
    assert stop.value.code == 1
    assert "no SUPERVISOR_TOKEN" in caplog.records[-1].getMessage()


def test_main_with_an_unreadable_state_exits(tmp_path, monkeypatch, caplog):
    """The app ends with the reason, and the watchdog may start it again."""
    cfg = make_config(tmp_path)
    monkeypatch.setattr(cfg_module, "load", lambda: cfg)
    monkeypatch.setattr(main_module, "DATA", tmp_path / "data")
    monkeypatch.setattr(main_module, "PUBLIC", tmp_path / "public")
    monkeypatch.setenv("SUPERVISOR_TOKEN", "token")
    (tmp_path / "data/state.json").mkdir(parents=True)  # there, but no file to read
    with pytest.raises(SystemExit) as stop:
        main_module.main()
    assert stop.value.code == 1
    assert "state.json cannot be read" in caplog.records[-1].getMessage()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_main_stops_on_a_signal(tmp_path, monkeypatch, caplog, sig):
    caplog.set_level(logging.INFO, logger="r2_archive")
    cfg = make_config(tmp_path, log_level="warning")
    monkeypatch.setattr(cfg_module, "load", lambda: cfg)
    stopped = []

    async def run(got):
        assert got is cfg
        try:
            os.kill(os.getpid(), sig)
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.append(True)
            raise

    monkeypatch.setattr(main_module, "run", run)
    main_module.main()  # returns: the signal stops it, no exit code
    assert stopped == [True]
    assert caplog.records[-1].getMessage() == "Stopped"
    assert logging.getLogger("aiomqtt").level == logging.WARNING


def test_python_m_runs_main(monkeypatch):
    def load():
        raise cfg_module.ConfigError("set account_id")

    monkeypatch.setattr(cfg_module, "load", load)
    # As python -m does it: the module runs fresh, not the copy the tests imported
    monkeypatch.delitem(sys.modules, "r2_archive.__main__")
    with pytest.raises(SystemExit) as stop:
        runpy.run_module("r2_archive", run_name="__main__")
    assert stop.value.code == 1
