"""What goes into the bucket and under which key: log entries, snapshots and
daily summaries; and a line for the log about the bucket's own rules.

Folders follow the local date, so they match the daily summary; times inside
the objects are UTC.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
import gzip
import hashlib
import json
import re
from typing import NotRequired, TypedDict
from zoneinfo import ZoneInfo

from .cloudflare import LifecycleRule, LockRule
from .ha import LogRow

# Prefix per kind of data
PREFIX = {"log": "protokoll/", "snapshots": "snapshots/", "summaries": "zusammenfassung/"}
DAY_SECONDS = 86400
# Folder state of a snapshot an automation asked for, and the longest reason kept
REQUEST = "request"
REASON_MAX = 200
PANEL_STATES = (
    "armed_home",
    "armed_away",
    "armed_night",
    "armed_vacation",
    "armed_custom_bypass",
    "arming",
    "pending",
    "triggered",
    "disarmed",
)
# Attributes that hold access tokens (cameras, media players); they stay out of the archive
SECRET_ATTRIBUTES = ("access_token", "entity_picture")

# The keys the app writes, and nothing else: a key read back from the bucket
# reaches the web page and the ZIP export only when it has this form
_DAY = r"(?P<y>[0-9]{4})/(?P<m>[0-9]{2})/(?P<d>[0-9]{2})/"
_STAMP = r"[0-9]{8}T[0-9]{6}\.[0-9]{6}Z"
LOG_KEY = re.compile(rf"^protokoll/{_DAY}{_STAMP}_[0-9a-f]{{8}}\.json\Z")
SNAPSHOT_FOLDER = re.compile(
    rf"^snapshots/{_DAY}{_STAMP}_(?:{'|'.join((*PANEL_STATES, REQUEST))})\Z"
)
SNAPSHOT_FILE = re.compile(r"^(?:meta\.json|zustand\.json\.gz|kamera_[a-z0-9_]+\.jpg)\Z")


class LogEntry(TypedDict):
    """A log entry; its object in the bucket has all but `when`."""

    time: str  # ISO time, UTC
    when: float  # epoch seconds
    message: str
    name: NotRequired[str]
    user_id: NotRequired[str]


class ArchivedState(TypedDict):
    """An entity in a snapshot's zustand.json.gz."""

    entity_id: str
    state: str | None
    attributes: dict[str, object]
    last_changed: str | None


class SnapshotStates(TypedDict):
    """A snapshot's zustand.json.gz."""

    time: str
    reconstructed: bool
    states: list[ArchivedState]


# "from" is no name for a class body
SnapshotMeta = TypedDict(
    "SnapshotMeta",
    {
        "time": str,
        "panel": str | None,
        "from": str | None,
        "to": str,
        "reason": str | None,
        "attributes": dict[str, object],
        "user_id": str | None,
        "reconstructed": bool,
        "cameras": dict[str, str],
        "missing_cameras": list[str],
        "series": NotRequired[dict[str, list[str]]],
    },
)


def utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, UTC)


def stamp(moment: datetime) -> str:
    """20261031T082409.123456Z: sorts by time, safe in a key."""
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%S.%fZ")


def local_day(moment: datetime, tz: ZoneInfo) -> str:
    return moment.astimezone(tz).date().isoformat()


def day_folder(day: str) -> str:
    return day.replace("-", "/") + "/"


# --- Log ----------------------------------------------------------------------
def log_entry(raw: LogRow, log_entity: str) -> LogEntry | None:
    """A log line from the logbook stream, or None for anything else
    (state changes of the anchor entity, other entities)."""
    if raw.get("entity_id") != log_entity or "state" in raw or not raw.get("message"):
        return None
    try:
        when = float(raw["when"])
    except KeyError, TypeError, ValueError:
        return None
    entry: LogEntry = {"time": utc(when).isoformat(), "when": when, "message": str(raw["message"])}
    if raw.get("name"):
        entry["name"] = str(raw["name"])
    if raw.get("context_user_id"):
        entry["user_id"] = str(raw["context_user_id"])
    return entry


