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

seed Job (one shot, read-only profile invdash-mirror-ro)
    -> download the 23 prefixes into the same directory

sync CronJob (profile invdash-hybrido-parquet-write)
    -> aws_signing_helper credential-process
    -> python services/data-jobs/scripts/sync_parquet_to_lake.py --lake-dir /var/lib/invdash/lake
```

The image is `localhost:5001/hcd-data-jobs`. Tilt builds it. `make images` builds the same Dockerfile as `hcd-data-jobs:ci` for the images CI job. The build downloads investor-dashboard at `INVDASH_REF`.

The default pin is `bc235075f00691979e77e5c077d8a0d4be153e8f`, investor-dashboard main after pull request 340. That commit only adds `python-dateutil>=2.9,<3` to the job requirements so pip does not backtrack. Collector names and entrypoints are unchanged. The same value is the `INVDASH_REF` default in the Makefile, `deploy/collectors/Dockerfile`, and `scripts/invdash_collectors.py`.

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

The sync cadence is not in the investor-dashboard contract. This repo runs it hourly at minute 40 on weekdays, after the :15 and :25 jobs in that hour, plus the manual targets below.

Follow-ups run once, in that order, in the same Job. A follow-up does not schedule its own follow-ups, so daily-prices runs release-day and then trend-metrics a single time. If release-day fails, trend-metrics still runs, and the Job exits non-zero.

`trend-metrics` and `q2-company-ir-extract` have no CronJob. Q2C stays on AWS. `q2-company-ir-extract` stays refused until `INVDASH_Q2_EXTRACT_ENABLED` is `true`. Leave that false while the AWS `job:Q2C?partial` rule still starts extract on Lambda. Both sides would write `curated/company_metrics/` otherwise.

Every CronJob is created with `suspend: true`. Local runs do not emit EventBridge `Job Finished`, so the hard cutover gate is not met. While AWS schedules are still on, a local cron would upsert the same yearly partitions. Leave the CronJobs suspended. This repo does not disable AWS schedules and does not set `disable_hybrido_collector_schedules`.

Cutover order, from the investor-dashboard runbook:

1. `make collect-seed` into `/var/lib/invdash/lake`. That path is not PelFi's mirror.
2. Stop here until local runs emit Job Finished events, or an equivalent trigger exists. They do not, today.
3. Disable the AWS Scheduler schedules in a later investor-dashboard deploy. That step is not wired here.
4. `make collect-sync` and, at that point, `make collect-sync-serving-json`.
5. Remove `suspend: true` from the CronJobs.

`INVDASH_CUTOVER_GATE` stays `false`. A real sync exits 1 before it calls `aws` while that value is false. A dry-run is still allowed. Setting the flag does not disable AWS schedules.

Ticker-added runs of q1-fundamentals, short-interest, backfill, sec-filings, and fund-filings stay on AWS. This cluster does not watch the prefs table. Set `WATCHLIST_TICKERS` so a scheduled run covers the watchlist.

Leave `SCHEDULER_ROLE_ARN` unset. The entrypoint removes it if it is present. release-day creates one-off `at()` schedules only when that variable is set.

## Storage

`deploy/overlays/local/collectors/pv.yaml` is a hostPath PersistentVolume at `/var/lib/invdash/lake` on the kind node (`type: DirectoryOrCreate`). The PVC `invdash-lake` in namespace `hcd` binds to it. Collectors, the seed Job, and the sync CronJob mount that claim at `/var/lib/invdash/lake`.

The path is inside the kind node. `kind delete cluster` removes it. To keep the lake on the Mac disk across cluster recreates, add an `extraMounts` entry to `deploy/local/kind-config.yaml` for the same path and recreate the cluster with `make cluster-down && make cluster-up`.

An init container chowns the mount to uid 65532 and sets the directory mode to `0700`. LocalLake creates new files at `0600` and new directories at `0700`. The main container has a read-only root filesystem. Home and `/tmp` are emptyDir volumes.

`LAKE_DIR` must not be the PelFi mirror directory. `make invdash-mirror` uses `INVDASH_MIRROR_DIR`, default `/Users/ram/invdash-mirror`. The collector ConfigMap sets `HYBRIDO_MIRROR_DIR` and `INVDASH_MIRROR_DIR` to that same path. The sync script refuses a lake directory that is that path or nested with it. The in-cluster lake stays `/var/lib/invdash/lake`.

## Image and Tilt

`tilt up` builds `localhost:5001/hcd-data-jobs` and applies `deploy/overlays/local`, including the CronJobs. Tilt gives that image its own tag (`localhost:5001/hcd-data-jobs:tilt-<hash>`) and passes `INVDASH_REF` as a build arg, so a new pin gives a new Tilt tag. Set the `INVDASH_REF` environment variable to override the default. Tilt does not push a `dev-<ref>` tag to the registry on port 5001. The first build clones investor-dashboard and compiles `aws_signing_helper`, so it needs network access to GitHub, the Go module proxy, and PyPI.

`make deploy` derives the image tag from `INVDASH_REF`: `localhost:5001/hcd-data-jobs:dev-<first 12 characters of INVDASH_REF>`. Changing the pin therefore gives a new tag, and pods that start afterwards run the new image. It always runs `docker build` with `--build-arg INVDASH_REF=...` (a warm layer cache makes that quick, and it picks up edits to the copied scripts). It never reuses an older `:dev` or `:ci` image. It loads the tag into the kind node with `kind load docker-image --name hcd`, rewrites the data-jobs image in the rendered overlay to that tag, and applies it with `kubectl --context kind-hcd`. `make deploy INVDASH_REF=<sha>` works without regenerating `deploy/overlays/local/collectors/workloads.yaml`. `make collect-render` writes the default tag into that file, and a test keeps it in step with the renderer.

```bash
make collect-list
make images          # CI tag hcd-data-jobs:ci, plus the facade and go-gcp images
make collect-list-image
make deploy          # build, kind-load dev-<ref>, and apply the overlay
```

`make collect-list` prints this repo's schedule catalog. `make collect-list-image` runs `python services/data-jobs/scripts/local_collect.py list` inside the CI image, which is the investor-dashboard entrypoint.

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

`make collect NAME=daily-prices` reads the image from `cronjob/invdash-sync` and starts a Job whose command is `python3 services/data-jobs/scripts/local_collect.py run daily-prices --lake-dir /var/lib/invdash/lake`. After `tilt up` that image is the Tilt tag. After `make deploy` it is `localhost:5001/hcd-data-jobs:dev-<ref>`. The same lookup is what `make collect-seed`, `make collect-sync-dry-run`, and the other `collect-*` job targets use. A missing `NAME` is the only case that stops before talking to the cluster.

`make collect NAME=trend-metrics` runs that one collector and does not chain a follow-up. A hand run calls `local_collect.py` directly, so it does not apply the wrapper's `INVDASH_Q2_EXTRACT_ENABLED` refusal. The suspended CronJob for the scheduled collectors still uses that wrapper. Leave the flag false while the AWS `job:Q2C?partial` rule is enabled.

`make collect-ls` prints a parquet count per allowlisted prefix. A zero count before the first successful collect is expected.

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
| `INVDASH_CUTOVER_GATE` | `false` until local runs emit Job Finished |
| `HYBRIDO_MIRROR_DIR` | `/Users/ram/invdash-mirror` |
| `WATCHLIST_TICKERS` | empty until you set every watchlist symbol, comma-separated |
| `LAKE_DIR` | `/var/lib/invdash/lake` |

An empty `WATCHLIST_TICKERS` is removed before the collector runs, and the handler then uses the prefs table. On this cluster the prefs table is the local emulator, so set the watchlist in the ConfigMap for a real collect.

Provider keys use `API_KEY_<NAME>` with hyphens turned into underscores: `API_KEY_ALPACA_KEY_ID`, `API_KEY_ALPACA_SECRET_KEY`, `API_KEY_FINNHUB`, `API_KEY_ALPHA_VANTAGE`, `API_KEY_MASSIVE`, `API_KEY_API_DATA_GOV`, `API_KEY_SAM_GOV`, `API_KEY_FRED`, `API_KEY_FINRA_CLIENT_ID`, `API_KEY_FINRA_CLIENT_SECRET`, `API_KEY_BLS`, `API_KEY_BEA`, `API_KEY_CENSUS`. `SEC_USER_AGENT` is required for `sec-filings`, `fund-filings`, and `q2-company-ir-extract`. Use a contact string the SEC accepts, for example a product name and an email address.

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

`make collect-secrets` also patches `WATCHLIST_TICKERS` on the ConfigMap when that variable is set. Apply the overlay first (`tilt up` or `kubectl --context kind-hcd apply -k deploy/overlays/local`) so the ConfigMap exists.

`local_collect` sets `LAKE_BUCKET` to `invdash-lake` when the variable is empty, so handlers that require a non-empty bucket can run. The filesystem client ignores that string. Sync rejects it. Before a real sync, set `INVDASH_BUCKET` in Secret `invdash-bucket-name`. The entrypoint copies that value to `LAKE_BUCKET` and does not print it.

## Seed

Run the seed once, before the first collector, so upserts see the rows already in the lake.

```bash
make collect-seed
```

The Job lists and downloads every object under the 23 prefixes into `/var/lib/invdash/lake`. That includes JSON sidecars such as the backfill state file, so a resumed backfill sees its checkpoint. It does not delete remote objects. It does not remove a local file that the listing omits. It does not download `serving/dashboard.json` or `curated/release_calendar`.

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
| `Roles Anywhere is not configured` | Expected until Secret `invdash-ra-cert` and Secret `invdash-ra-config` exist. No upload was attempted. |
| `invdash sync upload is off` | The cutover gate is closed. Local runs do not emit Job Finished. Leave the CronJobs suspended. |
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

AWS schedules stay enabled until a later investor-dashboard change sets `disable_hybrido_collector_schedules`. Do not apply Terraform from this repo for that flag. A local collect does not emit EventBridge `Job Finished`, so `dashboard-build` on AWS still depends on the AWS collectors until that gap is handled.

## What stays on AWS

`q2-company-ir-collect`, `q2-company-ir-serve`, `deep-dive-collect`, `fund-profile`, `dashboard-build`, and `status-feed` stay on AWS, along with `prefs_api`, `sms_notifier`, and `key_rotation_check`. This cluster does not run them and does not upload `serving/dashboard.json` or `curated/release_calendar`.
