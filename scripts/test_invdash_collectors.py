"""Collector schedules, chains, manifests, and the read-only seed.

Account ids in this file are the all-zero placeholder, not a real account.
"""

import ast
import importlib.util
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(__file__).resolve().parent
COLLECTORS_DIR = ROOT / "deploy" / "overlays" / "local" / "collectors"

# Placeholder only. The manifests must not contain an ARN.
TRUST = "arn:aws:rolesanywhere:us-west-1:000000000000:trust-anchor/example"
PROFILE_ARN = "arn:aws:rolesanywhere:us-west-1:000000000000:profile/example"
ROLE_ARN = "arn:aws:iam::000000000000:role/example"

CONTRACT_PREFIXES = (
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

K8S_SCHEDULES = {
    "daily-prices": "45 16 * * 1-5",
    "hourly-prices": "5 10-16 * * 1-5",
    "news-sentiment": "15 * * * 1-5",
    "regulatory-feeds": "25 6-22 * * 1-5",
    "gov-contracts": "45 17 * * 1-5",
    "macro-daily": "0 7 * * 1-5",
    "q1-fundamentals": "30 8 * * 1",
    "short-interest": "30 18 * * 1-5",
    "options-daily": "50 16 * * 1-5",
    "backfill": "*/15 * * * *",
    "price-reconcile": "15 19 * * 1-5",
    "release-day": "35 6 * * 1-5",
    "sec-filings": "0 6 * * 1-5",
    "fund-filings": "0 7 * * 1-5",
}


def _load(name, filename):
    path = SCRIPTS / filename
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


collectors = _load("invdash_collectors", "invdash_collectors.py")
seed = _load("invdash_lake_seed", "invdash_lake_seed.py")
mirror = _load("invdash_mirror_for_collectors", "invdash-mirror.py")


class FakeSTS:
    def __init__(self, arn):
        self.arn = arn

    def get_caller_identity(self):
        return {"Arn": self.arn, "Account": "000000000000", "UserId": "AIDAEXAMPLE"}


class FakeS3:
    def __init__(self, objects):
        self.objects = objects
        self.downloads = []

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, Bucket, Prefix, **kwargs):
        matched = [{"Key": key} for key in sorted(self.objects) if key.startswith(Prefix)]
        yield {"Contents": matched, "IsTruncated": False}

    def download_file(self, bucket, key, filename):
        self.downloads.append(key)
        Path(filename).write_bytes(self.objects[key])

    def put_object(self, **kwargs):
        raise AssertionError("put_object")

    def delete_object(self, **kwargs):
        raise AssertionError("delete_object")


class ListingS3:
    """Fake list_objects_v2 client. Values are body, size, and LastModified. No network."""

    def __init__(self, objects, fail_keys=()):
        self.objects = objects
        self.fail_keys = set(fail_keys)
        self.downloads = []
        self.download_paths = []
        self.deletes = []

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, Bucket, Prefix, **kwargs):
        contents = []
        for key in sorted(self.objects):
            if not key.startswith(Prefix):
                continue
            meta = self.objects[key]
            contents.append(
                {
                    "Key": key,
                    "Size": meta["size"],
                    "LastModified": meta["last_modified"],
                }
            )
        yield {"Contents": contents, "IsTruncated": False}

    def download_file(self, bucket, key, filename):
        self.downloads.append(key)
        self.download_paths.append(filename)
        Path(filename).write_bytes(self.objects[key]["body"])
        if key in self.fail_keys:
            raise OSError("download stopped")

    def delete_object(self, **kwargs):
        self.deletes.append(kwargs)
        raise AssertionError("delete_object")


def test_catalog_matches_the_contract():
    names = [spec.name for spec in collectors.COLLECTORS]
    assert names == [
        "daily-prices",
        "hourly-prices",
        "news-sentiment",
        "regulatory-feeds",
        "gov-contracts",
        "macro-daily",
        "q1-fundamentals",
        "q2-company-ir-extract",
        "short-interest",
        "options-daily",
        "backfill",
        "price-reconcile",
        "release-day",
        "sec-filings",
        "fund-filings",
        "trend-metrics",
    ]
    assert [spec.name for spec in collectors.scheduled()] == list(K8S_SCHEDULES)
    for spec in collectors.scheduled():
        assert collectors.k8s_schedule(spec) == K8S_SCHEDULES[spec.name]
    assert collectors.BY_NAME["q2-company-ir-extract"].aws_schedule == ""
    assert collectors.BY_NAME["trend-metrics"].aws_schedule == ""
    assert collectors.api_key_env("alpaca-key-id") == "API_KEY_ALPACA_KEY_ID"
    assert collectors.api_key_env("api-data-gov") == "API_KEY_API_DATA_GOV"
    assert seed.PREFIXES == CONTRACT_PREFIXES
    assert len(seed.PREFIXES) == 23


def test_follow_ups_match_the_cadence_table():
    assert collectors.follow_ups("daily-prices", {}) == ("release-day", "trend-metrics")
    assert collectors.follow_ups("macro-daily", {}) == ("trend-metrics",)
    assert collectors.follow_ups("price-reconcile", {}) == ("release-day", "trend-metrics")
    assert collectors.follow_ups("release-day", {}) == ("trend-metrics",)
    assert collectors.follow_ups("backfill", {"batches": 2}) == ("release-day", "trend-metrics")
    assert collectors.follow_ups("backfill", {"batches": 0}) == ()
    assert collectors.follow_ups("backfill", {"result": {"batches": "1"}}) == ("release-day", "trend-metrics")
    assert collectors.follow_ups("hourly-prices", {"batches": 9}) == ()
    assert collectors.follow_ups("q2-company-ir-extract", {"batches": 3}) == ()
    assert collectors.follow_ups("trend-metrics", {}) == ()
    assert "q2-company-ir-extract" not in collectors.FOLLOW_UPS


def test_q2_stays_off_until_the_flag_is_set():
    assert collectors.q2_blocked({})
    assert "Q2C" in collectors.q2_blocked({})
    assert collectors.q2_blocked({"INVDASH_Q2_EXTRACT_ENABLED": "false"})
    assert collectors.q2_blocked({"INVDASH_Q2_EXTRACT_ENABLED": "true"}) is None


def test_missing_inputs_name_the_env_vars():
    missing = collectors.missing_inputs("daily-prices", {})
    assert missing == ["API_KEY_ALPACA_KEY_ID", "API_KEY_ALPACA_SECRET_KEY"]
    message = collectors.missing_inputs_message("daily-prices", missing)
    assert "API_KEY_ALPACA_KEY_ID" in message
    assert "secret-value" not in message
    assert collectors.missing_inputs("sec-filings", {"SEC_USER_AGENT": "name email@example.com"}) == []
    assert "SEC_USER_AGENT" in collectors.missing_inputs("fund-filings", {})
    assert collectors.missing_inputs("trend-metrics", {}) == []
    assert collectors.missing_inputs("q2-company-ir-collect", {}) == ["SEC_USER_AGENT"]
    assert collectors.missing_inputs(
        "q2-company-ir-collect", {"SEC_USER_AGENT": "name email@example.com"}
    ) == []
    assert collectors.missing_inputs("fund-profile", {}) == []
    assert collectors.missing_inputs("deep-dive-collect", {}) == []


def test_prepare_env_drops_scheduler_role_and_empty_watchlist():
    prepared = collectors.prepare_collect_env(
        {
            "SCHEDULER_ROLE_ARN": TRUST,
            "WATCHLIST_TICKERS": "   ",
            "INVDASH_BUCKET": "",
            "PATH": "/usr/bin",
        }
    )
    assert "SCHEDULER_ROLE_ARN" not in prepared
    assert "WATCHLIST_TICKERS" not in prepared
    assert "LAKE_BUCKET" not in prepared
    assert prepared["HYBRIDO_MIRROR_DIR"] == "/Users/ram/invdash-mirror"
    assert prepared["AWS_EC2_METADATA_DISABLED"] == "true"
    kept = collectors.prepare_collect_env({"WATCHLIST_TICKERS": "AAA,BBB", "LAKE_BUCKET": "already"})
    assert kept["WATCHLIST_TICKERS"] == "AAA,BBB"
    assert kept["LAKE_BUCKET"] == "already"
    copied = collectors.prepare_collect_env({"INVDASH_BUCKET": "from-env"})
    assert copied["LAKE_BUCKET"] == "from-env"


def test_sync_preflight_fails_without_echoing_arns(tmp_path):
    env = {
        "INVDASH_RA_TRUST_ANCHOR_ARN": TRUST,
        "INVDASH_RA_PROFILE_ARN": PROFILE_ARN,
        "INVDASH_WRITE_ROLE_ARN": ROLE_ARN,
    }
    missing = collectors.sync_blockers(env, cert=tmp_path / "missing", key=tmp_path / "missing")
    message = collectors.sync_block_message(missing)
    assert "Roles Anywhere is not configured" in message
    assert "invdash-ra-cert" in message
    assert "example" not in message
    assert "000000000000" not in message
    cert = tmp_path / "certificate"
    key = tmp_path / "private-key"
    cert.write_text("cert")
    key.write_text("key")
    helper = tmp_path / "aws_signing_helper"
    helper.write_text("#!/bin/sh\n")
    assert collectors.sync_blockers(env, cert=cert, key=key, helper=helper) == []


def test_write_profile_uses_the_signing_helper_and_refuses_delete():
    rendered = collectors.render_write_profile(
        trust_anchor=TRUST,
        profile_arn=PROFILE_ARN,
        role_arn=ROLE_ARN,
    )
    assert "[profile invdash-hybrido-parquet-write]" in rendered
    assert "region = us-west-1" in rendered
    assert "aws_signing_helper credential-process" in rendered
    assert "--certificate /var/run/invdash-ra/certificate" in rendered
    assert "--private-key /var/run/invdash-ra/private-key" in rendered
    assert "--trust-anchor-arn " + TRUST in rendered
    assert "--profile-arn " + PROFILE_ARN in rendered
    assert "--role-arn " + ROLE_ARN in rendered
    assert "--delete" not in rendered.split()
    with pytest.raises(ValueError):
        collectors.render_write_profile(
            trust_anchor="arn with space",
            profile_arn=PROFILE_ARN,
            role_arn=ROLE_ARN,
        )


def test_sync_argv_has_no_delete_and_json_is_opt_in():
    argv = collectors.sync_argv(Path("/var/lib/invdash/lake"), dry_run=True)
    assert argv[-1] == "--dry-run"
    assert "--delete" not in argv
    assert "--include-serving-json" not in argv
    assert "serving/dashboard.json" not in argv
    real = collectors.sync_argv(Path("/var/lib/invdash/lake"), dry_run=False)
    assert "--dry-run" not in real
    assert "--delete" not in real
    assert "sync_parquet_to_lake.py" in real[1]
    opted = collectors.sync_argv(Path("/var/lib/invdash/lake"), dry_run=False, include_serving_json=True)
    assert opted[-1] == "--include-serving-json"
    assert "serving/dashboard.json" not in opted


def test_parse_collect_result_uses_the_last_collector_line():
    stdout = '\n'.join(
        [
            '{"level":"info","message":"job_finished"}',
            '{"collector": "daily-prices", "result": {"batches": 1, "rows_stored": 4}}',
        ]
    )
    payload = collectors.parse_collect_result(stdout)
    assert payload["result"]["batches"] == 1
    assert collectors.batches_of(payload) == 1


