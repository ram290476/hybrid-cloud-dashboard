#!/usr/bin/env python3
"""Copy local-lake serving outputs into the three local emulators.

Reads LAKE_DIR (default /var/lib/invdash/lake), the hostPath behind PV
invdash-lake. Writes hcd-serving on fake-gcs, SeaweedFS, and Azurite the same
way dash-import does. chart_data JSON is stored at the chart/ keys the
backends serve. serving/status.json is copied when the local status feed has
written it. The script refuses AWS, GCS, and Azure endpoints and does not
read cloud credentials.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_LAKE = "/var/lib/invdash/lake"
PUBLISH_KEY = "serving/_publish.json"
DASHBOARD_KEY = "serving/dashboard.json"

# Host suffixes that are cloud object stores. Local emulator hosts never match.
_CLOUD_HOSTS = (
    ("AWS", ("amazonaws.com", "amazonaws.com.cn", "aws.amazon.com")),
    ("GCS", ("googleapis.com", "googleusercontent.com", "storage.cloud.google.com")),
    ("Azure", (
        "blob.core.windows.net",
        "dfs.core.windows.net",
        "blob.core.usgovcloudapi.net",
        "blob.core.chinacloudapi.cn",
        "azure.com",
    )),
)


def _dash():
    path = Path(__file__).with_name("dash-import.py")
    spec = importlib.util.spec_from_file_location("dash_import_for_lake", path)
    if spec is None or spec.loader is None:
        raise SystemExit("dash-import.py is missing beside lake-publish.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dash = _dash()


def destination_key(key: str) -> str | None:
    """Local object key for a lake path, or None when the file is not published.

    The mapping matches dash-import: serving/chart_data/<T>.json becomes
    serving/chart/<T>.json, which is the key the three backends and the UI read.
    Gzip siblings, parquet, nested keys, and _lease / _debounce files are skipped.
    """
    return dash.destination_key(key)


def assert_local_endpoint(url: str) -> str:
    """Accept a local emulator URL. Refuse AWS, GCS, and Azure hosts."""
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme not in {"http", "https"} or not host:
        raise SystemExit(f"refusing endpoint {url}")
    for cloud, markers in _CLOUD_HOSTS:
        if any(host == marker or host.endswith("." + marker) for marker in markers):
            raise SystemExit(f"refusing to write to {cloud} endpoint {url}")
    return url


def _missing_outputs(lake: Path) -> SystemExit:
    return SystemExit(
        f"lake serving outputs are missing under {lake}: need serving/dashboard.json and "
        "serving/chart_data/<TICKER>.json. Run invdash-dashboard-build "
        "(make collect-dashboard-build) on context kind-hcd, namespace hcd. Nothing was written."
    )


def _json_object(label: str, body: bytes) -> dict:
    try:
        doc = json.loads(body)
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise SystemExit(f"{label} is not JSON ({exc}). Nothing was written.") from None
    if not isinstance(doc, dict):
        raise SystemExit(f"{label} is not a JSON object. Nothing was written.")
    return doc


def _check_dashboard(body: bytes) -> None:
    doc = _json_object(DASHBOARD_KEY, body)
    tickers = doc.get("tickers")
    generated = doc.get("generated_at")
    if not isinstance(tickers, dict) or not isinstance(generated, str) or not generated:
        raise SystemExit(
            "serving/dashboard.json is missing tickers or generated_at. "
            "Run invdash-dashboard-build (make collect-dashboard-build). Nothing was written."
        )


def _check_chart(key: str, body: bytes) -> None:
    """Chart objects are served as-is. The UI reads price_history, not bars."""
    source = "serving/chart_data/" + key.removeprefix("serving/chart/")
    doc = _json_object(source, body)
    if not isinstance(doc.get("price_history"), list):
        raise SystemExit(
            f"{source} has no price_history array. The backends serve that file as {key} "
            "and the UI reads price_history. Re-run invdash-dashboard-build "
            "(make collect-dashboard-build). Nothing was written."
        )


def _check_object(key: str, body: bytes) -> None:
    _json_object(key, body)


def lake_objects(lake: Path) -> list[tuple[str, bytes]]:
    """Selected (destination key, bytes) pairs. Does not validate or publish."""
    serving = lake / "serving"
    if not serving.is_dir():
        return []
    found: list[tuple[str, bytes]] = []
    for path in sorted(serving.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(lake).as_posix()
        dest = destination_key(rel)
        if dest is None or dest == PUBLISH_KEY:
            continue
        found.append((dest, path.read_bytes()))
    return found


def require_serving(lake: Path, objects: list[tuple[str, bytes]]) -> None:
    """Fail before any write when dashboard.json or chart_data JSON is absent or the wrong shape."""
    by_key = {key: body for key, body in objects}
    if DASHBOARD_KEY not in by_key:
        raise _missing_outputs(lake)
    charts = [key for key in by_key if key.startswith("serving/chart/")]
    if not charts:
        raise _missing_outputs(lake)
    _check_dashboard(by_key[DASHBOARD_KEY])
    for key in charts:
        _check_chart(key, by_key[key])
    for key, body in objects:
        if key == DASHBOARD_KEY or key.startswith("serving/chart/"):
            continue
        _check_object(key, body)


def load_lake(lake: Path) -> list[tuple[str, bytes]]:
    if not lake.is_dir():
        raise SystemExit(
            f"{lake} is not a directory, so serving/dashboard.json and serving/chart_data/<TICKER>.json "
            "are missing. The lake is PV invdash-lake at hostPath /var/lib/invdash/lake on context "
            "kind-hcd, namespace hcd (kind node hcd-control-plane). Run invdash-dashboard-build "
            "(make collect-dashboard-build) once that tree is visible, or set LAKE_DIR to a copy of it. "
            "Nothing was written."
        )
    objects = lake_objects(lake)
    require_serving(lake, objects)
    return objects


def publish_marker() -> tuple[str, bytes]:
    """serving/_publish.json so a lake publish is distinct from dash-import's _import.json."""
    body = json.dumps(
        {
            "source": "lake-publish",
            "origin": "invdash-lake",
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        separators=(",", ":"),
    ).encode()
    return PUBLISH_KEY, body


def with_publish_marker(objects: list[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    kept = [(key, body) for key, body in objects if key != PUBLISH_KEY]
    kept.append(publish_marker())
    return kept


def _endpoints() -> tuple[str, str, str, str, str, str]:
    gcs_host = os.environ.get("GCS_EMULATOR_HOST", "http://127.0.0.1:4443")
    gcs_bucket = os.environ.get("GCS_BUCKET", "hcd-serving")
    s3_endpoint = os.environ.get("S3_ENDPOINT", "http://127.0.0.1:9000")
    s3_bucket = os.environ.get("S3_BUCKET", "hcd-serving")
    azure_endpoint = os.environ.get("AZURE_BLOB_ENDPOINT", "http://127.0.0.1:10000")
    azure_container = os.environ.get("BLOB_CONTAINER", "hcd-serving")
    return gcs_host, gcs_bucket, s3_endpoint, s3_bucket, azure_endpoint, azure_container


def publish_all(objects: list[tuple[str, bytes]]) -> None:
    """Write every object to all three local stores. Endpoint checks run before any upload."""
    gcs_host, gcs_bucket, s3_endpoint, s3_bucket, azure_endpoint, azure_container = _endpoints()
    assert_local_endpoint(gcs_host)
    assert_local_endpoint(s3_endpoint)
    assert_local_endpoint(azure_endpoint)
    errors: list[str] = []
    try:
        dash.publish_gcs(gcs_host, gcs_bucket, objects)
        print(f"published {len(objects)} objects into fake-gcs")
    except Exception as exc:
        errors.append(f"fake-gcs: {exc}")
        print(f"fake-gcs failed: {exc}", file=sys.stderr)
    try:
        saved = {}
        for key in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"):
            if key in os.environ:
                saved[key] = os.environ.pop(key)
        try:
            client = dash.local_s3_client(s3_endpoint)
        finally:
            os.environ.update(saved)
        dash.publish_s3(client, s3_bucket, objects)
        print(f"published {len(objects)} objects into seaweedfs")
    except Exception as exc:
        errors.append(f"seaweedfs: {exc}")
        print(f"seaweedfs failed: {exc}", file=sys.stderr)
    try:
        dash.publish_azure(azure_endpoint, azure_container, objects)
        print(f"published {len(objects)} objects into azurite")
    except Exception as exc:
        errors.append(f"azurite: {exc}")
        print(f"azurite failed: {exc}", file=sys.stderr)
    if errors:
        raise SystemExit("lake-publish did not seed every local store: " + "; ".join(errors))


def main() -> None:
    lake = Path(os.environ.get("LAKE_DIR") or DEFAULT_LAKE)
    objects = load_lake(lake)
    chart = sum(1 for key, _ in objects if key.startswith("serving/chart/"))
    stock = sum(1 for key, _ in objects if key.startswith("serving/stock/"))
    funds = sum(1 for key, _ in objects if key.startswith("serving/funds/"))
    print(f"read {len(objects)} objects from the local lake (chart={chart} stock={stock} funds={funds})")
    publish_all(with_publish_marker(objects))


if __name__ == "__main__":
    main()
