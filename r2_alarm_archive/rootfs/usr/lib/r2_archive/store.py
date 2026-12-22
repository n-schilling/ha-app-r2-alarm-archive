"""What the app keeps in /data: the queue of objects R2 has not confirmed yet,
and its state (where the log stream resumes, what was uploaded per day,
which days are summarised).

Every file is written to a temporary name and renamed, so a crash leaves
either the old or the new file. A queued object is its body file plus a
meta file written after it; without the meta file it does not exist.
"""

from __future__ import annotations

from collections.abc import Callable
import contextlib
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
import json
import logging
import os
from pathlib import Path
import shutil
import time
from typing import Any, TypedDict

LOGGER = logging.getLogger(__name__)


def write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


@dataclass(frozen=True)
class Item:
    seq: int
    key: str  # object key in the bucket
    kind: str  # "log", "snapshots" or "summaries"
    day: str  # local date YYYY-MM-DD the object belongs to
    content_type: str
    size: int
    queued: float  # epoch seconds when it was queued


@dataclass(frozen=True)
class Quarantined:
    name: str
    size: int
    moved: float  # epoch seconds when it was set aside


class Queue:
    def __init__(self, folder: Path, quarantine: Path | None = None) -> None:
        self._folder = folder
        # Where unreadable entries go: a folder the user can reach, to look at
        # them and delete them by hand
        self.quarantine = quarantine or folder / "quarantine"
        folder.mkdir(parents=True, exist_ok=True)
        for tmp in folder.glob(".*.tmp"):
            tmp.unlink()
        # Bodies whose meta file never got written
        metas = {p.stem for p in folder.glob("*.json")}
        for body in folder.glob("*.bin"):
            if body.stem not in metas:
                body.unlink()
        self._items: dict[int, Item] = {}
        for meta in folder.glob("*.json"):
            try:
                raw = json.loads(meta.read_text())
                item = Item(seq=int(meta.stem), **raw)
                if not meta.with_suffix(".bin").is_file():
                    raise FileNotFoundError("its body file is missing")
            except (OSError, ValueError, TypeError) as err:
                # Never drop queued data: set it aside for a look by hand
                self._quarantine(meta, err)
                continue
            self._items[item.seq] = item
        self._keys = {item.key for item in self._items.values()}
        self._next = max(self._items, default=0) + 1

    def _quarantine(self, meta: Path, err: Exception) -> None:
        folder = self.quarantine
        folder.mkdir(parents=True, exist_ok=True)
        for path in (meta, meta.with_suffix(".bin")):
            if path.exists():
                # Another file system possibly: copy, then remove
                shutil.copy2(path, folder / path.name)
                path.unlink()
                os.utime(folder / path.name)
        LOGGER.error("Queued object %s is unreadable (%s); moved to %s", meta.stem, err, folder)

    def set_aside(self, item: Item, err: Exception) -> None:
        """Moves a queued object whose body cannot be read to the quarantine."""
        self._quarantine(self._folder / f"{item.seq:010d}.json", err)
        self._items.pop(item.seq, None)
        self._keys.discard(item.key)

    def quarantined(self) -> list[Quarantined]:
        """What lies in the quarantine; gone once the user deletes it."""
        try:
            paths = sorted(
                p for p in self.quarantine.iterdir() if p.is_file() and not p.name.startswith(".")
            )
        except OSError:
            return []
        out = []
        for path in paths:
            with contextlib.suppress(OSError):
                stat = path.stat()
                out.append(Quarantined(path.name, stat.st_size, stat.st_mtime))
        return out

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, key: str) -> bool:
        return key in self._keys

    def add(self, key: str, kind: str, day: str, body: bytes, content_type: str) -> bool:
        """Queues an object; False when the key is queued already."""
        if key in self._keys:
            return False
        seq = self._next
        self._next += 1
        write_atomic(self._folder / f"{seq:010d}.bin", body)
        item = Item(seq, key, kind, day, content_type, len(body), time.time())
        meta = {name: value for name, value in asdict(item).items() if name != "seq"}
        write_atomic(self._folder / f"{seq:010d}.json", json.dumps(meta).encode())
        self._items[seq] = item
        self._keys.add(key)
        return True

    def items(self) -> list[Item]:
        return [self._items[s] for s in sorted(self._items)]

    def body(self, item: Item) -> bytes:
        return (self._folder / f"{item.seq:010d}.bin").read_bytes()

    def done(self, item: Item) -> None:
        # Meta first: a crash in between leaves a body that the next start drops
        (self._folder / f"{item.seq:010d}.json").unlink(missing_ok=True)
        (self._folder / f"{item.seq:010d}.bin").unlink(missing_ok=True)
        self._items.pop(item.seq, None)
        self._keys.discard(item.key)

    def oldest(self) -> float | None:
        """When the longest waiting object was queued."""
        return min((item.queued for item in self._items.values()), default=None)

    def days(self) -> set[str]:
        return {item.day for item in self._items.values()}


class Summary(TypedDict):
    covered: list[str]  # the keys and snapshot folders the summary files name
    files: int  # the summary and its supplements


class StateData(TypedDict):
    """What the state file holds."""

    log_cursor: float | None  # "when" of the newest queued log entry
    panel_cursor: str | None  # time of the newest panel change handled
    installed: str | None  # local date of the first start
    time_zone: str | None  # Home Assistant's, as it last said
    uploaded: dict[str, list[str]]  # day -> keys confirmed by R2
    summaries: dict[str, Summary]  # by day
    last_upload: str | None
    last_summary: str | None
    storage_days: dict[str, list[int]]  # UTC date -> [account bytes, bucket bytes]