def test_rendered_manifests_match_the_files_and_stay_free_of_secrets():
    assert (COLLECTORS_DIR / "workloads.yaml").read_text() == collectors.render_workloads()
    assert (COLLECTORS_DIR / "configmap.yaml").read_text() == collectors.render_configmap()
    assert (COLLECTORS_DIR / "pvc.yaml").read_text() == collectors.render_pvc()
    assert (COLLECTORS_DIR / "pv.yaml").read_text() == collectors.render_pv()
    docs = [doc for doc in yaml.safe_load_all((COLLECTORS_DIR / "workloads.yaml").read_text()) if doc]
    assert len(docs) == 21
    names = {doc["metadata"]["name"] for doc in docs}
    assert "invdash-q2-company-ir-extract" not in names
    assert "invdash-trend-metrics" not in names
    assert "invdash-sync" in names
    assert "invdash-stock-payloads" in names
    assert "invdash-fund-profile" in names
    assert "invdash-deep-dive-collect" in names
    assert "invdash-q2-company-ir-collect" in names
    for doc in docs:
        assert doc["kind"] == "CronJob"
        if doc["metadata"]["name"] == "invdash-sync":
            assert doc["spec"]["suspend"] is True
        else:
            assert doc["spec"]["suspend"] is False
        assert doc["spec"]["timeZone"] == "America/New_York"
        assert doc["spec"]["concurrencyPolicy"] == "Forbid"
        rendered = yaml.dump(doc)
        assert "--delete" not in rendered
        assert "containerPort" not in rendered
        assert "8080" not in rendered
        assert "arn:aws:" not in rendered
        assert "SCHEDULER_ROLE_ARN" not in rendered
    backfill = next(doc for doc in docs if doc["metadata"]["name"] == "invdash-backfill")
    assert backfill["spec"]["schedule"] == "*/15 * * * *"
    sync = next(doc for doc in docs if doc["metadata"]["name"] == "invdash-sync")
    assert sync["spec"]["schedule"] == "40 * * * 1-5"
    sync_text = yaml.dump(sync)
    assert "invdash-ra-cert" in sync_text
    assert "invdash-mirror-ro" not in sync_text
    daily = next(doc for doc in docs if doc["metadata"]["name"] == "invdash-daily-prices")
    daily_text = yaml.dump(daily)
    assert "invdash-collector-keys" in daily_text
    assert "invdash-ra-cert" not in daily_text
    assert daily["spec"]["suspend"] is False
    assert sync["spec"]["suspend"] is True
    assert sync["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["args"] == ["sync"]
    assert "invdash-bucket-name" in sync_text
    assert daily["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["args"] == [
        "run",
        "daily-prices",
    ]
    config = yaml.safe_load((COLLECTORS_DIR / "configmap.yaml").read_text())
    assert config["data"]["INVDASH_CUTOVER_GATE"] == "false"
    assert config["data"]["HYBRIDO_MIRROR_DIR"] == "/Users/ram/invdash-mirror"
    assert "chmod 0700" in (COLLECTORS_DIR / "workloads.yaml").read_text()


def test_manual_jobs_split_read_and_write_credentials():
    daily = yaml.safe_load(collectors.render_job("daily-prices"))
    assert daily["metadata"]["name"] == "invdash-manual-daily-prices"
    assert daily["metadata"]["namespace"] == "hcd"
    container = daily["spec"]["template"]["spec"]["containers"][0]
    assert container["command"] == [
        "python3",
        "/opt/hcd/invdash_collectors.py",
        "run-one",
        "daily-prices",
    ]
    assert "args" not in container
    seed_job = yaml.safe_load(collectors.render_job("seed"))
    sync_job = yaml.safe_load(collectors.render_job("sync-dry-run"))
    assert "invdash-mirror-ro" in yaml.dump(seed_job)
    assert "invdash-ra-cert" not in yaml.dump(seed_job)
    assert sync_job["spec"]["template"]["spec"]["containers"][0]["args"] == ["sync", "--dry-run"]
    assert "invdash-ra-cert" in yaml.dump(sync_job)
    assert "invdash-mirror-ro" not in yaml.dump(sync_job)
    assert "8080" not in yaml.dump(daily)


def test_manual_job_uses_the_loaded_image():
    loaded = "localhost:5001/hcd-data-jobs:tilt-f515291687afc93d"
    job = yaml.safe_load(collectors.render_job("daily-prices", image=loaded))
    pod = job["spec"]["template"]["spec"]
    assert pod["containers"][0]["image"] == loaded
    assert pod["initContainers"][0]["image"] == loaded
    dev = yaml.safe_load(collectors.render_job("seed"))
    assert dev["spec"]["template"]["spec"]["containers"][0]["image"] == collectors.IMAGE
    assert collectors.IMAGE == f"localhost:5001/hcd-data-jobs:dev-{collectors.INVDASH_REF[:12]}"


def test_kustomize_wires_the_pv_outside_the_namespace():
    child = (COLLECTORS_DIR / "kustomization.yaml").read_text()
    assert "namespace: hcd" in child
    assert "pv.yaml" not in child
    assert "secret.example.yaml" not in child
    parent = (ROOT / "deploy" / "overlays" / "local" / "kustomization.yaml").read_text()
    assert "collectors" in parent
    assert "collectors/pv.yaml" in parent
    example = (ROOT / "deploy" / "collectors" / "secret.example.yaml").read_text()
    assert "REPLACE_ME" in example
    assert "AKIA" not in example


def test_seed_downloads_allowlisted_keys_and_leaves_local_extras(tmp_path):
    objects = {
        "curated/prices_daily/ticker=AAA/year=2026/prices.parquet": b"PAR1prices",
        "curated/prices_daily/_backfill/state.json": b"{}",
        "curated/macro_daily/source=fred/2026.parquet": b"PAR1fred",
        "curated/macro_daily/other.parquet": b"PAR1other",
        "curated/macro_daily/source=releases/2026.parquet": b"PAR1rel",
        "serving/dashboard.json": b'{"no":1}',
        "curated/release_calendar/2026.json": b"{}",
        "serving/trend_metrics/a.parquet": b"PAR1trend",
    }
    extra = tmp_path / "curated" / "prices_daily" / "keep.parquet"
    extra.parent.mkdir(parents=True)
    extra.write_bytes(b"keep")
    client = mirror.ReadOnlyS3(FakeS3(objects))
    summary = seed.seed_lake(
        tmp_path,
        "example-bucket",
        client,
        FakeSTS("arn:aws:iam::000000000000:user/invdash-mirror-ro"),
        mirror=mirror,
    )
    assert summary["files"] == 5
    assert extra.read_bytes() == b"keep"
    assert (tmp_path / "curated/prices_daily/ticker=AAA/year=2026/prices.parquet").read_bytes() == b"PAR1prices"
    assert (tmp_path / "curated/prices_daily/_backfill/state.json").read_bytes() == b"{}"
    assert not (tmp_path / "curated/macro_daily/other.parquet").exists()
    assert not (tmp_path / "serving/dashboard.json").exists()
    assert not (tmp_path / "curated/release_calendar/2026.json").exists()
    assert (tmp_path / "serving/trend_metrics/a.parquet").is_file()
    with pytest.raises(PermissionError):
        client.delete_object(Bucket="example-bucket", Key="curated/prices_daily/a.parquet")
    with pytest.raises(PermissionError):
        client.put_object(Bucket="example-bucket", Key="x", Body=b"x")


def _sync_would_update(path, last_modified):
    """Same rule as the pinned sync dry run: newer than LastModified by more than one second."""
    epoch = last_modified.timestamp() if isinstance(last_modified, datetime) else seed.mtime_epoch(last_modified)
    return path.stat().st_mtime > epoch + 1


def test_seed_sets_mtime_to_last_modified_and_skips_same_size(tmp_path, monkeypatch):
    same = datetime(2026, 12, 1, 15, 4, 5, tzinfo=timezone.utc)
    changed = datetime(2026, 11, 2, 8, 0, 0, tzinfo=timezone.utc)
    fresh = datetime(2026, 10, 3, 1, 2, 3, 250000, tzinfo=timezone.utc)
    same_key = "curated/prices_daily/ticker=AAA/year=2026/prices.parquet"
    changed_key = "serving/trend_metrics/a.parquet"
    fresh_key = "curated/prices_daily/_backfill/state.json"
    same_body = b"PAR1prices"
    changed_body = b"PAR1trend-new"
    fresh_body = b"{}"
    objects = {
        same_key: {"body": same_body, "size": len(same_body), "last_modified": same},
        changed_key: {"body": changed_body, "size": len(changed_body), "last_modified": changed},
        fresh_key: {"body": fresh_body, "size": len(fresh_body), "last_modified": fresh},
    }
    same_path = tmp_path / same_key
    same_path.parent.mkdir(parents=True)
    same_path.write_bytes(same_body)
    os.utime(same_path, (2_000_000_000, 2_000_000_000))
    changed_path = tmp_path / changed_key
    changed_path.parent.mkdir(parents=True)
    changed_path.write_bytes(b"old")
    extra = tmp_path / "curated" / "prices_daily" / "keep.parquet"
    extra.write_bytes(b"keep-local")
    omitted = tmp_path / "curated" / "filings" / "left-behind.parquet"
    omitted.parent.mkdir(parents=True)
    omitted.write_bytes(b"stay")

    replaced = []
    real_replace = os.replace

    def spy_replace(src, dst):
        src_path = Path(src)
        dest_path = Path(dst)
        assert src_path.name.endswith(".partial")
        key = dest_path.relative_to(tmp_path).as_posix()
        epoch = objects[key]["last_modified"].timestamp()
        assert src_path.stat().st_mtime == pytest.approx(epoch, abs=1e-6)
        if dest_path.exists():
            assert dest_path.read_bytes() != objects[key]["body"]
        replaced.append(key)
        return real_replace(src, dst)

    monkeypatch.setattr(seed.os, "replace", spy_replace)
    client = ListingS3(objects)
    wrapped = mirror.ReadOnlyS3(client)
    summary = seed.seed_lake(
        tmp_path,
        "example-bucket",
        wrapped,
        FakeSTS("arn:aws:iam::000000000000:user/invdash-mirror-ro"),
        mirror=mirror,
    )
    assert summary["files"] == 3
    assert client.downloads == [fresh_key, changed_key]
    assert client.deletes == []
    assert all(path.endswith(".partial") for path in client.download_paths)
    assert replaced == [fresh_key, changed_key]
    assert same_path.read_bytes() == same_body
    assert same_path.stat().st_mtime == pytest.approx(same.timestamp(), abs=1e-6)
    assert changed_path.read_bytes() == changed_body
    assert changed_path.stat().st_mtime == pytest.approx(changed.timestamp(), abs=1e-6)
    fresh_path = tmp_path / fresh_key
    assert fresh_path.read_bytes() == fresh_body
    assert fresh_path.stat().st_mtime == pytest.approx(fresh.timestamp(), abs=1e-6)
    for path, when in ((same_path, same), (changed_path, changed), (fresh_path, fresh)):
        assert _sync_would_update(path, when) is False
        assert not path.with_name(path.name + ".partial").exists()
    assert extra.read_bytes() == b"keep-local"
    assert omitted.read_bytes() == b"stay"

    listed = {item["key"]: item for item in seed.list_objects(wrapped, "example-bucket")}
    assert set(listed) == {same_key, changed_key, fresh_key}
    assert listed[same_key]["Size"] == len(same_body)
    assert listed[same_key]["LastModified"] == same
    assert listed[changed_key]["Size"] == len(changed_body)
    assert listed[fresh_key]["LastModified"] == fresh
    assert seed.list_keys(wrapped, "example-bucket") == [item["key"] for item in seed.list_objects(wrapped, "example-bucket")]

    client.downloads.clear()
    again = seed.seed_lake(
        tmp_path,
        "example-bucket",
        wrapped,
        FakeSTS("arn:aws:iam::000000000000:user/invdash-mirror-ro"),
        mirror=mirror,
    )
    assert again["files"] == 3
    assert client.downloads == []
    assert replaced == [fresh_key, changed_key]
    assert extra.read_bytes() == b"keep-local"
    assert omitted.read_bytes() == b"stay"
    assert same_path.stat().st_mtime == pytest.approx(same.timestamp(), abs=1e-6)
    with pytest.raises(PermissionError):
        wrapped.delete_object(Bucket="example-bucket", Key=same_key)


def test_seed_download_failure_does_not_replace_or_leave_a_partial(tmp_path):
    key = "curated/prices_daily/a.parquet"
    when = datetime(2026, 12, 1, tzinfo=timezone.utc)
    dest = tmp_path / key
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"OLD")
    client = ListingS3(
        {key: {"body": b"NEW!", "size": len(b"NEW!"), "last_modified": when}},
        fail_keys={key},
    )
    with pytest.raises(OSError, match="download stopped"):
        seed.seed_lake(
            tmp_path,
            "example-bucket",
            mirror.ReadOnlyS3(client),
            FakeSTS("arn:aws:iam::000000000000:user/invdash-mirror-ro"),
            mirror=mirror,
        )
    assert dest.read_bytes() == b"OLD"
    assert not dest.with_name("a.parquet.partial").exists()
    assert client.download_paths == [str(dest.with_name("a.parquet.partial"))]
    assert client.deletes == []


