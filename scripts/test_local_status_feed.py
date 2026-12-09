"""Local status feed: create, update, schema, conditional writes, and the STATUS guard."""

import importlib.util
import json
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


feed = _load("local_status_feed", "local_status_feed.py")

NOW = datetime(2026, 11, 20, 22, tzinfo=UTC)
ISO_SECONDS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00")
ISO_MINUTES = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}\+00:00")


def _by_job(document: dict) -> dict:
    return {row["job"]: row for row in document["jobs"]}


def _assert_entry_types(row: dict, *, updated: bool) -> None:
    assert set(feed.ENTRY_KEYS) <= set(row)
    assert isinstance(row["job"], str) and row["job"]
    assert isinstance(row["name"], str) and row["name"]
    assert row["status"] in {"ok", "partial", "failed", "skipped", "never_run"}
    assert row["last_run"] is None or isinstance(row["last_run"], str)
    assert row["last_outcome"] is None or isinstance(row["last_outcome"], str)
    assert isinstance(row["failed_sources"], int)
    assert row["next_run"] is None or isinstance(row["next_run"], str)
    assert row["trigger"] is None or isinstance(row["trigger"], str)
    if updated:
        assert isinstance(row["failed_source_ids"], list)
        assert all(isinstance(item, str) for item in row["failed_source_ids"])
        assert row["reason"] is None or isinstance(row["reason"], str)


def test_create_writes_one_entry_per_job_with_the_dash_schema(tmp_path):
    client = feed.FilesystemLake(tmp_path)
    document = feed.update_feed(
        client,
        feed.LOCAL_BUCKET,
        {"job": "D4", "outcome": "success", "failed_sources": 0, "failed_source_ids": []},
    )
    stored = json.loads((tmp_path / "serving" / "status.json").read_text())
    assert set(stored) == {"generated_at", "jobs"}
    assert ISO_SECONDS.fullmatch(stored["generated_at"])
    assert [row["job"] for row in stored["jobs"]] == list(feed.JOBS)
    assert document == stored
    by_job = _by_job(stored)
    assert "STATUS" not in by_job
    _assert_entry_types(by_job["D4"], updated=True)
    assert by_job["D4"]["status"] == "ok"
    assert by_job["D4"]["last_outcome"] == "success"
    assert by_job["D4"]["failed_sources"] == 0
    assert ISO_SECONDS.fullmatch(by_job["D4"]["last_run"])
    assert by_job["D4"]["reason"] is None
    for job, (name, cron, _calendar, trigger) in feed.JOBS.items():
        row = by_job[job]
        assert row["name"] == name
        assert row["trigger"] == trigger
        if job == "D4":
            continue
        _assert_entry_types(row, updated=False)
        assert row["status"] == "never_run"
        assert row["last_run"] is None
        assert row["last_outcome"] is None
        assert row["failed_sources"] == 0
        if cron:
            assert ISO_MINUTES.fullmatch(row["next_run"])
            assert trigger is None
        else:
            assert row["next_run"] is None
    assert by_job["KALSHI"]["trigger"] is None and by_job["KALSHI"]["next_run"] is None
    assert by_job["TREND"]["trigger"] == "After market close and release day"
    path = tmp_path / "serving" / "status.json"
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_update_keeps_the_other_job_and_refreshes_outcome(tmp_path):
    client = feed.FilesystemLake(tmp_path)
    feed.update_feed(client, feed.LOCAL_BUCKET, {"job": "D4", "outcome": "success", "failed_sources": 0})
    first = json.loads((tmp_path / "serving" / "status.json").read_text())
    feed.update_feed(
        client,
        feed.LOCAL_BUCKET,
        {"job": "H1", "outcome": "failure", "failed_sources": 0, "reason": "lease held", "status": "skipped"},
    )
    failed = _by_job(json.loads((tmp_path / "serving" / "status.json").read_text()))
    assert failed["H1"]["status"] == "failed"
    assert failed["D4"]["last_run"] == _by_job(first)["D4"]["last_run"]
    feed.update_feed(client, feed.LOCAL_BUCKET, {"job": "H1", "outcome": "partial", "failed_sources": 3, "failed_source_ids": ["fred"]})
    stored = json.loads((tmp_path / "serving" / "status.json").read_text())
    by_job = _by_job(stored)
    assert by_job["D4"]["status"] == "ok"
    assert by_job["D4"]["last_run"] == _by_job(first)["D4"]["last_run"]
    assert by_job["H1"]["status"] == "partial"
    assert by_job["H1"]["last_outcome"] == "partial"
    assert by_job["H1"]["failed_sources"] == 3
    assert by_job["H1"]["failed_source_ids"] == ["fred"]
    assert stored["generated_at"] >= first["generated_at"]


def test_links_summary_and_over_cap_match_the_pinned_shapes():
    prior = "2026-10-01T12:00:00+00:00"
    document = feed.apply_event(
        {"jobs": [{"job": "M1", "status": "ok", "last_run": prior, "last_outcome": "success", "failed_sources": 0}]},
        {"job": "M1", "outcome": "success", "mode": "links", "failed_sources": 0, "dropped": []},
        NOW,
    )
    row = _by_job(document)["M1"]
    assert row["last_run"] == prior
    assert row["status"] == "ok"
    assert row["last_links_run"] == NOW.isoformat(timespec="seconds")
    assert "over_cap" not in row
    document = feed.apply_event(
        document,
        {
            "job": "SEC",
            "outcome": "success",
            "failed_sources": 0,
            "dropped": ["ZZZ"],
            "summary": {"tickers_processed": 4, "new_filings": 1, "failures": 0, "no_sec_filer": 2},
        },
        NOW,
    )
    sec = _by_job(document)["SEC"]
    assert sec["over_cap"] == "over the ticker cap"
    assert sec["dropped"] == ["ZZZ"]
    assert sec["summary"] == {"tickers_processed": 4, "new_filings": 1, "failures": 0, "no_sec_filer": 2}
    assert all(isinstance(value, int) for value in sec["summary"].values())
    skipped = feed.apply_event(None, {"job": "Q1", "outcome": "success", "status": "skipped", "reason": "lease held"}, NOW)
    q1 = _by_job(skipped)["Q1"]
    assert q1["status"] == "skipped"
    assert q1["reason"] == "lease held"
    failed = feed.apply_event(skipped, {"job": "Q1", "outcome": "failure", "failed_sources": 0}, NOW)
    assert _by_job(failed)["Q1"]["status"] == "failed"


