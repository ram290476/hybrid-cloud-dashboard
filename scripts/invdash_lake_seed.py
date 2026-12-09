#!/usr/bin/env python3
"""One-shot read-only seed of the 23 Parquet prefixes into the local lake.

This is not the PelFi downward mirror (`make invdash-mirror`) and it is not
the upward sync. It lists and downloads objects under the allowlist into
LAKE_DIR, using profile invdash-mirror-ro. It never deletes remote objects
and it never removes local files that the listing does not mention.

Each downloaded file's mtime is the object's S3 LastModified, set with
os.utime before the partial file is renamed into place. A later seed leaves
a same-size file in place and only corrects that mtime, and downloads again
when the size differs. The sync dry run then reports skip for an unchanged
seeded file, because it treats a local file as an update only when the file
is newer than LastModified.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

# Exact allowlist from services/data-jobs/scripts/sync_parquet_to_lake.py.
# serving/dashboard.json and curated/release_calendar are not on it.
PREFIXES = (
    "curated/prices_daily",
    "curated/prices_hourly",
    "curated/news_articles",
    "curated/news_daily",
    "curated/filings",
    "curated/events",
    "curated/events_daily",
    "curated/contracts",
    "curated/contract_opportunities",
    "curated/macro_daily/source=fred",
    "curated/fundamentals_quarterly",
    "curated/company_metrics",
    "curated/short_interest",
    "curated/options_daily",
    "curated/releases",
    "curated/macro_daily/source=releases",
    "curated/sec_filings",
    "curated/fund_holdings",
    "curated/manager_holdings",
    "curated/fund_filings",
    "curated/fund_universe",
    "serving/trend_metrics",
    "curated/ingestion_runs",
)

READ_PROFILE = "invdash-mirror-ro"
REFUSED_PROFILES = frozenset({"default", "root", "invdash-hybrido-parquet-write"})
# Same default as scripts/invdash-mirror.py. The sync script reads HYBRIDO_MIRROR_DIR.
MIRROR_DIR_DEFAULT = "/Users/ram/invdash-mirror"
RO_DIR = Path("/var/run/invdash-ro")
BUCKET_ENV = "INVDASH_BUCKET"


class SeedError(Exception):
    """A seed failure whose text is safe to print."""


def _mirror():
    path = Path(__file__).resolve().with_name("invdash-mirror.py")
    spec = importlib.util.spec_from_file_location("invdash_mirror", path)
    if spec is None or spec.loader is None:
        raise SeedError("invdash-mirror.py is missing beside the seed script")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def prefix_for(key: str) -> str | None:
    """Longest allowlisted prefix that contains this key, if any."""
    matched = None
    for prefix in PREFIXES:
        head = prefix if prefix.endswith("/") else prefix + "/"
        if key.startswith(head) and (matched is None or len(prefix) > len(matched)):
            matched = prefix
    return matched


def seed_blockers(env: dict | None = None, ro_dir: Path = RO_DIR) -> list[str]:
    """Names of missing seed inputs. Values are not included."""
    env = os.environ if env is None else env
    missing = []
    if not (env.get(BUCKET_ENV) or "").strip():
        missing.append(BUCKET_ENV)
    access = ro_dir / "access-key-id"
    secret = ro_dir / "secret-access-key"
    if not access.is_file() or access.stat().st_size == 0:
        missing.append("Secret invdash-mirror-ro key access-key-id")
    if not secret.is_file() or secret.stat().st_size == 0:
        missing.append("Secret invdash-mirror-ro key secret-access-key")
    return missing


def seed_block_message(missing: list[str]) -> str:
    detail = "; ".join(missing)
    return (
        "invdash seed cannot start: the read-only download is not configured "
        f"({detail}). Create Secret invdash-mirror-ro from the Mac keychain "
        "items used by make invdash-mirror, and set INVDASH_BUCKET in Secret "
        "invdash-bucket-name (make collect-secrets). The seed uses profile "
        "invdash-mirror-ro. It does not use profile invdash-hybrido-parquet-write. "
        "See docs/invdash-collectors.md. No download was attempted."
    )


def render_read_profile(script_path: Path, region: str = "us-west-1") -> str:
    if READ_PROFILE in REFUSED_PROFILES:
        raise SeedError("refusing the read profile")
    return (
        f"[profile {READ_PROFILE}]\n"
        f"region = {region}\n"
        f"credential_process = {script_path}\n"
    )


def read_credential_script() -> str:
    """credential_process that reads the mounted key files. The script holds no secret."""
    return """#!/bin/sh
