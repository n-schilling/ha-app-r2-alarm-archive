"""The Home Assistant websocket client and the Cloudflare API client against
small fakes of both."""

import asyncio
import contextlib
from datetime import UTC, datetime

import aiohttp
from aiohttp import web
import pytest

from r2_archive.cloudflare import Cloudflare, CloudflareError, Usage
from r2_archive.ha import HA, HAError


class FakeCore:
    def __init__(self):
        self.token = "supervisor-token"
        self.sockets = []

        self.down = False

    def app(self):
        app = web.Application()
        app.router.add_get("/websocket", self.websocket)
        app.router.add_get("/api/camera_proxy/{entity}", self.camera)
        return app

    async def camera(self, request):
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return web.Response(status=401)
        if request.match_info["entity"] == "camera.front":
            return web.Response(body=b"jpeg", content_type="image/jpeg")
        return web.Response(status=500)

    async def websocket(self, request):
        if self.down:
            # The Supervisor's proxy while Core restarts
            return web.Response(status=502)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.append(ws)
        await ws.send_json({"type": "auth_required"})
        auth = await ws.receive_json()
        if auth.get("access_token") != self.token:
            await ws.send_json({"type": "auth_invalid", "message": "Invalid access token"})
            await ws.close()
            return ws
        await ws.send_json({"type": "auth_ok"})
        async for msg in ws:
            data = msg.json()
            kind, msg_id = data["type"], data["id"]
            if kind == "get_config":
                await ws.send_json(
                    {
                        "id": msg_id,
                        "type": "result",
                        "success": True,
                        "result": {"time_zone": "Europe/Berlin"},
                    }
                )
            elif kind == "get_states":
                await ws.send_json(
                    {
                        "id": msg_id,
                        "type": "result",
                        "success": True,
                        "result": [{"entity_id": "person.nora", "state": "home"}],
                    }
                )
            elif kind == "config/auth/list":
                await ws.send_json(
                    {
                        "id": msg_id,
                        "type": "result",
                        "success": True,
                        "result": [{"id": "wd", "name": "Wall Display"}],
                    }
                )
            elif kind == "logbook/event_stream":
                assert data["entity_ids"] == ["input_boolean.alarm_log"]
                await ws.send_json(
                    {"id": msg_id, "type": "result", "success": True, "result": None}
                )
                # Historical and live events can come batched in one frame
                await ws.send_json(
                    [
                        {
                            "id": msg_id,
                            "type": "event",
                            "event": {"events": [{"message": "alt", "when": 1.0}]},
                        },
                        {
                            "id": msg_id,
                            "type": "event",
                            "event": {"events": [{"message": "neu", "when": 2.0}]},
                        },
                    ]
                )
            elif kind == "subscribe_events":
                assert data["event_type"] == "r2_alarm_archive_snapshot"
                await ws.send_json(
                    {"id": msg_id, "type": "result", "success": True, "result": None}
                )
                await ws.send_json(
                    {
                        "id": msg_id,
                        "type": "event",
                        "event": {
                            "event_type": "r2_alarm_archive_snapshot",
                            "data": {"reason": "Guest opened the study"},
                            "time_fired": "2026-10-31T10:17:33.250000+00:00",
                            "context": {"user_id": None},
                        },
                    }
                )
            elif kind == "history/history_during_period":
                await ws.send_json(
                    {
                        "id": msg_id,
                        "type": "result",
                        "success": True,
                        "result": {e: [{"s": "on", "lu": 1.0}] for e in data["entity_ids"]},
                    }
                )
            else:
                await ws.send_json(
                    {
                        "id": msg_id,
                        "type": "result",
                        "success": False,
                        "error": {"code": "unknown_command", "message": "Unknown command."},
                    }
                )
        return ws


@pytest.fixture
async def core(aiohttp_server):
    fake = FakeCore()
    server = await aiohttp_server(fake.app())
    async with aiohttp.ClientSession() as http:
        yield fake, HA(http, fake.token, base=f"http://{server.host}:{server.port}"), http, server