def test_mtime_epoch_treats_naive_and_zulu_times_as_utc():
    naive = datetime(2026, 12, 1, 15, 4, 5)
    aware = naive.replace(tzinfo=timezone.utc)
    assert seed.mtime_epoch(naive) == aware.timestamp()
    assert seed.mtime_epoch("2026-12-01T15:04:05Z") == aware.timestamp()
    assert seed.mtime_epoch(aware) == aware.timestamp()
    assert seed.mtime_epoch(None) is None
    assert seed.mtime_epoch("") is None


def test_seed_refuses_root_and_a_bad_key(tmp_path):
    with pytest.raises(mirror.MirrorError):
        seed.seed_lake(
            tmp_path,
            "example-bucket",
            mirror.ReadOnlyS3(FakeS3({})),
            FakeSTS("arn:aws:iam::000000000000:root"),
            mirror=mirror,
        )
    bad = FakeS3({"curated/prices_daily/../secret.parquet": b"nope"})
    with pytest.raises(mirror.MirrorError):
        seed.seed_lake(tmp_path, "example-bucket", mirror.ReadOnlyS3(bad), FakeSTS("arn:aws:iam::000000000000:user/x"), mirror=mirror)


def test_seed_preflight_and_profile_do_not_use_the_write_profile(tmp_path):
    message = seed.seed_block_message(seed.seed_blockers({}, ro_dir=tmp_path))
    assert "invdash-mirror-ro" in message
    assert "invdash-hybrido-parquet-write" in message
    assert "INVDASH_BUCKET" in message
    assert seed.READ_PROFILE == "invdash-mirror-ro"
    assert "invdash-hybrido-parquet-write" in seed.REFUSED_PROFILES
    rendered = seed.render_read_profile(Path("/home/invdash/invdash-ro-credential-process"))
    assert "invdash-mirror-ro" in rendered
    assert "invdash-hybrido-parquet-write" not in rendered
    assert "--delete" not in rendered


def test_mirror_prefixes_and_make_target_stay():
    assert mirror.PREFIXES == (
        "curated/macro_daily/",
        "curated/release_calendar/",
        "curated/releases/",
        "serving/trend_metrics/",
        "serving/dashboard.json",
    )
    makefile = (ROOT / "Makefile").read_text()
    assert "\ninvdash-mirror:\n\tpython3 scripts/invdash-mirror.py\n" in makefile


def test_image_pin_is_shared_and_the_dockerfile_does_not_listen():
    ref = collectors.INVDASH_REF
    dockerfile = (ROOT / "deploy" / "collectors" / "Dockerfile").read_text()
    makefile = (ROOT / "Makefile").read_text()
    assert ref in dockerfile
    assert ref in makefile
    assert "EXPOSE" not in dockerfile
    assert "8080" not in dockerfile
    assert "aws_signing_helper" in dockerfile
    tilt = (ROOT / "Tiltfile").read_text()
    assert "localhost:5001/hcd-data-jobs" in tilt
    assert ref in tilt
    assert 'build_args = {"INVDASH_REF": INVDASH_REF}' in tilt
    assert 'port_forwards = "8080:8080"' in tilt
    assert "scripts/invdash_local_watchlist.py" in tilt
    assert "watchlist.local" in tilt
    assert 'kustomize("deploy/overlays/local")' in tilt
    assert "--kustomize" in tilt
    assert "allow_duplicates" not in tilt


def _imported_top_level_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".", 1)[0])
    return names


def _local_scripts_needed_by_collectors() -> set[str]:
    pending = [SCRIPTS / "invdash_collectors.py"]
    needed: set[str] = set()
    seen: set[Path] = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        needed.add(path.name)
        for name in _imported_top_level_modules(path):
            candidate = SCRIPTS / f"{name}.py"
            if candidate.is_file():
                pending.append(candidate)
    return needed


def _dockerfile_hcd_copies(text: str) -> set[str]:
    copied: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("COPY "):
            continue
        parts = line.split()
        dest = parts[-1].rstrip("/")
        if dest != "/opt/hcd":
            continue
        for src in parts[1:-1]:
            if src.startswith("--"):
                continue
            copied.add(Path(src).name)
    return copied


def _tilt_data_jobs_only(text: str) -> set[str]:
    match = re.search(
        r'docker_build\(\s*"localhost:5001/hcd-data-jobs".*?only\s*=\s*\[(.*?)\]',
        text,
        re.S,
    )
    assert match, "Tiltfile is missing the hcd-data-jobs only= list"
    return set(re.findall(r'"([^"]+)"', match.group(1)))


def test_collector_image_and_tilt_include_scripts_invdash_collectors_imports():
    needed = _local_scripts_needed_by_collectors()
    assert "invdash_collectors.py" in needed
    assert "local_status_feed.py" in needed
    assert "invdash_lake_seed.py" in needed

    dockerfile = (ROOT / "deploy" / "collectors" / "Dockerfile").read_text()
    copied = _dockerfile_hcd_copies(dockerfile)
    missing_from_image = sorted(needed - copied)
    assert not missing_from_image, (
        "deploy/collectors/Dockerfile must COPY every script invdash_collectors.py "
        f"imports into /opt/hcd; missing: {missing_from_image}"
    )

    tilt_only = _tilt_data_jobs_only((ROOT / "Tiltfile").read_text())
    missing_from_tilt = sorted(
        f"scripts/{name}" for name in needed if f"scripts/{name}" not in tilt_only
    )
    assert not missing_from_tilt, (
        "Tiltfile only= for hcd-data-jobs must list every script "
        f"invdash_collectors.py imports; missing: {missing_from_tilt}"
    )

    makefile = (ROOT / "Makefile").read_text()
    assert '-c "import invdash_collectors"' in makefile
    assert "PYTHONPATH=/opt/hcd" in makefile


def test_cutover_gate_blocks_upload_and_rejects_the_placeholder(monkeypatch, tmp_path):
    monkeypatch.delenv("LAKE_BUCKET", raising=False)
    monkeypatch.delenv("INVDASH_BUCKET", raising=False)
    monkeypatch.delenv("INVDASH_CUTOVER_GATE", raising=False)
    assert collectors.cutover_open() is False
    assert "Job Finished" in collectors.cutover_block_message()
    assert "does not disable" in collectors.cutover_block_message()
    assert "AWS schedules" in collectors.cutover_block_message()
    assert "invdash-sync stays" in collectors.cutover_block_message()
    assert collectors.sync_bucket_block({"LAKE_BUCKET": "invdash-lake"})
    assert collectors.sync_bucket_block({})
    assert collectors.sync_bucket_block({"INVDASH_BUCKET": "named-in-env"}) is None
    code = collectors.run_sync(dry_run=False)
    assert code == 1


def test_lake_dir_must_differ_from_the_mirror(tmp_path):
    mirror = tmp_path / "invdash-mirror"
    mirror.mkdir()
    nested = mirror / "lake"
    nested.mkdir()
    env = {"INVDASH_MIRROR_DIR": str(mirror)}
    assert seed.lake_overlaps_mirror(mirror, env)
    assert seed.lake_overlaps_mirror(nested, env)
    other = tmp_path / "lake"
    other.mkdir()
    assert seed.lake_overlaps_mirror(other, env) is False
    assert "/Users/ram/invdash-mirror" == seed.MIRROR_DIR_DEFAULT


