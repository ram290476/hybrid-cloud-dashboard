"""lake-publish maps chart_data onto chart/ keys and refuses cloud endpoints."""

import importlib.util
import json
import re
from pathlib import Path

import pytest


def _load():
    path = Path(__file__).with_name("lake-publish.py")
    spec = importlib.util.spec_from_file_location("lake_publish", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lake = _load()


def _write(root: Path, rel: str, body: bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)


def _dashboard() -> bytes:
    return json.dumps(
        {
            "generated_at": "2026-12-06T21:00:00Z",
            "tickers": {"TSLA": {"symbol": "TSLA", "price_history": [{"date": "2026-12-05", "close": 430.0}]}},
        }
    ).encode()


def _chart(ticker: str = "TSLA") -> bytes:
    return json.dumps(
        {
            "schema_version": 1,
            "ticker": ticker,
            "generated_at": "2026-12-06T21:00:00Z",
            "price_history": [{"date": "2026-12-05", "close": 430.0}],
        }
    ).encode()


def _seed_lake(root: Path) -> None:
    _write(root, "serving/dashboard.json", _dashboard())
    _write(root, "serving/chart_data/TSLA.json", _chart())
    _write(root, "serving/chart_data/TSLA.json.gz", b"\x1f\x8b")
    _write(root, "serving/chart_data/nested/TSLA.json", b"{}")
    _write(root, "serving/chart_data/TSLA.parquet", b"PAR1")
    _write(root, "serving/dashboard-build/_debounce.json", b"{}")
    _write(root, "serving/dashboard-build/_lease.json", b"{}")
    _write(root, "serving/stock/TSLA.json.gz", b"\x1f\x8b")
    _write(root, "serving/funds/ARKK.json", b'{"ticker":"ARKK","schema_version":1}')
    _write(root, "serving/status.json", b'{"jobs":[]}')
    _write(root, "curated/prices_daily/ticker=TSLA/year=2026/prices.parquet", b"PAR1")


def test_destination_renames_chart_data_and_skips_the_rest():
    assert lake.destination_key("serving/dashboard.json") == "serving/dashboard.json"
    assert lake.destination_key("serving/chart_data/TSLA.json") == "serving/chart/TSLA.json"
    assert lake.destination_key("serving/status.json") == "serving/status.json"
    assert lake.destination_key("serving/stock/TSLA.json") == "serving/stock/TSLA.json"
    assert lake.destination_key("serving/funds/ARKK.json") == "serving/funds/ARKK.json"
    assert lake.destination_key("serving/chart_data/TSLA.json.gz") is None
    assert lake.destination_key("serving/chart_data/TSLA.parquet") is None
    assert lake.destination_key("serving/chart_data/nested/TSLA.json") is None
    assert lake.destination_key("serving/dashboard-build/_debounce.json") is None
    assert lake.destination_key("serving/dashboard-build/_lease.json") is None
    assert lake.destination_key("serving/stock/_lease") is None
    assert lake.destination_key("serving/trend_metrics/latest/TSLA.json") is None
    assert lake.destination_key("serving/managers/0001.json") is None


def test_load_lake_maps_chart_data_and_keeps_optional_serving_json(tmp_path):
    _seed_lake(tmp_path)
    loaded = lake.load_lake(tmp_path)
    assert loaded == [
        ("serving/chart/TSLA.json", _chart()),
        ("serving/dashboard.json", _dashboard()),
        ("serving/funds/ARKK.json", b'{"ticker":"ARKK","schema_version":1}'),
        ("serving/status.json", b'{"jobs":[]}'),
    ]
    assert all("chart_data" not in key for key, _ in loaded)
    assert all(not key.endswith(".gz") for key, _ in loaded)


def test_missing_outputs_write_nothing(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr(lake, "publish_all", lambda objects: called.append(objects))
    monkeypatch.setenv("LAKE_DIR", str(tmp_path))
    with pytest.raises(SystemExit, match="invdash-dashboard-build"):
        lake.main()
    assert called == []

    (tmp_path / "serving").mkdir()
    (tmp_path / "serving" / "dashboard.json").write_bytes(_dashboard())
    with pytest.raises(SystemExit, match="Nothing was written"):
        lake.main()
    assert called == []


def test_missing_lake_directory_writes_nothing(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr(lake, "publish_all", lambda objects: called.append(objects))
    monkeypatch.setenv("LAKE_DIR", str(tmp_path / "absent"))
    with pytest.raises(SystemExit, match="invdash-dashboard-build") as raised:
        lake.main()
    assert "Nothing was written" in str(raised.value)
    assert called == []


def test_chart_without_price_history_writes_nothing(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr(lake, "publish_all", lambda objects: called.append(objects))
    monkeypatch.setenv("LAKE_DIR", str(tmp_path))
    _write(tmp_path, "serving/dashboard.json", _dashboard())
    _write(tmp_path, "serving/chart_data/TSLA.json", b'{"ticker":"TSLA","bars":[{"date":"2026-12-05","close":1}]}')
    with pytest.raises(SystemExit, match="price_history") as raised:
        lake.main()
    assert called == []
    assert "Nothing was written" in str(raised.value)


def test_local_endpoint_refuses_aws_gcs_and_azure():
    with pytest.raises(SystemExit, match="AWS"):
        lake.assert_local_endpoint("https://s3.us-east-1.amazonaws.com")
    with pytest.raises(SystemExit, match="AWS"):
        lake.assert_local_endpoint("https://bucket.s3.amazonaws.com")
    with pytest.raises(SystemExit, match="GCS"):
        lake.assert_local_endpoint("https://storage.googleapis.com")
    with pytest.raises(SystemExit, match="GCS"):
        lake.assert_local_endpoint("https://storage.cloud.google.com/hcd-serving")
    with pytest.raises(SystemExit, match="Azure"):
        lake.assert_local_endpoint("https://hcdserving.blob.core.windows.net/hcd-serving")
    with pytest.raises(SystemExit, match="Azure"):
        lake.assert_local_endpoint("https://management.azure.com")
    with pytest.raises(SystemExit, match="refusing endpoint"):
        lake.assert_local_endpoint("ftp://127.0.0.1:9000")
    assert lake.assert_local_endpoint("http://127.0.0.1:9000") == "http://127.0.0.1:9000"
    assert lake.assert_local_endpoint("http://localhost:4443") == "http://localhost:4443"
    assert lake.assert_local_endpoint("http://minio.hcd-deps.svc:9000") == "http://minio.hcd-deps.svc:9000"


def test_publish_all_checks_every_endpoint_before_any_write(monkeypatch):
    called = []
    monkeypatch.setenv("GCS_EMULATOR_HOST", "http://127.0.0.1:4443")
    monkeypatch.setenv("S3_ENDPOINT", "http://127.0.0.1:9000")
    monkeypatch.setenv("AZURE_BLOB_ENDPOINT", "https://acct.blob.core.windows.net")
    monkeypatch.setattr(lake.dash, "publish_gcs", lambda *args: called.append("gcs"))
    monkeypatch.setattr(lake.dash, "publish_s3", lambda *args: called.append("s3"))
    monkeypatch.setattr(lake.dash, "publish_azure", lambda *args: called.append("azure"))
    monkeypatch.setattr(lake.dash, "local_s3_client", lambda endpoint: called.append(("client", endpoint)))
    with pytest.raises(SystemExit, match="Azure"):
        lake.publish_all([("serving/chart/TSLA.json", _chart())])
    assert called == []


def test_publish_all_sends_the_chart_key_to_each_store(monkeypatch):
    seen = []
    monkeypatch.delenv("GCS_EMULATOR_HOST", raising=False)
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    monkeypatch.delenv("AZURE_BLOB_ENDPOINT", raising=False)
    monkeypatch.setattr(lake.dash, "publish_gcs", lambda host, bucket, objects: seen.append(("gcs", host, bucket, objects)))
    monkeypatch.setattr(lake.dash, "publish_s3", lambda client, bucket, objects: seen.append(("s3", client, bucket, objects)))
    monkeypatch.setattr(lake.dash, "local_s3_client", lambda endpoint: ("local", endpoint))
    monkeypatch.setattr(lake.dash, "publish_azure", lambda endpoint, container, objects: seen.append(("azure", endpoint, container, objects)))
    objects = [("serving/chart/TSLA.json", _chart()), ("serving/_publish.json", b"{}")]
    lake.publish_all(objects)
    assert [row[0] for row in seen] == ["gcs", "s3", "azure"]
    assert seen[0][1] == "http://127.0.0.1:4443"
    assert seen[0][2] == "hcd-serving"
    assert seen[1][1] == ("local", "http://127.0.0.1:9000")
    assert seen[1][2] == "hcd-serving"
    assert seen[2][1] == "http://127.0.0.1:10000"
    assert seen[2][2] == "hcd-serving"
    for row in seen:
        assert row[-1] == objects
        assert all("chart_data" not in key for key, _ in row[-1])


def test_main_publishes_mapped_keys_and_a_lake_marker(monkeypatch, tmp_path):
    _seed_lake(tmp_path)
    published = []
    monkeypatch.setenv("LAKE_DIR", str(tmp_path))
    monkeypatch.setattr(lake, "publish_all", lambda objects: published.append(objects))
    lake.main()
    assert len(published) == 1
    keys = [key for key, _ in published[0]]
    assert keys[-1] == "serving/_publish.json"
    assert "serving/_import.json" not in keys
    assert set(keys) == {
        "serving/dashboard.json",
        "serving/chart/TSLA.json",
        "serving/funds/ARKK.json",
        "serving/status.json",
        "serving/_publish.json",
    }
    chart = next(body for key, body in published[0] if key == "serving/chart/TSLA.json")
    assert chart == _chart()
    doc = json.loads(published[0][-1][1])
    assert doc["source"] == "lake-publish"
    assert doc["origin"] == "invdash-lake"
    assert doc["at"].endswith("Z")
    assert "bucket" not in doc
    assert re.search(r"\d{12}", json.dumps(doc)) is None


def test_script_leaves_cutover_sync_and_watchlist_alone():
    text = Path(__file__).with_name("lake-publish.py").read_text()
    assert "INVDASH_CUTOVER_GATE" not in text
    assert "invdash-sync" not in text
    assert "terraform" not in text.lower()
    assert "WATCHLIST_TICKERS" not in text
    assert "amazonaws.com" in text