async def test_websocket(core):
    _fake, ha, _, _ = core
    await ha.connect()
    assert (await ha.config())["time_zone"] == "Europe/Berlin"
    assert await ha.states() == [{"entity_id": "person.nora", "state": "home"}]
    assert await ha.users() == [{"id": "wd", "name": "Wall Display"}]
    history = await ha.history(["a.b"], "2026-10-31T00:00:00+00:00")
    assert history == {"a.b": [{"s": "on", "lu": 1.0}]}
    events = []
    async for event in ha.logbook("input_boolean.alarm_log", "2026-10-01T00:00:00+00:00"):
        events.append(event["events"][0]["message"])
        if len(events) == 2:
            break
    assert events == ["alt", "neu"]
    request = await anext(ha.snapshot_requests())
    assert request["data"] == {"reason": "Guest opened the study"}
    with pytest.raises(HAError, match="Unknown command"):
        await ha.call({"type": "nope"})
    assert await ha.camera("camera.front") == b"jpeg"
    with pytest.raises(HAError, match="HTTP 500"):
        await ha.camera("camera.kaputt")
    await ha.close()


async def test_websocket_closed_ends_waits(core):
    fake, ha, _, _ = core
    await ha.connect()
    stream = ha.logbook("input_boolean.alarm_log", "2026-10-01T00:00:00+00:00")
    await anext(stream)
    await fake.sockets[0].close()
    with pytest.raises(HAError):
        async with asyncio.timeout(2):
            async for _ in stream:
                pass
    with pytest.raises(HAError):
        await ha.wait_closed()
    await ha.close()


async def test_restart_is_named(core):
    """Home Assistant closing the line and the Supervisor's 502 while Core is
    away both say that Home Assistant is gone, not that the app failed."""
    fake, ha, _, _ = core
    await ha.connect()
    stream = ha.logbook("input_boolean.alarm_log", "2026-10-01T00:00:00+00:00")
    await anext(stream)
    await fake.sockets[0].close()
    with pytest.raises(HAError, match="closed the connection") as closed:
        async with asyncio.timeout(2):
            async for _ in stream:
                pass
    assert closed.value.down
    with pytest.raises(HAError, match="closed the connection"):
        await ha.wait_closed()
    await ha.close()
    fake.down = True
    with pytest.raises(HAError, match="Supervisor answers 502") as refused:
        await ha.connect()
    assert refused.value.down


async def test_websocket_refused(core):
    _, _, http, server = core
    ha = HA(http, "wrong", base=f"http://{server.host}:{server.port}")
    with pytest.raises(HAError, match="refused"):
        await ha.connect()


class FakeApi:
    def __init__(self):
        self.status = 200
        self.queries = []
        self.expires_on = "2027-01-31T23:59:59Z"

    def app(self):
        app = web.Application()
        app.router.add_post("/graphql", self.graphql)
        app.router.add_get("/accounts/{account}/r2/buckets/{bucket}/{what}", self.rules)
        app.router.add_get("/accounts/{account}/tokens/verify", self.account_token)
        app.router.add_get("/user/tokens/verify", self.user_token)
        return app

    async def account_token(self, request):
        # A user token is no account token
        return web.json_response({"success": False, "errors": [{"code": 1000}]}, status=401)

    async def user_token(self, request):
        return web.json_response(
            {
                "success": True,
                "result": {"id": "t", "status": "active", "expires_on": self.expires_on},
            }
        )

    async def graphql(self, request):
        if self.status != 200:
            return web.Response(status=self.status)
        body = await request.json()
        self.queries.append((request.headers, body["variables"]))
        return web.json_response(
            {
                "data": {
                    "viewer": {
                        "accounts": [
                            {
                                "operations": [
                                    {
                                        "sum": {"requests": 3},
                                        "dimensions": {"actionType": "PutObject"},
                                    }
                                ],
                                "storage": [
                                    {
                                        "max": {"payloadSize": 9, "metadataSize": 1},
                                        "dimensions": {"bucketName": "x"},
                                    }
                                ],
                            }
                        ]
                    }
                },
                "errors": None,
            }
        )

    async def rules(self, request):
        what = request.match_info["what"]
        return web.json_response(
            {"success": True, "errors": [], "result": {"rules": [{"id": what}]}}
        )


