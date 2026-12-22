"""App options from /data/options.json, and the MQTT broker the Supervisor knows."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import TypedDict
import urllib.request

from .archive import PANEL_STATES

OPTIONS = Path("/data/options.json")
ACCOUNT_ID = re.compile(r"^[0-9a-f]{32}$")
BUCKET = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
ENTITY_ID = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
# The three kinds of data, each under its own prefix in the bucket


class ConfigError(Exception):
    """The options are incomplete or invalid."""


class Broker(TypedDict):
    host: str
    port: int
    username: str | None
    password: str | None


class MqttService(TypedDict, total=False):
    """The Supervisor's answer about the MQTT service."""

    host: str
    port: int
    username: str | None
    password: str | None


class Options(TypedDict, total=False):
    """options.json, as the schema in config.yaml has the Supervisor write it."""

    account_id: str
    bucket: str
    jurisdiction: str
    access_key_id: str
    secret_access_key: str
    api_token: str | None
    free_tier_guard: bool
    log_entity: str
    alarm_panel: str | None
    snapshot_states: list[str]
    snapshot_entities: list[str]
    snapshot_all_entities: bool
    cameras: list[str]
    camera_states: list[str]
    camera_pictures: int
    camera_interval: int
    r2_check_interval: int
    discovery_prefix: str
    mqtt_host: str | None
    mqtt_port: int | None
    mqtt_username: str | None
    mqtt_password: str | None
    log_level: str


@dataclass(frozen=True)
class Config:
    account_id: str
    bucket: str
    jurisdiction: str  # "default" or "eu"
    access_key_id: str
    secret_access_key: str
    api_token: str | None
    free_tier_guard: bool
    log_entity: str
    alarm_panel: str | None
    snapshot_states: tuple[str, ...]
    snapshot_entities: tuple[str, ...]
    snapshot_all_entities: bool
    cameras: tuple[str, ...]
    camera_states: tuple[str, ...]  # snapshots that also get pictures
    camera_pictures: int  # pictures per camera and snapshot, a series
    camera_interval: int  # seconds between the pictures of a series
    r2_check_interval: int  # minutes between checks of the R2 connection
    # The broker from the options; None: ask the Supervisor (see supervisor_mqtt)
    mqtt: Broker | None
    discovery_prefix: str
    log_level: str


class BrokerUnavailable(Exception):
    """The Supervisor knows no MQTT broker (yet)."""


