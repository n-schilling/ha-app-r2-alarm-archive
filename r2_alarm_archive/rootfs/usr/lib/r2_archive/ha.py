"""Home Assistant through the Supervisor's proxy: the websocket for the
logbook stream, panel changes, snapshot requests, states and history, and
the REST API for camera pictures."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
import itertools
from typing import Any, TypedDict

import aiohttp

CORE = "http://supervisor/core"
# The event an automation fires to ask for a snapshot
SNAPSHOT_EVENT = "r2_alarm_archive_snapshot"


# What the Supervisor's proxy answers while Core is stopped or starting
CORE_DOWN = (502, 503, 504)


# The JSON of Home Assistant's websocket API, as far as the app reads it. Every
# key may be missing: the readers ask with .get() for what they can do without
class Context(TypedDict, total=False):
    user_id: str | None


class EntityState(TypedDict, total=False):
    """A state as get_states and the state trigger give it."""

    entity_id: str
    state: str
    attributes: dict[str, object]
    last_changed: str  # ISO time
    context: Context


class HistoryState(TypedDict, total=False):
    """A compressed state of the recorder's history."""

    s: str  # state
    a: dict[str, object]  # attributes
    lc: float  # last changed, epoch seconds; missing when it equals lu
    lu: float  # last updated


class LogRow(TypedDict, total=False):
    """A line of the logbook: a log entry, or a state change (then with `state`)."""

    when: float  # epoch seconds
    entity_id: str
    name: str
    message: str
    state: str
    context_user_id: str | None


class LogbookEvent(TypedDict, total=False):
    events: list[LogRow]


class StateTrigger(TypedDict, total=False):
    from_state: EntityState | None
    to_state: EntityState | None


class TriggerVariables(TypedDict, total=False):
    trigger: StateTrigger


class TriggerEvent(TypedDict, total=False):
    variables: TriggerVariables


class SnapshotRequest(TypedDict, total=False):
    """The event an automation fires; its data are whatever the user wrote."""

    data: object
    time_fired: str  # ISO time
    context: Context


class CoreConfig(TypedDict, total=False):
    language: str
    time_zone: str


class User(TypedDict, total=False):
    id: str
    name: str | None


class ErrorDetail(TypedDict, total=False):
    message: str


class Message(TypedDict, total=False):
    """What arrives on the websocket: the answer to a request or an event of a
    subscription. What `result` and `event` hold depends on the request; the
    methods below give each its type."""

    id: int
    type: str
    success: bool
    result: Any
    error: ErrorDetail | None
    event: Any


class HAError(Exception):
    """Home Assistant could not be reached or refused a request. `down` is set
    when Home Assistant itself is away (it closed the connection, or the
    Supervisor cannot reach it): a restart, not a fault of this app."""

    def __init__(self, message: str, down: bool = False) -> None:
        super().__init__(message)
        self.down = down


