"""The shared fakes for Home Assistant, R2 and Cloudflare, and a configuration
made from options; puts the archive package on the path. Without pytest, so
scripts/screenshots.py can serve its demo data with them inside the image."""

import asyncio
from datetime import UTC, datetime
import gzip
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "r2_alarm_archive/rootfs/usr/lib"))

from r2_archive import config as cfg_module
from r2_archive.cloudflare import Usage
from r2_archive.r2 import R2Error

BERLIN = ZoneInfo("Europe/Berlin")
ACCOUNT = "0123456789abcdef0123456789abcdef"


def options(**extra):
    opts = {
        "account_id": ACCOUNT,
        "bucket": "alarm-archive",
        "jurisdiction": "default",
        "access_key_id": "AKID",
        "secret_access_key": "SECRET",
        "api_token": "TOKEN",
        "free_tier_guard": True,
        "log_entity": "input_boolean.alarm_log",
        "alarm_panel": "alarm_control_panel.home",
        "snapshot_states": ["armed_away", "armed_night", "triggered", "disarmed"],
        "snapshot_entities": ["binary_sensor.doors_and_windows"],
        "snapshot_all_entities": False,
        "cameras": ["camera.front"],
        "camera_states": ["armed_night", "triggered"],
        "mqtt_host": "localhost",
    }
    opts.update(extra)
    return opts


def make_config(tmp_path, **extra):
    path = tmp_path / "options.json"
    path.write_text(json.dumps(options(**extra)))
    return cfg_module.load(path)


class FakeR2:
    """Stands in for R2: objects by key, PUT only once, optional failures."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.fail: Exception | None = None
        self.calls: list[tuple[str, str]] = []

    async def put_once(self, key, body, content_type):
        self.calls.append(("PUT", key))
        if self.fail:
            raise self.fail
        if key in self.objects:
            return False
        self.objects[key] = body
        return True

    async def get(self, key):
        self.calls.append(("GET", key))
        if self.fail:
            raise self.fail
        if key not in self.objects:
            raise R2Error(f"GET {key}: HTTP 404", 404, "NoSuchKey")
        return self.objects[key]

    async def check(self):
        self.calls.append(("HEAD", ""))
        if self.fail:
            raise self.fail

    async def list(self, prefix):
        self.calls.append(("LIST", prefix))
        if self.fail:
            raise self.fail
        return sorted(k for k in self.objects if k.startswith(prefix))


class FakeHA:
    """Stands in for Home Assistant: states, history, cameras and three
    subscriptions fed from queues."""

    def __init__(self):
        self.state_list: list[dict] = []
        self.user_list: list[dict] = []
        self.history_data: dict[str, list[dict]] = {}
        self.history_calls: list[tuple] = []
        self.pictures: dict[str, bytes] = {"camera.front": b"\xff\xd8jpeg"}
        self.log_events: asyncio.Queue = asyncio.Queue()
        self.panel_events: asyncio.Queue = asyncio.Queue()
        self.request_events: asyncio.Queue = asyncio.Queue()
        self.log_start: str | None = None

    async def states(self):
        return self.state_list

    async def users(self):
        return self.user_list

    async def history(self, entity_ids, start, end=None, attributes=True):
        self.history_calls.append((tuple(entity_ids), start, end))
        return {e: self.history_data[e] for e in entity_ids if e in self.history_data}

    async def camera(self, entity_id):
        from r2_archive.ha import HAError

        if entity_id not in self.pictures:
            raise HAError(f"{entity_id}: HTTP 500")
        return self.pictures[entity_id]

    async def logbook(self, entity_id, start):
        self.log_start = start
        while True:
            yield await self.log_events.get()

    async def panel_changes(self, entity_id):
        while True:
            yield await self.panel_events.get()

    async def snapshot_requests(self):
        while True:
            yield await self.request_events.get()


SMALL_USAGE = Usage(10, 100, 1000)


class FakeCloudflare:
    def __init__(self, usage=SMALL_USAGE):
        self.result = usage
        self.lifecycle: list[dict] = []
        self.locks: list[dict] = []
        self.expiry = None

    async def token_expiry(self):
        return self.expiry

    async def usage(self, now):
        return self.result

    async def lifecycle_rules(self):
        return self.lifecycle

    async def lock_rules(self):
        return self.locks


class Clock:
    def __init__(self, moment=datetime(2026, 10, 31, 8, 0, tzinfo=UTC)):
        self.moment = moment

    def __call__(self):
        return self.moment


def unzip(body: bytes) -> dict:
    return json.loads(gzip.decompress(body))


class MqttBroker:
    """A real broker on a socket, as small as the MQTT client needs it: it takes
    connections and retained values, and can be restarted."""

    def __init__(self) -> None:
        self.port = 0
        self.connects = 0
        self.retained: dict[str, str] = {}
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self._server
        self._server.close()
        for writer in list(self._writers):
            writer.close()
        await self._server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            while True:
                head = (await reader.readexactly(1))[0]
                size = shift = 0
                while True:
                    byte = (await reader.readexactly(1))[0]
                    size |= (byte & 0x7F) << shift
                    shift += 7
                    if byte < 0x80:
                        break
                body = await reader.readexactly(size)
                if head >> 4 == 1:  # CONNECT
                    self.connects += 1
                    writer.write(b"\x20\x02\x00\x00")
                elif head >> 4 == 3:  # PUBLISH with QoS 1
                    end = 2 + int.from_bytes(body[:2])
                    self.retained[body[2:end].decode()] = body[end + 2 :].decode()
                    writer.write(b"\x40\x02" + body[end : end + 2])
                elif head >> 4 == 12:  # PINGREQ
                    writer.write(b"\xd0\x00")
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            self._writers.discard(writer)
            writer.close()
