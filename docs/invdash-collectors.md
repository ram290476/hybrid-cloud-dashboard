# Investor-dashboard collectors on Hybrido

The 16 Parquet collectors from [investor-dashboard#339](https://github.com/ram290476/investor-dashboard/pull/339) run on the local kind cluster `hcd`. They write the same object keys as files under `/var/lib/invdash/lake`. A separate sync CronJob uploads `*.parquet` from that directory. This page is the Hybrido side of that contract. The collector code itself stays in investor-dashboard.

`make invdash-mirror` is a different copy. It still fills `/Users/ram/invdash-mirror` for PelFi and it still uses profile `invdash-mirror-ro`. Nothing in this setup changes that command.

The collectors do not listen on a port. Host port 8080 stays the Tilt facade forward. See [local-ports.md](local-ports.md).

## Architecture

```
CronJob (America/New_York)
    -> data-jobs image
        -> python services/data-jobs/scripts/local_collect.py run <name> --lake-dir /var/lib/invdash/lake
        -> follow-up run, when the cadence table says so
    -> PVC invdash-lake mounted at /var/lib/invdash/lake
        -> kind node hostPath /var/lib/invdash/lake

Collector Job finishes
    -> pending marker in the lake: serving/dashboard-build/_debounce.json
    -> serving/status.json, one entry per Dash job id (local status feed)
dashboard-build CronJob (weekday batch)
    -> python /opt/hcd/invdash_collectors.py dashboard-build, publishes only when pending
ticker-added CronJob (every 10 minutes)
    -> compares WATCHLIST_TICKERS with the symbols already handled, runs the five
       ticker-added collectors once per new symbol

fund-profile CronJob (Monday 08:00, runs on local kind)
    -> fund_profile.handler({}) writes curated/fund_profile and raw/fund_profile on the lake
deep-dive-collect CronJob (Monday 08:00, runs on local kind)
    -> deep_dive.handler({}) writes curated/deep_dive on the lake
q2-company-ir-collect CronJob (weekdays 07:15, runs on local kind)
    -> company_ir.collect_handler, {"reason": "weekly"} on Monday and {"reason": "schedule"} otherwise
    -> writes raw/company_ir on the lake and does not run q2-company-ir-extract

seed Job (one shot, read-only profile invdash-mirror-ro)
    -> download the 23 prefixes into the same directory

sync CronJob (profile invdash-hybrido-parquet-write)
    -> aws_signing_helper credential-process
    -> python services/data-jobs/scripts/sync_parquet_to_lake.py --lake-dir /var/lib/invdash/lake
```

The image is `localhost:5001/hcd-data-jobs`. Tilt builds it. `make images` builds the same Dockerfile as `hcd-data-jobs:ci` for the images CI job, then runs `python3 -c "import invdash_collectors"` inside that image so a missing `/opt/hcd` script fails the build check. The build downloads investor-dashboard at `INVDASH_REF`. The Dockerfile copies `invdash_collectors.py` and every local script it imports, including `local_status_feed.py`, into `/opt/hcd`.

The default pin is `bc235075f00691979e77e5c077d8a0d4be153e8f`, investor-dashboard main after pull request 340. That commit only adds `python-dateutil>=2.9,<3` to the job requirements so pip does not backtrack. Collector names and entrypoints are unchanged. The same value is the `INVDASH_REF` default in the Makefile, `deploy/collectors/Dockerfile`, and `scripts/invdash_collectors.py`.

investor-dashboard `8db067a`, recorded through `61f6deab000fcf7d73a5039554292347760cdef8` in the [sync log](sync/investor-dashboard.md), adds `local_follow.py` and teaches `local_collect.py` to run the JSON jobs and to chain Job Finished with `--follow`. `sync_parquet_to_lake.py` gains `--include-json-jobs`. This image stays on the pin above, so `local_collect.py list` still returns 16 collectors and `aws_json_jobs_stay`. The kube-native Job Finished equivalent, the direct handler CronJobs, and the 23-prefix sync below are the counterparts this repo runs. They do not call those new flags. `INVDASH_REF` moves in a later change.

## Schedule

Times are America/New_York. Kubernetes CronJob `timeZone` is `America/New_York`. EventBridge `cron(minute hour ? * dow *)` becomes `minute hour * * dow`, with `MON-FRI` as `1-5` and `MON` as `1`. `rate(15 minutes)` becomes `*/15 * * * *`, including weekends, which is what a rate expression does.

| Collector | Job id | Kubernetes schedule | After a successful run |
| --- | --- | --- | --- |
| daily-prices | D4 | `45 16 * * 1-5` | release-day, then trend-metrics |
| hourly-prices | H1 | `5 10-16 * * 1-5` | |
| news-sentiment | H2 | `15 * * * 1-5` | |
| regulatory-feeds | H3 | `25 6-22 * * 1-5` | |
| gov-contracts | D5 | `45 17 * * 1-5` | |
| macro-daily | D1 | `0 7 * * 1-5` | trend-metrics |
| q1-fundamentals | Q1 | `30 8 * * 1` | |
| q2-company-ir-extract | Q2X | none | manual, and only after the AWS rule is disabled |
| short-interest | SHORT | `30 18 * * 1-5` | |
| options-daily | OPTIONS | `50 16 * * 1-5` | |
| backfill | BACKFILL | `*/15 * * * *` | release-day and trend-metrics when `batches > 0` |
| price-reconcile | RECONCILE | `15 19 * * 1-5` | release-day, then trend-metrics |
| release-day | M1 | `35 6 * * 1-5` | trend-metrics |
| sec-filings | SEC | `0 6 * * 1-5` | |
| fund-filings | FUND | `0 7 * * 1-5` | |
| trend-metrics | TREND | none | chained, as the rows above describe |
| sync | | `40 * * * 1-5` | |
| dashboard-build | DASHBOARD | `45 7,9,11,13,15,17,19,21 * * 1-5` | publishes when a finished collector left it pending |
| ticker-added | TICKER | `*/10 * * * *` | q1-fundamentals, short-interest, backfill, sec-filings, fund-filings, once per new symbol |
| status-feed | STATUS | on demand (`make collect-status`) | rewrites `serving/status.json` in the local lake |
| fund-profile | FUNDPROFILE | `0 8 * * 1` | marks dashboard-build pending and updates `serving/status.json`. Active deadline 120s |
| deep-dive-collect | DEEP | `0 8 * * 1` | marks dashboard-build pending and updates `serving/status.json`. Active deadline 300s |
| q2-company-ir-collect | Q2C | `15 7 * * 1-5` | no dashboard mark and no extract. Updates `serving/status.json`. Active deadline 1800s |

The sync cadence is not in the investor-dashboard contract. This repo runs it hourly at minute 40 on weekdays, after the :15 and :25 jobs in that hour, plus the manual targets below.

Follow-ups run once, in that order, in the same Job. A follow-up does not schedule its own follow-ups, so daily-prices runs release-day and then trend-metrics a single time. If release-day fails, trend-metrics still runs, and the Job exits non-zero.

`trend-metrics` and `q2-company-ir-extract` have no CronJob. `q2-company-ir-collect` has a local CronJob that only collects into the local lake. `q2-company-ir-extract` stays refused until `INVDASH_Q2_EXTRACT_ENABLED` is `true`. Leave that false while Dash's `job:Q2C?partial` rule still starts extract on Lambda. That rule matches a collect outcome of success or partial. A local Q2C run does not start extract in either case. Both sides would write `curated/company_metrics/` otherwise. Handle that AWS rule before extract is enabled here.

Local kind and AWS follow different rules. On the local overlay, every `invdash-*` CronJob except `invdash-sync` is `suspend: false`, including `ticker-added`. Local collector runs write the kind lake at `/var/lib/invdash/lake` and cost nothing on this cluster. `invdash-sync` stays `suspend: true`: it is the only job with AWS credentials, and it uploads Parquet to S3. `INVDASH_CUTOVER_GATE` stays `false`. AWS, Azure, and GCP overlays and Terraform are unchanged. This repo does not disable AWS schedules and does not set `disable_hybrido_collector_schedules`.

Local runs still do not publish EventBridge `Job Finished` events. The two things those events did on AWS, starting `dashboard-build` and the ticker-added runs, have a kube-native local equivalent. See [Local Job Finished equivalent](#local-job-finished-equivalent). The status feed, which also ran on those events, writes `serving/status.json` in the local lake after each finished collector. Nothing is published to AWS and the cutover gate stays closed.

Cutover order, from the investor-dashboard runbook:

1. `make collect-seed` into `/var/lib/invdash/lake`. That path is not PelFi's mirror.
2. The local Job Finished equivalent exists (see below). `INVDASH_CUTOVER_GATE` still stays `false` until the cutover itself is approved.
3. Disable the AWS Scheduler schedules in a later investor-dashboard deploy. That step is not wired here.
4. `make collect-sync` and, at that point, `make collect-sync-serving-json`.
5. Open the cutover gate and unsuspend `invdash-sync` only after AWS schedules are off. Local collector CronJobs already run on kind before that step.

`INVDASH_CUTOVER_GATE` stays `false`. A real sync exits 1 before it calls `aws` while that value is false. A dry-run is still allowed. Setting the flag does not disable AWS schedules.

Ticker-added runs of q1-fundamentals, short-interest, backfill, sec-filings, and fund-filings are started on this cluster by the `ticker-added` CronJob, which watches `WATCHLIST_TICKERS` and not the prefs table. Set `WATCHLIST_TICKERS` (see [Watchlist source](#watchlist-source)) so a scheduled run covers the watchlist.

Leave `SCHEDULER_ROLE_ARN` unset. The entrypoint removes it if it is present. release-day creates one-off `at()` schedules only when that variable is set.

## Storage

`deploy/overlays/local/collectors/pv.yaml` is a hostPath PersistentVolume at `/var/lib/invdash/lake` on the kind node (`type: DirectoryOrCreate`). The PVC `invdash-lake` in namespace `hcd` binds to it. Collectors, the seed Job, and the sync CronJob mount that claim at `/var/lib/invdash/lake`.

The path is inside the kind node. `kind delete cluster` removes it. To keep the lake on the Mac disk across cluster recreates, add an `extraMounts` entry to `deploy/local/kind-config.yaml` for the same path and recreate the cluster with `make cluster-down && make cluster-up`.

An init container chowns the mount to uid 65532 and sets the directory mode to `0700`. LocalLake creates new files at `0600` and new directories at `0700`. The main container has a read-only root filesystem. Home and `/tmp` are emptyDir volumes.

`LAKE_DIR` must not be the PelFi mirror directory. `make invdash-mirror` uses `INVDASH_MIRROR_DIR`, default `/Users/ram/invdash-mirror`. The collector ConfigMap sets `HYBRIDO_MIRROR_DIR` and `INVDASH_MIRROR_DIR` to that same path. The sync script refuses a lake directory that is that path or nested with it. The in-cluster lake stays `/var/lib/invdash/lake`.

## Image and Tilt

`tilt up` builds `localhost:5001/hcd-data-jobs` and applies `deploy/overlays/local`, including the CronJobs. Tilt renders that overlay, then fills ConfigMap `WATCHLIST_TICKERS` from the untracked local file described in [Watchlist source](#watchlist-source). Tilt gives that image its own tag (`localhost:5001/hcd-data-jobs:tilt-<hash>`) and passes `INVDASH_REF` as a build arg, so a new pin gives a new Tilt tag. Set the `INVDASH_REF` environment variable to override the default. Tilt does not push a `dev-<ref>` tag to the registry on port 5001. The first build clones investor-dashboard and compiles `aws_signing_helper`, so it needs network access to GitHub, the Go module proxy, and PyPI.

`make deploy` derives the image tag from `INVDASH_REF`: `localhost:5001/hcd-data-jobs:dev-<first 12 characters of INVDASH_REF>`. Changing the pin therefore gives a new tag, and pods that start afterwards run the new image. It always runs `docker build` with `--build-arg INVDASH_REF=...` (a warm layer cache makes that quick, and it picks up edits to the copied scripts). It never reuses an older `:dev` or `:ci` image. It loads the tag into the kind node with `kind load docker-image --name hcd`, rewrites the data-jobs image in the rendered overlay to that tag, and applies it with `kubectl --context kind-hcd`. `make deploy INVDASH_REF=<sha>` works without regenerating `deploy/overlays/local/collectors/workloads.yaml`. `make collect-render` writes the default tag into that file, and a test keeps it in step with the renderer.

```bash
make collect-list
make images          # CI tag hcd-data-jobs:ci, plus the facade and go-gcp images
make collect-list-image
make deploy          # build, kind-load dev-<ref>, and apply the overlay
```

`make collect-list` prints this repo's schedule catalog. `make collect-list-image` runs `python services/data-jobs/scripts/local_collect.py list` inside the CI image, which is the investor-dashboard entrypoint. `make images` also imports `invdash_collectors` from `/opt/hcd` in that image.

## Run one collector, seed, or sync

These targets pass `--context kind-hcd` on every kubectl call. The Mac's current context is often `orbstack`, which does not have these resources.

```bash
make collect-list
make collect NAME=daily-prices
make collect-seed
make collect-sync-dry-run
make collect-sync
make collect-ls
```

Every `kubectl` call in these targets passes `--context kind-hcd`. The host's current context is often a different cluster.

`make collect` with no `NAME` exits 1 and prints `usage: make collect NAME=daily-prices`. It does not run `make test`.

`make collect NAME=daily-prices` reads the image from `cronjob/invdash-sync` and starts a Job whose command is `python3 /opt/hcd/invdash_collectors.py run-one daily-prices`. After `tilt up` that image is the Tilt tag. After `make deploy` it is `localhost:5001/hcd-data-jobs:dev-<ref>`. The same lookup is what `make collect-seed`, `make collect-sync-dry-run`, and the other `collect-*` job targets use. A missing `NAME` is the only case that stops before talking to the cluster. `run-one` writes `serving/status.json` and does not chain follow-ups.

`make collect NAME=fund-profile`, `make collect NAME=deep-dive-collect`, and `make collect NAME=q2-company-ir-collect` use that same Job machinery. Their command is `invdash_collectors.py` with the job name, not `local_collect.py run`, because those three are not in the Parquet collector list. They still mount only the lake PVC. Each one updates `serving/status.json` when it finishes.

`make collect NAME=trend-metrics` runs that one collector and does not chain a follow-up. A hand run uses `run-one`, so it does not apply the wrapper's `INVDASH_Q2_EXTRACT_ENABLED` refusal. The local CronJob for the scheduled collectors still uses `run`, which does apply it. Leave the flag false while the AWS `job:Q2C?partial` rule is enabled.

`make collect-ls` prints a parquet count per allowlisted prefix. A zero count before the first successful collect is expected.

## Local Job Finished equivalent

On AWS, EventBridge starts `dashboard-build` after a list of jobs finish and starts five collectors when a ticker is added. Local runs have no event bus. These two local jobs do the same work with plain Kubernetes objects and files in the lake. Nothing is sent to AWS. On local kind those CronJobs run on their schedules.

### dashboard-build

AWS rules send `Job Finished` events to `dashboard-build` for D4, TREND, Q1, SHORT, OPTIONS, RECONCILE, H1, H2, H3, D5, M1, SEC, FUND, FUNDPROFILE, and BACKFILL when it completed a ticker. The handler does not build for each event. Inside its two-hour window an event only marks the dashboard pending in `serving/dashboard-build/_debounce.json`, and the weekday schedule publishes when that marker is set. A finished local `fund-profile` or `deep-dive-collect` marks that same file. `q2-company-ir-collect` does not. On AWS, `job:DEEP?partial` starts `q2-company-ir-serve` and `job:Q2C?partial` starts extract. Neither of those follow-ups runs on this cluster.

Locally:

1. When a collector run finishes successfully, in `make collect` follow-ups or the CronJobs (`run_chain` in `scripts/invdash_collectors.py`), and it is one of those jobs, the run writes the same marker: `pending: true`, the first `pending_since`, and `last_trigger`. A backfill counts only when `tickers_completed` is greater than zero. macro-daily has no AWS trigger of its own, and its trend-metrics follow-up does mark. A failed run marks nothing, and a failure to write the marker never fails the collector.
2. The `invdash-dashboard-build` CronJob runs `invdash_collectors.py dashboard-build` on the AWS weekday schedule (`45 7,9,11,13,15,17,19,21 * * 1-5`, America/New_York). It calls `dashboard_build.handler` with `{"source": "schedule"}` against `/var/lib/invdash/lake`, so it builds only when the marker is set, then clears the marker.
3. Output goes to `serving/dashboard.json`, `serving/chart_data/`, and `serving/dashboard-build/` in the local lake. The Parquet sync does not upload them, and `serving/dashboard.json` stays blocked unless `make collect-sync-serving-json` is run with the gate open. Hybrido reads bucket `hcd-serving`, so the UI still shows the last seed or dash-import until `make lake-publish` copies this snapshot into the local emulators. See [Lake publish](lake-publish.md).

Run it by hand with `make collect-dashboard-build`. The build reads the watchlist the same way the collectors do. Set `WATCHLIST_TICKERS` first, or it exits 1 with the watchlist message. Then, with the emulator port forwards up on context `kind-hcd`, run `make lake-publish`.

### ticker-added

AWS publishes one `TickerAdded` event per new watchlist symbol, and q1-fundamentals, short-interest, backfill, sec-filings, and fund-filings start on it. This cluster has no prefs table to watch, so the watchlist is the ConfigMap value `WATCHLIST_TICKERS`.

The `invdash-ticker-added` CronJob runs `invdash_collectors.py ticker-added` every 10 minutes:

- It compares `WATCHLIST_TICKERS` with the symbols recorded in `_hybrido/watchlist-seen.json` in the lake.
- The first run records the current list as the baseline and starts nothing, so turning this on does not re-collect the whole watchlist. Scheduled collectors cover those symbols.
- For each new symbol it runs the five collectors with the event `{"detail-type": "TickerAdded", "detail": {"ticker": "<SYMBOL>"}}`, the shape `prefs_api` publishes. Finished collectors mark `dashboard-build` pending like any other run.
- A symbol is recorded only after all five finished, so a failure (including a missing `API_KEY_*` or `SEC_USER_AGENT`) is retried on the next run. Collectors upsert, so a retry is safe.
- An empty `WATCHLIST_TICKERS` with no prefs access exits 1 with the watchlist message. With prefs access there is no local list to compare, so it starts nothing and says so.

Run it by hand with `make collect-ticker-added`. Patch the list with `make collect-secrets`, which updates the ConfigMap.

### stock-payloads

`make collect-stock-payloads` builds per-stock serving JSON on the lake for every `WATCHLIST_TICKERS` symbol. It calls the pinned investor-dashboard builders (`company_ir.run_serve`, which attaches `deep_dive`, and `dashboard_build.publish_fund_documents`). It does not collect from the network and it does not upload. Chart files stay with `make collect-dashboard-build`. The run order, the lake prefixes, and the still-open publisher from #114 are in [stock-payloads.md](stock-payloads.md).

The CronJob `invdash-stock-payloads` runs on local kind (`suspend: false`, `15 8 * * 1`, America/New_York). An empty `WATCHLIST_TICKERS` exits 1 even when AWS credentials are present. This job does not scan the prefs table.

### status feed

On AWS, `status-feed` rebuilds `serving/status.json` from every `Job Finished` detail (`job`, outcome, failed sources, and the handler fields the event copies). Local runs have no event bus. After each collector in `run`, `run-one`, and ticker-added follow-ups, after `dashboard-build` and `stock-payloads`, and after `fund-profile`, `deep-dive-collect`, and `q2-company-ir-collect`, the runner builds that same detail from the `job_finished` log line and the result JSON, then calls `update_feed` on the lake directory. A status-feed error is logged and the collector Job still exits with the collector's code.

The file has one entry per Dash job id. The keys and value types match `app/status_feed.py` at the `INVDASH_REF` pin. `FUNDPROFILE` and `Q2C` are rows in that feed. `DEEP` is not, so a finished deep-dive run still rewrites the file and refreshes `next_run` without adding a row. Job id `STATUS` does not update the file, the same guard as the Lambda. `make collect-status` (the same Job as `make collect NAME=status-feed`) rebuilds the file in place, refreshing `next_run` and leaving entries already recorded. There is no status-feed CronJob. `make lake-publish` copies `serving/status.json` into the local `hcd-serving` emulators when the lake has it. The command does not upload to AWS.

### fund-profile, deep-dive-collect, and q2-company-ir-collect

These three are the JSON collectors `local_collect.py` lists under `AWS_JSON_JOBS`. The handlers work against a directory when `LAKE_LOCAL_DIR` is set, so the local jobs call them directly instead of `local_collect.py run`. Each local CronJob is `suspend: false`. `make collect NAME=fund-profile`, `make collect NAME=deep-dive-collect`, and `make collect NAME=q2-company-ir-collect` still run one Job from the same manifests. The container mounts PVC `invdash-lake` at `/var/lib/invdash/lake` and sets `LAKE_LOCAL_DIR` to that path before the handler runs. The pod has no AWS credentials, no `invdash-ra-cert`, and no S3 call. Any credentials present in the process are dropped before the import.

| Job | Schedule (America/New_York) | Handler | Active deadline |
| --- | --- | --- | --- |
| `invdash-fund-profile` | `0 8 * * 1` | `fund_profile.handler({})` | 120s |
| `invdash-deep-dive-collect` | `0 8 * * 1` | `deep_dive.handler({})` | 300s |
| `invdash-q2-company-ir-collect` | `15 7 * * 1-5` | `company_ir.collect_handler` | 1800s |

The stub context `get_remaining_time_in_millis()` returns that deadline in milliseconds. Q2C turns it into the crawl deadline by subtracting 20 seconds. On Monday the Q2C event is `{"reason": "weekly"}`. On every other day it is `{"reason": "schedule"}`, so an earnings window can still collect and a plain weekday does not force a weekly crawl. An empty event returns `skipped` except on Monday or inside an earnings window.

Q2C calls `collect_handler` only. It does not call `extract_handler`. `INVDASH_Q2_EXTRACT_ENABLED` stays `false`. When the collect status is `ok` or `partial`, the log says Dash's `job:Q2C?partial` rule must be handled before extract is enabled. That rule starts extract on AWS for success and partial. A failed or skipped collect does not.

`SEC_USER_AGENT` is required for `q2-company-ir-collect`. A missing value exits 1 with the same missing-inputs message as `sec-filings`, before the handler is imported. `fund-profile` and `deep-dive-collect` do not need it. `deep-dive-collect` and `q2-company-ir-collect` read the watchlist and refuse an empty `WATCHLIST_TICKERS` even when AWS credentials are present, because they do not scan the prefs table. `fund-profile` reads `curated/fund_universe/fund_map.json` from the lake and does not read the watchlist.

A finished `fund-profile` or `deep-dive-collect` marks `dashboard-build` pending. A finished `q2-company-ir-collect` does not.

`raw/company_ir` starts empty on a fresh local lake. The Parquet seed does not download `raw/`. Filling that prefix is the optional raw seed ([#122](https://github.com/ram290476/hybrid-cloud-dashboard/issues/122)). Until then, Q2C writes only the documents it collects into `raw/company_ir/` on the lake PVC. Those files are not uploaded.

A finished run of any of the three also updates `serving/status.json`. `FUNDPROFILE` and `Q2C` get an entry. `DEEP` refreshes the file. A failure to write that file does not fail the Job.

## Configuration

Non-secret values are ConfigMap `invdash-collector-config`:

| Key | Value |
| --- | --- |
| `OPTIONS_ENABLED` | `true` (matches `enable_options_daily`) |
| `MAX_USER_TICKERS` | `25` |
| `BACKFILL_YEARS` | `5` |
| `BACKFILL_BATCH_DAYS` | `90` |
| `BACKFILL_MAX_BATCHES` | `5` |
| `AWS_DEFAULT_REGION` | `us-west-1` |
| `AWS_EC2_METADATA_DISABLED` | `true` |
| `INVDASH_Q2_EXTRACT_ENABLED` | `false` |
| `INVDASH_CUTOVER_GATE` | `false` until the cutover is approved. The local Job Finished equivalent does not change it |
| `HYBRIDO_MIRROR_DIR` | `/Users/ram/invdash-mirror` |
| `WATCHLIST_TICKERS` | empty in the committed ConfigMap. Tilt and `make deploy` fill it from an untracked local file |
| `LAKE_DIR` | `/var/lib/invdash/lake` |

### Watchlist source

On AWS the collectors read the watchlist from the DynamoDB prefs table. A pod on this cluster has no AWS credentials and no prefs table, so the watchlist comes from `WATCHLIST_TICKERS` instead. With `LOCAL_COLLECT=1` (which `local_collect.py` sets), a non-empty value is the whole user-ticker input. The base tickers and index proxies are still added, the same as on Lambda.

The committed ConfigMap keeps `WATCHLIST_TICKERS` empty so a personal watchlist is not committed to this public repo. Tilt, `make deploy`, and `make cluster-up` read an untracked local file and write that value into ConfigMap `invdash-collector-config` on every apply, so a Tilt reload does not clear the list.

Read order:

1. `WATCHLIST_TICKERS` in the process environment, when it is non-empty
2. `INVDASH_COLLECTORS_ENV`, otherwise `~/.config/invdash-collectors.env`
3. The gitignored overlay file `deploy/overlays/local/collectors/watchlist.local` (either `WATCHLIST_TICKERS=AAA,BBB` or a comma-separated line)
4. Empty default, which makes the watchlist jobs refuse to start

```bash
# in ~/.config/invdash-collectors.env (or the environment)
WATCHLIST_TICKERS=AAA,BBB,CCC     # comma-separated symbols, no secrets

tilt up
# or: make deploy
# or: make cluster-up
```

`make collect-secrets` still patches the same ConfigMap key and prints `configmap invdash-collector-config key: WATCHLIST_TICKERS`, never the symbols. A later Tilt reload puts back whatever the untracked file currently holds. Keep the list in that file. `make collect-secrets` warns on stderr, and still creates the Secrets, when `WATCHLIST_TICKERS` is not set.

Jobs that read the watchlist are `daily-prices`, `hourly-prices`, `news-sentiment`, `regulatory-feeds`, `options-daily`, `price-reconcile`, `release-day`, `sec-filings`, `short-interest`, `fund-filings`, `trend-metrics`, `dashboard-build`, `ticker-added`, `stock-payloads`, `deep-dive-collect`, and `q2-company-ir-collect`. `macro-daily`, `q1-fundamentals`, `gov-contracts`, `backfill`, `q2-company-ir-extract`, and `fund-profile` do not. `stock-payloads`, `deep-dive-collect`, and `q2-company-ir-collect` are stricter than the others: an empty `WATCHLIST_TICKERS` exits 1 even when AWS credentials are present, and they never scan the prefs table.

An empty `WATCHLIST_TICKERS` with no prefs access is an error for those jobs, not a silent fallback. Each one exits 1 before it starts any collector and prints:

```
invdash collect daily-prices needs a watchlist. WATCHLIST_TICKERS is empty and this run has no prefs access (no AWS credentials), ...
```

- CronJobs and the follow-ups they chain run the check in `scripts/invdash_collectors.py`. A follow-up such as the `trend-metrics` that follows `macro-daily` is checked too.
- `make collect NAME=<job>` reads `WATCHLIST_TICKERS` from the ConfigMap and runs the same check on your Mac before it creates the Job, so a bad run never reaches the cluster. It ignores your Mac's own AWS credentials, because the Job pod has none.
- Prefs access means AWS credentials are present in the process (`AWS_ACCESS_KEY_ID` with `AWS_SECRET_ACCESS_KEY`, `AWS_PROFILE`, a web identity token file, or container credentials). With them, an empty value is dropped before the collector runs and the handler scans the prefs table, as it does on Lambda. The manifests in this repo set none of those, so on this cluster the watchlist is always required.

Provider keys use `API_KEY_<NAME>` with hyphens turned into underscores: `API_KEY_ALPACA_KEY_ID`, `API_KEY_ALPACA_SECRET_KEY`, `API_KEY_FINNHUB`, `API_KEY_ALPHA_VANTAGE`, `API_KEY_MASSIVE`, `API_KEY_API_DATA_GOV`, `API_KEY_SAM_GOV`, `API_KEY_FRED`, `API_KEY_FINRA_CLIENT_ID`, `API_KEY_FINRA_CLIENT_SECRET`, `API_KEY_BLS`, `API_KEY_BEA`, `API_KEY_CENSUS`. `SEC_USER_AGENT` is required for `sec-filings`, `fund-filings`, `q2-company-ir-extract`, and `q2-company-ir-collect`. Use a contact string the SEC accepts, for example a product name and an email address.

Those values, the bucket name, and the Roles Anywhere ARNs are Secrets created on the Mac. The repo has `deploy/collectors/secret.example.yaml` and `deploy/collectors/collectors.env.example` with `REPLACE_ME` and blank lines. Kustomize does not apply the example.

```bash
cp deploy/collectors/collectors.env.example ~/.config/invdash-collectors.env
chmod 600 ~/.config/invdash-collectors.env
# fill the values, then:
make collect-secrets
```

`make collect-secrets` reads `~/.config/invdash-collectors.env` (or `INVDASH_COLLECTORS_ENV`) and the environment. It prints secret names and key names. It does not print values. On a Mac it also reads Keychain items when the env var is empty:

| Secret | Keys | Mac source |
| --- | --- | --- |
| `invdash-collector-keys` | `API_KEY_*`, `SEC_USER_AGENT` | env, or Keychain account `invdash`, service `invdash-collector-<ENV_NAME>` |
| `invdash-bucket-name` | `INVDASH_BUCKET` | env |
| `invdash-ra-config` | `INVDASH_RA_TRUST_ANCHOR_ARN`, `INVDASH_RA_PROFILE_ARN`, `INVDASH_WRITE_ROLE_ARN` | env. All three together |
| `invdash-ra-cert` | `certificate`, `private-key` | `INVDASH_RA_CERT_FILE` and `INVDASH_RA_KEY_FILE` |
| `invdash-mirror-ro` | `access-key-id`, `secret-access-key` | env `INVDASH_MIRROR_ACCESS_KEY_ID` and `INVDASH_MIRROR_SECRET_ACCESS_KEY`, or the Keychain items `make invdash-mirror` already uses |

Keychain examples, with placeholders:

```bash
security add-generic-password -a invdash -s invdash-collector-API_KEY_FRED -w '<key>' -U
security add-generic-password -a invdash-mirror-ro -s invdash-mirror-access-key-id -w '<ACCESS_KEY_ID>' -U
security add-generic-password -a invdash-mirror-ro -s invdash-mirror-secret-access-key -w '<SECRET_ACCESS_KEY>' -U
```

`make collect-secrets` also patches `WATCHLIST_TICKERS` on the ConfigMap when that variable is set. Apply the overlay first (`tilt up`, `make deploy`, or `make cluster-up`) so the ConfigMap exists. Prefer keeping the list in `~/.config/invdash-collectors.env` so the next Tilt reload restores it.

`local_collect` sets `LAKE_BUCKET` to `invdash-lake` when the variable is empty, so handlers that require a non-empty bucket can run. The filesystem client ignores that string. Sync rejects it. Before a real sync, set `INVDASH_BUCKET` in Secret `invdash-bucket-name`. The entrypoint copies that value to `LAKE_BUCKET` and does not print it.

## Seed

Run the seed once, before the first collector, so upserts see the rows already in the lake.

```bash
make collect-seed
```

The Job lists and downloads every object under the 23 prefixes into `/var/lib/invdash/lake`. That includes JSON sidecars such as the backfill state file, so a resumed backfill sees its checkpoint. It does not delete remote objects. It does not remove a local file that the listing omits. It does not download `serving/dashboard.json` or `curated/release_calendar`.

Each downloaded file's modification time is that object's LastModified. The time is set on the partial file before the rename into place. A later seed does not download a file whose size already matches; it only corrects that modification time. A different size is downloaded again. After a seed, `make collect-sync-dry-run` reports `update=0` for those unchanged files. A file a local collector wrote afterwards still shows up as create or update.

The profile is `invdash-mirror-ro`, the same read-only profile as `make invdash-mirror`. The seed does not use `invdash-hybrido-parquet-write`. The destination is the lake volume, not `/Users/ram/invdash-mirror`.

`INVDASH_BUCKET` is required. The Job exits non-zero, before any download, when the bucket or the read-only Secret is missing.

## Sync and Roles Anywhere

```bash
make collect-sync-dry-run
make collect-sync
make collect-sync-serving-json
```

Dry-run is the investor-dashboard command with `--dry-run`. It lists objects and does not put them. The real sync is the same command without `--dry-run`, and the wrapper refuses it while `INVDASH_CUTOVER_GATE` is `false`. The wrapper never passes `--delete`. The upstream script uploads Parquet with `--sse AES256`, `--content-type application/vnd.apache.parquet`, `--exclude *`, `--include *.parquet`, and profile `invdash-hybrido-parquet-write`.

`--include-serving-json` is off on the CronJob and on `make collect-sync`. `make collect-sync-serving-json` passes it, and that Job still stops at the cutover gate. When the gate is open the flag uploads only `serving/filings/<T>.json`, `serving/fundamentals_quarterly.json`, `serving/trend_metrics/latest/<T>.json`, and `curated/release_calendar/upcoming.json`, each with content-type `application/json`. `serving/dashboard.json` is never uploaded. The collector module's notes still say some of those JSON files stay local; the sync script and the runbook are the ones this repo follows.

That profile is rendered at start into the container home, mode `0600`:

```
[profile invdash-hybrido-parquet-write]
region = us-west-1
credential_process = /usr/local/bin/aws_signing_helper credential-process --certificate /var/run/invdash-ra/certificate --private-key /var/run/invdash-ra/private-key --trust-anchor-arn <INVDASH_RA_TRUST_ANCHOR_ARN> --profile-arn <INVDASH_RA_PROFILE_ARN> --role-arn <INVDASH_WRITE_ROLE_ARN>
```

The certificate and private key come from Secret `invdash-ra-cert`. The three ARNs come from Secret `invdash-ra-config`. None of those values are in git.

Until the certificate and the trust anchor exist, which is the current state, the sync command exits 1 before it calls `aws`. The message names the missing Secret keys and env vars and points back at this page. The hourly CronJob does the same thing until the Secret is created. `backoffLimit` is 1, so a missing cert does not retry inside the Job.

The sync script in the pinned investor-dashboard commit names the destination bucket itself. This repo does not pass `INVDASH_BUCKET` into that script and does not store the bucket name. `INVDASH_BUCKET` is for the seed.

The write principal is only on the sync Pod. Collector Pods do not mount the certificate. The seed Pod mounts `invdash-mirror-ro` and does not mount the certificate.

## Verify Parquet locally

After a collect:

```bash
make collect-ls
kubectl --context kind-hcd -n hcd logs job/invdash-manual-daily-prices
```

On the kind node the files are under `/var/lib/invdash/lake`, for example `curated/prices_daily/ticker=<T>/year=<YYYY>/prices.parquet`. A local run also writes `curated/ingestion_runs/year=<YYYY>/month=<MM>/<run_id>.parquet`.

From a machine with the lake directory and `pyarrow`:

```bash
python3 -c 'import pyarrow.parquet as pq; print(pq.read_schema("/var/lib/invdash/lake/curated/prices_daily/ticker=TSLA/year=2026/prices.parquet"))'
```

Replace the path with a file `make collect-ls` showed. Schema parity with the lake is what investor-dashboard's tests cover. The known company-metrics gaps (NVIDIA through the July 26 quarter, Marvell through the August 1 quarter, missing diluted EPS at fiscal year end, Amazon gross profit in companyfacts through 2009, QuantumScape with no revenue series) are not regressions.

Then:

```bash
make collect-sync-dry-run
```

A dry-run prints `create`, `update`, or `skip` and does not put objects. Run `make collect-sync` only after that output looks right.

## Troubleshooting

| What you see | What to do |
| --- | --- |
| `missing API_KEY_...` or `SEC_USER_AGENT` | Run `make collect-secrets` after the env file or Keychain items exist. The message lists env names, not values. |
| `invdash collect <name> needs a watchlist` | `WATCHLIST_TICKERS` is empty and this cluster has no prefs access. Set it in `~/.config/invdash-collectors.env` and rerun `tilt up` or `make deploy`. `make collect-secrets` still patches the ConfigMap. See [Watchlist source](#watchlist-source). |
| `Roles Anywhere is not configured` | Expected until Secret `invdash-ra-cert` and Secret `invdash-ra-config` exist. No upload was attempted. |
| `invdash sync upload is off` | The cutover gate is closed. AWS schedules are still on. Leave `invdash-sync` suspended. |
| `Set LAKE_BUCKET to the lake bucket name` | `INVDASH_BUCKET` is missing, or it is still the collector placeholder. Put the real name in Secret `invdash-bucket-name`. |
| `lake dir overlaps the PelFi mirror` | `LAKE_DIR` is the mirror directory or nested with it. Keep the lake at `/var/lib/invdash/lake`. |
| `the read-only download is not configured` | The seed needs Secret `invdash-mirror-ro` and Secret `invdash-bucket-name`. Use the same Keychain items as `make invdash-mirror`. |
| `q2-company-ir-extract is not scheduled` | Leave it that way until the AWS `job:Q2C?partial` rule is disabled, then set `INVDASH_Q2_EXTRACT_ENABLED` to `true`. |
| CronJob pods stay `CreateContainerConfigError` | A required Secret was marked optional in the manifest, so this should be rare. `kubectl --context kind-hcd -n hcd describe pod` names a missing key. |
| PVC `invdash-lake` is Pending | The PV is cluster-scoped and is applied from `deploy/overlays/local/collectors/pv.yaml`. Re-apply the overlay. The kind node must allow hostPath. |
| Collector writes `Permission denied` on the lake | The init container `lake-perms` should chown the mount to uid 65532. Check that container's logs. |
| Job failed and the handler error is an HTTP 401 or 403 | The `API_KEY_*` value for that collector is missing or stale. Update the Secret and rerun `make collect NAME=<name>`. |
| `unknown collector` | `make collect-list` prints the names. |
| Sync dry-run fails after the preflight | The profile rendered, and `aws` returned an error. The usual causes are a cert that does not match the trust anchor, a clock skew, or a role that cannot list the prefix. The collector logs do not include the ARN values. |
| `make collect` talks to the wrong cluster | The targets pass `--context kind-hcd`. If kubectl still misses the CronJob, the cluster is not the kind cluster named `hcd`. Run `tilt up` or `make deploy` against that cluster. |
| Image pull `ErrImageNeverPull` or `ImagePullBackOff` for `localhost:5001/hcd-data-jobs:dev-<ref>` | The manual Job is using a tag the cluster does not have. After Tilt, run `make collect` again so it copies the `tilt-<hash>` tag from `cronjob/invdash-sync`. After a manifest apply, run `make deploy`, which builds and `kind load`s the `dev-<ref>` tag into cluster `hcd`. |

AWS schedules stay enabled until a later investor-dashboard change sets `disable_hybrido_collector_schedules`. Do not apply Terraform from this repo for that flag. A local collect does not emit EventBridge `Job Finished`, so `dashboard-build` on AWS still depends on the AWS collectors. The local `dashboard-build` stand-in (see Local Job Finished equivalent) builds only into the local lake.

## What stays on AWS

`q2-company-ir-serve` and the AWS `status-feed` Lambda stay on AWS, along with `prefs_api`, `sms_notifier`, and `key_rotation_check`. `fund-profile`, `deep-dive-collect`, and `q2-company-ir-collect` have local CronJobs that run on kind and write only to the lake PVC, including `serving/status.json`. They do not upload, and the AWS schedules for those three stay on until a later cutover. `q2-company-ir-extract` stays refused while Dash's `job:Q2C?partial` rule is enabled. The local `dashboard-build` writes `serving/dashboard.json` and `serving/chart_data/` into the local lake. The local status feed writes `serving/status.json` after each finished collector. The Parquet sync does not upload them. `make lake-publish` copies that lake snapshot, including `serving/status.json`, into the local `hcd-serving` emulators only. It does not upload to AWS and it leaves the cutover gate closed. `serving/stock/<T>.json` is still built by `make collect-stock-payloads` from files already on the lake, not by the sync.