def test_make_collect_requires_a_name_and_does_not_run_tests():
    missing = subprocess.run(["make", "collect"], cwd=ROOT, capture_output=True, text=True)
    assert missing.returncode != 0
    combined = missing.stdout + missing.stderr
    assert "usage: make collect NAME=daily-prices" in combined
    assert "pytest" not in combined
    assert "test-go" not in combined
    assert "test-python" not in combined
    planned = subprocess.run(
        ["make", "-n", "collect", "NAME=daily-prices"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert planned.returncode == 0
    assert "invdash-collect-job.sh" in planned.stdout
    assert "make test" not in planned.stdout
    assert "pytest" not in planned.stdout
    script = (SCRIPTS / "invdash-collect-job.sh").read_text()
    assert 'context="kind-hcd"' in script
    assert "cronjob invdash-sync" in script
    makefile = (ROOT / "Makefile").read_text()
    for line in makefile.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if "kubectl" in stripped:
            assert "--context kind-hcd" in stripped, stripped
        if stripped.startswith("kind ") and "get clusters" not in stripped:
            assert "--name hcd" in stripped, stripped
    assert "kind load docker-image" in makefile
    assert "deploy:" in makefile


def test_lake_summary_counts_parquet_only(tmp_path):
    path = tmp_path / "curated" / "prices_daily" / "a.parquet"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"PAR1")
    (tmp_path / "curated" / "prices_daily" / "note.json").write_text("{}")
    text = collectors.lake_summary(tmp_path)
    assert "curated/prices_daily parquet=1" in text
    assert "total parquet=1" in text


def test_secret_script_dry_run_hides_values(tmp_path):
    env_file = tmp_path / "collectors.env"
    env_file.write_text(
        "\n".join(
            [
                "API_KEY_FRED=sentinel-fred-value",
                "INVDASH_BUCKET=sentinel-bucket-value",
                "WATCHLIST_TICKERS=sentinel-ticker-value",
                "INVDASH_MIRROR_ACCESS_KEY_ID=sentinel-access-value",
                "INVDASH_MIRROR_SECRET_ACCESS_KEY=sentinel-secret-value",
                "",
            ]
        )
    )
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("CERT")
    key.write_text("KEY")
    env = os.environ.copy()
    env.update(
        {
            "INVDASH_COLLECTORS_ENV": str(env_file),
            "INVDASH_RA_CERT_FILE": str(cert),
            "INVDASH_RA_KEY_FILE": str(key),
            "HOME": str(tmp_path),
        }
    )
    for name in (
        "API_KEY_FRED",
        "INVDASH_BUCKET",
        "WATCHLIST_TICKERS",
        "INVDASH_MIRROR_ACCESS_KEY_ID",
        "INVDASH_MIRROR_SECRET_ACCESS_KEY",
        "INVDASH_RA_TRUST_ANCHOR_ARN",
        "INVDASH_RA_PROFILE_ARN",
        "INVDASH_WRITE_ROLE_ARN",
    ):
        env.pop(name, None)
    completed = subprocess.run(
        ["bash", str(SCRIPTS / "invdash-collectors-secret.sh"), "--dry-run"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    combined = completed.stdout + completed.stderr
    for secret in (
        "sentinel-fred-value",
        "sentinel-bucket-value",
        "sentinel-ticker-value",
        "sentinel-access-value",
        "sentinel-secret-value",
        "CERT",
    ):
        assert secret not in combined
    assert "secret invdash-collector-keys keys:" in completed.stdout
    assert "API_KEY_FRED" in completed.stdout
    assert "secret invdash-bucket-name keys:" in completed.stdout
    assert "secret invdash-ra-cert keys: certificate private-key" in completed.stdout
    assert "secret invdash-mirror-ro keys: access-key-id secret-access-key" in completed.stdout
    assert "configmap invdash-collector-config key: WATCHLIST_TICKERS" in completed.stdout
    assert "skip secret invdash-ra-config" in completed.stdout

    partial = tmp_path / "partial.env"
    partial.write_text("INVDASH_MIRROR_ACCESS_KEY_ID=sentinel-access-value\n")
    partial_env = env.copy()
    partial_env["INVDASH_COLLECTORS_ENV"] = str(partial)
    partial_env.pop("INVDASH_RA_CERT_FILE", None)
    partial_env.pop("INVDASH_RA_KEY_FILE", None)
    refused = subprocess.run(
        ["bash", str(SCRIPTS / "invdash-collectors-secret.sh"), "--dry-run"],
        check=False,
        capture_output=True,
        text=True,
        env=partial_env,
    )
    assert refused.returncode == 1
    assert "needs both" in refused.stderr
    assert "sentinel-access-value" not in refused.stdout + refused.stderr


def test_secret_script_refuses_command_substitution(tmp_path):
    env_file = tmp_path / "collectors.env"
    env_file.write_text("API_KEY_FRED=$(echo pwned-value)\n")
    env = os.environ.copy()
    env["INVDASH_COLLECTORS_ENV"] = str(env_file)
    env["HOME"] = str(tmp_path)
    env.pop("API_KEY_FRED", None)
    completed = subprocess.run(
        ["bash", str(SCRIPTS / "invdash-collectors-secret.sh"), "--dry-run"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 1
    assert "command substitution" in completed.stderr
    assert "pwned-value" not in completed.stdout + completed.stderr


def test_no_live_account_material_in_the_collector_tree():
    banned_account = "3086" + "39168050"
    roots = [
        ROOT / "scripts" / "invdash_collectors.py",
        ROOT / "scripts" / "invdash_local_watchlist.py",
        ROOT / "scripts" / "invdash_lake_seed.py",
        ROOT / "scripts" / "invdash-collectors-secret.sh",
        ROOT / "deploy" / "collectors",
        ROOT / "deploy" / "overlays" / "local" / "collectors",
        ROOT / "docs" / "invdash-collectors.md",
        ROOT / "Tiltfile",
        ROOT / "Makefile",
    ]
    files = []
    for path in roots:
        if path.is_dir():
            files.extend(item for item in path.rglob("*") if item.is_file())
        else:
            files.append(path)
    for path in files:
        text = path.read_text()
        assert banned_account not in text
        assert "AKIA" not in text
        assert "arn:aws:" not in text
        assert "invdash-lake-" not in text or path.name == "kustomization.yaml"


def _deploy_plan(*extra):
    planned = subprocess.run(
        ["make", "-n", "deploy", *extra],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert planned.returncode == 0, planned.stderr
    return planned.stdout


def test_deploy_image_tag_follows_invdash_ref():
    ref = collectors.INVDASH_REF
    plan = _deploy_plan()
    assert f'img="localhost:5001/hcd-data-jobs:dev-{ref[:12]}"' in plan
    assert f"--build-arg INVDASH_REF={ref}" in plan
    assert 'kind load docker-image "$img" --name hcd' in plan
    assert "scripts/invdash_local_watchlist.py --inject" in plan
    assert "kubectl --context kind-hcd apply -f" in plan
    # A stale :dev or :ci tag is never reused. Every deploy builds.
    assert "docker image inspect" not in plan
    assert "docker tag" not in plan

    other = "1234567890abcdef1234567890abcdef12345678"
    changed = _deploy_plan(f"INVDASH_REF={other}")
    assert 'img="localhost:5001/hcd-data-jobs:dev-1234567890ab"' in changed
    assert f"--build-arg INVDASH_REF={other}" in changed
    assert f"dev-{ref[:12]}" not in changed


def test_committed_collector_manifests_match_the_renderer(tmp_path):
    rendered = subprocess.run(
        [sys.executable, str(SCRIPTS / "invdash_collectors.py"), "render", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert rendered.returncode == 0, rendered.stderr
    for name in ("workloads.yaml", "configmap.yaml", "pvc.yaml", "pv.yaml"):
        assert (tmp_path / name).read_text() == (COLLECTORS_DIR / name).read_text(), name


# ---- local Job Finished chaining: dashboard-build marker and ticker-added ----


@pytest.fixture(autouse=True)
def _no_ambient_aws_or_watchlist(monkeypatch):
    """The checks read the environment. A developer shell may carry AWS credentials."""
    for name in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        *collectors.AWS_CREDENTIAL_ENV,
        "WATCHLIST_TICKERS",
    ):
        monkeypatch.delenv(name, raising=False)

import json  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
import types  # noqa: E402


def _debounce(lake):
    return json.loads((lake / collectors.DASHBOARD_DEBOUNCE_KEY).read_text())


def test_only_the_aws_trigger_jobs_mark_the_dashboard_pending(tmp_path):
    for name in sorted(collectors.DASHBOARD_TRIGGERS):
        assert name in collectors.BY_NAME
        assert collectors.mark_dashboard_pending(name, {}, tmp_path) is True
    # macro-daily has no AWS dashboard trigger. TREND covers it through its own run.
    assert "macro-daily" not in collectors.DASHBOARD_TRIGGERS
    fresh = tmp_path / "fresh"
    assert collectors.mark_dashboard_pending("macro-daily", {}, fresh) is False
    assert collectors.mark_dashboard_pending("q2-company-ir-extract", {}, fresh) is False
    assert collectors.mark_dashboard_pending("q2-company-ir-collect", {}, fresh) is False
    assert "q2-company-ir-collect" not in collectors.DASHBOARD_TRIGGERS
    assert "q2-company-ir-collect" not in collectors.JSON_LAKE_DASHBOARD_TRIGGERS
    assert collectors.mark_dashboard_pending("backfill", {"tickers_completed": 0}, fresh) is False
    assert collectors.mark_dashboard_pending("backfill", {"batches": 3}, fresh) is False
    assert not (fresh / collectors.DASHBOARD_DEBOUNCE_KEY).exists()
    assert collectors.mark_dashboard_pending("backfill", {"result": {"tickers_completed": "2"}}, fresh) is True
    assert _debounce(fresh)["last_trigger"] == "backfill"


def test_pending_marker_keeps_the_handler_state_and_the_first_pending_since(tmp_path):
    path = tmp_path / collectors.DASHBOARD_DEBOUNCE_KEY
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"pending": False, "pending_since": None, "last_built_at": "2026-12-01T10:00:00+00:00"}))
    first = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)
    later = datetime(2026, 12, 2, 11, 0, tzinfo=timezone.utc)
    assert collectors.mark_dashboard_pending("daily-prices", {}, tmp_path, now=first)
    assert collectors.mark_dashboard_pending("trend-metrics", {}, tmp_path, now=later)
    state = _debounce(tmp_path)
    assert state["pending"] is True
    assert state["pending_since"] == "2026-12-02T09:00:00+00:00"
    assert state["last_built_at"] == "2026-12-01T10:00:00+00:00"
    assert state["last_trigger"] == "trend-metrics"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert not list(path.parent.glob("*.tmp"))


def test_marker_failure_does_not_fail_the_collector(tmp_path, capsys):
    blocker = tmp_path / "serving"
    blocker.write_text("a file where the directory should be")
    assert collectors.mark_dashboard_pending("daily-prices", {}, tmp_path) is False
    assert "could not mark dashboard-build pending" in capsys.readouterr().err


def _fake_collect(calls, outcomes=None, results=None):
    outcomes = outcomes or {}
    results = results or {}

    def fake(name, lake_dir, env, event=None):
        calls.append((name, event))
        return outcomes.get(name, 0), (None if outcomes.get(name, 0) else results.get(name, {"status": "ok"}))

    return fake


@pytest.fixture
def chain_env(monkeypatch, tmp_path):
    monkeypatch.setenv("API_KEY_ALPACA_KEY_ID", "x")
    monkeypatch.setenv("API_KEY_ALPACA_SECRET_KEY", "x")
    for var in ("API_KEY_BLS", "API_KEY_BEA", "API_KEY_CENSUS", "API_KEY_FRED"):
        monkeypatch.setenv(var, "x")
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(tmp_path / "mirror"))
    monkeypatch.setenv("WATCHLIST_TICKERS", "AAA,BBB")
    return tmp_path / "lake"


def test_a_finished_collector_and_its_follow_ups_mark_the_dashboard_pending(monkeypatch, chain_env):
    calls = []
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls))
    assert collectors.run_chain("daily-prices", chain_env) == 0
    assert [name for name, _event in calls] == ["daily-prices", "release-day", "trend-metrics"]
    assert _debounce(chain_env)["pending"] is True
    assert _debounce(chain_env)["last_trigger"] == "trend-metrics"


def test_a_failed_collector_does_not_mark_the_dashboard(monkeypatch, chain_env):
    calls = []
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls, outcomes={"daily-prices": 3}))
    assert collectors.run_chain("daily-prices", chain_env) == 3
    assert [name for name, _event in calls] == ["daily-prices"]
    assert not (chain_env / collectors.DASHBOARD_DEBOUNCE_KEY).exists()


def test_a_failed_follow_up_still_marks_for_the_ones_that_finished(monkeypatch, chain_env):
    calls = []
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls, outcomes={"release-day": 4}))
    assert collectors.run_chain("daily-prices", chain_env) == 4
    assert [name for name, _event in calls] == ["daily-prices", "release-day", "trend-metrics"]
    assert _debounce(chain_env)["last_trigger"] == "trend-metrics"


def test_macro_daily_alone_does_not_mark_but_its_trend_follow_up_does(monkeypatch, chain_env):
    calls = []
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls))
    assert collectors.run_chain("macro-daily", chain_env) == 0
    assert _debounce(chain_env)["last_trigger"] == "trend-metrics"


def test_run_local_collect_passes_the_event_to_local_collect(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return types.SimpleNamespace(returncode=0, stdout='{"collector":"backfill","result":{"batches":0}}\n', stderr="")

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    code, result = collectors.run_local_collect("backfill", tmp_path, {}, event=collectors.ticker_added_event("NEW"))
    assert code == 0 and result == {"batches": 0}
    argv = seen["argv"]
    assert argv[argv.index("--event") + 1] == json.dumps(collectors.ticker_added_event("NEW"), separators=(",", ":"))
    collectors.run_local_collect("backfill", tmp_path, {})
    assert "--event" not in seen["argv"]


def test_ticker_added_event_matches_what_prefs_api_publishes():
    event = collectors.ticker_added_event("NVDA")
    assert event["detail-type"] == "TickerAdded"
    assert event["detail"] == {"ticker": "NVDA"}
    assert collectors.TICKER_ADDED_JOBS == (
        "q1-fundamentals",
        "short-interest",
        "backfill",
        "sec-filings",
        "fund-filings",
    )
    for name in collectors.TICKER_ADDED_JOBS:
        assert name in collectors.BY_NAME


def test_parse_watchlist_trims_uppercases_and_dedupes():
    assert collectors.parse_watchlist(" aapl, MSFT ,,aapl\nnvda ") == ["AAPL", "MSFT", "NVDA"]
    assert collectors.parse_watchlist("") == []
    assert collectors.parse_watchlist(None) == []


@pytest.fixture
def ticker_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SEC_USER_AGENT", "example example@example.com")
    monkeypatch.setenv("API_KEY_FINRA_CLIENT_ID", "x")
    monkeypatch.setenv("API_KEY_FINRA_CLIENT_SECRET", "x")
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(tmp_path / "mirror"))
    return tmp_path / "lake"


def test_ticker_added_first_run_records_a_baseline_and_starts_nothing(monkeypatch, ticker_env):
    calls = []
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls))
    monkeypatch.setenv("WATCHLIST_TICKERS", "AAA,BBB")
    assert collectors.run_ticker_added(ticker_env) == 0
    assert calls == []
    assert json.loads((ticker_env / collectors.WATCHLIST_SEEN_KEY).read_text()) == {"tickers": ["AAA", "BBB"]}
    assert collectors.run_ticker_added(ticker_env) == 0
    assert calls == []


def test_ticker_added_runs_the_five_collectors_once_for_a_new_symbol(monkeypatch, ticker_env):
    calls = []
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls))
    monkeypatch.setenv("WATCHLIST_TICKERS", "AAA")
    collectors.run_ticker_added(ticker_env)
    monkeypatch.setenv("WATCHLIST_TICKERS", "AAA,ccc")
    assert collectors.run_ticker_added(ticker_env) == 0
    assert [name for name, _event in calls] == list(collectors.TICKER_ADDED_JOBS)
    assert {json.dumps(event, sort_keys=True) for _name, event in calls} == {
        json.dumps(collectors.ticker_added_event("CCC"), sort_keys=True)
    }
    assert json.loads((ticker_env / collectors.WATCHLIST_SEEN_KEY).read_text()) == {"tickers": ["AAA", "CCC"]}
    # The dashboard is marked pending by the collectors that trigger it.
    assert _debounce(ticker_env)["pending"] is True
    calls.clear()
    assert collectors.run_ticker_added(ticker_env) == 0
    assert calls == []