async def test_cloudflare(aiohttp_server):
    fake = FakeApi()
    server = await aiohttp_server(fake.app())
    async with aiohttp.ClientSession() as http:
        api = Cloudflare(
            http, "tok", "acc", "bucket", "eu", api=f"http://{server.host}:{server.port}"
        )
        usage = await api.usage(datetime(2026, 10, 31, 8, 0, tzinfo=UTC))
        assert usage == Usage(3, 0, 10)
        headers, variables = fake.queries[0]
        assert headers["Authorization"] == "Bearer tok" and headers["cf-r2-jurisdiction"] == "eu"
        assert variables["monthStart"] == "2026-10-01T00:00:00+00:00"
        assert variables["dayStart"] == "2026-10-30T08:00:00+00:00"
        assert await api.lifecycle_rules() == [{"id": "lifecycle"}]
        assert await api.lock_rules() == [{"id": "lock"}]
        assert await api.token_expiry() == datetime(2027, 1, 31, 23, 59, 59, tzinfo=UTC)
        fake.expires_on = None
        assert await api.token_expiry() is None
        fake.status = 403
        with pytest.raises(CloudflareError, match="refused"):
            await api.usage(datetime(2026, 10, 31, tzinfo=UTC))


async def test_stop_is_no_lost_connection(core):
    """Cancelling the wait (the app stops) must not turn into 'websocket closed'."""
    _, ha, _, _ = core
    await ha.connect()
    waiter = asyncio.create_task(ha.wait_closed())
    await asyncio.sleep(0.05)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await ha.close()


async def test_send_on_a_broken_line_is_an_ha_error(core, monkeypatch):
    """The line breaks between the check and the send: an HAError like any
    lost connection (the loop connects again), not a crash of the app."""
    _, ha, _, _ = core
    await ha.connect()

    async def broken(*args, **kwargs):
        raise ConnectionResetError("Cannot write to closing transport")

    monkeypatch.setattr(ha._ws, "send_json", broken)
    with pytest.raises(HAError, match="closing transport"):
        await ha.config()
    with pytest.raises(HAError, match="closing transport"):
        await anext(ha.snapshot_requests())
    assert not ha._results and not ha._streams
    await ha.close()


async def test_panel_trigger_uses_the_trigger_key(core):
    _, ha, _, _ = core
    sent = []
    await ha.connect()
    original = ha._ws.send_json

    async def spy(data, *args, **kwargs):
        sent.append(data)
        await original(data, *args, **kwargs)

    ha._ws.send_json = spy
    with pytest.raises(HAError):
        await anext(ha.panel_changes("alarm_control_panel.home"))
    assert sent[0]["trigger"] == {"trigger": "state", "entity_id": "alarm_control_panel.home"}
    await ha.close()


# --- Cloudflare answering with errors -----------------------------------------------
class OddApi:
    """A Cloudflare API that answers each path with what the test sets in `answers`:
    a status, a body (bytes or JSON) or nothing (the port is closed)."""

    def __init__(self):
        self.answers: dict[str, tuple[int, object]] = {}

    def app(self):
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.answer)
        return app

    async def answer(self, request):
        status, body = self.answers.get(request.match_info["path"], (404, {"success": False}))
        if isinstance(body, bytes):
            return web.Response(status=status, body=body, content_type="application/json")
        return web.json_response(body, status=status)


@pytest.fixture
async def odd_api(aiohttp_server):
    fake = OddApi()
    server = await aiohttp_server(fake.app())
    async with aiohttp.ClientSession() as http:
        yield (
            fake,
            Cloudflare(
                http, "tok", "acc", "bucket", "default", api=f"http://{server.host}:{server.port}"
            ),
        )


NOW = datetime(2026, 10, 31, 8, 0, tzinfo=UTC)
VERIFY = ("accounts/acc/tokens/verify", "user/tokens/verify")


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ((500, {}), r"graphql: HTTP 500"),
        ((200, b"<html>maintenance</html>"), r"graphql: .*"),
        (
            (200, {"data": None, "errors": [{"message": "quota exceeded"}]}),
            r"^GraphQL: quota exceeded$",
        ),
        (
            (200, {"data": {"viewer": {"accounts": []}}, "errors": None}),
            r"no R2 usage in the answer",
        ),
    ],
)
async def test_usage_not_read(odd_api, answer, message):
    fake, api = odd_api
    fake.answers["graphql"] = answer
    with pytest.raises(CloudflareError, match=message):
        await api.usage(NOW)