class StateError(Exception):
    """The state file is there, but cannot be read or, damaged, not be set aside."""


def _is_day(value: object) -> bool:
    try:
        return isinstance(value, str) and bool(date.fromisoformat(value))
    except ValueError:
        return False


def _is_moment(value: object) -> bool:
    try:
        return isinstance(value, str) and datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _is_epoch(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        datetime.fromtimestamp(value - 1, UTC)
    except ValueError, OverflowError, OSError:
        return False
    return True


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_texts(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(text, str) for text in value)


def _is_summary(value: object) -> bool:
    return (
        isinstance(value, dict)
        and _is_texts(value.get("covered"))
        and _is_count(value.get("files"))
    )


def _is_storage(value: object) -> bool:
    return isinstance(value, list) and len(value) == 2 and all(_is_count(n) for n in value)


def _by_day(value: object, check: Callable[[object], bool]) -> bool:
    return isinstance(value, dict) and all(_is_day(d) and check(v) for d, v in value.items())


# The form of each field of StateData, as every version of the app wrote it
FORM: dict[str, Callable[[object], bool]] = {
    "log_cursor": lambda v: v is None or _is_epoch(v),
    "panel_cursor": lambda v: v is None or _is_moment(v),
    "installed": lambda v: v is None or _is_day(v),
    "time_zone": lambda v: v is None or isinstance(v, str),
    "uploaded": lambda v: _by_day(v, _is_texts),
    "summaries": lambda v: _by_day(v, _is_summary),
    "last_upload": lambda v: v is None or _is_moment(v),
    "last_summary": lambda v: v is None or _is_moment(v),
    "storage_days": lambda v: _by_day(v, _is_storage),
}


def damage(stored: object) -> str | None:
    """What is wrong with the content of a state file, None when nothing is. A
    field may be missing: older versions of the app did not know all of them."""
    if not isinstance(stored, dict):
        return "no JSON object"
    wrong = [name for name, check in FORM.items() if name in stored and not check(stored[name])]
    return f"wrong content in {', '.join(wrong)}" if wrong else None


class State:
    """JSON state with a few known fields, saved by save(). Which keys are
    uploaded per day is also kept as sets, for quick lookups.

    A damaged file is set aside as <name>.broken and the state starts empty; the
    index then comes from the bucket (Archive.restore_index). A file that is
    there but cannot be read may be a good one: StateError, so that no save
    overwrites it."""

    def __init__(self, path: Path) -> None:
        self._path = path
        # What a new or older file lacks is added right below
        self.data: StateData = self._load()
        self.data.setdefault("log_cursor", None)
        self.data.setdefault("panel_cursor", None)
        self.data.setdefault("installed", None)
        self.data.setdefault("time_zone", None)
        self.data.setdefault("uploaded", {})
        self.data.setdefault("summaries", {})
        self.data.setdefault("last_upload", None)
        self.data.setdefault("last_summary", None)
        self.data.setdefault("storage_days", {})
        self._sets = {day: set(keys) for day, keys in self.data["uploaded"].items()}
        # Days whose summary covers every uploaded key
        self._complete: set[str] = set()

    def _load(self) -> Any:
        """The content of the file, checked against FORM; {} without a file (the
        first start) or with a damaged one."""
        try:
            raw = self._path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError as err:
            raise StateError(
                f"{self._path} cannot be read ({err}); it is left as it is, the app stops"
            ) from err
        try:
            stored = json.loads(raw)
            wrong = damage(stored)
        except ValueError as err:
            wrong = f"no valid JSON: {err}"
        if wrong is None:
            return stored
        broken = self._path.with_name(f"{self._path.name}.broken")
        try:
            os.replace(self._path, broken)
        except OSError as err:
            raise StateError(
                f"{self._path} is damaged ({wrong}) and cannot be set aside ({err}); the app stops"
            ) from err
        LOGGER.warning(
            "%s is damaged (%s); starting with an empty state, what is archived is read "
            "from the bucket. The old file is kept as %s",
            self._path,
            wrong,
            broken,
        )
        return {}

    def save(self) -> None:
        write_atomic(self._path, json.dumps(self.data, separators=(",", ":")).encode())

    def uploaded(self, day: str, key: str) -> None:
        keys = self._sets.setdefault(day, set())
        if key not in keys:
            keys.add(key)
            self.data["uploaded"].setdefault(day, []).append(key)
            self._complete.discard(day)

    def has(self, day: str, key: str) -> bool:
        return key in self._sets.get(day, ())

    def set_summary(self, day: str, covered: list[str], files: int) -> None:
        self.data["summaries"][day] = {"covered": covered, "files": files}
        self._complete.discard(day)

    def summary_files(self, day: str) -> int:
        """How many summary files the day has: the summary and its supplements."""
        done = self.data["summaries"].get(day)
        return done["files"] if done else 0

    def summary_complete(self, day: str) -> bool:
        """Whether the day has a summary that covers every uploaded key."""
        if day in self._complete:
            return True
        done = self.data["summaries"].get(day)
        if done is None or not self._sets.get(day, set()) <= set(done["covered"]):
            return False
        self._complete.add(day)
        return True