def test_ticker_added_retries_a_symbol_whose_collector_failed(monkeypatch, ticker_env):
    calls = []
    monkeypatch.setenv("WATCHLIST_TICKERS", "AAA")
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls))
    collectors.run_ticker_added(ticker_env)
    monkeypatch.setenv("WATCHLIST_TICKERS", "AAA,BBB,CCC")
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls, outcomes={"sec-filings": 2}))
    assert collectors.run_ticker_added(ticker_env) == 1
    # Every collector still ran for every new symbol, and neither symbol is recorded.
    assert len(calls) == 2 * len(collectors.TICKER_ADDED_JOBS)
    assert json.loads((ticker_env / collectors.WATCHLIST_SEEN_KEY).read_text()) == {"tickers": ["AAA"]}
    calls.clear()
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls))
    assert collectors.run_ticker_added(ticker_env) == 0
    assert {event["detail"]["ticker"] for _name, event in calls} == {"BBB", "CCC"}
    assert json.loads((ticker_env / collectors.WATCHLIST_SEEN_KEY).read_text()) == {"tickers": ["AAA", "BBB", "CCC"]}


def test_ticker_added_reports_missing_provider_inputs_and_retries(monkeypatch, ticker_env, capsys):
    calls = []
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls))
    monkeypatch.setenv("WATCHLIST_TICKERS", "AAA")
    collectors.run_ticker_added(ticker_env)
    monkeypatch.setenv("WATCHLIST_TICKERS", "AAA,BBB")
    monkeypatch.delenv("SEC_USER_AGENT")
    assert collectors.run_ticker_added(ticker_env) == 1
    assert "SEC_USER_AGENT" in capsys.readouterr().err
    assert json.loads((ticker_env / collectors.WATCHLIST_SEEN_KEY).read_text()) == {"tickers": ["AAA"]}


def test_ticker_added_drops_removed_symbols(monkeypatch, ticker_env):
    calls = []
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls))
    monkeypatch.setenv("WATCHLIST_TICKERS", "AAA,BBB")
    collectors.run_ticker_added(ticker_env)
    monkeypatch.setenv("WATCHLIST_TICKERS", "BBB,CCC")
    collectors.run_ticker_added(ticker_env)
    assert json.loads((ticker_env / collectors.WATCHLIST_SEEN_KEY).read_text()) == {"tickers": ["BBB", "CCC"]}


def test_dashboard_build_runs_the_schedule_event_against_the_lake(monkeypatch, tmp_path, capsys):
    seen = {}
    fake_collect = types.ModuleType("local_collect")
    fake_collect.prepare_env = lambda lake: seen.setdefault("lake", lake)
    fake_collect.install_import_path = lambda: seen.setdefault("paths", True)
    fake_collect._Context = lambda name: ("context", name)
    fake_build = types.ModuleType("dashboard_build")

    def handler(event, context):
        seen["event"], seen["context"] = event, context
        return {"status": "published"}

    fake_build.handler = handler
    monkeypatch.setitem(sys.modules, "local_collect", fake_collect)
    monkeypatch.setitem(sys.modules, "dashboard_build", fake_build)
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(tmp_path / "mirror"))
    monkeypatch.setenv("WATCHLIST_TICKERS", "AAA")
    lake = tmp_path / "lake"
    assert collectors.run_dashboard_build(lake) == 0
    assert seen["event"] == {"source": "schedule"}
    assert seen["context"] == ("context", "dashboard-build")
    assert seen["lake"] == lake and seen["paths"] is True
    assert json.loads(capsys.readouterr().out)["result"] == {"status": "published"}

    def boom(event, context):
        raise RuntimeError("lake unreadable")

    fake_build.handler = boom
    assert collectors.run_dashboard_build(lake) == 1
    assert "dashboard-build failed: RuntimeError" in capsys.readouterr().err


def test_local_cronjobs_are_unsuspended_plain_jobs_with_no_aws_publishing():
    docs = {doc["metadata"]["name"]: doc for doc in yaml.safe_load_all((COLLECTORS_DIR / "workloads.yaml").read_text()) if doc}
    build = docs["invdash-dashboard-build"]
    assert build["spec"]["schedule"] == "45 7,9,11,13,15,17,19,21 * * 1-5"
    assert build["spec"]["timeZone"] == "America/New_York"
    ticker = docs["invdash-ticker-added"]
    assert ticker["spec"]["schedule"] == "*/10 * * * *"
    stock = docs["invdash-stock-payloads"]
    assert stock["spec"]["schedule"] == "15 8 * * 1"
    for doc, args in ((build, ["dashboard-build"]), (ticker, ["ticker-added"]), (stock, ["stock-payloads"])):
        assert doc["kind"] == "CronJob"
        assert doc["spec"]["suspend"] is False
        assert doc["spec"]["concurrencyPolicy"] == "Forbid"
        container = doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
        assert container["args"] == args
        text = yaml.dump(doc)
        assert "invdash-ra-cert" not in text
        assert "invdash-mirror-ro" not in text
        assert "SCHEDULER_ROLE_ARN" not in text
        assert "events.amazonaws" not in text
    config = yaml.safe_load((COLLECTORS_DIR / "configmap.yaml").read_text())
    assert config["data"]["INVDASH_CUTOVER_GATE"] == "false"


def test_manual_jobs_exist_for_the_local_stand_ins_and_make_targets_wait_on_them():
    for kind in collectors.LOCAL_JOBS:
        job = yaml.safe_load(collectors.render_job(kind))
        assert job["metadata"]["name"] == f"invdash-manual-{kind}"
        assert job["spec"]["template"]["spec"]["containers"][0]["args"] == [kind]
    makefile = (ROOT / "Makefile").read_text()
    assert "collect-dashboard-build:\n\t@$(MAKE) collect NAME=dashboard-build" in makefile
    assert "collect-ticker-added:\n\t@$(MAKE) collect NAME=ticker-added" in makefile
    assert "collect-stock-payloads:\n\t@$(MAKE) collect NAME=stock-payloads" in makefile
    assert "collect-fund-profile:\n\t@$(MAKE) collect NAME=fund-profile" in makefile
    assert "collect-deep-dive-collect:\n\t@$(MAKE) collect NAME=deep-dive-collect" in makefile
    assert "collect-q2-company-ir-collect:\n\t@$(MAKE) collect NAME=q2-company-ir-collect" in makefile
    planned = subprocess.run(["make", "-n", "collect-dashboard-build"], cwd=ROOT, capture_output=True, text=True, check=False)
    assert planned.returncode == 0 and "invdash-collect-job.sh" in planned.stdout
    assert "dashboard-build" in collectors.catalog_text()
    assert "ticker-added" in collectors.catalog_text()
    assert "stock-payloads" in collectors.catalog_text()


# ---- local watchlist source: WATCHLIST_TICKERS, and a clear failure when it is empty ----


def test_watchlist_jobs_are_the_handlers_that_read_the_universe():
    assert collectors.WATCHLIST_JOBS == {
        "daily-prices",
        "hourly-prices",
        "news-sentiment",
        "regulatory-feeds",
        "options-daily",
        "price-reconcile",
        "release-day",
        "sec-filings",
        "short-interest",
        "fund-filings",
        "trend-metrics",
        "dashboard-build",
        "ticker-added",
        "stock-payloads",
        "deep-dive-collect",
        "q2-company-ir-collect",
    }
    for name in collectors.WATCHLIST_JOBS - set(collectors.LOCAL_JOBS):
        assert name in collectors.BY_NAME
    # These never read user tickers, so an empty watchlist must not stop them.
    for name in (
        "macro-daily",
        "q1-fundamentals",
        "gov-contracts",
        "backfill",
        "q2-company-ir-extract",
        "fund-profile",
    ):
        assert name not in collectors.WATCHLIST_JOBS


def test_empty_watchlist_without_prefs_access_is_blocked_with_a_clear_message():
    for value in (None, "", "   ", ",,"):
        env = {} if value is None else {"WATCHLIST_TICKERS": value}
        message = collectors.watchlist_block("daily-prices", env)
        assert message
        assert "WATCHLIST_TICKERS" in message
        assert "make collect-secrets" in message
        assert "no prefs access" in message
        assert "invdash collect daily-prices" in message
    assert collectors.watchlist_block("daily-prices", {"WATCHLIST_TICKERS": "aaa, bbb"}) is None
    assert collectors.watchlist_block("macro-daily", {}) is None
    assert collectors.watchlist_block("ls", {}) is None


def test_prefs_access_means_aws_credentials_are_present():
    assert collectors.prefs_access({}) is False
    assert collectors.prefs_access({"AWS_ACCESS_KEY_ID": "x"}) is False
    assert collectors.prefs_access({"AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "y"}) is True
    assert collectors.prefs_access({"AWS_PROFILE": "p"}) is True
    assert collectors.prefs_access({"AWS_WEB_IDENTITY_TOKEN_FILE": "/t"}) is True
    assert collectors.prefs_access({"AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://x"}) is True
    assert collectors.prefs_access({"AWS_PROFILE": "  "}) is False
    # With prefs access an empty watchlist is allowed: the handler scans prefs.
    assert collectors.watchlist_block("daily-prices", {"AWS_PROFILE": "p"}) is None
    # The Mac preflight ignores the Mac's own credentials, because the Job pod has none.
    assert collectors.watchlist_block("daily-prices", {"AWS_PROFILE": "p"}, assume_no_prefs=True)


def test_blank_watchlist_is_dropped_only_when_prefs_can_take_over():
    prepared = collectors.prepare_collect_env({"WATCHLIST_TICKERS": "  ", "AWS_PROFILE": "p"})
    assert "WATCHLIST_TICKERS" not in prepared
    assert collectors.watchlist_block("daily-prices", {"WATCHLIST_TICKERS": "  ", "AWS_PROFILE": "p"}) is None
    assert collectors.watchlist_block("daily-prices", {"WATCHLIST_TICKERS": "  "})


def test_run_chain_refuses_before_any_collector_runs_when_the_watchlist_is_empty(monkeypatch, tmp_path, capsys):
    calls = []
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls))
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(tmp_path / "mirror"))
    monkeypatch.setenv("API_KEY_ALPACA_KEY_ID", "x")
    monkeypatch.setenv("API_KEY_ALPACA_SECRET_KEY", "x")
    assert collectors.run_chain("daily-prices", tmp_path / "lake") == 1
    assert calls == []
    assert "needs a watchlist" in capsys.readouterr().err
    assert not (tmp_path / "lake").exists()
    # macro-daily itself does not read the watchlist, but its trend-metrics follow-up does.
    monkeypatch.setenv("API_KEY_FRED", "x")
    assert collectors.run_chain("macro-daily", tmp_path / "lake") == 1
    assert [name for name, _event in calls] == ["macro-daily"]
    assert "invdash collect trend-metrics needs a watchlist" in capsys.readouterr().err
    # Setting the list lets the same run through.
    calls.clear()
    monkeypatch.setenv("WATCHLIST_TICKERS", "AAA")
    assert collectors.run_chain("macro-daily", tmp_path / "lake") == 0
    assert [name for name, _event in calls] == ["macro-daily", "trend-metrics"]


def test_dashboard_build_and_ticker_added_refuse_an_empty_watchlist(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(tmp_path / "mirror"))
    calls = []
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls))
    assert collectors.run_dashboard_build(tmp_path / "lake") == 1
    assert "invdash collect dashboard-build needs a watchlist" in capsys.readouterr().err
    assert collectors.run_ticker_added(tmp_path / "lake") == 1
    assert "invdash collect ticker-added needs a watchlist" in capsys.readouterr().err
    assert calls == []
    assert not (tmp_path / "lake").exists()
    # With prefs access there is simply no local list to compare, which is not an error.
    monkeypatch.setenv("AWS_PROFILE", "p")
    assert collectors.run_ticker_added(tmp_path / "lake") == 0
    assert "no local watchlist to compare" in capsys.readouterr().err