class HA:
    def __init__(self, http: aiohttp.ClientSession, token: str, base: str = CORE) -> None:
        self._http = http
        self._token = token
        self._base = base
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._ids = itertools.count(1)
        self._results: dict[int, asyncio.Future[Any]] = {}
        self._streams: dict[int, asyncio.Queue[Any]] = {}
        self._reader: asyncio.Task[None] | None = None
        self._lost: HAError | None = None

    # --- Connection -----------------------------------------------------------
    async def connect(self) -> None:
        self._lost = None
        try:
            self._ws = await self._http.ws_connect(
                f"{self._base}/websocket".replace("http", "ws", 1), heartbeat=30, max_msg_size=0
            )
            hello = await self._ws.receive_json()
            if hello.get("type") != "auth_required":
                raise HAError(f"unexpected greeting {hello}")
            await self._ws.send_json({"type": "auth", "access_token": self._token})
            answer = await self._ws.receive_json()
        except aiohttp.WSServerHandshakeError as err:
            if err.status in CORE_DOWN:
                raise HAError(
                    f"is not running (Supervisor answers {err.status})", down=True
                ) from err
            raise HAError(f"websocket: {err}") from err
        except (aiohttp.ClientError, TimeoutError, TypeError, ValueError) as err:
            raise HAError(f"websocket: {err or type(err).__name__}") from err
        if answer.get("type") != "auth_ok":
            raise HAError(f"websocket login refused: {answer.get('message', answer)}")
        self._reader = asyncio.create_task(self._read(self._ws))

    async def close(self) -> None:
        if self._reader:
            self._reader.cancel()
            # A reader that failed (e.g. a broken frame) ended the connection; wait_closed
            # reported that already, and closing must not raise it a second time
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader
        if self._ws:
            await self._ws.close()

    async def wait_closed(self) -> None:
        """Returns when the websocket is gone; raises HAError then. A stop of
        the app is no lost connection: its cancellation passes through."""
        if self._reader:
            try:
                await self._reader
            except asyncio.CancelledError:
                raise
            except Exception as err:
                raise self._lost or HAError(f"websocket: {err or type(err).__name__}") from err
        raise self._lost or HAError("websocket closed")

    def _why_closed(self, ws: aiohttp.ClientWebSocketResponse) -> HAError:
        """A closing handshake comes from Home Assistant going away (the
        Supervisor's proxy passes it on); without one (1006) or after an error
        the line itself broke, e.g. no answer to the heartbeat."""
        error = ws.exception()
        code = ws.close_code
        if error is not None or code is None or code == aiohttp.WSCloseCode.ABNORMAL_CLOSURE:
            return HAError(f"connection lost: {error or 'no answer from Home Assistant'}")
        return HAError("closed the connection (restart or stop)", down=True)

    async def _read(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        lost = HAError("websocket closed")
        try:
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    break
                data = msg.json()
                for item in data if isinstance(data, list) else [data]:
                    self._dispatch(item)
            lost = self._why_closed(ws)
        except Exception as err:
            lost = HAError(f"connection lost: {err or type(err).__name__}")
            raise
        finally:
            # Everyone waiting learns the same reason
            self._lost = lost
            for future in self._results.values():
                if not future.done():
                    future.set_exception(lost)
            self._results.clear()
            for queue in self._streams.values():
                queue.put_nowait(None)

    def _dispatch(self, item: Message) -> None:
        msg_id = item.get("id")
        if item.get("type") == "result" and msg_id in self._results:
            future = self._results.pop(msg_id)
            if future.done():
                return
            if item.get("success"):
                future.set_result(item.get("result"))
            else:
                future.set_exception(HAError(f"{(item.get('error') or {}).get('message', item)}"))
        elif item.get("type") == "event" and msg_id in self._streams:
            self._streams[msg_id].put_nowait(item.get("event"))

    # The limit is for the answer alone, sending comes on top
    async def call(self, message: dict[str, object], timeout: float = 60) -> Any:  # noqa: ASYNC109
        if self._ws is None or self._ws.closed:
            raise HAError("websocket not connected")
        msg_id = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        self._results[msg_id] = future
        try:
            await self._send(self._ws, msg_id, message)
            async with asyncio.timeout(timeout):
                return await future
        except TimeoutError as err:
            raise HAError(f"{message.get('type')}: no answer in {timeout:.0f} s") from err
        finally:
            self._results.pop(msg_id, None)

    async def _send(
        self, ws: aiohttp.ClientWebSocketResponse, msg_id: int, message: dict[str, object]
    ) -> None:
        """Sends a message; a connection that breaks meanwhile is an HAError
        like any other lost connection."""
        try:
            await ws.send_json({"id": msg_id, **message})
        except (aiohttp.ClientError, ConnectionError, RuntimeError) as err:
            raise HAError(f"websocket: {err or type(err).__name__}") from err

    async def subscribe(self, message: dict[str, object]) -> AsyncIterator[Any]:
        """Events of a subscription until the websocket closes (then HAError)."""
        if self._ws is None or self._ws.closed:
            raise HAError("websocket not connected")
        msg_id = next(self._ids)
        queue: asyncio.Queue[Any] = asyncio.Queue()
        self._streams[msg_id] = queue
        future = asyncio.get_running_loop().create_future()
        self._results[msg_id] = future
        try:
            await self._send(self._ws, msg_id, message)
            await future
            while True:
                event = await queue.get()
                if event is None:
                    raise self._lost or HAError("websocket closed")
                yield event
        finally:
            self._results.pop(msg_id, None)
            self._streams.pop(msg_id, None)

    # --- Requests ---------------------------------------------------------------
    async def config(self) -> CoreConfig:
        config: CoreConfig = await self.call({"type": "get_config"})
        return config

    async def states(self) -> list[EntityState]:
        states: list[EntityState] = await self.call({"type": "get_states"})
        return states

    async def users(self) -> list[User]:
        users: list[User] = await self.call({"type": "config/auth/list"})
        return users

    def logbook(self, entity_id: str, start: str) -> AsyncIterator[LogbookEvent]:
        """Log entries from `start` (ISO time), first those in the recorder,
        then live ones."""
        return self.subscribe(
            {"type": "logbook/event_stream", "start_time": start, "entity_ids": [entity_id]}
        )

    def panel_changes(self, entity_id: str) -> AsyncIterator[TriggerEvent]:
        return self.subscribe(
            {"type": "subscribe_trigger", "trigger": {"trigger": "state", "entity_id": entity_id}}
        )

    def snapshot_requests(self) -> AsyncIterator[SnapshotRequest]:
        """Events of type r2_alarm_archive_snapshot as they are fired; those
        fired while the websocket is closed are gone."""
        return self.subscribe({"type": "subscribe_events", "event_type": SNAPSHOT_EVENT})

    async def history(
        self, entity_ids: list[str], start: str, end: str | None = None, attributes: bool = True
    ) -> dict[str, list[HistoryState]]:
        """States from `start` on, the first one per entity being its state at
        `start`; compressed keys s (state), a (attributes), lc/lu (times)."""
        message: dict[str, object] = {
            "type": "history/history_during_period",
            "start_time": start,
            "entity_ids": entity_ids,
            "include_start_time_state": True,
            "significant_changes_only": False,
            "minimal_response": False,
            "no_attributes": not attributes,
        }
        if end:
            message["end_time"] = end
        found: dict[str, list[HistoryState]] = await self.call(message, timeout=120)
        return found

    async def camera(self, entity_id: str) -> bytes:
        try:
            async with self._http.get(
                f"{self._base}/api/camera_proxy/{entity_id}",
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status != 200:
                    raise HAError(f"{entity_id}: HTTP {resp.status}")
                return await resp.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HAError(f"{entity_id}: {err or type(err).__name__}") from err
