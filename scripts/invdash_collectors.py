#!/usr/bin/env python3
"""Hybrido schedules, chains, and manifests for the investor-dashboard collectors.

The collector code lives in investor-dashboard. This module is the companion
side: America/New_York CronJobs, one-level follow-up runs, the upward sync
preflight, and the Kubernetes manifests. It does not contain credentials,
account ids, or bucket names.

Image pin is investor-dashboard main after pull request 339 merged.
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import invdash_lake_seed as seed  # noqa: E402
import local_status_feed  # noqa: E402

INVDASH_REF = "bc235075f00691979e77e5c077d8a0d4be153e8f"
INVDASH_REPO = "https://github.com/ram290476/investor-dashboard"
IMAGE = f"localhost:5001/hcd-data-jobs:dev-{INVDASH_REF[:12]}"
LAKE_MOUNT = "/var/lib/invdash/lake"
TIMEZONE = "America/New_York"
WRITE_PROFILE = "invdash-hybrido-parquet-write"
REGION = "us-west-1"
SIGNING_HELPER = "/usr/local/bin/aws_signing_helper"
CERT_PATH = Path("/var/run/invdash-ra/certificate")
KEY_PATH = Path("/var/run/invdash-ra/private-key")
REPO_ROOT = Path(os.environ.get("INVDASH_REPO_ROOT") or "/opt/investor-dashboard")
SYNC_SCHEDULE = "40 * * * 1-5"
NAMESPACE = "hcd"

# API key names copied from local_collect.COLLECTORS. Hyphens become underscores.
API_KEY_NAMES = (
    "alpaca-key-id",
    "alpaca-secret-key",
    "finnhub",
    "alpha-vantage",
    "massive",
    "api-data-gov",
    "sam-gov",
    "fred",
    "finra-client-id",
    "finra-client-secret",
    "bls",
    "bea",
    "census",
)


class Collector:
    def __init__(
        self,
        name,
        job_id,
        aws_schedule,
        api_keys=(),
        needs_sec_ua=False,
        active_deadline_seconds=3600,
        starting_deadline_seconds=3600,
    ):
        self.name = name
        self.job_id = job_id
        self.aws_schedule = aws_schedule
        self.api_keys = tuple(api_keys)
        self.needs_sec_ua = needs_sec_ua
        self.active_deadline_seconds = active_deadline_seconds
        self.starting_deadline_seconds = starting_deadline_seconds


# Order matches the investor-dashboard cadence table.
COLLECTORS: tuple[Collector, ...] = (
    Collector("daily-prices", "D4", "cron(45 16 ? * MON-FRI *)", ("alpaca-key-id", "alpaca-secret-key")),
    Collector(
        "hourly-prices",
        "H1",
        "cron(5 10-16 ? * MON-FRI *)",
        ("alpaca-key-id", "alpaca-secret-key", "finnhub", "alpha-vantage"),
    ),
    Collector(
        "news-sentiment",
        "H2",
        "cron(15 * ? * MON-FRI *)",
        ("finnhub", "alpha-vantage", "massive"),
    ),
    Collector("regulatory-feeds", "H3", "cron(25 6-22 ? * MON-FRI *)", ("api-data-gov",)),
    Collector("gov-contracts", "D5", "cron(45 17 ? * MON-FRI *)", ("sam-gov",)),
    Collector("macro-daily", "D1", "cron(0 7 ? * MON-FRI *)", ("fred",)),
    Collector("q1-fundamentals", "Q1", "cron(30 8 ? * MON *)"),
    Collector("q2-company-ir-extract", "Q2X", "", needs_sec_ua=True),
    Collector(
        "short-interest",
        "SHORT",
        "cron(30 18 ? * MON-FRI *)",
        ("finra-client-id", "finra-client-secret"),
    ),
    Collector(
        "options-daily",
        "OPTIONS",
        "cron(50 16 ? * MON-FRI *)",
        ("alpaca-key-id", "alpaca-secret-key"),
    ),
    Collector("backfill", "BACKFILL", "rate(15 minutes)", starting_deadline_seconds=600),
    Collector("price-reconcile", "RECONCILE", "cron(15 19 ? * MON-FRI *)"),
    Collector(
        "release-day",
        "M1",
        "cron(35 6 ? * MON-FRI *)",
        ("bls", "bea", "census", "fred"),
    ),
    Collector("sec-filings", "SEC", "cron(0 6 ? * MON-FRI *)", needs_sec_ua=True),
    Collector("fund-filings", "FUND", "cron(0 7 ? * MON-FRI *)", needs_sec_ua=True),
    Collector("trend-metrics", "TREND", ""),
)

# One level only. release-day inside this list does not schedule another release-day.
FOLLOW_UPS = {
    "daily-prices": ("release-day", "trend-metrics"),
    "macro-daily": ("trend-metrics",),
    "price-reconcile": ("release-day", "trend-metrics"),
    "release-day": ("trend-metrics",),
}

BY_NAME = {spec.name: spec for spec in COLLECTORS}

# Local stand-ins for the EventBridge rules that start other jobs on AWS. They
# are kube-native: a pending marker in the lake plus plain CronJobs. Nothing is
# published to AWS, and INVDASH_CUTOVER_GATE is not touched.
#
# dashboard-build: AWS runs it on a weekday batch schedule and on 'Job Finished'
# events from the jobs below. A Job Finished event only marks the dashboard
# pending (the handler skips inside its 2 hour window), and the schedule
# publishes when pending. Locally a finished collector writes the same pending
# marker and the dashboard-build CronJob publishes it.
DASHBOARD_SCHEDULE = "45 7,9,11,13,15,17,19,21 * * 1-5"
DASHBOARD_DEBOUNCE_KEY = "serving/dashboard-build/_debounce.json"
# job:D4, TREND, Q1, SHORT, OPTIONS, RECONCILE, H1, H2, H3, D5, M1, SEC, FUND.
# BACKFILL counts only when it completed a ticker.
DASHBOARD_TRIGGERS = frozenset(
    {
        "daily-prices",
        "trend-metrics",
        "q1-fundamentals",
        "short-interest",
        "options-daily",
        "price-reconcile",
        "hourly-prices",
        "news-sentiment",
        "regulatory-feeds",
        "gov-contracts",
        "release-day",
        "sec-filings",
        "fund-filings",
    }
)

# ticker-added: AWS publishes one TickerAdded event per new watchlist symbol.
# Locally the watchlist is ConfigMap WATCHLIST_TICKERS, so a CronJob compares it
# with the symbols it has already handled and runs the same collectors.
TICKER_ADDED_SCHEDULE = "*/10 * * * *"
TICKER_ADDED_JOBS = ("q1-fundamentals", "short-interest", "backfill", "sec-filings", "fund-filings")
WATCHLIST_SEEN_KEY = "_hybrido/watchlist-seen.json"
# stock-payloads: local serve of per-stock JSON from the lake. It calls the
# pinned builders (company_ir.run_serve and dashboard_build.publish_fund_documents)
# and does not collect. fund-profile and deep-dive-collect are separate lake
# CronJobs below. On the local overlay they run; invdash-sync stays suspended.
# Monday 08:15 America/New_York.
STOCK_PAYLOADS_JOB = "stock-payloads"
STOCK_PAYLOADS_SCHEDULE = "15 8 * * 1"
# JSON collectors that local_collect.py lists under AWS_JSON_JOBS. The handlers
# write the same keys as files when LAKE_LOCAL_DIR is set. They are not in
# COLLECTORS, so `local_collect.py run` cannot start them. The CronJobs call
# the handlers from this module. On the local overlay they are unsuspended.
# Deadlines: fund-profile and deep-dive-collect match the Lambda timeout in
# investor-dashboard var.jobs. Q2C's Lambda is 300s (COLLECT_BUDGET_S is 280);
# the local crawl budget is 1800s so a weekly company-IR collect can finish.
# The stub context reports that same number from get_remaining_time_in_millis.
FUND_PROFILE_JOB = "fund-profile"
DEEP_DIVE_JOB = "deep-dive-collect"
Q2C_JOB = "q2-company-ir-collect"
JSON_LAKE_JOBS: tuple[Collector, ...] = (
    Collector(FUND_PROFILE_JOB, "FUNDPROFILE", "cron(0 8 ? * MON *)", active_deadline_seconds=120),
    Collector(DEEP_DIVE_JOB, "DEEP", "cron(0 8 ? * MON *)", active_deadline_seconds=300),
    Collector(
        Q2C_JOB,
        "Q2C",
        "cron(15 7 ? * MON-FRI *)",
        needs_sec_ua=True,
        active_deadline_seconds=1800,
    ),
)
JSON_LAKE_BY_NAME = {spec.name: spec for spec in JSON_LAKE_JOBS}
# module, handler. Q2C calls collect_handler only. extract_handler stays unused.
JSON_LAKE_HANDLERS = {
    FUND_PROFILE_JOB: ("fund_profile", "handler"),
    DEEP_DIVE_JOB: ("deep_dive", "handler"),
    Q2C_JOB: ("company_ir", "collect_handler"),
}
# fund-profile matches AWS dashboard-build trigger job:FUNDPROFILE.
# deep-dive-collect marks the local dashboard pending as well (issue #119).
# AWS job:DEEP?partial starts q2-company-ir-serve, which stays on AWS.
# Q2C does not mark. AWS job:Q2C?partial starts extract, which stays refused.
JSON_LAKE_DASHBOARD_TRIGGERS = frozenset({FUND_PROFILE_JOB, DEEP_DIVE_JOB})
LOCAL_JOBS = ("dashboard-build", "ticker-added", STOCK_PAYLOADS_JOB, *tuple(JSON_LAKE_BY_NAME))
# On-demand rebuild of serving/status.json. AWS status-feed has no cron, so
# this is a manual Job only (make collect-status). It is not a CronJob.
STATUS_FEED_JOB = "status-feed"
STATUS_JOB_ID = "STATUS"
# Job ids for local stand-ins. DASHBOARD, STOCK, and DEEP are not rows in the
# Dash feed; update_feed still refreshes next_run. FUNDPROFILE and Q2C are.
# STATUS is refused by the handler guard.
LOCAL_JOB_IDS = {
    "dashboard-build": "DASHBOARD",
    "ticker-added": "TICKER",
    STOCK_PAYLOADS_JOB: "STOCK",
    STATUS_FEED_JOB: STATUS_JOB_ID,
    FUND_PROFILE_JOB: "FUNDPROFILE",
    DEEP_DIVE_JOB: "DEEP",
    Q2C_JOB: "Q2C",
}
# Keys a handler return value may add to the Job Finished detail. Same list
# observability._finished_detail copies at the INVDASH_REF pin. rows_stored
# is published as rows_written.
FINISHED_DETAIL_FIELDS = (
    "batches",
    "rows_written",
    "mode",
    "dropped",
    "over_cap",
    "status",
    "reason",
    "collected",
    "documents",
    "skipped",
    "tickers",
    "manifests",
    "extracted",
    "mismatches",
    "served",
    "run_status",
    "filing",
    "tickers_completed",
    "summary",
)

# Jobs whose handlers read the watchlist (universe.collection_universe or
# watchlist_universe over user_ticker_union). macro-daily, q1-fundamentals,
# gov-contracts, backfill, q2-company-ir-extract, and fund-profile do not.
# fund-profile reads the fund map already on the lake. With LOCAL_COLLECT=1
# a non-empty WATCHLIST_TICKERS is the whole user-ticker input. When it is
# empty the handler scans the DynamoDB prefs table, which needs AWS credentials.
# deep-dive-collect and q2-company-ir-collect never take that fallback: the run
# drops cloud credentials and writes only to the lake.
WATCHLIST_JOBS = frozenset(
    {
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
        DEEP_DIVE_JOB,
        Q2C_JOB,
    }
)
JSON_LAKE_WATCHLIST = frozenset({DEEP_DIVE_JOB, Q2C_JOB})
# Environment that gives boto3 a way to sign a DynamoDB request. The collector
# Job and CronJob manifests set none of these, so a pod has no prefs access.
AWS_CREDENTIAL_ENV = (
    "AWS_PROFILE",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
)


def api_key_env(name: str) -> str:
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in name).upper()
    return f"API_KEY_{cleaned}"


def aws_schedule_to_k8s(expr: str) -> str:
    """EventBridge cron or rate to a five-field Kubernetes cron, minute hour day month dow."""
    text = expr.strip()
    if text == "rate(15 minutes)":
        return "*/15 * * * *"
    if not (text.startswith("cron(") and text.endswith(")")):
        raise ValueError(f"unsupported schedule: {expr}")
    fields = text[len("cron(") : -1].split()
    if len(fields) != 6:
        raise ValueError(f"unsupported schedule: {expr}")
    minute, hour, dom, month, dow, year = fields
    if dom != "?" or month != "*" or year != "*":
        raise ValueError(f"unsupported schedule: {expr}")
    if dow == "MON-FRI":
        dow = "1-5"
    elif dow == "MON":
        dow = "1"
    elif dow == "*":
        pass
    else:
        raise ValueError(f"unsupported day-of-week: {expr}")
    return f"{minute} {hour} * * {dow}"


def k8s_schedule(spec: Collector) -> str:
    if not spec.aws_schedule:
        raise ValueError(f"{spec.name} has no schedule")
    return aws_schedule_to_k8s(spec.aws_schedule)


def scheduled() -> tuple[Collector, ...]:
    return tuple(spec for spec in COLLECTORS if spec.aws_schedule)


def batches_of(result) -> int:
    if not isinstance(result, dict):
        return 0
    raw = result.get("batches")
    if raw is None and isinstance(result.get("result"), dict):
        raw = result["result"].get("batches")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def follow_ups(name: str, result) -> tuple[str, ...]:
    if name == "backfill":
        if batches_of(result) > 0:
            return ("release-day", "trend-metrics")
        return ()
    return FOLLOW_UPS.get(name, ())


def q2_block_message() -> str:
    return (
        "q2-company-ir-extract is not scheduled. Q2C still runs on AWS and the "
        "job:Q2C?partial rule still starts extract there. Set INVDASH_Q2_EXTRACT_ENABLED=true "
        "only after that rule is disabled, then run make collect NAME=q2-company-ir-extract. "
        "See docs/invdash-collectors.md."
    )


def q2_collect_note() -> str:
    """Shown when a local Q2C collect finishes in a state that would start extract on AWS."""
    return (
        "q2-company-ir-collect does not run q2-company-ir-extract. "
        "Dash's job:Q2C?partial rule still starts extract on AWS when the collect "
        "outcome is success or partial. Leave INVDASH_Q2_EXTRACT_ENABLED false until "
        "that rule is disabled. See docs/invdash-collectors.md."
    )


def q2_blocked(env: dict | None = None) -> str | None:
    env = os.environ if env is None else env
    if env.get("INVDASH_Q2_EXTRACT_ENABLED", "").strip().lower() == "true":
        return None
    return q2_block_message()


def collector_spec(name: str) -> Collector:
    spec = BY_NAME.get(name) or JSON_LAKE_BY_NAME.get(name)
    if spec is None:
        raise KeyError(name)
    return spec


def missing_inputs(name: str, env: dict | None = None) -> list[str]:
    spec = collector_spec(name)
    env = os.environ if env is None else env
    missing = []
    for key in spec.api_keys:
        var = api_key_env(key)
        if not (env.get(var) or "").strip():
            missing.append(var)
    if spec.needs_sec_ua and not (env.get("SEC_USER_AGENT") or "").strip():
        missing.append("SEC_USER_AGENT")
    return missing


def missing_inputs_message(name: str, missing: list[str]) -> str:
    return (
        f"invdash collect {name} cannot start: missing {', '.join(missing)}. "
        "Create Secret invdash-collector-keys with make collect-secrets. "
        "See docs/invdash-collectors.md."
    )


def sync_blockers(
    env: dict | None = None,
    cert: Path = CERT_PATH,
    key: Path = KEY_PATH,
    helper: Path = Path(SIGNING_HELPER),
) -> list[str]:
    env = os.environ if env is None else env
    missing = []
    if not helper.is_file():
        missing.append(f"aws_signing_helper at {helper}")
    if not cert.is_file() or cert.stat().st_size == 0:
        missing.append("Secret invdash-ra-cert key certificate mounted at /var/run/invdash-ra/certificate")
    if not key.is_file() or key.stat().st_size == 0:
        missing.append("Secret invdash-ra-cert key private-key mounted at /var/run/invdash-ra/private-key")
    for var in ("INVDASH_RA_TRUST_ANCHOR_ARN", "INVDASH_RA_PROFILE_ARN", "INVDASH_WRITE_ROLE_ARN"):
        if not (env.get(var) or "").strip():
            missing.append(var)
    return missing


def sync_block_message(missing: list[str]) -> str:
    return (
        "invdash sync cannot start: Roles Anywhere is not configured ("
        + "; ".join(missing)
        + "). Create Secret invdash-ra-cert from the certificate and private key files, "
        "and Secret invdash-ra-config with INVDASH_RA_TRUST_ANCHOR_ARN, "
        "INVDASH_RA_PROFILE_ARN, and INVDASH_WRITE_ROLE_ARN (make collect-secrets). "
        "See docs/invdash-collectors.md. No upload was attempted."
    )


def _reject_config_token(label: str, value: str) -> str:
    if not value or not value.strip():
        raise ValueError(f"{label} is empty")
    if any(ch.isspace() for ch in value) or any(ch in value for ch in "\"'`$"):
        raise ValueError(f"{label} has characters that cannot go in the AWS config")
    return value.strip()


def render_write_profile(
    cert: str = str(CERT_PATH),
    key: str = str(KEY_PATH),
    trust_anchor: str = "",
    profile_arn: str = "",
    role_arn: str = "",
) -> str:
    """AWS config for the write profile. Caller passes runtime values; nothing here is a real ARN."""
    trust_anchor = _reject_config_token("INVDASH_RA_TRUST_ANCHOR_ARN", trust_anchor)
    profile_arn = _reject_config_token("INVDASH_RA_PROFILE_ARN", profile_arn)
    role_arn = _reject_config_token("INVDASH_WRITE_ROLE_ARN", role_arn)
    cert = _reject_config_token("certificate", cert)
    key = _reject_config_token("private-key", key)
    command = (
        f"{SIGNING_HELPER} credential-process"
        f" --certificate {cert}"
        f" --private-key {key}"
        f" --trust-anchor-arn {trust_anchor}"
        f" --profile-arn {profile_arn}"
        f" --role-arn {role_arn}"
    )
    if "--delete" in command.split():
        raise ValueError("refusing to render a config that deletes objects")
    return f"[profile {WRITE_PROFILE}]\nregion = {REGION}\ncredential_process = {command}\n"


def sync_argv(lake_dir: Path, dry_run: bool, include_serving_json: bool = False) -> list[str]:
    argv = [
        sys.executable,
        "services/data-jobs/scripts/sync_parquet_to_lake.py",
        "--lake-dir",
        str(lake_dir),
    ]
    if dry_run:
        argv.append("--dry-run")
    if include_serving_json:
        argv.append("--include-serving-json")
    if "--delete" in argv or any(arg.startswith("--delete") for arg in argv):
        raise RuntimeError("refusing to build a sync command that deletes objects")
    if "serving/dashboard.json" in argv:
        raise RuntimeError("refusing to upload serving/dashboard.json")
    return argv


def prepare_collect_env(env: dict | None = None) -> dict:
    """Environment for one local_collect invocation. SCHEDULER_ROLE_ARN stays unset."""
    base = os.environ if env is None else env
    prepared = dict(base)
    prepared.pop("SCHEDULER_ROLE_ARN", None)
    if not (prepared.get("WATCHLIST_TICKERS") or "").strip():
        prepared.pop("WATCHLIST_TICKERS", None)
    # Leave LAKE_BUCKET unset when no real name was supplied. local_collect then
    # sets its own non-empty placeholder. Sync rejects that placeholder.
    if not (prepared.get("LAKE_BUCKET") or "").strip():
        incoming = (prepared.get("INVDASH_BUCKET") or "").strip()
        if incoming:
            prepared["LAKE_BUCKET"] = incoming
        else:
            prepared.pop("LAKE_BUCKET", None)
    if not (prepared.get("HYBRIDO_MIRROR_DIR") or "").strip():
        prepared["HYBRIDO_MIRROR_DIR"] = str(seed.mirror_dir(prepared))
    prepared["AWS_EC2_METADATA_DISABLED"] = "true"
    prepared.setdefault("AWS_DEFAULT_REGION", REGION)
    prepared["PYTHONUNBUFFERED"] = "1"
    prepared["PYTHONDONTWRITEBYTECODE"] = "1"
    return prepared


def prefs_access(env: dict | None = None) -> bool:
    """True when this process could scan the prefs table: AWS credentials are present."""
    env = os.environ if env is None else env
    if (env.get("AWS_ACCESS_KEY_ID") or "").strip() and (env.get("AWS_SECRET_ACCESS_KEY") or "").strip():
        return True
    return any((env.get(name) or "").strip() for name in AWS_CREDENTIAL_ENV)


def watchlist_block_message(name: str) -> str:
    return (
        f"invdash collect {name} needs a watchlist. WATCHLIST_TICKERS is empty and this run has no "
        "prefs access (no AWS credentials), so the handler would scan the DynamoDB prefs table and fail. "
        "Set WATCHLIST_TICKERS to comma-separated symbols in ~/.config/invdash-collectors.env, "
        "run make collect-secrets, then rerun. See docs/invdash-collectors.md."
    )


def stock_payload_refuse(env: dict | None = None) -> str | None:
    """Empty WATCHLIST_TICKERS always refuses. This job never scans the prefs table."""
    env = os.environ if env is None else env
    if parse_watchlist(env.get("WATCHLIST_TICKERS")):
        return None
    return (
        "invdash collect stock-payloads needs a watchlist. WATCHLIST_TICKERS is empty. "
        "This job does not read the prefs table. "
        "Set WATCHLIST_TICKERS to comma-separated symbols in ~/.config/invdash-collectors.env, "
        "run make collect-secrets, then rerun. See docs/stock-payloads.md."
    )


def watchlist_block(name: str, env: dict | None = None, assume_no_prefs: bool = False) -> str | None:
    """Message when a watchlist job would run with no watchlist and no prefs access, else None.

    assume_no_prefs is for a check made outside the pod (the Mac preflight in
    make collect), where the Mac's own AWS environment says nothing about the Job.
    stock-payloads refuses an empty list even when AWS credentials are present.
    """
    if name == STOCK_PAYLOADS_JOB:
        return stock_payload_refuse(env)
    if name in JSON_LAKE_WATCHLIST:
        env = os.environ if env is None else env
        if parse_watchlist(env.get("WATCHLIST_TICKERS")):
            return None
        return (
            f"invdash collect {name} needs a watchlist. WATCHLIST_TICKERS is empty. "
            "This job writes only to the local lake and does not read the prefs table. "
            "Set WATCHLIST_TICKERS to comma-separated symbols in ~/.config/invdash-collectors.env, "
            "run make collect-secrets, then rerun. See docs/invdash-collectors.md."
        )
    if name not in WATCHLIST_JOBS:
        return None
    env = os.environ if env is None else env
    if parse_watchlist(env.get("WATCHLIST_TICKERS")):
        return None
    if not assume_no_prefs and prefs_access(env):
        return None
    return watchlist_block_message(name)


def parse_collect_result(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and "collector" in payload and "result" in payload:
            return payload
    raise RuntimeError("collector output had no result JSON")


def lake_summary(lake_dir: Path) -> str:
    lines = []
    total = 0
    for prefix in seed.PREFIXES:
        root = lake_dir / prefix
        count = 0
        if root.is_dir():
            count = sum(1 for path in root.rglob("*.parquet") if path.is_file())
        total += count
        lines.append(f"{prefix} parquet={count}")
    lines.append(f"total parquet={total}")
    return "\n".join(lines) + "\n"


def _indent(text: str, spaces: int) -> str:
    pad = " " * spaces
    return "\n".join(pad + line if line else line for line in text.splitlines())


def _env_from_yaml(mode: str) -> str:
    refs = [("configMapRef", "invdash-collector-config", False)]
    if mode == "collect":
        refs.append(("secretRef", "invdash-collector-keys", True))
    elif mode == "sync":
        refs.append(("secretRef", "invdash-ra-config", True))
        refs.append(("secretRef", "invdash-bucket-name", True))
    elif mode == "seed":
        refs.append(("secretRef", "invdash-bucket-name", True))
    lines = ["envFrom:"]
    for kind, name, optional in refs:
        lines.append(f"- {kind}:")
        lines.append(f"    name: {name}")
        if optional:
            lines.append("    optional: true")
    return "\n".join(lines)


def _volumes_yaml(mode: str) -> tuple[str, str]:
    mounts = [
        "volumeMounts:",
        "- name: lake",
        f"  mountPath: {LAKE_MOUNT}",
        "- name: home",
        "  mountPath: /home/invdash",
        "- name: tmp",
        "  mountPath: /tmp",
    ]
    volumes = [
        "volumes:",
        "- name: lake",
        "  persistentVolumeClaim:",
        "    claimName: invdash-lake",
        "- name: home",
        "  emptyDir: {}",
        "- name: tmp",
        "  emptyDir: {}",
    ]
    if mode == "sync":
        mounts.extend(
            [
                "- name: ra",
                "  mountPath: /var/run/invdash-ra",
                "  readOnly: true",
            ]
        )
        volumes.extend(
            [
                "- name: ra",
                "  secret:",
                "    secretName: invdash-ra-cert",
                "    optional: true",
                "    items:",
                "    - key: certificate",
                "      path: certificate",
                "    - key: private-key",
                "      path: private-key",
            ]
        )
    elif mode == "seed":
        mounts.extend(
            [
                "- name: ro",
                "  mountPath: /var/run/invdash-ro",
                "  readOnly: true",
            ]
        )
        volumes.extend(
            [
                "- name: ro",
                "  secret:",
                "    secretName: invdash-mirror-ro",
                "    optional: true",
                "    items:",
                "    - key: access-key-id",
                "      path: access-key-id",
                "    - key: secret-access-key",
                "      path: secret-access-key",
            ]
        )
    return "\n".join(mounts), "\n".join(volumes)


def _resources_yaml(mode: str) -> str:
    if mode == "collect":
        return "\n".join(
            [
                "resources:",
                "  requests:",
                "    cpu: 100m",
                "    memory: 512Mi",
                "  limits:",
                '    cpu: "1"',
                "    memory: 2Gi",
            ]
        )
    return "\n".join(
        [
            "resources:",
            "  requests:",
            "    cpu: 50m",
            "    memory: 256Mi",
            "  limits:",
            "    cpu: 500m",
            "    memory: 1Gi",
        ]
    )


def collect_command(name: str) -> list[str]:
    """One collector plus a status-feed update, with no follow-up chain.

    Replaces the image entrypoint. The CronJob uses `run`, which chains
    follow-ups. `run-one` does not apply the q2-company-ir-extract refusal.
    """
    return [
        "python3",
        "/opt/hcd/invdash_collectors.py",
        "run-one",
        name,
    ]


def _container_yaml(mode: str, args: list[str], image: str | None = None, command: list[str] | None = None) -> str:
    image = image or IMAGE
    if command:
        invocation = ["command:"] + [f"- {json.dumps(part)}" for part in command]
    else:
        invocation = ["args:"] + [f"- {json.dumps(part)}" for part in args]
    mounts, _volumes = _volumes_yaml(mode)
    body = "\n".join(
        [
            "- name: task",
            f"  image: {image}",
            "  imagePullPolicy: IfNotPresent",
            _indent(_env_from_yaml(mode), 2),
            "  env:",
            "  - name: HOME",
            "    value: /home/invdash",
            "  - name: LAKE_DIR",
            f"    value: {LAKE_MOUNT}",
            "  - name: AWS_EC2_METADATA_DISABLED",
            '    value: "true"',
            "  - name: AWS_DEFAULT_REGION",
            f"    value: {REGION}",
            "  - name: PYTHONUNBUFFERED",
            '    value: "1"',
            "  - name: PYTHONDONTWRITEBYTECODE",
            '    value: "1"',
            *_indent("\n".join(invocation), 2).splitlines(),
            _indent(mounts, 2),
            _indent(_resources_yaml(mode), 2),
            "  securityContext:",
            "    runAsNonRoot: true",
            "    runAsUser: 65532",
            "    runAsGroup: 65532",
            "    allowPrivilegeEscalation: false",
            "    readOnlyRootFilesystem: true",
            "    capabilities:",
            "      drop: [\"ALL\"]",
        ]
    )
    return body


def _init_yaml(image: str | None = None) -> str:
    image = image or IMAGE
    return "\n".join(
        [
            "initContainers:",
            "- name: lake-perms",
            f"  image: {image}",
            "  imagePullPolicy: IfNotPresent",
            "  command: [\"sh\", \"-c\", \"mkdir -p /var/lib/invdash/lake && chown 65532:65532 /var/lib/invdash/lake && chmod 0700 /var/lib/invdash/lake\"]",
            "  volumeMounts:",
            "  - name: lake",
            f"    mountPath: {LAKE_MOUNT}",
            "  securityContext:",
            "    runAsUser: 0",
            "    allowPrivilegeEscalation: false",
        ]
    )


def _pod_spec(
    mode: str,
    args: list[str],
    deadline: int,
    image: str | None = None,
    command: list[str] | None = None,
) -> str:
    _mounts, volumes = _volumes_yaml(mode)
    return "\n".join(
        [
            f"activeDeadlineSeconds: {deadline}",
            "template:",
            "  metadata:",
            "    labels:",
            "      app: invdash-collector",
            f"      invdash.collector/mode: {mode}",
            "  spec:",
            "    restartPolicy: Never",
            _indent(_init_yaml(image), 4),
            "    securityContext:",
            "      fsGroup: 65532",
            "      seccompProfile:",
            "        type: RuntimeDefault",
            "    containers:",
            _indent(_container_yaml(mode, args, image=image, command=command), 4),
            _indent(volumes, 4),
        ]
    )


def local_cronjob_suspend(name: str) -> bool:
    """Local overlay: collector CronJobs run. invdash-sync stays suspended."""
    return name in {"sync", "invdash-sync"}


def render_cronjob(spec: Collector) -> str:
    schedule = k8s_schedule(spec)
    body = _pod_spec("collect", ["run", spec.name], spec.active_deadline_seconds)
    suspend = "true" if local_cronjob_suspend(spec.name) else "false"
    return "\n".join(
        [
            "apiVersion: batch/v1",
            "kind: CronJob",
            "metadata:",
            f"  name: invdash-{spec.name}",
            "  labels:",
            "    app: invdash-collector",
            f"    invdash.collector/name: {spec.name}",
            f"    invdash.collector/job-id: {spec.job_id}",
            "spec:",
            f"  timeZone: {TIMEZONE}",
            f"  schedule: {json.dumps(schedule)}",
            f"  suspend: {suspend}",
            "  concurrencyPolicy: Forbid",
            "  successfulJobsHistoryLimit: 1",
            "  failedJobsHistoryLimit: 2",
            f"  startingDeadlineSeconds: {spec.starting_deadline_seconds}",
            "  jobTemplate:",
            "    spec:",
            "      backoffLimit: 1",
            "      ttlSecondsAfterFinished: 86400",
            _indent(body, 6),
        ]
    )


def render_local_cronjob(kind: str, job_id: str, schedule: str, deadline: int, starting_deadline: int) -> str:
    """CronJob for a local stand-in job (dashboard-build, ticker-added). Same shape as a collector."""
    body = _pod_spec("collect", [kind], deadline)
    suspend = "true" if local_cronjob_suspend(kind) else "false"
    return "\n".join(
        [
            "apiVersion: batch/v1",
            "kind: CronJob",
            "metadata:",
            f"  name: invdash-{kind}",
            "  labels:",
            "    app: invdash-collector",
            f"    invdash.collector/name: {kind}",
            f"    invdash.collector/job-id: {job_id}",
            "spec:",
            f"  timeZone: {TIMEZONE}",
            f"  schedule: {json.dumps(schedule)}",
            f"  suspend: {suspend}",
            "  concurrencyPolicy: Forbid",
            "  successfulJobsHistoryLimit: 1",
            "  failedJobsHistoryLimit: 2",
            f"  startingDeadlineSeconds: {starting_deadline}",
            "  jobTemplate:",
            "    spec:",
            "      backoffLimit: 1",
            "      ttlSecondsAfterFinished: 86400",
            _indent(body, 6),
        ]
    )


def render_sync_cronjob() -> str:
    body = _pod_spec("sync", ["sync"], 7200)
    return "\n".join(
        [
            "apiVersion: batch/v1",
            "kind: CronJob",
            "metadata:",
            "  name: invdash-sync",
            "  labels:",
            "    app: invdash-collector",
            "    invdash.collector/name: sync",
            "spec:",
            f"  timeZone: {TIMEZONE}",
            f"  schedule: {json.dumps(SYNC_SCHEDULE)}",
            "  suspend: true",
            "  concurrencyPolicy: Forbid",
            "  successfulJobsHistoryLimit: 1",
            "  failedJobsHistoryLimit: 2",
            "  startingDeadlineSeconds: 3600",
            "  jobTemplate:",
            "    spec:",
            "      backoffLimit: 1",
            "      ttlSecondsAfterFinished: 86400",
            _indent(body, 6),
        ]
    )


def render_workloads() -> str:
    header = "\n".join(
        [
            "# Generated by scripts/invdash_collectors.py. Regenerate with make collect-render.",
            f"# investor-dashboard pin {INVDASH_REF}",
            "# CronJob timeZone is America/New_York. Kubernetes has no year field and no '?'.",
            "# Sync is hourly at minute 40 on weekdays. The investor-dashboard contract does not set that cadence.",
            "# Local overlay: every invdash-* CronJob except invdash-sync has suspend false.",
            "# invdash-sync stays suspend true. INVDASH_CUTOVER_GATE stays false. AWS schedules stay on.",
            "# This file does not disable AWS schedules and is not applied to AWS, Azure, or GCP.",
            "# trend-metrics and q2-company-ir-extract have no CronJob.",
            "# dashboard-build and ticker-added are the local stand-ins for the EventBridge rules that",
            "# start them on AWS. stock-payloads builds serving/stock and serving/funds from the lake.",
            "# fund-profile, deep-dive-collect, and q2-company-ir-collect write only to the lake PVC.",
            "# q2-company-ir-collect does not run q2-company-ir-extract.",
            "# See docs/invdash-collectors.md and docs/stock-payloads.md.",
        ]
    )
    docs = [render_sync_cronjob()]
    docs.extend(render_cronjob(spec) for spec in scheduled())
    docs.append(render_local_cronjob("dashboard-build", "DASHBOARD", DASHBOARD_SCHEDULE, 3600, 3600))
    docs.append(render_local_cronjob("ticker-added", "TICKER", TICKER_ADDED_SCHEDULE, 21600, 600))
    docs.append(render_local_cronjob(STOCK_PAYLOADS_JOB, "STOCK", STOCK_PAYLOADS_SCHEDULE, 3600, 3600))
    for spec in JSON_LAKE_JOBS:
        docs.append(
            render_local_cronjob(
                spec.name,
                spec.job_id,
                k8s_schedule(spec),
                spec.active_deadline_seconds,
                spec.starting_deadline_seconds,
            )
        )
    return header + "\n" + "\n---\n".join(docs) + "\n"


def manual_job_name(kind: str) -> str:
    allowed = {"sync", "sync-dry-run", "sync-serving-json", "seed", "ls", *LOCAL_JOBS, STATUS_FEED_JOB}
    if kind not in BY_NAME and kind not in allowed:
        raise SystemExit(f"unknown job {kind}")
    return f"invdash-manual-{kind}"


def local_active_deadline(kind: str) -> int:
    spec = JSON_LAKE_BY_NAME.get(kind)
    if spec is not None:
        return spec.active_deadline_seconds
    if kind == "ticker-added":
        return 21600
    return 3600


def render_job(kind: str, image: str | None = None) -> str:
    """One-shot Job for make collect / collect-seed / collect-sync.

    image is the reference already loaded in the cluster. Collectors run
    run-one, which updates the local status feed and does not chain follow-ups.
    Seed, sync, and ls keep the image entrypoint.
    """
    name = manual_job_name(kind)
    command = None
    if kind in BY_NAME:
        mode = "collect"
        args = []
        command = collect_command(kind)
        deadline = BY_NAME[kind].active_deadline_seconds
        label = kind
    elif kind in LOCAL_JOBS:
        mode, args, deadline, label = "collect", [kind], local_active_deadline(kind), kind
    elif kind == STATUS_FEED_JOB:
        mode, args, deadline, label = "collect", [STATUS_FEED_JOB], 600, STATUS_FEED_JOB
    elif kind == "sync":
        mode, args, deadline, label = "sync", ["sync"], 7200, "sync"
    elif kind == "sync-dry-run":
        mode, args, deadline, label = "sync", ["sync", "--dry-run"], 7200, "sync-dry-run"
    elif kind == "sync-serving-json":
        mode, args, deadline, label = "sync", ["sync", "--include-serving-json"], 7200, "sync-serving-json"
    elif kind == "seed":
        mode, args, deadline, label = "seed", ["seed"], 21600, "seed"
    elif kind == "ls":
        mode, args, deadline, label = "collect", ["ls"], 300, "ls"
    else:
        raise SystemExit(f"unknown job {kind}")
    body = _pod_spec(mode, args, deadline, image=image, command=command)
    return "\n".join(
        [
            "apiVersion: batch/v1",
            "kind: Job",
            "metadata:",
            f"  name: {name}",
            f"  namespace: {NAMESPACE}",
            "  labels:",
            "    app: invdash-collector",
            f"    invdash.collector/name: {label}",
            "spec:",
            "  backoffLimit: 1",
            "  ttlSecondsAfterFinished: 86400",
            _indent(body, 2),
            "",
        ]
    )


def render_configmap(watchlist: str = "") -> str:
    """Committed ConfigMap. watchlist stays empty in git; Tilt fills it from a local file."""
    watchlist_yaml = json.dumps(watchlist)
    return "\n".join(
        [
            "apiVersion: v1",
            "kind: ConfigMap",
            "metadata:",
            "  name: invdash-collector-config",
            "  labels:",
            "    app: invdash-collector",
            "data:",
            "  # Matches investor-dashboard var.enable_options_daily (default true).",
            '  OPTIONS_ENABLED: "true"',
            "  # Matches var.max_user_tickers.",
            '  MAX_USER_TICKERS: "25"',
            '  BACKFILL_YEARS: "5"',
            '  BACKFILL_BATCH_DAYS: "90"',
            '  BACKFILL_MAX_BATCHES: "5"',
            f"  AWS_DEFAULT_REGION: {REGION}",
            '  AWS_EC2_METADATA_DISABLED: "true"',
            "  # Stays false until the AWS job:Q2C?partial rule is disabled.",
            '  INVDASH_Q2_EXTRACT_ENABLED: "false"',
            "  # Stays false until the cutover is opened. This cluster does not disable AWS schedules.",
            '  INVDASH_CUTOVER_GATE: "false"',
            "  # PelFi mirror directory. --lake-dir must be a different path. Matches make invdash-mirror.",
            f"  HYBRIDO_MIRROR_DIR: {seed.MIRROR_DIR_DEFAULT}",
            f"  INVDASH_MIRROR_DIR: {seed.MIRROR_DIR_DEFAULT}",
            "  # Local source of the watchlist. The committed value is empty.",
            "  # Tilt and make deploy fill this from ~/.config/invdash-collectors.env",
            "  # (or INVDASH_COLLECTORS_ENV, or the gitignored overlay file watchlist.local).",
            "  # Empty fails the jobs that read the watchlist. This cluster has no prefs access.",
            f"  WATCHLIST_TICKERS: {watchlist_yaml}",
            '  POWERTOOLS_TRACE_DISABLED: "true"',
            "  POWERTOOLS_SERVICE_NAME: invdash",
            "  POWERTOOLS_METRICS_NAMESPACE: InvestorDashboard",
            f"  LAKE_DIR: {LAKE_MOUNT}",
            "",
        ]
    )


def render_pvc() -> str:
    return "\n".join(
        [
            "apiVersion: v1",
            "kind: PersistentVolumeClaim",
            "metadata:",
            "  name: invdash-lake",
            "  labels:",
            "    app: invdash-collector",
            "spec:",
            "  accessModes: [\"ReadWriteOnce\"]",
            "  storageClassName: invdash-lake",
            "  volumeName: invdash-lake",
            "  resources:",
            "    requests:",
            "      storage: 20Gi",
            "",
        ]
    )


def render_pv() -> str:
    return "\n".join(
        [
            "apiVersion: v1",
            "kind: PersistentVolume",
            "metadata:",
            "  name: invdash-lake",
            "  labels:",
            "    app: invdash-collector",
            "spec:",
            "  capacity:",
            "    storage: 20Gi",
            "  accessModes: [\"ReadWriteOnce\"]",
            "  persistentVolumeReclaimPolicy: Retain",
            "  storageClassName: invdash-lake",
            "  claimRef:",
            f"    namespace: {NAMESPACE}",
            "    name: invdash-lake",
            "  hostPath:",
            f"    path: {LAKE_MOUNT}",
            "    type: DirectoryOrCreate",
            "",
        ]
    )


def catalog_text() -> str:
    rows = []
    for spec in COLLECTORS:
        if spec.aws_schedule:
            when = f"{spec.aws_schedule} -> {k8s_schedule(spec)} {TIMEZONE}"
        else:
            when = "no CronJob"
        chain = ", ".join(follow_ups(spec.name, {"batches": 1})) or "-"
        keys = ", ".join(api_key_env(name) for name in spec.api_keys) or "-"
        rows.append(f"{spec.name}\t{spec.job_id}\t{when}\tfollow={chain}\tkeys={keys}")
    rows.append(f"sync\tSYNC\t{SYNC_SCHEDULE} {TIMEZONE}\tfollow=-\tkeys=-")
    rows.append(f"dashboard-build\tDASHBOARD\t{DASHBOARD_SCHEDULE} {TIMEZONE}\tpending-marker=local\tkeys=-")
    rows.append(f"ticker-added\tTICKER\t{TICKER_ADDED_SCHEDULE} {TIMEZONE}\truns={','.join(TICKER_ADDED_JOBS)}\tkeys=-")
    rows.append(
        f"stock-payloads\tSTOCK\t{STOCK_PAYLOADS_SCHEDULE} {TIMEZONE}\t"
        "serving/stock and serving/funds from the lake\tkeys=-"
    )
    rows.append(f"status-feed\t{STATUS_JOB_ID}\ton demand via make collect-status\tfollow=-\tkeys=-")
    for spec in JSON_LAKE_JOBS:
        keys = "SEC_USER_AGENT" if spec.needs_sec_ua else "-"
        rows.append(
            f"{spec.name}\t{spec.job_id}\t{spec.aws_schedule} -> {k8s_schedule(spec)} {TIMEZONE}\t"
            f"lake-only\tkeys={keys}"
        )
    rows.append(f"prefixes\t{len(seed.PREFIXES)}")
    rows.append(f"image-ref\t{INVDASH_REF}")
    return "\n".join(rows) + "\n"


def last_job_finished(text: str) -> dict | None:
    """Last job_finished log record in collector stdout or stderr."""
    found = None
    for line in text.splitlines():
        raw = line.strip()
        if not raw.startswith("{"):
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("message") == "job_finished":
            found = payload
    return found


def _reported_outcome(result, code: int) -> str:
    """Outcome the Job Finished event would carry when the log line has none.

    A zero exit with status partial, failed, or skipped still publishes that
    outcome. run_status wins when the handler set it, matching chain_outcome.
    """
    if isinstance(result, dict):
        reported = result.get("run_status")
        if reported is None:
            reported = result.get("status")
        if reported == "partial":
            return "partial"
        if reported in {"failed", "failure"}:
            return "failure"
        if reported == "skipped":
            return "skipped"
    return "failure" if code else "success"


def job_finished_detail(
    name: str,
    code: int,
    stdout: str,
    stderr: str,
    result,
    job_id: str | None = None,
) -> dict | None:
    """Detail the AWS Job Finished event would carry, from the log and the result."""
    log = last_job_finished(f"{stdout or ''}\n{stderr or ''}")
    spec = BY_NAME.get(name) or JSON_LAKE_BY_NAME.get(name)
    job = job_id or (log or {}).get("job") or (spec.job_id if spec else None) or LOCAL_JOB_IDS.get(name)
    if not job:
        return None
    detail: dict = {"job": str(job)}
    if isinstance(log, dict):
        if log.get("run_id"):
            detail["run_id"] = log["run_id"]
        if log.get("outcome"):
            detail["outcome"] = log["outcome"]
        if log.get("sources") is not None:
            detail["sources"] = log["sources"]
        if log.get("failed_sources") is not None:
            detail["failed_sources"] = log["failed_sources"]
        if isinstance(log.get("failed_source_ids"), list):
            detail["failed_source_ids"] = list(log["failed_source_ids"])
    if "outcome" not in detail:
        detail["outcome"] = _reported_outcome(result, code)
    if isinstance(result, dict):
        for key in FINISHED_DETAIL_FIELDS:
            if result.get(key) is not None:
                detail[key] = result[key]
        if "rows_written" not in detail and result.get("rows_stored") is not None:
            detail["rows_written"] = result["rows_stored"]
    if detail.get("outcome") == "skipped" and detail.get("status") is None:
        detail["status"] = "skipped"
    return detail


def status_module():
    """Pinned status_feed when the image has it, otherwise the local port.

    The pinned module is the output format at INVDASH_REF. Import failures
    stay on the local port so a collector can still write the file.
    """
    app = REPO_ROOT / "services" / "data-jobs" / "src" / "app"
    if app.is_dir():
        entry = str(app)
        if entry not in sys.path:
            sys.path.insert(0, entry)
        try:
            import status_feed as pinned  # type: ignore[import-not-found]

            if callable(getattr(pinned, "update_feed", None)) and getattr(pinned, "JOBS", None):
                return pinned
        except Exception:
            pass
    return local_status_feed


def publish_status(lake_dir: Path, detail: dict | None) -> dict | None:
    """Write serving/status.json. Job id STATUS is ignored, same as the Lambda.

    Returns the feed, or None when the event is the status feed itself.
    The filesystem client never opens an AWS connection.
    """
    detail = dict(detail or {})
    if detail.get("job") == STATUS_JOB_ID:
        return None
    module = status_module()
    client = local_status_feed.FilesystemLake(lake_dir)
    return module.update_feed(client, local_status_feed.LOCAL_BUCKET, detail)


def record_job_status(
    name: str,
    code: int,
    stdout: str,
    stderr: str,
    result,
    lake_dir: Path,
    job_id: str | None = None,
) -> bool:
    """Update the local feed. A failure here never fails the collector Job."""
    try:
        detail = job_finished_detail(name, code, stdout, stderr, result, job_id=job_id)
        if detail is None:
            return False
        feed = publish_status(lake_dir, detail)
        if feed is None:
            print(f"status feed skipped {detail.get('job')}", file=sys.stderr)
            return False
        print(f"status feed updated {detail.get('job')}", file=sys.stderr)
        return True
    except Exception as exc:  # noqa: BLE001 - bookkeeping must not fail the Job
        print(f"status feed was not updated after {name}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return False


def run_local_collect(
    name: str, lake_dir: Path, env: dict, event: dict | None = None
) -> tuple[int, dict | None]:
    argv = [
        sys.executable,
        "services/data-jobs/scripts/local_collect.py",
        "run",
        name,
        "--lake-dir",
        str(lake_dir),
    ]
    if event is not None:
        argv.extend(["--event", json.dumps(event, separators=(",", ":"))])
    proc = subprocess.run(
        argv,
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    if proc.returncode != 0:
        failed_result = None
        try:
            payload = parse_collect_result(proc.stdout)
            raw = payload.get("result")
            if isinstance(raw, dict):
                failed_result = raw
        except RuntimeError:
            pass
        record_job_status(name, proc.returncode or 1, proc.stdout, proc.stderr, failed_result, lake_dir)
        return proc.returncode or 1, None
    try:
        payload = parse_collect_result(proc.stdout)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        record_job_status(name, 1, proc.stdout, proc.stderr, None, lake_dir)
        return 1, None
    result = payload.get("result")
    parsed = result if isinstance(result, dict) else {"result": result}
    record_job_status(name, 0, proc.stdout, proc.stderr, parsed, lake_dir)
    return 0, parsed


def _collector_ready(name: str, lake_dir: Path, *, refuse_q2: bool) -> int:
    """Shared preflight for `run` and `run-one`. 0 means the collector may start."""
    if name not in BY_NAME:
        print(f"unknown collector {name}; try: invdash_collectors.py list", file=sys.stderr)
        return 2
    if refuse_q2 and name == "q2-company-ir-extract":
        blocked = q2_blocked()
        if blocked:
            print(blocked, file=sys.stderr)
            return 2
    missing = missing_inputs(name)
    if missing:
        print(missing_inputs_message(name, missing), file=sys.stderr)
        return 1
    blocked = watchlist_block(name)
    if blocked:
        print(blocked, file=sys.stderr)
        return 1
    if seed.lake_overlaps_mirror(lake_dir):
        print(seed.mirror_overlap_message(), file=sys.stderr)
        return 1
    lake_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(lake_dir, 0o700)
    except OSError:
        pass
    return 0


def run_one(name: str, lake_dir: Path) -> int:
    """One collector and its status-feed update. No follow-up chain.

    A hand run of q2-company-ir-extract stays allowed. The CronJob path
    (`run`) still refuses it while INVDASH_Q2_EXTRACT_ENABLED is not true.
    """
    ready = _collector_ready(name, lake_dir, refuse_q2=False)
    if ready:
        return ready
    env = prepare_collect_env()
    code, _result = run_local_collect(name, lake_dir, env)
    return code


def run_chain(name: str, lake_dir: Path) -> int:
    if name in JSON_LAKE_BY_NAME:
        return run_json_lake_job(name, lake_dir)
    ready = _collector_ready(name, lake_dir, refuse_q2=True)
    if ready:
        return ready
    env = prepare_collect_env()
    code, result = run_local_collect(name, lake_dir, env)
    if code != 0:
        return code
    mark_dashboard_pending(name, result, lake_dir)
    first_failure = 0
    for follow in follow_ups(name, result):
        follow_blocked = watchlist_block(follow)
        if follow_blocked:
            print(follow_blocked, file=sys.stderr)
            if first_failure == 0:
                first_failure = 1
            continue
        follow_missing = missing_inputs(follow)
        if follow_missing:
            print(missing_inputs_message(follow, follow_missing), file=sys.stderr)
            if first_failure == 0:
                first_failure = 1
            continue
        follow_code, follow_result = run_local_collect(follow, lake_dir, env)
        if follow_code == 0:
            mark_dashboard_pending(follow, follow_result, lake_dir)
        elif first_failure == 0:
            first_failure = follow_code
    return first_failure


def tickers_completed_of(result) -> int:
    if not isinstance(result, dict):
        return 0
    raw = result.get("tickers_completed")
    if raw is None and isinstance(result.get("result"), dict):
        raw = result["result"].get("tickers_completed")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def triggers_dashboard(name: str, result) -> bool:
    """True when a finished collector should mark the local dashboard pending.

    Parquet jobs follow the AWS dashboard-build trigger list. fund-profile and
    deep-dive-collect do too (issue #119). q2-company-ir-collect does not: the
    AWS rule for that outcome starts extract, which stays refused.
    """
    if name == "backfill":
        return tickers_completed_of(result) > 0
    if name in JSON_LAKE_DASHBOARD_TRIGGERS:
        return True
    return name in DASHBOARD_TRIGGERS


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":"), sort_keys=True))
    tmp.chmod(0o600)
    os.replace(tmp, path)


def _read_json_file(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def mark_dashboard_pending(name: str, result, lake_dir: Path, now: datetime | None = None) -> bool:
    """Local 'Job Finished': mark serving/dashboard-build/_debounce.json pending.

    This is what dashboard_build.handler writes when a job event arrives inside
    its window. The dashboard-build CronJob publishes when pending is true. A
    failure here never fails the collector Job.
    """
    if not triggers_dashboard(name, result):
        return False
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    path = lake_dir / DASHBOARD_DEBOUNCE_KEY
    try:
        state = _read_json_file(path)
        state = dict(state) if isinstance(state, dict) else {}
        state["pending"] = True
        state["pending_since"] = state.get("pending_since") or stamp
        state["last_trigger"] = name
        _atomic_write_json(path, state)
    except OSError as exc:
        print(f"could not mark dashboard-build pending after {name}: {exc}", file=sys.stderr)
        return False
    print(f"dashboard-build marked pending after {name}")
    return True


def run_dashboard_build(lake_dir: Path) -> int:
    """Run dashboard_build.handler with the weekday schedule event against the local lake.

    The handler builds only when the pending marker is set (or it has never
    built). It reads and writes the lake directory. Nothing is uploaded.
    """
    blocked = watchlist_block("dashboard-build")
    if blocked:
        print(blocked, file=sys.stderr)
        return 1
    if seed.lake_overlaps_mirror(lake_dir):
        print(seed.mirror_overlap_message(), file=sys.stderr)
        return 1
    lake_dir.mkdir(parents=True, exist_ok=True)
    os.environ.update(prepare_collect_env())
    scripts = str(REPO_ROOT / "services" / "data-jobs" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    try:
        import local_collect  # type: ignore[import-not-found]

        local_collect.prepare_env(lake_dir)
        local_collect.install_import_path()
        import dashboard_build  # type: ignore[import-not-found]

        result = dashboard_build.handler({"source": "schedule"}, local_collect._Context("dashboard-build"))
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - report and fail the Job
        print(f"dashboard-build failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        record_job_status("dashboard-build", 1, "", "", None, lake_dir, job_id="DASHBOARD")
        return 1
    record_job_status(
        "dashboard-build",
        0,
        "",
        "",
        result if isinstance(result, dict) else None,
        lake_dir,
        job_id="DASHBOARD",
    )
    json.dump({"collector": "dashboard-build", "result": result}, sys.stdout, default=str)
    sys.stdout.write("\n")
    return 0


def parse_watchlist(raw) -> list[str]:
    seen: list[str] = []
    for part in str(raw or "").replace("\n", ",").split(","):
        symbol = part.strip().upper()
        if symbol and symbol not in seen:
            seen.append(symbol)
    return seen


def ticker_added_event(ticker: str) -> dict:
    """Same shape prefs_api publishes: one TickerAdded event per symbol."""
    return {"source": "hybrido.local", "detail-type": "TickerAdded", "detail": {"ticker": ticker}}


def run_ticker_added(lake_dir: Path) -> int:
    """Run the ticker-added collectors for symbols new in WATCHLIST_TICKERS.

    The first run records the current list as the baseline and starts nothing,
    so enabling this does not re-collect the whole watchlist. A symbol is
    recorded only after every collector finished for it, so a failure retries on
    the next run. Collectors upsert, so a retry is safe.
    """
    if seed.lake_overlaps_mirror(lake_dir):
        print(seed.mirror_overlap_message(), file=sys.stderr)
        return 1
    blocked = watchlist_block("ticker-added")
    if blocked:
        print(blocked, file=sys.stderr)
        return 1
    current = parse_watchlist(os.environ.get("WATCHLIST_TICKERS"))
    if not current:
        # Prefs access exists but there is no local list to compare against.
        print("WATCHLIST_TICKERS is empty, so there is no local watchlist to compare.", file=sys.stderr)
        return 0
    lake_dir.mkdir(parents=True, exist_ok=True)
    path = lake_dir / WATCHLIST_SEEN_KEY
    stored = _read_json_file(path)
    if not isinstance(stored, dict) or not isinstance(stored.get("tickers"), list):
        _atomic_write_json(path, {"tickers": current})
        print(f"recorded the baseline watchlist of {len(current)} symbols; no collectors started")
        return 0
    handled = parse_watchlist(",".join(str(item) for item in stored["tickers"]))
    added = [symbol for symbol in current if symbol not in handled]
    if not added:
        print("no new watchlist symbols")
        return 0
    env = prepare_collect_env()
    failed = False
    completed = [symbol for symbol in handled if symbol in current]
    for symbol in added:
        symbol_ok = True
        for name in TICKER_ADDED_JOBS:
            missing = missing_inputs(name)
            if missing:
                print(missing_inputs_message(name, missing), file=sys.stderr)
                symbol_ok = False
                continue
            code, result = run_local_collect(name, lake_dir, env, event=ticker_added_event(symbol))
            if code == 0:
                mark_dashboard_pending(name, result, lake_dir)
            else:
                symbol_ok = False
        if symbol_ok:
            completed.append(symbol)
        else:
            failed = True
    _atomic_write_json(path, {"tickers": completed})
    return 1 if failed else 0


def company_metrics_key(ticker: str) -> str:
    """Same key company_ir.curated_observations_key writes at the INVDASH_REF pin."""
    return f"curated/company_metrics/ticker={ticker.upper()}/observations.json"


def deep_dive_observations_key(ticker: str) -> str:
    """Same key deep_dive.observations_key writes at the INVDASH_REF pin."""
    return f"curated/deep_dive/ticker={ticker.upper()}/observations.json"


def fund_map_key() -> str:
    return "curated/fund_universe/fund_map.json"


def _rows(document) -> list:
    if isinstance(document, dict) and isinstance(document.get("rows"), list):
        return document["rows"]
    return []


def stock_lake_ready(read_json, ticker: str) -> bool:
    """True when the lake has company-metric rows or deep-dive observations for this ticker."""
    try:
        metrics = read_json(company_metrics_key(ticker))
        dive = read_json(deep_dive_observations_key(ticker))
    except (OSError, ValueError, TypeError):
        return False
    if _rows(metrics):
        return True
    if not isinstance(dive, dict):
        return False
    series = dive.get("series")
    sources = dive.get("sources")
    return (isinstance(series, list) and bool(series)) or (isinstance(sources, list) and bool(sources))


def stock_document_ok(document, ticker: str) -> bool:
    """Shape company_ir.run_serve writes, which is what the stock route returns as-is."""
    if not isinstance(document, dict):
        return False
    if str(document.get("ticker") or "").upper() != ticker.upper():
        return False
    metrics = document.get("metrics")
    if not isinstance(metrics, list) or not isinstance(document.get("unavailable"), list):
        return False
    for metric in metrics:
        if not isinstance(metric, dict) or not metric.get("metric_id"):
            return False
        if "series" in metric and not isinstance(metric["series"], list):
            return False
    dive = document.get("deep_dive")
    if dive is None:
        return True
    return isinstance(dive, dict) and isinstance(dive.get("sections"), list)


def fund_document_ok(document) -> bool:
    """Shape fund_serving.build_fund_document writes. The fund route returns that object."""
    if not isinstance(document, dict):
        return False
    return (
        isinstance(document.get("ticker"), str)
        and document.get("ticker")
        and document.get("schema_version") == 1
        and isinstance(document.get("status"), str)
        and isinstance(document.get("holdings"), list)
    )


def fund_expected(read_json, ticker: str) -> bool:
    """True when the lake fund map or the is_fund stamp says this symbol is a fund."""
    try:
        fund_map = read_json(fund_map_key()) or {}
        stamp = read_json(f"curated/fund_universe/is_fund/{ticker.upper()}.json")
    except (OSError, ValueError, TypeError):
        return False
    funds = fund_map.get("funds") if isinstance(fund_map, dict) else None
    entry = funds.get(ticker.upper()) if isinstance(funds, dict) else None
    if isinstance(entry, dict) and entry.get("kind") == "fund":
        return True
    return isinstance(stamp, dict) and stamp.get("is_fund") is True


def _drop_cloud_credentials() -> None:
    """Remove anything that would let a builder sign a prefs or lake request."""
    for name in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        *AWS_CREDENTIAL_ENV,
        "PREFS_TABLE",
    ):
        os.environ.pop(name, None)
    os.environ["AWS_EC2_METADATA_DISABLED"] = "true"


def load_stock_builders(lake_dir: Path):
    """Import the pinned serve and fund builders. LAKE_LOCAL_DIR keeps every read on disk."""
    os.environ.update(prepare_collect_env())
    _drop_cloud_credentials()
    scripts = str(REPO_ROOT / "services" / "data-jobs" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import local_collect  # type: ignore[import-not-found]

    local_collect.prepare_env(lake_dir)
    local_collect.install_import_path()
    import company_ir  # type: ignore[import-not-found]
    import dashboard_build  # type: ignore[import-not-found]
    from lake import read_json, read_parquet_prefix, write_json_and_gzip  # type: ignore[import-not-found]

    bucket = os.environ.get("LAKE_BUCKET")

    def read(key: str):
        return read_json(key, bucket)

    def serve_stock(ticker: str):
        def write_json(key: str, obj: dict):
            if key == f"serving/stock/{ticker}.json" and not stock_document_ok(obj, ticker):
                raise ValueError(
                    "serving/stock document is missing ticker, metrics, unavailable, or deep_dive.sections"
                )
            return write_json_and_gzip(obj, key, bucket=bucket, cache_seconds=0)

        company_ir.run_serve(
            {"tickers": [ticker], "status": "ok", "run_status": "ok"},
            read_json=read,
            write_json=write_json,
        )
        return read(f"serving/stock/{ticker}.json")

    def publish_funds(tickers: list[str]) -> dict:
        written: dict[str, dict] = {}

        def write(document: dict, key: str):
            if key.startswith("serving/funds/") and not fund_document_ok(document):
                raise ValueError("serving/funds document is missing ticker, schema_version, status, or holdings")
            write_json_and_gzip(document, key, bucket=bucket, cache_seconds=30)
            if key.startswith("serving/funds/") and isinstance(document, dict):
                written[str(document.get("ticker") or "").upper()] = document

        now = datetime.now(timezone.utc)
        dashboard_build.publish_fund_documents(
            list(tickers),
            read_json=read,
            read_rows=lambda prefix: read_parquet_prefix(prefix).to_dicts(),
            write=write,
            now=now,
            generated_at=now.isoformat(timespec="seconds"),
        )
        return written

    return read, serve_stock, publish_funds


def build_stock_payloads(tickers: list[str], read_json, serve_stock, publish_funds) -> dict:
    """Build one ticker at a time. A missing or broken ticker is reported and does not stop the rest."""
    built: list[str] = []
    skipped: list[dict] = []
    for ticker in tickers:
        if not stock_lake_ready(read_json, ticker):
            skipped.append({
                "ticker": ticker,
                "reason": (
                    "missing curated/company_metrics observations and curated/deep_dive observations"
                ),
            })
            continue
        try:
            document = serve_stock(ticker)
        except Exception as exc:  # noqa: BLE001 - one ticker must not fail the job
            skipped.append({"ticker": ticker, "reason": f"{type(exc).__name__}: {exc}"})
            continue
        if not stock_document_ok(document, ticker):
            skipped.append({
                "ticker": ticker,
                "reason": "serving/stock document is missing ticker, metrics, unavailable, or deep_dive.sections",
            })
            continue
        built.append(ticker)
    funds_built: list[str] = []
    funds_skipped: list[dict] = []
    for ticker in tickers:
        try:
            documents = publish_funds([ticker]) or {}
        except Exception as exc:  # noqa: BLE001 - fund panels must not fail the stock job
            funds_skipped.append({"ticker": ticker, "reason": f"{type(exc).__name__}: {exc}"})
            continue
        if isinstance(documents, dict):
            documents = {str(key).upper(): value for key, value in documents.items()}
        document = documents.get(ticker) if isinstance(documents, dict) else None
        if not isinstance(document, dict):
            if fund_expected(read_json, ticker):
                funds_skipped.append({
                    "ticker": ticker,
                    "reason": "fund map marks this ticker as a fund but no serving/funds document was written",
                })
            continue
        if not fund_document_ok(document):
            funds_skipped.append({
                "ticker": ticker,
                "reason": "serving/funds document is missing ticker, schema_version, status, or holdings",
            })
            continue
        funds_built.append(ticker)
    return {
        "stock": built,
        "stock_skipped": skipped,
        "funds": funds_built,
        "funds_skipped": funds_skipped,
        "chart": "serving/chart_data comes from dashboard-build, not this job",
    }


def run_stock_payloads(lake_dir: Path, builders=None) -> int:
    """Write serving/stock/<T>.json and serving/funds/<T>.json for WATCHLIST_TICKERS.

    Stock documents come from company_ir.run_serve, which attaches deep_dive.
    Fund documents come from dashboard_build.publish_fund_documents. Chart JSON
    stays with dashboard-build. Nothing is uploaded, and an empty watchlist
    returns before any builder import.
    """
    blocked = stock_payload_refuse()
    if blocked:
        print(blocked, file=sys.stderr)
        return 1
    if seed.lake_overlaps_mirror(lake_dir):
        print(seed.mirror_overlap_message(), file=sys.stderr)
        return 1
    tickers = parse_watchlist(os.environ.get("WATCHLIST_TICKERS"))
    _drop_cloud_credentials()
    lake_dir.mkdir(parents=True, exist_ok=True)
    if builders is None:
        try:
            builders = load_stock_builders(lake_dir)
        except Exception as exc:  # noqa: BLE001 - the image is missing the pinned builders
            print(f"stock-payloads could not load the pinned builders: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
    read_json, serve_stock, publish_funds = builders
    result = build_stock_payloads(tickers, read_json, serve_stock, publish_funds)
    for item in result["stock_skipped"]:
        print(f"stock-payloads skipped {item['ticker']}: {item['reason']}", file=sys.stderr)
    for item in result["funds_skipped"]:
        print(f"stock-payloads funds skipped {item['ticker']}: {item['reason']}", file=sys.stderr)
    print(
        f"stock-payloads stock={len(result['stock'])} "
        f"stock_skipped={len(result['stock_skipped'])} "
        f"funds={len(result['funds'])} "
        f"funds_skipped={len(result['funds_skipped'])}"
    )
    record_job_status("stock-payloads", 0, "", "", result, lake_dir, job_id="STOCK")
    json.dump({"collector": "stock-payloads", "result": result}, sys.stdout, default=str)
    sys.stdout.write("\n")
    return 0


def q2_collect_event(now: datetime | None = None) -> dict:
    """Monday in America/New_York is the weekly crawl. Other days pass schedule.

    An empty event makes collect_handler return skipped except on Monday or
    inside an earnings window. The weekday CronJob therefore always passes a
    reason. Earnings-window days still need {"reason": "schedule"} so the
    handler can see the window; {"reason": "weekly"} would collect every day.
    """
    stamp = now or datetime.now(ZoneInfo(TIMEZONE))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=ZoneInfo(TIMEZONE))
    else:
        stamp = stamp.astimezone(ZoneInfo(TIMEZONE))
    if stamp.weekday() == 0:
        return {"reason": "weekly"}
    return {"reason": "schedule"}


def json_lake_event(name: str, now: datetime | None = None) -> dict:
    if name == Q2C_JOB:
        return q2_collect_event(now)
    return {}


class LakeJobContext:
    """Stub Lambda context. Remaining time matches the Job's active deadline.

    Q2C subtracts 20 seconds from get_remaining_time_in_millis and uses that as
    its crawl deadline. invoked_function_arn is the literal local, not an ARN.
    """

    def __init__(self, name: str, budget_seconds: int):
        self.function_name = f"local-{name}"
        self.memory_limit_in_mb = 1024
        self.invoked_function_arn = "local"
        self.aws_request_id = "local"
        self._remaining_ms = int(budget_seconds) * 1000

    def get_remaining_time_in_millis(self) -> int:
        return self._remaining_ms


def load_json_lake_handler(name: str, lake_dir: Path):
    """Import one pinned handler with LAKE_LOCAL_DIR set and cloud credentials gone."""
    os.environ.update(prepare_collect_env())
    _drop_cloud_credentials()
    os.environ["LOCAL_COLLECT"] = "1"
    os.environ["LAKE_LOCAL_DIR"] = str(lake_dir.resolve())
    scripts = str(REPO_ROOT / "services" / "data-jobs" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import local_collect  # type: ignore[import-not-found]

    local_collect.prepare_env(lake_dir)
    local_collect.install_import_path()
    module_name, handler_name = JSON_LAKE_HANDLERS[name]
    module = importlib.import_module(module_name)
    handler = getattr(module, handler_name)
    if not callable(handler):
        raise RuntimeError(f"{module_name}.{handler_name} is not callable")
    return handler


def run_json_lake_job(name: str, lake_dir: Path, now: datetime | None = None) -> int:
    """Run one JSON collector against the lake PVC. Nothing is uploaded.

    fund-profile calls fund_profile.handler({}). deep-dive-collect calls
    deep_dive.handler({}). q2-company-ir-collect calls company_ir.collect_handler
    and does not call extract_handler. A finished fund-profile or deep-dive
    marks dashboard-build pending. Q2C does not.
    """
    if name not in JSON_LAKE_BY_NAME:
        print(f"unknown collector {name}; try: invdash_collectors.py list", file=sys.stderr)
        return 2
    missing = missing_inputs(name)
    if missing:
        print(missing_inputs_message(name, missing), file=sys.stderr)
        return 1
    blocked = watchlist_block(name)
    if blocked:
        print(blocked, file=sys.stderr)
        return 1
    if seed.lake_overlaps_mirror(lake_dir):
        print(seed.mirror_overlap_message(), file=sys.stderr)
        return 1
    lake_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(lake_dir, 0o700)
    except OSError:
        pass
    spec = JSON_LAKE_BY_NAME[name]
    event = json_lake_event(name, now)
    context = LakeJobContext(name, spec.active_deadline_seconds)
    try:
        handler = load_json_lake_handler(name, lake_dir)
        result = handler(event, context)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - report and fail the Job
        print(f"{name} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        record_job_status(name, 1, "", "", None, lake_dir, job_id=spec.job_id)
        return 1
    status = result.get("status") if isinstance(result, dict) else None
    if name == Q2C_JOB and status in {"ok", "partial", "success"}:
        print(q2_collect_note(), file=sys.stderr)
    if status != "failed":
        mark_dashboard_pending(name, result, lake_dir)
    record_job_status(
        name,
        0,
        "",
        "",
        result if isinstance(result, dict) else None,
        lake_dir,
        job_id=spec.job_id,
    )
    json.dump({"collector": name, "result": result}, sys.stdout, default=str)
    sys.stdout.write("\n")
    return 0


def install_write_profile() -> None:
    missing = sync_blockers()
    if missing:
        raise SystemExit(sync_block_message(missing))
    home = Path(os.environ.get("HOME") or "/home/invdash")
    aws_dir = home / ".aws"
    aws_dir.mkdir(parents=True, exist_ok=True)
    rendered = render_write_profile(
        trust_anchor=os.environ["INVDASH_RA_TRUST_ANCHOR_ARN"],
        profile_arn=os.environ["INVDASH_RA_PROFILE_ARN"],
        role_arn=os.environ["INVDASH_WRITE_ROLE_ARN"],
    )
    path = aws_dir / "config"
    path.write_text(rendered)
    path.chmod(0o600)
    os.environ["AWS_PROFILE"] = WRITE_PROFILE
    os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
    os.environ.setdefault("AWS_DEFAULT_REGION", REGION)
    os.environ.pop("SCHEDULER_ROLE_ARN", None)


def cutover_open(env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    return (env.get("INVDASH_CUTOVER_GATE") or "").strip().lower() == "true"


def cutover_block_message() -> str:
    return (
        "invdash sync upload is off. The cutover gate is closed. AWS schedules are "
        "still on, and this cluster does not disable them. invdash-sync stays "
        "suspended. Local collector CronJobs write only to the kind lake and do "
        "not open the gate. The local Job Finished equivalent (dashboard-build pending "
        "marker and ticker-added) does not open the gate. A dry-run does not upload. "
        "See docs/invdash-collectors.md."
    )


def sync_bucket_block(env: dict | None = None) -> str | None:
    """Refuse the collector placeholder. Do not print the bucket value."""
    env = os.environ if env is None else env
    name = (env.get("LAKE_BUCKET") or env.get("INVDASH_BUCKET") or "").strip()
    if not name or name == "invdash-lake" or "/" in name or any(ch.isspace() for ch in name):
        return (
            "Set LAKE_BUCKET to the lake bucket name before syncing. "
            "The collector placeholder is not a sync destination."
        )
    return None


def publish_sync_env() -> None:
    if not os.environ.get("LAKE_BUCKET", "").strip() and os.environ.get("INVDASH_BUCKET", "").strip():
        os.environ["LAKE_BUCKET"] = os.environ["INVDASH_BUCKET"].strip()
    if not os.environ.get("HYBRIDO_MIRROR_DIR", "").strip():
        os.environ["HYBRIDO_MIRROR_DIR"] = str(seed.mirror_dir())


def run_status_feed(lake_dir: Path) -> int:
    """Rebuild serving/status.json on demand. Does not send job id STATUS."""
    if seed.lake_overlaps_mirror(lake_dir):
        print(seed.mirror_overlap_message(), file=sys.stderr)
        return 1
    lake_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(lake_dir, 0o700)
    except OSError:
        pass
    try:
        feed = publish_status(lake_dir, {})
    except Exception as exc:  # noqa: BLE001 - the dedicated Job should surface a failed rebuild
        print(f"status feed was not updated: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if not isinstance(feed, dict) or not isinstance(feed.get("jobs"), list):
        print("status feed was not updated", file=sys.stderr)
        return 1
    print(f"serving/status.json jobs={len(feed['jobs'])}")
    return 0


def run_sync(dry_run: bool, include_serving_json: bool = False) -> int:
    publish_sync_env()
    if not dry_run and not cutover_open():
        print(cutover_block_message(), file=sys.stderr)
        return 1
    lake = Path(os.environ.get("LAKE_DIR") or LAKE_MOUNT)
    if seed.lake_overlaps_mirror(lake):
        print(seed.mirror_overlap_message(), file=sys.stderr)
        return 1
    blocked = sync_bucket_block()
    if blocked:
        print(blocked, file=sys.stderr)
        return 1
    try:
        install_write_profile()
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not lake.is_dir():
        print(f"lake dir does not exist or is not a directory: {lake}", file=sys.stderr)
        return 1
    proc = subprocess.run(
        sync_argv(lake, dry_run, include_serving_json=include_serving_json),
        cwd=REPO_ROOT,
        check=False,
    )
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in {"-h", "--help"}:
        print(
            "usage: invdash_collectors.py list|render|job|run|run-one|status-feed|watchlist-check|"
            "dashboard-build|ticker-added|stock-payloads|fund-profile|deep-dive-collect|"
            "q2-company-ir-collect|sync|seed|ls",
            file=sys.stderr,
        )
        return 2
    command = argv[0]
    if command == "list":
        sys.stdout.write(catalog_text())
        return 0
    if command == "render":
        dest = Path(argv[1]) if len(argv) > 1 else Path("deploy/overlays/local/collectors")
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "workloads.yaml").write_text(render_workloads())
        (dest / "configmap.yaml").write_text(render_configmap())
        (dest / "pvc.yaml").write_text(render_pvc())
        (dest / "pv.yaml").write_text(render_pv())
        return 0
    if command == "job":
        rest = argv[1:]
        image = None
        if "--image" in rest:
            slot = rest.index("--image")
            if slot + 1 >= len(rest):
                print("usage: invdash_collectors.py job <name> [--image REF]", file=sys.stderr)
                return 2
            image = rest[slot + 1]
            rest = rest[:slot] + rest[slot + 2 :]
        if len(rest) != 1:
            print("usage: invdash_collectors.py job <name> [--image REF]", file=sys.stderr)
            return 2
        sys.stdout.write(render_job(rest[0], image=image))
        return 0
    if command == "run":
        if len(argv) != 2:
            print("usage: invdash_collectors.py run <name>", file=sys.stderr)
            return 2
        lake = Path(os.environ.get("LAKE_DIR") or LAKE_MOUNT)
        return run_chain(argv[1], lake)
    if command == "run-one":
        if len(argv) != 2:
            print("usage: invdash_collectors.py run-one <name>", file=sys.stderr)
            return 2
        lake = Path(os.environ.get("LAKE_DIR") or LAKE_MOUNT)
        return run_one(argv[1], lake)
    if command == "status-feed":
        if len(argv) != 1:
            print("usage: invdash_collectors.py status-feed", file=sys.stderr)
            return 2
        return run_status_feed(Path(os.environ.get("LAKE_DIR") or LAKE_MOUNT))
    if command == "watchlist-check":
        # Preflight for make collect. WATCHLIST_TICKERS comes from the ConfigMap.
        if len(argv) != 2:
            print("usage: invdash_collectors.py watchlist-check <name>", file=sys.stderr)
            return 2
        blocked = watchlist_block(argv[1], assume_no_prefs=True)
        if blocked:
            print(blocked, file=sys.stderr)
            return 1
        return 0
    if command == "dashboard-build":
        return run_dashboard_build(Path(os.environ.get("LAKE_DIR") or LAKE_MOUNT))
    if command == "ticker-added":
        return run_ticker_added(Path(os.environ.get("LAKE_DIR") or LAKE_MOUNT))
    if command == "stock-payloads":
        return run_stock_payloads(Path(os.environ.get("LAKE_DIR") or LAKE_MOUNT))
    if command in JSON_LAKE_BY_NAME:
        return run_json_lake_job(command, Path(os.environ.get("LAKE_DIR") or LAKE_MOUNT))
    if command == "sync":
        dry = "--dry-run" in argv[1:]
        include_json = "--include-serving-json" in argv[1:]
        return run_sync(dry, include_serving_json=include_json)
    if command == "seed":
        return seed.main()
    if command == "ls":
        lake = Path(os.environ.get("LAKE_DIR") or LAKE_MOUNT)
        sys.stdout.write(lake_summary(lake))
        return 0
    print(f"unknown command {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