def test_watchlist_check_command_is_the_make_collect_preflight(monkeypatch, capsys):
    monkeypatch.setenv("AWS_PROFILE", "p")  # the Mac's credentials must not count
    assert collectors.main(["watchlist-check", "daily-prices"]) == 1
    assert "needs a watchlist" in capsys.readouterr().err
    assert collectors.main(["watchlist-check", "macro-daily"]) == 0
    assert collectors.main(["watchlist-check", "seed"]) == 0
    monkeypatch.setenv("WATCHLIST_TICKERS", "AAA,BBB")
    assert collectors.main(["watchlist-check", "daily-prices"]) == 0
    assert collectors.main(["watchlist-check"]) == 2


def _stub_kubectl(tmp_path, watchlist):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "kubectl.log"
    stub = bin_dir / "kubectl"
    stub.write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> {log}\n'
        'case "$*" in\n'
        '  *"get cronjob invdash-sync"*) printf "%s" "localhost:5001/hcd-data-jobs:dev-test" ;;\n'
        '  *"get configmap invdash-collector-config"*) printf "%s" "$STUB_WATCHLIST" ;;\n'
        "esac\n"
        "exit 0\n"
    )
    stub.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["STUB_WATCHLIST"] = watchlist
    env["AWS_PROFILE"] = "mac-only"
    return env, log


def test_make_collect_fails_before_creating_a_job_when_the_configmap_has_no_watchlist(tmp_path):
    env, log = _stub_kubectl(tmp_path, "")
    blocked = subprocess.run(
        ["bash", str(SCRIPTS / "invdash-collect-job.sh"), "daily-prices", "60"],
        capture_output=True, text=True, env=env, check=False,
    )
    assert blocked.returncode == 1
    assert "invdash collect daily-prices needs a watchlist" in blocked.stderr
    assert "make collect-secrets" in blocked.stderr
    calls = log.read_text()
    assert "apply" not in calls and "delete job" not in calls

    # A collector that never reads the watchlist is not stopped.
    allowed = subprocess.run(
        ["bash", str(SCRIPTS / "invdash-collect-job.sh"), "macro-daily", "60"],
        capture_output=True, text=True, env=env, check=False,
    )
    assert allowed.returncode == 0, allowed.stderr
    assert "apply -f" in log.read_text()


def test_make_collect_runs_a_watchlist_collector_once_the_configmap_has_symbols(tmp_path):
    env, log = _stub_kubectl(tmp_path, "AAA,BBB")
    done = subprocess.run(
        ["bash", str(SCRIPTS / "invdash-collect-job.sh"), "daily-prices", "60"],
        capture_output=True, text=True, env=env, check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "apply -f" in log.read_text()
    assert "wait --for=condition=complete job/invdash-manual-daily-prices" in log.read_text()


def test_collect_secrets_warns_without_failing_when_no_watchlist_is_set(tmp_path):
    env_file = tmp_path / "collectors.env"
    env_file.write_text("API_KEY_FRED=sentinel-fred-value\n")
    env = os.environ.copy()
    env.update({"INVDASH_COLLECTORS_ENV": str(env_file), "HOME": str(tmp_path)})
    for name in ("WATCHLIST_TICKERS", "INVDASH_BUCKET", "INVDASH_MIRROR_ACCESS_KEY_ID", "INVDASH_MIRROR_SECRET_ACCESS_KEY",
                 "INVDASH_RA_TRUST_ANCHOR_ARN", "INVDASH_RA_PROFILE_ARN", "INVDASH_WRITE_ROLE_ARN",
                 "INVDASH_RA_CERT_FILE", "INVDASH_RA_KEY_FILE"):
        env.pop(name, None)
    without = subprocess.run(["bash", str(SCRIPTS / "invdash-collectors-secret.sh"), "--dry-run"],
                             capture_output=True, text=True, env=env, check=False)
    assert without.returncode == 0, without.stderr
    assert "warning: WATCHLIST_TICKERS is not set" in without.stderr
    assert "sentinel-fred-value" not in without.stdout + without.stderr
    env_file.write_text("API_KEY_FRED=sentinel-fred-value\nWATCHLIST_TICKERS=AAA,BBB\n")
    withlist = subprocess.run(["bash", str(SCRIPTS / "invdash-collectors-secret.sh"), "--dry-run"],
                              capture_output=True, text=True, env=env, check=False)
    assert withlist.returncode == 0, withlist.stderr
    assert "warning: WATCHLIST_TICKERS" not in withlist.stderr
    assert "configmap invdash-collector-config key: WATCHLIST_TICKERS" in withlist.stdout


def test_watchlist_example_stays_a_placeholder_and_the_configmap_stays_empty():
    example = (ROOT / "deploy" / "collectors" / "collectors.env.example").read_text()
    assert "\nWATCHLIST_TICKERS=\n" in example
    config = yaml.safe_load((COLLECTORS_DIR / "configmap.yaml").read_text())
    assert config["data"]["WATCHLIST_TICKERS"] == ""
    assert config["data"]["INVDASH_CUTOVER_GATE"] == "false"
    gitignore = (ROOT / ".gitignore").read_text()
    assert "deploy/overlays/local/collectors/watchlist.local" in gitignore
    assert not (COLLECTORS_DIR / "watchlist.local").exists()


def _stock_doc(ticker, *, dive=True):
    document = {
        "ticker": ticker,
        "generated_at": "2026-12-06T00:00:00+00:00",
        "metrics": [{"metric_id": "revenue_gaap", "series": [{"fiscal_period": "2026Q2", "value": 1}]}],
        "unavailable": [],
    }
    if dive:
        document["deep_dive"] = {"title": "Deep dive", "sections": [{"id": "scoreboard", "title": "Scoreboard"}]}
    return document


def _fund_doc(ticker):
    return {"ticker": ticker, "schema_version": 1, "status": "ok", "holdings": [], "fund_name": ticker}


def test_stock_document_shape_matches_the_serve_builder():
    assert collectors.stock_document_ok(_stock_doc("TSLA"), "TSLA")
    assert collectors.stock_document_ok(_stock_doc("NVDA", dive=False), "NVDA")
    assert not collectors.stock_document_ok({"ticker": "TSLA", "metrics": [], "unavailable": []}, "SPCX")
    broken = _stock_doc("TSLA")
    broken["deep_dive"] = {"title": "Deep dive"}
    assert not collectors.stock_document_ok(broken, "TSLA")
    assert not collectors.stock_document_ok({"ticker": "TSLA", "unavailable": []}, "TSLA")
    assert collectors.fund_document_ok(_fund_doc("ARKK"))
    assert not collectors.fund_document_ok({"ticker": "ARKK", "holdings": []})
    assert collectors.company_metrics_key("tsla") == "curated/company_metrics/ticker=TSLA/observations.json"
    assert collectors.deep_dive_observations_key("tsla") == "curated/deep_dive/ticker=TSLA/observations.json"


def test_stock_payloads_refuses_an_empty_watchlist_even_when_aws_credentials_exist(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "y")
    monkeypatch.setenv("AWS_PROFILE", "p")
    monkeypatch.setenv("PREFS_TABLE", "prefs")
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(tmp_path / "mirror"))
    loaded = []
    monkeypatch.setattr(collectors, "load_stock_builders", lambda lake: loaded.append(lake))
    lake = tmp_path / "lake"
    assert collectors.run_stock_payloads(lake) == 1
    err = capsys.readouterr().err
    assert "invdash collect stock-payloads needs a watchlist" in err
    assert "does not read the prefs table" in err
    assert loaded == []
    assert not lake.exists()
    assert collectors.watchlist_block("stock-payloads", {"AWS_PROFILE": "p", "WATCHLIST_TICKERS": ""})
    assert collectors.watchlist_block("stock-payloads", {"WATCHLIST_TICKERS": "AAA"}) is None
    assert collectors.main(["watchlist-check", "stock-payloads"]) == 1


def test_stock_payloads_skips_missing_tickers_and_still_builds_the_rest(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("WATCHLIST_TICKERS", "tsla, nope, fail, arkk")
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(tmp_path / "mirror"))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "y")
    monkeypatch.setenv("AWS_PROFILE", "p")
    monkeypatch.setenv("PREFS_TABLE", "prefs")
    store = {
        collectors.company_metrics_key("TSLA"): {"rows": [{"metric_id": "revenue_gaap"}]},
        collectors.company_metrics_key("FAIL"): {"rows": [{"metric_id": "revenue_gaap"}]},
        collectors.deep_dive_observations_key("TSLA"): {"series": [{"metric_id": "deliveries"}]},
        collectors.fund_map_key(): {
            "funds": {
                "ARKK": {"kind": "fund", "status": "resolved"},
                "TSLA": {"kind": "operating"},
            }
        },
    }
    seen = {"served": [], "funds": [], "creds": None}

    def read_json(key):
        return store.get(key)

    def serve_stock(ticker):
        seen["creds"] = {
            "key": os.environ.get("AWS_ACCESS_KEY_ID"),
            "profile": os.environ.get("AWS_PROFILE"),
            "prefs": os.environ.get("PREFS_TABLE"),
        }
        seen["served"].append(ticker)
        if ticker == "FAIL":
            raise RuntimeError("observations unreadable")
        if ticker == "NOPE":
            raise AssertionError("missing ticker was served")
        return _stock_doc(ticker, dive=ticker == "TSLA")

    def publish_funds(tickers):
        seen["funds"].extend(tickers)
        ticker = tickers[0]
        if ticker == "ARKK":
            return {"arkk": _fund_doc("ARKK")}
        if ticker == "FAIL":
            raise RuntimeError("holdings unreadable")
        return {}

    lake = tmp_path / "lake"
    assert collectors.run_stock_payloads(lake, builders=(read_json, serve_stock, publish_funds)) == 0
    captured = capsys.readouterr()
    assert seen["served"] == ["TSLA", "FAIL"]
    assert seen["funds"] == ["TSLA", "NOPE", "FAIL", "ARKK"]
    assert seen["creds"] == {"key": None, "profile": None, "prefs": None}
    assert "stock-payloads skipped NOPE: missing curated/company_metrics" in captured.err
    assert "stock-payloads skipped FAIL: RuntimeError: observations unreadable" in captured.err
    assert "stock-payloads skipped ARKK: missing curated/company_metrics" in captured.err
    assert "stock-payloads funds skipped FAIL: RuntimeError: holdings unreadable" in captured.err
    assert "funds skipped TSLA" not in captured.err
    assert "funds skipped NOPE" not in captured.err
    payload = json.loads(captured.out.strip().splitlines()[-1])
    assert payload["collector"] == "stock-payloads"
    assert payload["result"]["stock"] == ["TSLA"]
    assert payload["result"]["funds"] == ["ARKK"]
    assert payload["result"]["chart"].startswith("serving/chart_data")
    assert any(item["ticker"] == "NOPE" for item in payload["result"]["stock_skipped"])


def test_stock_payloads_reports_a_fund_with_no_document_and_rejects_a_bad_stock_shape(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("WATCHLIST_TICKERS", "ARKK,TSLA")
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(tmp_path / "mirror"))
    store = {
        collectors.company_metrics_key("TSLA"): {"rows": [{"metric_id": "revenue_gaap"}]},
        collectors.company_metrics_key("ARKK"): {"rows": [{"metric_id": "revenue_gaap"}]},
        collectors.fund_map_key(): {"funds": {"ARKK": {"kind": "fund"}}},
        f"curated/fund_universe/is_fund/TSLA.json": {"is_fund": False},
    }

    def read_json(key):
        return store.get(key)

    def serve_stock(ticker):
        if ticker == "TSLA":
            return {"ticker": "TSLA", "metrics": [{"metric_id": ""}], "unavailable": []}
        return _stock_doc("ARKK", dive=False)

    def publish_funds(tickers):
        return {}

    assert collectors.run_stock_payloads(tmp_path / "lake", builders=(read_json, serve_stock, publish_funds)) == 0
    err = capsys.readouterr().err
    assert "stock-payloads skipped TSLA:" in err
    assert "stock-payloads funds skipped ARKK:" in err
    assert "funds skipped TSLA" not in err


def test_stock_payloads_stops_before_builders_when_the_lake_is_the_mirror(monkeypatch, tmp_path, capsys):
    lake = tmp_path / "lake"
    monkeypatch.setenv("WATCHLIST_TICKERS", "TSLA")
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(lake))
    called = []
    monkeypatch.setattr(collectors, "load_stock_builders", lambda path: called.append(path))
    assert collectors.run_stock_payloads(lake) == 1
    assert "PelFi mirror" in capsys.readouterr().err
    assert called == []