async def test_usage_of_the_own_bucket(odd_api):
    """The account's figures and, apart, the share of the archive's bucket;
    operations of other kinds count for neither class."""
    fake, api = odd_api
    fake.answers["graphql"] = (
        200,
        {
            "data": {
                "viewer": {
                    "accounts": [
                        {
                            "operations": [
                                {
                                    "sum": {"requests": 5},
                                    "dimensions": {
                                        "actionType": "PutObject",
                                        "bucketName": "bucket",
                                    },
                                },
                                {
                                    "sum": {"requests": 2},
                                    "dimensions": {
                                        "actionType": "PutObject",
                                        "bucketName": "other",
                                    },
                                },
                                {
                                    "sum": {"requests": 7},
                                    "dimensions": {
                                        "actionType": "GetObject",
                                        "bucketName": "bucket",
                                    },
                                },
                                {
                                    "sum": {"requests": 9},
                                    "dimensions": {
                                        "actionType": "DeleteObject",
                                        "bucketName": "bucket",
                                    },
                                },
                            ],
                            "storage": [
                                {
                                    "max": {"payloadSize": 90, "metadataSize": 10},
                                    "dimensions": {"bucketName": "bucket"},
                                },
                                {"max": {"payloadSize": 50}, "dimensions": {"bucketName": "other"}},
                            ],
                        }
                    ]
                }
            },
            "errors": None,
        },
    )
    assert await api.usage(NOW) == Usage(7, 7, 150, 5, 7, 100)


async def test_rules_not_read(odd_api):
    fake, api = odd_api
    fake.answers["accounts/acc/r2/buckets/bucket/lifecycle"] = (
        200,
        {"success": False, "errors": [{"code": 10006, "message": "bucket not found"}]},
    )
    with pytest.raises(CloudflareError, match=r"lifecycle rules: .*bucket not found"):
        await api.lifecycle_rules()
    fake.answers["accounts/acc/r2/buckets/bucket/lock"] = (200, {"success": True, "result": None})
    assert await api.lock_rules() == []


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ({VERIFY[0]: (500, {})}, r"tokens/verify: HTTP 500"),
        ({VERIFY[0]: (200, b"not json")}, r"tokens/verify: "),
        (
            {VERIFY[0]: (200, {"success": True, "result": {"status": "disabled"}})},
            r"not active: disabled",
        ),
        (
            {VERIFY[1]: (200, {"success": False, "errors": [{"code": 1000}]})},
            r"not active: \[\{'code': 1000\}\]",
        ),
        (
            {
                VERIFY[0]: (
                    200,
                    {"success": True, "result": {"status": "active", "expires_on": "soon"}},
                )
            },
            r"unreadable expires_on 'soon'",
        ),
        ({VERIFY[0]: (401, {}), VERIFY[1]: (400, {})}, r"^api_token could not be verified$"),
    ],
)
async def test_token_not_verified(odd_api, answers, message):
    fake, api = odd_api
    fake.answers.update(answers)
    with pytest.raises(CloudflareError, match=message):
        await api.token_expiry()


async def test_cloudflare_not_reachable(unused_tcp_port):
    async with aiohttp.ClientSession() as http:
        api = Cloudflare(
            http, "tok", "acc", "bucket", "default", api=f"http://127.0.0.1:{unused_tcp_port}"
        )
        for call in (api.usage(NOW), api.lifecycle_rules(), api.token_expiry()):
            with pytest.raises(CloudflareError, match=f"127.0.0.1:{unused_tcp_port}"):
                await call


# --- Home Assistant answering oddly -------------------------------------------------
class OddCore:
    """A websocket that greets as `greeting` says, or a handshake answered with `status`."""

    def __init__(self, greeting=None, status=None):
        self.greeting, self.status = greeting, status

    def app(self):
        app = web.Application()
        app.router.add_get("/websocket", self.websocket)
        return app

    async def websocket(self, request):
        if self.status:
            return web.Response(status=self.status)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        if self.greeting == "binary":
            await ws.send_bytes(b"\x00")
        else:
            await ws.send_json(self.greeting)
        await ws.receive()
        return ws


@pytest.mark.parametrize(
    ("core_kwargs", "message", "down"),
    [
        ({"greeting": {"type": "hello"}}, r"unexpected greeting", False),
        ({"greeting": "binary"}, r"websocket: ", False),
        ({"status": 401}, r"websocket: 401", False),
        ({"status": 504}, r"Supervisor answers 504", True),
    ],
)
async def test_websocket_not_opened(aiohttp_server, core_kwargs, message, down):
    server = await aiohttp_server(OddCore(**core_kwargs).app())
    async with aiohttp.ClientSession() as http:
        ha = HA(http, "tok", base=f"http://{server.host}:{server.port}")
        with pytest.raises(HAError, match=message) as err:
            await ha.connect()
    assert err.value.down is down