set -eu
set +x
exec python3 -c 'import json, pathlib
root = pathlib.Path("/var/run/invdash-ro")
print(json.dumps({
    "Version": 1,
    "AccessKeyId": (root / "access-key-id").read_text().strip(),
    "SecretAccessKey": (root / "secret-access-key").read_text().strip(),
}))'
"""


def list_objects(s3, bucket: str) -> list[dict]:
    """Allowlisted objects, keeping Size and LastModified from list_objects_v2."""
    found: list[dict] = []
    paginator = s3.get_paginator("list_objects_v2")
    for prefix in PREFIXES:
        head = prefix if prefix.endswith("/") else prefix + "/"
        for page in paginator.paginate(Bucket=bucket, Prefix=head):
            for item in page.get("Contents") or []:
                key = item.get("Key") or ""
                if not key or key.endswith("/"):
                    continue
                if prefix_for(key) != prefix:
                    continue
                size = item.get("Size")
                found.append(
                    {
                        "key": key,
                        "Size": None if size is None else int(size),
                        "LastModified": item.get("LastModified"),
                    }
                )
    return found


def list_keys(s3, bucket: str) -> list[str]:
    return [item["key"] for item in list_objects(s3, bucket)]


def mtime_epoch(value) -> float | None:
    """UTC epoch seconds for an S3 LastModified, or None when it is missing."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        when = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return when.timestamp()
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def apply_mtime(path: Path, last_modified) -> None:
    """Set path's mtime to LastModified. A missing timestamp leaves the file alone."""
    epoch = mtime_epoch(last_modified)
    if epoch is None:
        return
    os.utime(path, (epoch, epoch), follow_symlinks=False)


def mirror_dir(env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    raw = (env.get("HYBRIDO_MIRROR_DIR") or env.get("INVDASH_MIRROR_DIR") or MIRROR_DIR_DEFAULT).strip()
    return Path(raw).expanduser()


def _within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return path != parent


def lake_overlaps_mirror(lake_dir: Path, env: dict | None = None) -> bool:
    """True when the lake directory is the PelFi mirror, or either path contains the other."""
    local = lake_dir.expanduser().resolve()
    other = mirror_dir(env).resolve()
    return local == other or _within(local, other) or _within(other, local)


def mirror_overlap_message() -> str:
    return (
        "lake dir overlaps the PelFi mirror directory. "
        "Point LAKE_DIR at a different directory from INVDASH_MIRROR_DIR. "
        "The mirror default is the directory make invdash-mirror uses. "
        "See docs/invdash-collectors.md. No download was attempted."
    )


def seed_lake(lake_dir: Path, bucket: str, s3, sts, mirror=None) -> dict:
    """Download allowlisted keys into lake_dir. Local-only files stay in place.

    A file whose size already matches is left in place and its mtime is set to
    LastModified. A download is written to a partial name, stamped with
    os.utime, then renamed into place with os.replace.
    """
    mirror = mirror or _mirror()
    if lake_overlaps_mirror(lake_dir):
        raise SeedError(mirror_overlap_message())
    if not bucket or not bucket.strip():
        raise SeedError("INVDASH_BUCKET is required")
    mirror.assert_not_root(sts)
    lake_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(lake_dir, 0o700)
    except OSError:
        pass
    objects = list_objects(s3, bucket)
    written = 0
    for item in objects:
        key = item["key"]
        relative = mirror.safe_relative(key)
        dest = lake_dir / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.is_file() and item["Size"] is not None and dest.stat().st_size == item["Size"]:
            apply_mtime(dest, item["LastModified"])
            written += 1
            continue
        partial = dest.with_name(dest.name + ".partial")
        try:
            s3.download_file(bucket, key, str(partial))
            apply_mtime(partial, item["LastModified"])
            os.replace(partial, dest)
        finally:
            if partial.exists():
                partial.unlink()
        written += 1
    return {"files": written, "prefixes": len(PREFIXES)}


def main(argv: list[str] | None = None) -> int:
    del argv
    missing = seed_blockers()
    if missing:
        print(seed_block_message(missing), file=sys.stderr)
        return 1
    lake = Path(os.environ.get("LAKE_DIR") or "/var/lib/invdash/lake")
    if not os.environ.get("HYBRIDO_MIRROR_DIR", "").strip():
        os.environ["HYBRIDO_MIRROR_DIR"] = str(mirror_dir())
    if lake_overlaps_mirror(lake):
        print(mirror_overlap_message(), file=sys.stderr)
        return 1
    home = Path(os.environ.get("HOME") or "/home/invdash")
    aws_dir = home / ".aws"
    aws_dir.mkdir(parents=True, exist_ok=True)
    script_path = home / "invdash-ro-credential-process"
    script_path.write_text(read_credential_script())
    script_path.chmod(0o700)
    config_path = aws_dir / "config"
    config_path.write_text(render_read_profile(script_path))
    config_path.chmod(0o600)
    os.environ["AWS_PROFILE"] = READ_PROFILE
    os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-1")
    os.environ.setdefault("AWS_REGION", os.environ["AWS_DEFAULT_REGION"])
    mirror = _mirror()
    try:
        s3, sts = mirror.open_clients(READ_PROFILE, os.environ["AWS_REGION"])
        summary = seed_lake(lake, os.environ[BUCKET_ENV].strip(), s3, sts, mirror=mirror)
    except mirror.MirrorError as exc:
        print(f"invdash seed status=error error={exc}", file=sys.stderr)
        return 1
    except SeedError as exc:
        print(f"invdash seed status=error error={exc}", file=sys.stderr)
        return 1
    print(f"invdash seed status=ok files={summary['files']} prefixes={summary['prefixes']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
