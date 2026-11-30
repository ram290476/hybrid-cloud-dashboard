#!/usr/bin/env python3
"""Read-only mirror of the investor-dashboard S3 lake onto the local disk.

The bucket name comes from INVDASH_BUCKET. The profile defaults to
invdash-mirror-ro and the region defaults to us-west-1. Objects are copied
byte for byte under INVDASH_MIRROR_DIR (default /Users/ram/invdash-mirror),
keeping the S3 key layout. A run stages into .staging, then points the
current symlink at that tree. A failed run leaves the previous current
tree in place, writes latest.json with status error, and returns 1.

The script never falls back to the default or root AWS profile, and it
refuses to run when sts get-caller-identity returns a root ARN.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

PREFIXES = (
    "curated/macro_daily/",
    "curated/release_calendar/",
    "curated/releases/",
    "serving/trend_metrics/",
    "serving/dashboard.json",
)

DEFAULT_PROFILE = "invdash-mirror-ro"
DEFAULT_REGION = "us-west-1"
DEFAULT_MIRROR = "/Users/ram/invdash-mirror"
REFUSED_PROFILES = frozenset({"default", "root"})
SOURCE_BUCKET_ENV = "INVDASH_BUCKET"
LA_ZONE = ZoneInfo("America/Los_Angeles")
INDEX_NAME = ".mirror-index.json"

_ENV_CREDENTIALS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN",
)
_ENV_ENDPOINTS = ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL_STS")
_S3_ALLOWED = frozenset({"list_objects_v2", "get_object", "head_object", "get_paginator", "download_file"})


class MirrorError(Exception):
    """A sync failure that is safe to print and store in latest.json."""


class Settings:
    def __init__(self, bucket: str, region: str, profile: str, mirror_dir: Path):
        self.bucket = bucket
        self.region = region
        self.profile = profile
        self.mirror_dir = mirror_dir


class ReadOnlyS3:
    """Blocks every S3 call except list and get. The sync holds this, not the raw client."""

    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        if name not in _S3_ALLOWED:
            raise PermissionError(f"invdash-mirror never writes to AWS ({name})")
        return getattr(self._client, name)


def is_root_arn(arn: str) -> bool:
    """True when the ARN is the account root (arn:partition:iam::account:root)."""
    parts = arn.split(":")
    return len(parts) >= 6 and parts[0] == "arn" and parts[2] == "iam" and parts[5] == "root"


def assert_not_root(sts) -> None:
    try:
        identity = sts.get_caller_identity()
    except (ClientError, BotoCoreError) as exc:
        raise MirrorError(public_error(exc)) from exc
    arn = ""
    if isinstance(identity, dict):
        arn = identity.get("Arn") or ""
    if not arn:
        raise MirrorError("refusing to run because sts get-caller-identity returned no ARN")
    if is_root_arn(arn):
        raise MirrorError("refusing to run because sts get-caller-identity returned a root ARN")


def public_error(exc: BaseException) -> str:
    """Error text that omits ARNs, account ids, and bucket names."""
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "ClientError")
        return f"aws error {code}"
    if isinstance(exc, MirrorError):
        return str(exc)
    text = str(exc).strip() or exc.__class__.__name__
    lowered = text.lower()
    if "arn:" in lowered or "s3://" in lowered or "akia" in lowered:
        return exc.__class__.__name__
    return text


def settings_from_env(env: dict | None = None) -> Settings:
    env = os.environ if env is None else env
    bucket = (env.get(SOURCE_BUCKET_ENV) or "").strip()
    if not bucket:
        raise MirrorError("INVDASH_BUCKET is required")
    profile = (env.get("AWS_PROFILE") or "").strip() or DEFAULT_PROFILE
    if profile in REFUSED_PROFILES:
        raise MirrorError(f"refusing AWS profile {profile!r}; use {DEFAULT_PROFILE}")
    region = (env.get("AWS_REGION") or "").strip() or DEFAULT_REGION
    mirror = (env.get("INVDASH_MIRROR_DIR") or "").strip() or DEFAULT_MIRROR
    return Settings(bucket=bucket, region=region, profile=profile, mirror_dir=Path(mirror).expanduser())


def format_time(value) -> str:
    if isinstance(value, str):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def synced_at(now: datetime) -> dict:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    utc = now.astimezone(timezone.utc)
    local = now.astimezone(LA_ZONE)
    return {
        "utc": utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "America/Los_Angeles": local.isoformat(timespec="seconds"),
    }


def normalize_etag(etag: str) -> str:
    return (etag or "").strip().strip('"')


def selected(prefix: str, key: str) -> bool:
    if not key or key.endswith("/"):
        return False
    if prefix.endswith("/"):
        return key.startswith(prefix)
    return key == prefix


def safe_relative(key: str) -> Path:
    if not key or key.startswith(("/", "\\")) or "\\" in key or "\x00" in key:
        raise MirrorError("refusing an unsafe object key")
    parts = key.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise MirrorError("refusing an unsafe object key")
    return Path(*parts)


def build_manifest(region: str, items: list[dict], now: datetime, status: str, error: str | None) -> dict:
    grouped = {prefix: [] for prefix in PREFIXES}
    for item in items:
        grouped[item["prefix"]].append(item)
    prefixes = {}
    for prefix, group in grouped.items():
        group.sort(key=lambda item: item["key"])
        newest = max((item["last_modified"] for item in group), default=None)
        prefixes[prefix] = {
            "file_count": len(group),
            "newest_last_modified": newest,
            "files": [
                {"key": item["key"], "size": item["size"], "last_modified": item["last_modified"]}
                for item in group
            ],
        }
    return {
        "synced_at": synced_at(now),
        "status": status,
        "error": error,
        "source_bucket_env": SOURCE_BUCKET_ENV,
        "region": region,
        "prefixes": prefixes,
    }


def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, path)


def write_latest(mirror: Path, manifest: dict) -> None:
    write_json_atomic(mirror / "latest.json", manifest)


def record_error(mirror: Path, region: str, now: datetime, message: str, items: list[dict] | None) -> None:
    try:
        mirror.mkdir(parents=True, exist_ok=True)
        write_latest(mirror, build_manifest(region, items or [], now, "error", message))
    except OSError as exc:
        print(f"invdash-mirror could not write latest.json ({exc.__class__.__name__})", file=sys.stderr)


def list_remote(s3, bucket: str) -> list[dict]:
    found: dict[str, dict] = {}
    paginator = s3.get_paginator("list_objects_v2")
    for prefix in PREFIXES:
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for item in page.get("Contents") or []:
                key = item["Key"]
                if not selected(prefix, key):
                    continue
                safe_relative(key)
                found[key] = {
                    "key": key,
                    "prefix": prefix,
                    "size": int(item["Size"]),
                    "etag": normalize_etag(item.get("ETag") or ""),
                    "last_modified": format_time(item["LastModified"]),
                }
    return [found[key] for key in sorted(found)]


def unchanged(previous: dict, current: dict) -> bool:
    """Skip a download when size matches and the ETag matches.

    LastModified is the fallback when either side has no ETag. A different
    ETag is a different object even if the size and timestamp still match.
    """
    if int(previous.get("size", -1)) != int(current["size"]):
        return False
    prev_etag = previous.get("etag") or ""
    cur_etag = current.get("etag") or ""
    if prev_etag or cur_etag:
        return prev_etag == cur_etag
    modified = previous.get("last_modified")
    return bool(modified) and modified == current.get("last_modified")


def previous_tree(mirror: Path) -> tuple[Path | None, dict]:
    current = mirror / "current"
    if not current.is_symlink():
        return None, {}
    root = current.resolve()
    index_path = root / INDEX_NAME
    if not index_path.is_file():
        return root, {}
    try:
        payload = json.loads(index_path.read_text())
    except (OSError, json.JSONDecodeError):
        return root, {}
    files = payload.get("files")
    if not isinstance(files, dict):
        return root, {}
    return root, files


def link_or_copy(source: Path, dest: Path) -> None:
    try:
        os.link(source, dest)
    except OSError:
        shutil.copy2(source, dest)


def stage_objects(
    s3,
    bucket: str,
    staging: Path,
    items: list[dict],
    previous_root: Path | None,
    previous_index: dict,
) -> dict:
    index: dict[str, dict] = {}
    for item in items:
        relative = safe_relative(item["key"])
        dest = staging / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        meta = {
            "etag": item["etag"],
            "last_modified": item["last_modified"],
            "size": item["size"],
        }
        source = previous_root / relative if previous_root is not None else None
        prior = previous_index.get(item["key"])
        reused = False
        if source is not None and prior and source.is_file() and unchanged(prior, meta):
            if source.stat().st_size == item["size"]:
                link_or_copy(source, dest)
                reused = True
        if not reused:
            partial = dest.with_name(dest.name + ".partial")
            try:
                s3.download_file(bucket, item["key"], str(partial))
                os.replace(partial, dest)
            finally:
                if partial.exists():
                    partial.unlink()
            if dest.stat().st_size != item["size"]:
                raise MirrorError("size mismatch after download")
        index[item["key"]] = meta
    return index


def reset_staging(mirror: Path) -> Path:
    staging = mirror / ".staging"
    if staging.is_symlink():
        raise MirrorError("refusing to use a symlinked staging directory")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    return staging


def discard_staging(mirror: Path) -> None:
    staging = mirror / ".staging"
    if staging.is_symlink():
        return
    if staging.exists():
        shutil.rmtree(staging)


def version_stamp(now: datetime) -> str:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def promote(mirror: Path, staging: Path, stamp: str) -> Path:
    current = mirror / "current"
    if current.exists() and not current.is_symlink():
        raise MirrorError("refusing to replace a non-symlink current directory")
    versions = mirror / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    dest = versions / stamp
    suffix = 0
    while dest.exists():
        suffix += 1
        dest = versions / f"{stamp}-{suffix}"
    os.replace(staging, dest)
    temporary = mirror / ".current-new"
    try:
        if temporary.is_symlink() or temporary.exists():
            if temporary.is_dir() and not temporary.is_symlink():
                raise MirrorError("refusing to replace .current-new because it is a directory")
            temporary.unlink()
        temporary.symlink_to(Path("versions") / dest.name)
        os.replace(temporary, current)
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        try:
            if temporary.is_symlink() or temporary.exists():
                temporary.unlink()
        except OSError:
            pass
        raise
    return dest


def prune_versions(mirror: Path) -> None:
    current = mirror / "current"
    if not current.is_symlink():
        return
    keep = current.resolve()
    versions = mirror / "versions"
    if not versions.is_dir():
        return
    for child in versions.iterdir():
        if child.is_dir() and child.resolve() != keep:
            shutil.rmtree(child)


def client_config() -> Config:
    return Config(
        retries={"total_max_attempts": 5, "mode": "adaptive"},
        connect_timeout=5,
        read_timeout=60,
    )


def open_clients(profile: str, region: str):
    if not profile or profile in REFUSED_PROFILES:
        raise MirrorError(f"refusing AWS profile {profile!r}; use {DEFAULT_PROFILE}")
    saved = {}
    for key in _ENV_CREDENTIALS + _ENV_ENDPOINTS:
        if key in os.environ:
            saved[key] = os.environ.pop(key)
    try:
        import boto3

        session = boto3.Session(profile_name=profile, region_name=region)
        config = client_config()
        s3 = session.client("s3", config=config)
        sts = session.client("sts", config=config)
    except MirrorError:
        raise
    except Exception as exc:
        raise MirrorError(public_error(exc)) from exc
    finally:
        os.environ.update(saved)
    return ReadOnlyS3(s3), sts


def run_sync(cfg: Settings, s3, sts, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    mirror = cfg.mirror_dir
    mirror.mkdir(parents=True, exist_ok=True)
    listed: list[dict] | None = None
    promoted = False
    try:
        assert_not_root(sts)
        listed = list_remote(s3, cfg.bucket)
        previous_root, previous_index = previous_tree(mirror)
        staging = reset_staging(mirror)
        index = stage_objects(s3, cfg.bucket, staging, listed, previous_root, previous_index)
        write_json_atomic(staging / INDEX_NAME, {"files": index})
        manifest = build_manifest(cfg.region, listed, now, "ok", None)
        promote(mirror, staging, version_stamp(now))
        promoted = True
        write_latest(mirror, manifest)
        prune_versions(mirror)
        file_count = sum(entry["file_count"] for entry in manifest["prefixes"].values())
        print(f"invdash-mirror status=ok files={file_count}")
        return manifest
    except Exception as exc:
        if promoted:
            raise
        discard_staging(mirror)
        message = public_error(exc)
        record_error(mirror, cfg.region, now, message, listed)
        raise MirrorError(message) from exc


def main() -> int:
    now = datetime.now(timezone.utc)
    mirror = Path((os.environ.get("INVDASH_MIRROR_DIR") or "").strip() or DEFAULT_MIRROR).expanduser()
    region = (os.environ.get("AWS_REGION") or "").strip() or DEFAULT_REGION
    try:
        cfg = settings_from_env()
    except MirrorError as exc:
        record_error(mirror, region, now, str(exc), None)
        print(f"invdash-mirror status=error error={exc}", file=sys.stderr)
        return 1
    try:
        s3, sts = open_clients(cfg.profile, cfg.region)
        run_sync(cfg, s3, sts, now=now)
    except MirrorError as exc:
        print(f"invdash-mirror status=error error={exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