def log_object(entry: LogEntry, tz: ZoneInfo) -> tuple[str, str, bytes]:
    """(key, day, body) of a log entry. The key comes from time and text, so
    the same entry always gets the same key."""
    moment = utc(entry["when"])
    digest = hashlib.sha256(f"{entry['when']!r}|{entry['message']}".encode()).hexdigest()[:8]
    day = local_day(moment, tz)
    key = f"{PREFIX['log']}{day_folder(day)}{stamp(moment)}_{digest}.json"
    body = json.dumps(
        {k: v for k, v in entry.items() if k != "when"}, ensure_ascii=False, indent=1
    ).encode()
    return key, day, body


# --- Snapshots ------------------------------------------------------------------
def snapshot_folder(moment: datetime, state: str, tz: ZoneInfo) -> tuple[str, str]:
    day = local_day(moment, tz)
    return f"{PREFIX['snapshots']}{day_folder(day)}{stamp(moment)}_{state}/", day


def request_reason(raw: object) -> str | None:
    """The reason of a snapshot request: text, trimmed, at most REASON_MAX characters."""
    if raw is None:
        return None
    text = " ".join(str(raw).split())[:REASON_MAX].strip()
    return text or None


def camera_file(entity_id: str, number: int = 1) -> str:
    """The picture of a camera; further pictures of a series get _2, _3, ..."""
    suffix = "" if number == 1 else f"_{number}"
    return f"kamera_{entity_id.split('.', 1)[1]}{suffix}.jpg"


def without_secrets(attributes: dict[str, object]) -> dict[str, object]:
    """Attributes without access tokens."""
    return {k: v for k, v in attributes.items() if k not in SECRET_ATTRIBUTES}


def valid_folder(folder: str) -> bool:
    """A snapshot folder (without the trailing /) as the app names it."""
    match = SNAPSHOT_FOLDER.match(folder)
    return match is not None and _real_day(match)


def valid_key(key: str) -> bool:
    """A log or snapshot key as the app writes it, or a summary key."""
    if match := LOG_KEY.match(key):
        return _real_day(match)
    if key.startswith(PREFIX["snapshots"]):
        folder, _, name = key.rpartition("/")
        return valid_folder(folder) and bool(SNAPSHOT_FILE.match(name))
    return summary_part(key) is not None


def _real_day(match: re.Match[str]) -> bool:
    try:
        date(int(match["y"]), int(match["m"]), int(match["d"]))
    except ValueError:
        return False
    return True


def key_day(key: str) -> str | None:
    """The local day of a log or snapshot key from its folders."""
    parts = key.split("/")
    try:
        return date(int(parts[1]), int(parts[2]), int(parts[3])).isoformat()
    except IndexError, ValueError:
        return None


def summary_part(key: str) -> tuple[str, int] | None:
    """(day, part) of a summary key: 0 for the summary, N for nachtrag-N."""
    name = key.rsplit("/", 1)[-1].removesuffix(".txt")
    day, rest = name[:10], name[10:]
    try:
        date.fromisoformat(day)
        part = int(rest.removeprefix("-nachtrag-")) if rest else 0
    except ValueError:
        return None
    if summary_key(day, part) != key:
        return None
    return day, part


def states_body(moment: datetime, states: list[ArchivedState], reconstructed: bool) -> bytes:
    data: SnapshotStates = {
        "time": moment.astimezone(UTC).isoformat(),
        "reconstructed": reconstructed,
        "states": states,
    }
    return gzip.compress(json.dumps(data, ensure_ascii=False).encode(), mtime=0)