async def test_home_assistant_not_reachable(unused_tcp_port):
    async with aiohttp.ClientSession() as http:
        ha = HA(http, "tok", base=f"http://127.0.0.1:{unused_tcp_port}")
        with pytest.raises(HAError, match="websocket: ") as err:
            await ha.connect()
        assert not err.value.down
        with pytest.raises(HAError, match=f"camera.front: .*127.0.0.1:{unused_tcp_port}"):
            await ha.camera("camera.front")


async def test_requests_before_the_connection(core):
    _, ha, _, _ = core
    with pytest.raises(HAError, match="not connected"):
        await ha.config()
    with pytest.raises(HAError, match="not connected"):
        await anext(ha.snapshot_requests())
    # Never connected: waiting for the end ends at once
    with pytest.raises(HAError, match="websocket closed"):
        await ha.wait_closed()


async def test_request_without_an_answer(core, monkeypatch):
    _fake, ha, _, _ = core
    await ha.connect()
    original = ha._ws.send_json

    async def swallow(data, *args, **kwargs):
        if data.get("type") != "get_states":
            await original(data, *args, **kwargs)

    monkeypatch.setattr(ha._ws, "send_json", swallow)
    with pytest.raises(HAError, match=r"get_states: no answer in 0 s"):
        await ha.call({"type": "get_states"}, timeout=0.05)
    assert not ha._results
    await ha.close()


async def test_history_with_an_end(core, monkeypatch):
    _, ha, _, _ = core
    await ha.connect()
    sent = []
    original = ha._ws.send_json

    async def spy(data, *args, **kwargs):
        sent.append(data)
        await original(data, *args, **kwargs)

    monkeypatch.setattr(ha._ws, "send_json", spy)
    await ha.history(
        ["a.b"], "2026-10-31T10:00:00+00:00", "2026-10-31T10:00:00.001000+00:00", attributes=False
    )
    assert (
        sent[0]["end_time"] == "2026-10-31T10:00:00.001000+00:00"
        and sent[0]["no_attributes"] is True
    )
    await ha.close()


async def test_binary_frame_ends_the_connection(core):
    """Home Assistant only sends text; anything else ends the line as lost."""
    fake, ha, _, _ = core
    await ha.connect()
    await fake.sockets[0].send_bytes(b"\x00")
    with pytest.raises(HAError, match="connection lost"):
        async with asyncio.timeout(2):
            await ha.wait_closed()
    await ha.close()


async def test_broken_frame_is_a_lost_connection(core):
    """A frame that is no JSON ends the connection as lost; closing it then
    raises nothing, so the archive connects again instead of stopping."""
    fake, ha, _, _ = core
    await ha.connect()
    stream = ha.logbook("input_boolean.alarm_log", "2026-10-01T00:00:00+00:00")
    await anext(stream)
    await fake.sockets[0].send_str("{not json")
    with pytest.raises(HAError, match="connection lost: Expecting property name"):
        async with asyncio.timeout(2):
            async for _ in stream:
                pass
    with pytest.raises(HAError, match="connection lost: Expecting property name"):
        await ha.wait_closed()
    await ha.close()
    await ha.connect()
    assert (await ha.config())["time_zone"] == "Europe/Berlin"
    await ha.close()


async def test_archive_survives_a_broken_frame(core, tmp_path, monkeypatch):
    """The archive's Home Assistant loop with the real client: after a broken
    frame it connects again and keeps running, instead of ending the app."""
    from conftest import FakeR2, make_config
    from r2_archive import app as app_module
    from r2_archive.app import Archive
    from r2_archive.store import Queue, State

    fake, ha, _, _ = core
    monkeypatch.setattr(app_module, "BACKOFF", (0, 0, 0, 0))
    archive = Archive(
        make_config(tmp_path, alarm_panel=""),
        ha,
        FakeR2(),
        None,
        Queue(tmp_path / "queue"),
        State(tmp_path / "state.json"),
    )

    async def idle():
        await asyncio.Event().wait()

    archive.follow_log = archive.follow_requests = idle
    task = asyncio.create_task(archive.ha_loop())
    try:
        async with asyncio.timeout(2):
            while not archive.ha_connected:
                await asyncio.sleep(0.01)
            await fake.sockets[0].send_str("{not json")
            while len(fake.sockets) < 2 or not archive.ha_connected:
                await asyncio.sleep(0.01)
        assert not task.done()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