def _finished_stdout(name: str, job: str, result: dict, *, outcome: str = "success", failed: int = 0, failed_ids=None, code: int = 0):
    log = {
        "level": "INFO",
        "message": "job_finished",
        "job": job,
        "run_id": f"{job}-local",
        "outcome": outcome,
        "sources": 2,
        "failed_sources": failed,
        "failed_source_ids": list(failed_ids or []),
        "event": "job_run",
    }
    done = {"collector": name, "result": result}
    stdout = json.dumps(log) + "\n" + json.dumps(done) + "\n"
    return types.SimpleNamespace(returncode=code, stdout=stdout, stderr="")


def test_run_local_collect_writes_status_from_the_job_finished_log(monkeypatch, tmp_path):
    monkeypatch.setattr(
        collectors.subprocess,
        "run",
        lambda argv, **kwargs: _finished_stdout(
            "hourly-prices",
            "H1",
            {"rows_stored": 4, "summary": {"tickers_processed": 2, "new_filings": 0, "failures": 1, "no_sec_filer": 0}},
            failed=1,
            failed_ids=["DS-02"],
        ),
    )
    code, result = collectors.run_local_collect("hourly-prices", tmp_path, {})
    assert code == 0 and result["rows_stored"] == 4
    feed = json.loads((tmp_path / "serving" / "status.json").read_text())
    by_job = {row["job"]: row for row in feed["jobs"]}
    assert set(by_job) == set(collectors.local_status_feed.JOBS)
    assert "STATUS" not in by_job
    assert by_job["H1"]["status"] == "partial"
    assert by_job["H1"]["failed_sources"] == 1
    assert by_job["H1"]["failed_source_ids"] == ["DS-02"]
    assert by_job["H1"]["last_outcome"] == "success"
    assert isinstance(by_job["H1"]["last_run"], str)
    assert by_job["H2"]["status"] == "never_run"
    assert by_job["H1"]["summary"]["tickers_processed"] == 2
    assert by_job["H1"]["summary"]["failures"] == 1


def test_a_failed_collector_still_updates_status_and_skips_follow_ups(monkeypatch, chain_env):
    def fake_run(argv, **kwargs):
        name = argv[argv.index("run") + 1]
        if name == "daily-prices":
            return _finished_stdout("daily-prices", "D4", {}, outcome="failure", code=1)
        raise AssertionError(name)

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    assert collectors.run_chain("daily-prices", chain_env) == 1
    feed = json.loads((chain_env / "serving" / "status.json").read_text())
    by_job = {row["job"]: row for row in feed["jobs"]}
    assert by_job["D4"]["status"] == "failed"
    assert by_job["M1"]["status"] == "never_run"
    assert by_job["TREND"]["status"] == "never_run"
    assert not (chain_env / collectors.DASHBOARD_DEBOUNCE_KEY).exists()


def test_follow_ups_each_update_the_status_feed(monkeypatch, chain_env):
    seen = []

    def fake_run(argv, **kwargs):
        name = argv[argv.index("run") + 1]
        seen.append(name)
        job = collectors.BY_NAME[name].job_id
        return _finished_stdout(name, job, {"rows_stored": 1})

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    assert collectors.run_chain("daily-prices", chain_env) == 0
    assert seen == ["daily-prices", "release-day", "trend-metrics"]
    feed = json.loads((chain_env / "serving" / "status.json").read_text())
    by_job = {row["job"]: row for row in feed["jobs"]}
    assert by_job["D4"]["status"] == "ok"
    assert by_job["M1"]["status"] == "ok"
    assert by_job["TREND"]["status"] == "ok"
    assert by_job["TREND"]["next_run"] is None
    assert isinstance(by_job["TREND"]["trigger"], str)
    assert isinstance(by_job["D4"]["next_run"], str)


def test_status_feed_failure_does_not_fail_the_collector(monkeypatch, tmp_path, capsys):
    def boom(*_args, **_kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(collectors, "publish_status", boom)
    monkeypatch.setattr(
        collectors.subprocess,
        "run",
        lambda argv, **kwargs: _finished_stdout("hourly-prices", "H1", {"rows_stored": 1}),
    )
    code, result = collectors.run_local_collect("hourly-prices", tmp_path, {})
    assert code == 0 and result == {"rows_stored": 1}
    assert "status feed was not updated" in capsys.readouterr().err
    assert not (tmp_path / "serving" / "status.json").exists()


def test_status_job_does_not_trigger_itself(tmp_path):
    assert collectors.publish_status(tmp_path, {"job": "H1", "outcome": "success", "failed_sources": 0})
    before = (tmp_path / "serving" / "status.json").read_bytes()
    assert collectors.publish_status(tmp_path, {"job": "STATUS", "outcome": "success", "failed_sources": 0}) is None
    assert (tmp_path / "serving" / "status.json").read_bytes() == before
    assert collectors.record_job_status(
        "status-feed",
        0,
        json.dumps({"message": "job_finished", "job": "STATUS", "outcome": "success"}),
        "",
        {},
        tmp_path,
    ) is False
    assert (tmp_path / "serving" / "status.json").read_bytes() == before


def test_status_feed_command_rebuilds_without_adding_status(monkeypatch, tmp_path, capsys):
    lake = tmp_path / "lake"
    monkeypatch.setenv("LAKE_DIR", str(lake))
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(tmp_path / "mirror"))
    collectors.publish_status(lake, {"job": "H2", "outcome": "partial", "failed_sources": 0})
    assert collectors.main(["status-feed"]) == 0
    assert "serving/status.json jobs=" in capsys.readouterr().out
    feed = json.loads((lake / "serving" / "status.json").read_text())
    by_job = {row["job"]: row for row in feed["jobs"]}
    assert "STATUS" not in by_job
    assert by_job["H2"]["status"] == "partial"
    assert by_job["H2"]["last_outcome"] == "partial"
    assert isinstance(feed["generated_at"], str)


def test_run_one_updates_status_and_does_not_chain(monkeypatch, chain_env):
    seen = []

    def fake_run(argv, **kwargs):
        name = argv[argv.index("run") + 1]
        seen.append(name)
        return _finished_stdout(name, collectors.BY_NAME[name].job_id, {"rows_stored": 1})

    monkeypatch.setattr(collectors.subprocess, "run", fake_run)
    assert collectors.run_one("daily-prices", chain_env) == 0
    assert seen == ["daily-prices"]
    feed = json.loads((chain_env / "serving" / "status.json").read_text())
    by_job = {row["job"]: row for row in feed["jobs"]}
    assert by_job["D4"]["status"] == "ok"
    assert by_job["M1"]["status"] == "never_run"


def test_run_one_still_allows_q2_extract_while_run_refuses_it(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(collectors, "run_local_collect", _fake_collect(calls))
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(tmp_path / "mirror"))
    monkeypatch.setenv("SEC_USER_AGENT", "example example@example.com")
    monkeypatch.delenv("INVDASH_Q2_EXTRACT_ENABLED", raising=False)
    lake = tmp_path / "lake"
    assert collectors.run_one("q2-company-ir-extract", lake) == 0
    assert calls == [("q2-company-ir-extract", None)]
    assert collectors.run_chain("q2-company-ir-extract", lake) == 2


def test_collect_status_is_a_manual_job_and_not_a_cronjob():
    job = yaml.safe_load(collectors.render_job("status-feed"))
    assert job["metadata"]["name"] == "invdash-manual-status-feed"
    container = job["spec"]["template"]["spec"]["containers"][0]
    assert container["args"] == ["status-feed"]
    assert "command" not in container
    text = yaml.dump(job)
    assert "arn:aws:" not in text
    assert "amazonaws" not in text
    workloads = (COLLECTORS_DIR / "workloads.yaml").read_text()
    assert "invdash-status-feed" not in workloads
    for doc in yaml.safe_load_all(workloads):
        if doc:
            if doc["metadata"]["name"] == "invdash-sync":
                assert doc["spec"]["suspend"] is True
            else:
                assert doc["spec"]["suspend"] is False
    makefile = (ROOT / "Makefile").read_text()
    assert "collect-status:\n\t@$(MAKE) collect NAME=status-feed" in makefile
    planned = subprocess.run(["make", "-n", "collect-status"], cwd=ROOT, capture_output=True, text=True, check=False)
    assert planned.returncode == 0
    assert "status-feed" in planned.stdout
    assert "invdash-collect-job.sh" in planned.stdout
    assert "status-feed" in collectors.catalog_text()


# ---- lake JSON collectors: fund-profile, deep-dive-collect, q2-company-ir-collect ----


def test_json_lake_cronjobs_run_locally_on_the_aws_schedules():
    docs = {
        doc["metadata"]["name"]: doc
        for doc in yaml.safe_load_all((COLLECTORS_DIR / "workloads.yaml").read_text())
        if doc
    }
    expected = {
        "invdash-fund-profile": ("0 8 * * 1", 120, "FUNDPROFILE"),
        "invdash-deep-dive-collect": ("0 8 * * 1", 300, "DEEP"),
        "invdash-q2-company-ir-collect": ("15 7 * * 1-5", 1800, "Q2C"),
    }
    for name, (schedule, deadline, job_id) in expected.items():
        doc = docs[name]
        assert doc["kind"] == "CronJob"
        assert doc["spec"]["suspend"] is False
        assert doc["spec"]["schedule"] == schedule
        assert doc["spec"]["timeZone"] == "America/New_York"
        assert doc["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"] == deadline
        assert doc["metadata"]["labels"]["invdash.collector/job-id"] == job_id
        container = doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
        assert container["args"] == [name.removeprefix("invdash-")]
        text = yaml.dump(doc)
        assert "invdash-ra-cert" not in text
        assert "invdash-mirror-ro" not in text
        assert "AWS_ACCESS_KEY_ID" not in text
        assert "AWS_SECRET_ACCESS_KEY" not in text
        assert "q2-company-ir-extract" not in text
        assert "s3://" not in text
        assert "arn:aws:" not in text
        claim = doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]["volumes"]
        lake = next(item for item in claim if item["name"] == "lake")
        assert lake["persistentVolumeClaim"]["claimName"] == "invdash-lake"
    config = yaml.safe_load((COLLECTORS_DIR / "configmap.yaml").read_text())
    assert config["data"]["INVDASH_CUTOVER_GATE"] == "false"
    assert config["data"]["INVDASH_Q2_EXTRACT_ENABLED"] == "false"
    for name, (_schedule, deadline, _job_id) in expected.items():
        kind = name.removeprefix("invdash-")
        job = yaml.safe_load(collectors.render_job(kind))
        assert job["spec"]["activeDeadlineSeconds"] == deadline
        assert job["spec"]["template"]["spec"]["containers"][0]["args"] == [kind]
        assert "command" not in job["spec"]["template"]["spec"]["containers"][0]
        rendered = yaml.dump(job)
        assert "invdash-ra-cert" not in rendered
        assert "local_collect.py" not in rendered


def test_q2_collect_event_is_weekly_on_monday_and_schedule_otherwise():
    from zoneinfo import ZoneInfo

    ny = ZoneInfo("America/New_York")
    monday = datetime(2026, 12, 7, 7, 15, tzinfo=ny)
    tuesday = datetime(2026, 12, 8, 7, 15, tzinfo=ny)
    sunday_utc_that_is_still_sunday = datetime(2026, 12, 7, 3, 0, tzinfo=timezone.utc)
    assert collectors.q2_collect_event(monday) == {"reason": "weekly"}
    assert collectors.q2_collect_event(tuesday) == {"reason": "schedule"}
    assert collectors.q2_collect_event(sunday_utc_that_is_still_sunday) == {"reason": "schedule"}
    assert collectors.json_lake_event("fund-profile", monday) == {}
    assert collectors.json_lake_event("deep-dive-collect", tuesday) == {}
    assert collectors.json_lake_event("q2-company-ir-collect", monday) == {"reason": "weekly"}
    context = collectors.LakeJobContext("q2-company-ir-collect", 1800)
    assert context.get_remaining_time_in_millis() == 1_800_000
    assert context.invoked_function_arn == "local"
    assert "arn:aws:" not in context.invoked_function_arn


