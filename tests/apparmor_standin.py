"""Stand-ins for everything the app talks to, for tests/apparmor.sh: the
Supervisor (its MQTT service and Home Assistant behind /core), R2 over TLS
and an MQTT broker. Runs in a container of the app's own image (it has
aiohttp), unconfined, next to the app under its profile; writes what it saw
to <out>/seen.json for the script to check. Nothing here is real: made-up
token, account and entities.

    python3 apparmor_standin.py <out folder> <TLS certificate> <TLS key>
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import ssl
import sys
import time

from aiohttp import web

OUT = Path(sys.argv[1])
TOKEN = "test-supervisor-token"
LOG = "input_boolean.alarm_log"
PANEL = "alarm_control_panel.home"
JPEG = b"\xff\xd8\xff\xe0 made-up picture \xff\xd9"

bodies: dict[str, bytes] = {}
seen: dict = {
    "auth": [],
    "ws": [],
    "camera": [],
    "r2": [],
    "objects": {},
    "mqtt": {},
    "mqtt_clients": 0,
}


def save() -> None:
    tmp = OUT / "seen.json.tmp"
    tmp.write_text(json.dumps(seen, indent=1, default=str))
    tmp.replace(OUT / "seen.json")


# --- The Supervisor and Home Assistant -------------------------------------------------
async def services_mqtt(request: web.Request) -> web.Response:
    seen["auth"].append(request.headers.get("Authorization"))
    save()
    return web.json_response(
        {
            "result": "ok",
            "data": {
                "host": "supervisor",
                "port": 1883,
                "ssl": False,
                "username": "addons",
                "password": "made-up",
            },
        }
    )


async def camera(request: web.Request) -> web.Response:
    seen["camera"].append(request.match_info["entity"])
    save()
    if request.headers.get("Authorization") != f"Bearer {TOKEN}":
        return web.Response(status=401)
    return web.Response(body=JPEG, content_type="image/jpeg")


async def websocket(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    await ws.send_json({"type": "auth_required"})
    auth = await ws.receive_json()
    if auth.get("access_token") != TOKEN:
        await ws.send_json({"type": "auth_invalid", "message": "Invalid access token"})
        await ws.close()
        return ws
    await ws.send_json({"type": "auth_ok"})
    now = time.time()
    async for msg in ws:
        data = msg.json()
        kind, msg_id = data["type"], data["id"]
        seen["ws"].append(kind)
        save()

        async def result(value=None, msg_id=msg_id):
            await ws.send_json({"id": msg_id, "type": "result", "success": True, "result": value})

        async def event(value, msg_id=msg_id):
            await ws.send_json({"id": msg_id, "type": "event", "event": value})

        if kind == "get_config":
            await result({"time_zone": "Europe/Berlin", "language": "en"})
        elif kind == "logbook/event_stream":
            await result()
            await event(
                {
                    "events": [
                        {
                            "entity_id": LOG,
                            "name": "Alarm",
                            "message": "AppArmor test entry",
                            "when": now - 60,
                        }
                    ]
                }
            )
        elif kind == "subscribe_trigger":
            await result()
            # Give the app a moment to note its first start, then the alarm
            await asyncio.sleep(2)
            await event(
                {
                    "variables": {
                        "trigger": {
                            "from_state": {"state": "armed_away"},
                            "to_state": {
                                "state": "triggered",
                                "last_changed": datetime.now(UTC).isoformat(),
                                "attributes": {"friendly_name": "Home"},
                                "context": {"user_id": None},
                            },
                        }
                    }
                }
            )
        elif kind == "subscribe_events":
            await result()
        elif kind == "get_states":
            await result(
                [
                    {
                        "entity_id": PANEL,
                        "state": "triggered",
                        "attributes": {"friendly_name": "Home"},
                        "last_changed": datetime.now(UTC).isoformat(),
                    },
                    {
                        "entity_id": "binary_sensor.front_door",
                        "state": "on",
                        "attributes": {},
                        "last_changed": datetime.now(UTC).isoformat(),
                    },
                ]
            )
        elif kind == "history/history_during_period":
            await result({})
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


# --- R2 ----------------------------------------------------------------------------
async def r2(request: web.Request) -> web.Response:
    path = request.path.removeprefix("/alarm-archive").lstrip("/")
    seen["r2"].append(f"{request.method} {path or '?' + request.query_string}")
    save()
    if not request.headers.get("Authorization", "").startswith(
        "AWS4-HMAC-SHA256 Credential=AKID-TEST/"
    ):
        return web.Response(status=403)
    if request.method == "HEAD" and not path:
        return web.Response(status=200)
    if request.method == "PUT":
        if request.headers.get("If-None-Match") != "*":
            return web.Response(status=400)
        if path in seen["objects"]:
            return web.Response(status=412)
        bodies[path] = await request.read()
        seen["objects"][path] = len(bodies[path])
        save()
        return web.Response(status=200)
    if request.method == "GET" and not path:
        prefix = request.query.get("prefix", "")
        keys = "".join(
            f"<Contents><Key>{k}</Key></Contents>"
            for k in sorted(seen["objects"])
            if k.startswith(prefix)
        )
        return web.Response(
            text='<?xml version="1.0" encoding="UTF-8"?><ListBucketResult '
            f'xmlns="http://s3.amazonaws.com/doc/2006-03-01/">{keys}'
            "<IsTruncated>false</IsTruncated></ListBucketResult>",
            content_type="application/xml",
        )
    if request.method == "GET" and path in bodies:
        return web.Response(body=bodies[path])
    return web.Response(status=404, text="<Error><Code>NoSuchKey</Code></Error>")


# --- An MQTT broker, just enough for MQTT 3.1.1 at QoS 0 and 1 -----------------------------
async def read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    head = (await reader.readexactly(1))[0]
    length, shift = 0, 0
    while True:
        byte = (await reader.readexactly(1))[0]
        length |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            break
    return head, await reader.readexactly(length)


async def mqtt_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    seen["mqtt_clients"] += 1
    save()
    try:
        while True:
            head, body = await read_packet(reader)
            kind = head >> 4
            if kind == 1:  # CONNECT
                writer.write(b"\x20\x02\x00\x00")
            elif kind == 3:  # PUBLISH
                qos = (head >> 1) & 3
                size = int.from_bytes(body[:2])
                topic = body[2 : 2 + size].decode()
                rest = body[2 + size :]
                if qos:
                    writer.write(b"\x40\x02" + rest[:2])
                    rest = rest[2:]
                seen["mqtt"][topic] = rest.decode(errors="replace")[:200]
                save()
            elif kind == 12:  # PINGREQ
                writer.write(b"\xd0\x00")
            elif kind == 14:  # DISCONNECT
                break
            await writer.drain()
    except asyncio.IncompleteReadError, ConnectionError:
        pass
    finally:
        writer.close()


async def main() -> None:
    supervisor = web.Application()
    supervisor.router.add_get("/services/mqtt", services_mqtt)
    supervisor.router.add_get("/core/websocket", websocket)
    supervisor.router.add_get("/core/api/camera_proxy/{entity}", camera)
    bucket = web.Application(client_max_size=50 * 2**20)
    bucket.router.add_route("*", "/{path:.*}", r2)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(sys.argv[2], sys.argv[3])
    runners = []
    for app, port, context in ((supervisor, 80, None), (bucket, 443, tls)):
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port, ssl_context=context).start()
        runners.append(runner)
    broker = await asyncio.start_server(mqtt_client, "0.0.0.0", 1883)
    save()
    print("stand-ins ready", flush=True)
    async with broker:
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