def test_next_weekday_run_matches_the_pin_for_a_friday_close():
    # Friday 2026-11-20 22:00 UTC is after the H1 window. Next start is Monday 10:05 ET.
    assert feed.next_run("H1", NOW) == "2026-11-23T15:05+00:00"
    assert feed.next_run("TREND", NOW) is None
    assert feed.next_run("KALSHI", NOW) is None


def test_conditional_put_retries_instead_of_dropping_an_entry():
    class Racing:
        """The first create loses once, the way a concurrent put would."""

        def __init__(self):
            self.payload = None
            self.etag = None
            self.conflicts = 1
            self.exceptions = SimpleNamespace(NoSuchKey=feed.StatusNoSuchKey, ClientError=feed.StatusClientError)

        def get_object(self, *, Bucket, Key):
            del Bucket, Key
            if self.payload is None:
                raise feed.StatusNoSuchKey("serving/status.json")
            return {"Body": feed._Body(self.payload), "ETag": self.etag}

        def put_object(self, *, Bucket, Key, Body, **kwargs):
            del Bucket, Key
            if self.conflicts:
                self.conflicts -= 1
                other = feed.apply_event(None, {"job": "H2", "outcome": "success", "failed_sources": 0}, NOW)
                self.payload = json.dumps(other).encode()
                self.etag = '"other"'
                raise feed.StatusClientError("PreconditionFailed")
            if kwargs.get("IfMatch") not in (None, self.etag):
                raise feed.StatusClientError("PreconditionFailed")
            if kwargs.get("IfNoneMatch") == "*" and self.payload is not None:
                raise feed.StatusClientError("PreconditionFailed")
            self.payload = bytes(Body)
            self.etag = '"merged"'
            return {"ETag": self.etag}

    client = Racing()
    merged = feed.update_feed(client, feed.LOCAL_BUCKET, {"job": "H1", "outcome": "success", "failed_sources": 0})
    statuses = {row["job"]: row["status"] for row in merged["jobs"]}
    assert statuses["H1"] == "ok"
    assert statuses["H2"] == "ok"


def test_update_feed_stops_after_repeated_conflicts():
    class Never:
        exceptions = SimpleNamespace(NoSuchKey=feed.StatusNoSuchKey, ClientError=feed.StatusClientError)

        def get_object(self, *, Bucket, Key):
            del Bucket
            raise feed.StatusNoSuchKey(Key)

        def put_object(self, *, Bucket, Key, Body, **kwargs):
            del Bucket, Key, Body, kwargs
            raise feed.StatusClientError("ConditionalRequestConflict")

    with pytest.raises(RuntimeError, match="gave up"):
        feed.update_feed(Never(), feed.LOCAL_BUCKET, {"job": "H1", "outcome": "success"}, attempts=2)


def test_concurrent_updates_keep_both_jobs(tmp_path):
    barrier = threading.Barrier(2)
    errors = []

    def run(job: str) -> None:
        try:
            barrier.wait(timeout=5)
            feed.update_feed(
                feed.FilesystemLake(tmp_path),
                feed.LOCAL_BUCKET,
                {"job": job, "outcome": "success", "failed_sources": 0},
            )
        except Exception as exc:  # noqa: BLE001 - the assertion reports it
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(job,)) for job in ("H1", "H2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == []
    assert all(not thread.is_alive() for thread in threads)
    stored = json.loads((tmp_path / "serving" / "status.json").read_text())
    statuses = {row["job"]: row["status"] for row in stored["jobs"]}
    assert statuses["H1"] == "ok"
    assert statuses["H2"] == "ok"


def test_source_has_no_cloud_identifiers():
    text = Path(__file__).with_name("local_status_feed.py").read_text()
    assert "arn:" not in text
    assert "amazonaws" not in text
    assert "boto3" not in text
    assert "AKIA" not in text
    assert re.search(r"\b\d{12}\b", text) is None


def test_lake_publish_copies_a_feed_written_status_file(tmp_path):
    feed.update_feed(
        feed.FilesystemLake(tmp_path),
        feed.LOCAL_BUCKET,
        {"job": "SEC", "outcome": "success", "failed_sources": 0},
    )
    dashboard = {
        "generated_at": "2026-12-06T21:00:00Z",
        "tickers": {"TSLA": {"symbol": "TSLA"}},
    }
    chart = {"ticker": "TSLA", "price_history": [{"date": "2026-12-05", "close": 1.0}]}
    (tmp_path / "serving" / "dashboard.json").write_text(json.dumps(dashboard))
    chart_dir = tmp_path / "serving" / "chart_data"
    chart_dir.mkdir(parents=True)
    (chart_dir / "TSLA.json").write_text(json.dumps(chart))
    lake = _load("lake_publish_for_status", "lake-publish.py")
    loaded = dict(lake.load_lake(tmp_path))
    assert "serving/status.json" in loaded
    body = json.loads(loaded["serving/status.json"])
    assert _by_job(body)["SEC"]["status"] == "ok"
    assert lake.destination_key("serving/status.json") == "serving/status.json"