def _install_json_lake_fakes(monkeypatch, seen, result):
    fake_collect = types.ModuleType("local_collect")

    def prepare_env(lake):
        seen["lake"] = lake
        seen["lake_local_dir"] = os.environ.get("LAKE_LOCAL_DIR")

    fake_collect.prepare_env = prepare_env
    fake_collect.install_import_path = lambda: seen.setdefault("paths", True)

    def collect_handler(event, context):
        seen["event"] = event
        seen["remaining_ms"] = context.get_remaining_time_in_millis()
        seen["handler"] = "collect"
        return result

    def extract_handler(event, context):
        seen["extract"] = (event, context)
        raise AssertionError("extract must not run")

    company_ir = types.ModuleType("company_ir")
    company_ir.collect_handler = collect_handler
    company_ir.extract_handler = extract_handler
    fund_profile = types.ModuleType("fund_profile")
    deep_dive = types.ModuleType("deep_dive")

    def fund_handler(event, context):
        seen["event"] = event
        seen["remaining_ms"] = context.get_remaining_time_in_millis()
        seen["handler"] = "fund"
        return result

    def dive_handler(event, context):
        seen["event"] = event
        seen["remaining_ms"] = context.get_remaining_time_in_millis()
        seen["handler"] = "deep"
        return result

    fund_profile.handler = fund_handler
    deep_dive.handler = dive_handler
    monkeypatch.setitem(sys.modules, "local_collect", fake_collect)
    monkeypatch.setitem(sys.modules, "company_ir", company_ir)
    monkeypatch.setitem(sys.modules, "fund_profile", fund_profile)
    monkeypatch.setitem(sys.modules, "deep_dive", deep_dive)


def test_q2_collect_fails_fast_when_sec_user_agent_is_missing(monkeypatch, tmp_path, capsys):
    seen = {}
    _install_json_lake_fakes(monkeypatch, seen, {"status": "ok"})
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.setenv("WATCHLIST_TICKERS", "TSLA")
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(tmp_path / "mirror"))
    assert collectors.run_json_lake_job("q2-company-ir-collect", tmp_path / "lake") == 1
    err = capsys.readouterr().err
    assert err.strip() == collectors.missing_inputs_message(
        "q2-company-ir-collect", ["SEC_USER_AGENT"]
    )
    assert "SEC_USER_AGENT" in err
    assert seen == {}
    assert not (tmp_path / "lake").exists()


def test_json_lake_jobs_write_through_the_handler_and_mark_only_fund_and_deep_dive(
    monkeypatch, tmp_path, capsys
):
    from zoneinfo import ZoneInfo

    monkeypatch.setenv("SEC_USER_AGENT", "example example@example.com")
    monkeypatch.setenv("WATCHLIST_TICKERS", "TSLA,ARKK")
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(tmp_path / "mirror"))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "y")
    monkeypatch.setenv("AWS_PROFILE", "p")
    monday = datetime(2026, 12, 7, 7, 15, tzinfo=ZoneInfo("America/New_York"))
    tuesday = datetime(2026, 12, 8, 7, 15, tzinfo=ZoneInfo("America/New_York"))

    fund_seen = {}
    _install_json_lake_fakes(monkeypatch, fund_seen, {"status": "ok", "funds": 5})
    fund_lake = tmp_path / "fund"
    assert collectors.run_json_lake_job("fund-profile", fund_lake) == 0
    assert fund_seen["handler"] == "fund"
    assert fund_seen["event"] == {}
    assert fund_seen["remaining_ms"] == 120_000
    assert fund_seen["lake_local_dir"] == str(fund_lake.resolve())
    assert os.environ.get("LAKE_LOCAL_DIR") == str(fund_lake.resolve())
    assert "AWS_ACCESS_KEY_ID" not in os.environ
    assert "AWS_SECRET_ACCESS_KEY" not in os.environ
    assert "AWS_PROFILE" not in os.environ
    assert _debounce(fund_lake)["last_trigger"] == "fund-profile"
    assert _debounce(fund_lake)["pending"] is True
    fund_status = json.loads((fund_lake / "serving" / "status.json").read_text())
    fund_row = {row["job"]: row for row in fund_status["jobs"]}["FUNDPROFILE"]
    assert fund_row["status"] == "ok"
    assert fund_row["last_outcome"] == "success"

    dive_seen = {}
    _install_json_lake_fakes(monkeypatch, dive_seen, {"status": "ok", "tickers": 12})
    dive_lake = tmp_path / "dive"
    assert collectors.run_json_lake_job("deep-dive-collect", dive_lake) == 0
    assert dive_seen["event"] == {}
    assert dive_seen["remaining_ms"] == 300_000
    assert _debounce(dive_lake)["last_trigger"] == "deep-dive-collect"
    dive_status = json.loads((dive_lake / "serving" / "status.json").read_text())
    assert "DEEP" not in {row["job"] for row in dive_status["jobs"]}
    assert isinstance(dive_status["generated_at"], str)

    q2_seen = {}
    _install_json_lake_fakes(monkeypatch, q2_seen, {"status": "partial", "documents": 68})
    q2_lake = tmp_path / "q2"
    assert collectors.run_json_lake_job("q2-company-ir-collect", q2_lake, now=monday) == 0
    assert q2_seen["handler"] == "collect"
    assert q2_seen["event"] == {"reason": "weekly"}
    q2_status = json.loads((q2_lake / "serving" / "status.json").read_text())
    q2_row = {row["job"]: row for row in q2_status["jobs"]}["Q2C"]
    assert q2_row["status"] == "partial"
    assert q2_row["last_outcome"] == "partial"
    assert q2_seen["remaining_ms"] == 1_800_000
    assert "extract" not in q2_seen
    assert not (q2_lake / collectors.DASHBOARD_DEBOUNCE_KEY).exists()
    err = capsys.readouterr().err
    assert "job:Q2C?partial" in err
    assert "INVDASH_Q2_EXTRACT_ENABLED" in err
    assert "q2-company-ir-extract" in err

    later = {}
    _install_json_lake_fakes(monkeypatch, later, {"status": "skipped", "reason": "skip"})
    assert collectors.run_json_lake_job("q2-company-ir-collect", tmp_path / "skip", now=tuesday) == 0
    assert later["event"] == {"reason": "schedule"}
    assert "extract" not in later
    assert not (tmp_path / "skip" / collectors.DASHBOARD_DEBOUNCE_KEY).exists()


def test_json_lake_watchlist_jobs_refuse_an_empty_list_even_with_aws_credentials(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("SEC_USER_AGENT", "example example@example.com")
    monkeypatch.setenv("AWS_PROFILE", "p")
    monkeypatch.setenv("HYBRIDO_MIRROR_DIR", str(tmp_path / "mirror"))
    seen = {}
    _install_json_lake_fakes(monkeypatch, seen, {"status": "ok"})
    assert collectors.run_json_lake_job("deep-dive-collect", tmp_path / "lake") == 1
    assert "does not read the prefs table" in capsys.readouterr().err
    assert seen == {}
    assert collectors.watchlist_block("fund-profile", {}) is None
    assert collectors.q2_blocked({})
    assert "job:Q2C?partial" in collectors.q2_blocked({})


# ---- local watchlist survives Tilt reloads without committing a personal list ----

watchlist_helper = _load("invdash_local_watchlist", "invdash_local_watchlist.py")


def test_local_cronjob_suspend_rule_keeps_only_sync_suspended():
    assert collectors.local_cronjob_suspend("sync") is True
    assert collectors.local_cronjob_suspend("invdash-sync") is True
    assert collectors.local_cronjob_suspend("daily-prices") is False
    assert collectors.local_cronjob_suspend("ticker-added") is False
    docs = [doc for doc in yaml.safe_load_all((COLLECTORS_DIR / "workloads.yaml").read_text()) if doc]
    suspended = [doc["metadata"]["name"] for doc in docs if doc["spec"]["suspend"] is True]
    unsuspended = [doc["metadata"]["name"] for doc in docs if doc["spec"]["suspend"] is False]
    assert suspended == ["invdash-sync"]
    assert "invdash-ticker-added" in unsuspended
    assert "invdash-daily-prices" in unsuspended
    assert len(unsuspended) == 20
    config = yaml.safe_load((COLLECTORS_DIR / "configmap.yaml").read_text())
    assert config["data"]["INVDASH_CUTOVER_GATE"] == "false"
    for cloud in ("aws", "azure", "gcp"):
        overlay = ROOT / "deploy" / "overlays" / cloud
        assert not overlay.exists()
    terraform = ROOT / "infra" / "terraform"
    for path in terraform.rglob("*"):
        if path.is_file():
            text = path.read_text(errors="ignore")
            assert "invdash-sync" not in text
            assert "WATCHLIST_TICKERS" not in text


def test_local_watchlist_defaults_empty_and_reads_untracked_files(tmp_path, monkeypatch):
    env_file = tmp_path / "collectors.env"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("WATCHLIST_TICKERS", raising=False)
    monkeypatch.delenv("INVDASH_COLLECTORS_ENV", raising=False)
    monkeypatch.setattr(watchlist_helper, "OVERLAY_WATCHLIST", tmp_path / "missing.local")
    assert watchlist_helper.resolve_watchlist() == ""
    env_file.write_text(
        "API_KEY_FRED=sentinel-fred-value\nWATCHLIST_TICKERS=aaa, BBB,aaa\n"
    )
    monkeypatch.setenv("INVDASH_COLLECTORS_ENV", str(env_file))
    assert watchlist_helper.resolve_watchlist() == "AAA,BBB"
    sources = watchlist_helper.source_paths()
    assert env_file in sources
    overlay = tmp_path / "watchlist.local"
    overlay.write_text("WATCHLIST_TICKERS=ccc\n")
    monkeypatch.setattr(watchlist_helper, "OVERLAY_WATCHLIST", overlay)
    # The env file wins over the overlay file.
    assert watchlist_helper.resolve_watchlist() == "AAA,BBB"
    env_file.write_text("API_KEY_FRED=sentinel-fred-value\nWATCHLIST_TICKERS=\n")
    assert watchlist_helper.resolve_watchlist() == "CCC"
    rendered = watchlist_helper.render_local_configmap()
    assert 'WATCHLIST_TICKERS: "CCC"' in rendered
    assert "namespace: hcd" in rendered
    assert "sentinel-fred-value" not in rendered
    assert 'INVDASH_CUTOVER_GATE: "false"' in rendered
    injected = watchlist_helper.inject_watchlist(
        'data:\n  WATCHLIST_TICKERS: ""\n  INVDASH_CUTOVER_GATE: "false"\n'
    )
    assert 'WATCHLIST_TICKERS: "CCC"' in injected
    assert 'INVDASH_CUTOVER_GATE: "false"' in injected


def test_local_watchlist_cli_hides_secrets_and_refuses_substitution(tmp_path):
    env_file = tmp_path / "collectors.env"
    env_file.write_text("API_KEY_FRED=sentinel-fred-value\nWATCHLIST_TICKERS=AAA,BBB\n")
    env = os.environ.copy()
    env["INVDASH_COLLECTORS_ENV"] = str(env_file)
    env["HOME"] = str(tmp_path)
    env.pop("WATCHLIST_TICKERS", None)
    printed = subprocess.run(
        [sys.executable, str(SCRIPTS / "invdash_local_watchlist.py"), "--configmap"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert printed.returncode == 0, printed.stderr
    assert "sentinel-fred-value" not in printed.stdout + printed.stderr
    assert 'WATCHLIST_TICKERS: "AAA,BBB"' in printed.stdout
    sources = subprocess.run(
        [sys.executable, str(SCRIPTS / "invdash_local_watchlist.py"), "--sources"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert sources.returncode == 0, sources.stderr
    assert str(env_file) in sources.stdout
    assert "AAA,BBB" not in sources.stdout
    env_file.write_text("WATCHLIST_TICKERS=$(echo pwned)\n")
    refused = subprocess.run(
        [sys.executable, str(SCRIPTS / "invdash_local_watchlist.py"), "--configmap"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert refused.returncode == 1
    assert "command substitution" in refused.stderr
    assert "pwned" not in refused.stdout + refused.stderr
