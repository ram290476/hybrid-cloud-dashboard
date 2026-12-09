#!/usr/bin/env python3
"""Local serving/status.json writer, matching investor-dashboard at bc23507.

The pinned module is services/data-jobs/src/app/status_feed.py
(bc235075f00691979e77e5c077d8a0d4be153e8f). update_feed does a
read-modify-write of serving/status.json. This file is the filesystem
client and the same merge, for a lake directory. It does not call AWS.

Job ids, display names, crons, and the entry keys come from that pin.
A links-only M1 run (detail.mode == "links") sets last_links_run and
leaves last_run. status is ok, partial, failed, skipped, or never_run.
next_run is the next scheduled start in UTC, or null when the job has
no cron. trigger is why an event-driven job runs, or null.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

try:
    import fcntl
except ImportError:  # pragma: no cover - Linux lake hosts have fcntl
    fcntl = None

ET = ZoneInfo("America/New_York")
STATUS_KEY = "serving/status.json"
# Passed through to the client and ignored. Not an object-storage bucket.
LOCAL_BUCKET = "local"

# job -> (display name, cron in ET or None, holiday calendar, trigger or None)
# A job has a cron or a trigger, except KALSHI, which stays unset.
JOBS: dict[str, tuple[str, str | None, str, str | None]] = {
    "H1": ("Market prices", "5 10-16 * * 1-5", "nyse", None),
    "H2": ("News & sentiment", "15 * * * 1-5", "nyse", None),
    "H3": ("Regulatory & company feeds", "25 6-22 * * 1-5", "federal", None),
    "D1": ("Morning macro & calendars", "0 7 * * 1-5", "federal", None),
    "D4": ("Market close", "45 16 * * 1-5", "nyse", None),
    "D5": ("Government contracts", "45 17 * * 1-5", "federal", None),
    "M1": ("Release-day data & calendar", "35 6 * * 1-5", "federal", None),
    "Q1": ("Quarterly fundamentals", "30 8 * * 1", "nyse", None),
    "Q2C": ("Company IR collect", "15 7 * * 1-5", "federal", None),
    "Q2X": ("Company IR extract", None, "federal", "After company IR collect"),
    "Q2S": ("Company metrics serve", None, "federal", "After company IR extract"),
    "SHORT": ("Short interest", "30 18 * * 1-5", "nyse", None),
    "OPTIONS": ("Options put/call and IV", "50 16 * * 1-5", "nyse", None),
    "TREND": ("Trend metrics", None, "nyse", "After market close and release day"),
    "BACKFILL": ("Ticker history backfill", None, "nyse", "When a ticker is added"),
    "RECONCILE": ("Split & dividend adjustment", "15 19 * * 1-5", "nyse", None),
    "SEC": ("SEC filings", "0 6 * * 1-5", "federal", None),
    "FUND": ("Fund holdings (SEC N-PORT)", "0 7 * * 1-5", "federal", None),
    "FUNDPROFILE": ("Fund summaries (Yahoo)", "0 8 * * 1", "nyse", None),
    "KALSHI": ("FOMC odds (Kalshi)", None, "federal", None),
}

UNSCHEDULED = frozenset({"KALSHI"})

# Keys present on every job entry after apply_event. Types are checked in tests.
ENTRY_KEYS = (
    "job",
    "name",
    "status",
    "last_run",
    "last_outcome",
    "failed_sources",
    "next_run",
    "trigger",
)

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class StatusClientError(Exception):
    """Conditional put lost the race. update_feed retries these codes."""

    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": code}}


class StatusNoSuchKey(Exception):
    def __init__(self, key: str):
        super().__init__(key)
        self.response = {"Error": {"Code": "NoSuchKey", "Message": key}}


class _Body:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self) -> bytes:
        return self._payload


def _thread_lock(root: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(root)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[root] = lock
        return lock


def _mkdir_private(path: Path) -> None:
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    path.mkdir(parents=True, exist_ok=True)
    for directory in reversed(missing):
        if directory.is_dir():
            directory.chmod(0o700)


def _holidays(calendar: str, years: range) -> set[date]:
    try:
        import holidays as hol
    except ImportError:
        return set()
    if calendar == "nyse":
        return set(hol.financial_holidays("NYSE", years=list(years)).keys())
    return set(hol.US(years=list(years)).keys())


def _field_matches(field: str, value: int) -> bool:
    if field == "*":
        return True
    if "-" in field:
        start, end = field.split("-", 1)
        return int(start) <= value <= int(end)
    return int(field) == value


def next_run(job: str, now: datetime) -> str | None:
    """Next cron start in UTC, skipping weekends via the cron and holidays when installed.

    The expressions at the pin are minute, hour, and a weekday field. Hour and
    minute may be a single value, a range, or star.
    """
    _name, cron, calendar, _trigger = JOBS[job]
    if not cron:
        return None
    minute_f, hour_f, _dom, _month, dow_f = cron.split()
    cursor = now.astimezone(ET).replace(second=0, microsecond=0) + timedelta(minutes=1)
    off = _holidays(calendar, range(cursor.year, cursor.year + 2))
    limit = cursor + timedelta(days=370)
    while cursor < limit:
        if cursor.date() in off or not _field_matches(dow_f, cursor.isoweekday()):
            cursor = (cursor + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if _field_matches(minute_f, cursor.minute) and _field_matches(hour_f, cursor.hour):
            return cursor.astimezone(UTC).isoformat(timespec="minutes")
        cursor += timedelta(minutes=1)
    return None


def apply_event(feed: dict | None, detail: dict, now: datetime) -> dict:
    """Merge one Job Finished detail into the feed and refresh every next_run."""
    feed = feed or {"jobs": []}
    by_job = {j["job"]: j for j in feed.get("jobs", []) if isinstance(j, dict) and j.get("job")}
    job = detail.get("job")
    if job in JOBS:
        previous = by_job.get(job, {})
        if detail.get("mode") == "links":
            entry = {
                "status": "never_run",
                "last_run": None,
                "last_outcome": None,
                "failed_sources": 0,
                **previous,
                "job": job,
                "last_links_run": now.isoformat(timespec="seconds"),
            }
        else:
            failed = int(detail.get("failed_sources") or 0)
            outcome = detail.get("outcome", "success")
            status = (
                "failed" if outcome in {"failure", "failed"}
                else "partial" if outcome == "partial" or failed
                else "skipped" if detail.get("status") == "skipped" else "ok"
            )
            entry = {
                **previous,
                "job": job,
                "last_run": now.isoformat(timespec="seconds"),
                "last_outcome": outcome,
                "status": status,
                "failed_sources": failed,
                "failed_source_ids": list(detail.get("failed_source_ids") or []),
                "reason": detail.get("reason"),
            }
        summary = detail.get("summary")
        if isinstance(summary, dict):
            entry["summary"] = {
                "tickers_processed": int(summary.get("tickers_processed") or 0),
                "new_filings": int(summary.get("new_filings") or 0),
                "failures": int(summary.get("failures") or 0),
                "no_sec_filer": int(summary.get("no_sec_filer") or 0),
            }
        if "dropped" in detail:
            dropped = list(detail.get("dropped") or [])
            if dropped:
                entry["dropped"] = dropped
                entry["over_cap"] = "over the ticker cap"
            else:
                entry.pop("dropped", None)
                entry.pop("over_cap", None)
        by_job[job] = entry
    jobs = []
    for j, (name, _cron, _cal, trigger) in JOBS.items():
        entry = by_job.get(j, {"job": j, "status": "never_run", "last_run": None, "last_outcome": None})
        entry.update({"name": name, "next_run": next_run(j, now), "trigger": trigger})
        entry.setdefault("failed_sources", 0)
        jobs.append(entry)
    return {"generated_at": now.isoformat(timespec="seconds"), "jobs": jobs}


def update_feed(s3, bucket: str, detail: dict, key: str = STATUS_KEY, attempts: int = 5) -> dict:
    """Read-modify-write with If-Match / If-None-Match so concurrent updates retry."""
    for _ in range(attempts):
        try:
            obj = s3.get_object(Bucket=bucket, Key=key)
            current, etag = json.loads(obj["Body"].read()), obj["ETag"]
        except s3.exceptions.NoSuchKey:
            current, etag = None, None
        feed = apply_event(current, detail, datetime.now(UTC))
        body = json.dumps(feed, separators=(",", ":")).encode()
        cond = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
        try:
            s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=body,
                ContentType="application/json",
                CacheControl="max-age=30",
                **cond,
            )
            return feed
        except s3.exceptions.ClientError as exc:
            if exc.response["Error"]["Code"] not in ("PreconditionFailed", "ConditionalRequestConflict"):
                raise
    raise RuntimeError("status.json kept changing; gave up after retries")


class FilesystemLake:
    """Filesystem stand-in that honors If-Match and If-None-Match.

    The check and the write share a process lock and an flock, so two
    collectors finishing together retry instead of dropping an entry.
    """

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.exceptions = SimpleNamespace(NoSuchKey=StatusNoSuchKey, ClientError=StatusClientError)
        self._lock_path = self.root / ".status-feed.lock"

    def _path(self, key: str) -> Path:
        if not key or key.startswith(("/", "\\")) or "\\" in key:
            raise ValueError(f"invalid lake key: {key}")
        parts = Path(key).parts
        if not parts or any(part in {"", ".", ".."} for part in parts):
            raise ValueError(f"invalid lake key: {key}")
        path = self.root.joinpath(*parts)
        if not path.is_relative_to(self.root):
            raise ValueError(f"invalid lake key: {key}")
        return path

    @staticmethod
    def _etag(payload: bytes) -> str:
        return f'"{hashlib.md5(payload, usedforsecurity=False).hexdigest()}"'

    def _locked(self):
        return _FileLock(self)

    def get_object(self, *, Bucket: str, Key: str) -> dict:
        del Bucket
        path = self._path(Key)
        with self._locked():
            if not path.is_file():
                raise StatusNoSuchKey(Key)
            payload = path.read_bytes()
            return {"Body": _Body(payload), "ETag": self._etag(payload), "ContentLength": len(payload)}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, **kwargs) -> dict[str, str]:
        del Bucket
        if not isinstance(Body, (bytes, bytearray)):
            raise TypeError("local lake put_object expects bytes")
        payload = bytes(Body)
        path = self._path(Key)
        with self._locked():
            current = path.read_bytes() if path.is_file() else None
            etag = self._etag(current) if current is not None else None
            if_match = kwargs.get("IfMatch")
            if_none = kwargs.get("IfNoneMatch")
            if if_match is not None and etag != if_match:
                raise StatusClientError("PreconditionFailed")
            if if_none == "*" and current is not None:
                raise StatusClientError("PreconditionFailed")
            previous = os.umask(0o077)
            try:
                _mkdir_private(path.parent)
                temporary = path.with_name(path.name + ".tmp")
                temporary.write_bytes(payload)
                temporary.replace(path)
                path.chmod(0o600)
            finally:
                os.umask(previous)
            return {"ETag": self._etag(payload)}


class _FileLock:
    def __init__(self, store: FilesystemLake):
        self._store = store
        self._thread = _thread_lock(str(store.root))
        self._handle = None

    def __enter__(self):
        self._thread.acquire()
        try:
            _mkdir_private(self._store.root)
            self._handle = open(self._store._lock_path, "a+b")
            if fcntl is not None:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX)
        except BaseException:
            if self._handle is not None:
                self._handle.close()
                self._handle = None
            self._thread.release()
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if self._handle is not None:
                if fcntl is not None:
                    fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
                self._handle.close()
        finally:
            self._thread.release()