def supervisor_mqtt() -> Broker:
    """The broker the Supervisor knows, e.g. the Mosquitto broker app."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise BrokerUnavailable("no MQTT broker set and no Supervisor to ask for one")
    req = urllib.request.Request(
        "http://supervisor/services/mqtt", headers={"Authorization": f"Bearer {token}"}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data: MqttService = json.load(resp)["data"]
    except (OSError, ValueError, KeyError) as err:
        raise BrokerUnavailable(
            f"no MQTT broker available from the Supervisor ({err}); "
            "install the Mosquitto broker app or set mqtt_host"
        ) from err
    return {
        "host": data["host"],
        "port": int(data.get("port") or 1883),
        "username": data.get("username") or None,
        "password": data.get("password") or None,
    }


def _entities(name: str, raw: Iterable[object] | None) -> tuple[str, ...]:
    values = tuple(str(v).strip() for v in (raw or []) if str(v).strip())
    if bad := [v for v in values if not ENTITY_ID.match(v)]:
        raise ConfigError(f"{name}: {', '.join(bad)} is no entity ID")
    return values


def _number(name: str, raw: object, low: int, high: int) -> int:
    try:
        if not isinstance(raw, (str, int, float)):
            raise TypeError(f"{type(raw).__name__} is no number")
        value = int(raw)
    except (TypeError, ValueError) as err:
        raise ConfigError(f"{name} must be a number from {low} to {high}, not {raw!r}") from err
    if not low <= value <= high:
        raise ConfigError(f"{name} must be a number from {low} to {high}, not {value}")
    return value


def load(path: Path = OPTIONS) -> Config:
    try:
        opts: Options = json.loads(path.read_text())
    except (OSError, ValueError) as err:
        raise ConfigError(f"{path} not readable: {err}") from err

    missing = [
        k
        for k in ("account_id", "bucket", "access_key_id", "secret_access_key", "log_entity")
        if not str(opts.get(k) or "").strip()
    ]
    if missing:
        raise ConfigError(f"set {', '.join(missing)} on the app's Configuration tab")
    account_id = str(opts["account_id"]).strip().lower()
    if not ACCOUNT_ID.match(account_id):
        raise ConfigError("account_id must be the 32 hex digits of the Cloudflare account ID")
    bucket = str(opts["bucket"]).strip()
    if not BUCKET.match(bucket):
        raise ConfigError(f"bucket {bucket!r} is no R2 bucket name")
    jurisdiction = str(opts.get("jurisdiction") or "default")
    if jurisdiction not in ("default", "eu"):
        raise ConfigError("jurisdiction must be default or eu")
    log_entity = _entities("log_entity", [opts["log_entity"]])[0]
    panel = _entities("alarm_panel", [opts.get("alarm_panel")])
    if panel and not panel[0].startswith("alarm_control_panel."):
        raise ConfigError("alarm_panel must be an alarm_control_panel entity")
    states = tuple(opts.get("snapshot_states") or ())
    if bad := [s for s in states if s not in PANEL_STATES]:
        raise ConfigError(f"snapshot_states: {', '.join(bad)} is no state of an alarm panel")
    cameras = _entities("cameras", opts.get("cameras"))
    if bad := [c for c in cameras if not c.startswith("camera.")]:
        raise ConfigError(f"cameras: {', '.join(bad)} is no camera entity")
    camera_states = tuple(opts.get("camera_states") or ())
    if bad := [s for s in camera_states if s not in states]:
        raise ConfigError(
            f"camera_states: {', '.join(bad)} is not in snapshot_states; "
            "pictures are taken only with a snapshot"
        )
    camera_pictures = _number("camera_pictures", opts.get("camera_pictures", 1), 1, 10)
    camera_interval = _number("camera_interval", opts.get("camera_interval", 10), 1, 60)
    r2_check_interval = _number("r2_check_interval", opts.get("r2_check_interval", 15), 1, 1440)

    api_token = str(opts.get("api_token") or "").strip() or None
    guard = bool(opts.get("free_tier_guard", True))
    if guard and not api_token:
        raise ConfigError(
            "free_tier_guard needs api_token (Account Analytics Read and "
            "Workers R2 Storage Read); or turn the guard off"
        )

    mqtt: Broker | None = None
    if opts.get("mqtt_host"):
        mqtt = {
            "host": str(opts["mqtt_host"]),
            "port": int(opts.get("mqtt_port") or 1883),
            "username": opts.get("mqtt_username") or None,
            "password": opts.get("mqtt_password") or None,
        }

    return Config(
        account_id=account_id,
        bucket=bucket,
        jurisdiction=jurisdiction,
        access_key_id=str(opts["access_key_id"]).strip(),
        secret_access_key=str(opts["secret_access_key"]).strip(),
        api_token=api_token,
        free_tier_guard=guard,
        log_entity=log_entity,
        alarm_panel=panel[0] if panel else None,
        snapshot_states=states,
        snapshot_entities=_entities("snapshot_entities", opts.get("snapshot_entities")),
        snapshot_all_entities=bool(opts.get("snapshot_all_entities", False)),
        cameras=cameras,
        camera_states=camera_states,
        camera_pictures=camera_pictures,
        camera_interval=camera_interval,
        r2_check_interval=r2_check_interval,
        mqtt=mqtt,
        discovery_prefix=opts.get("discovery_prefix") or "homeassistant",
        log_level=str(opts.get("log_level") or "info").upper(),
    )