def meta_body(
    moment: datetime,
    panel: str | None,
    old: str | None,
    new: str,
    attributes: dict[str, object],
    user_id: str | None,
    cameras: dict[str, str | None],
    reconstructed: bool,
    series: dict[str, list[str]] | None = None,
    reason: str | None = None,
) -> bytes:
    """`cameras`: entity -> file name, or None when its picture is missing;
    `series`: entity -> all file names of its picture series, the first included;
    `reason`: what an automation gave when it asked for the snapshot."""
    data: SnapshotMeta = {
        "time": moment.astimezone(UTC).isoformat(),
        "panel": panel,
        "from": old,
        "to": new,
        "reason": reason,
        "attributes": attributes,
        "user_id": user_id,
        "reconstructed": reconstructed,
        "cameras": {cam: name for cam, name in cameras.items() if name},
        "missing_cameras": [cam for cam, name in cameras.items() if not name],
    }
    if series:
        data["series"] = series
    return json.dumps(data, ensure_ascii=False, indent=1).encode()


# --- Daily summary --------------------------------------------------------------
def summary_key(day: str, part: int) -> str:
    year, month, _ = day.split("-")
    suffix = "" if part == 0 else f"-nachtrag-{part}"
    return f"{PREFIX['summaries']}{year}/{month}/{day}{suffix}.txt"


def summary_text(
    day: str,
    entries: list[tuple[str, bytes]],
    snapshots: list[str],
    tz: ZoneInfo | None,
    part: int,
    created: datetime,
) -> bytes:
    """`entries`: (key, body) of the log objects in R2, `snapshots`: their folders;
    `tz`: None while Home Assistant's zone is not known, the times are then in UTC
    and the text says so."""
    shown = date.fromisoformat(day).strftime("%d.%m.%Y")
    title = f"Alarm-Protokoll {shown}" + (f" – Nachtrag {part}" if part else "")
    lines = [title, "=" * len(title), ""]
    if tz is None:
        lines += ["Alle Uhrzeiten in UTC (Zeitzone von Home Assistant noch nicht bekannt)", ""]
    zone = tz or UTC
    rows = []
    for key, body in entries:
        try:
            entry = json.loads(body)
            moment = datetime.fromisoformat(entry["time"]).astimezone(zone)
            rows.append((moment, f"{moment.strftime('%d.%m.%Y %H:%M:%S')} - {entry['message']}"))
        except ValueError, KeyError, TypeError:
            rows.append((datetime.max.replace(tzinfo=UTC), f"(nicht lesbar: {key})"))
    lines += [text for _, text in sorted(rows)] or ["(keine Einträge)"]
    if snapshots:
        lines += ["", "Snapshots:"] + [f"  {folder}" for folder in sorted(snapshots)]
    lines += [
        "",
        f"{len(entries)} Einträge, erstellt {created.astimezone(zone).isoformat()}",
        "",
        "SHA-256:",
    ]
    lines += [f"  {hashlib.sha256(body).hexdigest()}  {key}" for key, body in sorted(entries)]
    return ("\n".join(lines) + "\n").encode()


# --- Bucket rules ---------------------------------------------------------------
def describe_rules(lifecycle: list[LifecycleRule], locks: list[LockRule]) -> str:
    """The bucket's lifecycle and lock rules in one line for the log. The app does not
    manage them (they belong to the Cloudflare account), so they are only described."""

    deletes = []
    for rule in lifecycle:
        age = ((rule.get("deleteObjectsTransition") or {}).get("condition") or {}).get("maxAge")
        if rule.get("enabled") and age:
            deletes.append(
                f"{(rule.get('conditions') or {}).get('prefix') or 'whole bucket'} after {age // DAY_SECONDS} days"
            )
    held = []
    for lock in locks:
        if not lock.get("enabled"):
            continue
        condition = lock.get("condition") or {}
        if condition.get("type") == "Indefinite":
            how = "indefinitely"
        elif condition.get("type") == "Age":
            how = f"{(condition.get('maxAgeSeconds') or 0) // DAY_SECONDS} days"
        else:
            how = str(condition.get("date") or condition.get("type"))
        held.append(f"{lock.get('prefix') or 'whole bucket'} {how}")
    return (
        f"lifecycle deletes {', '.join(deletes) if deletes else 'nothing'}; "
        f"lock holds {', '.join(held) if held else 'nothing'}"
    )
