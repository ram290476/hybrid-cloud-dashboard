# Lake publish

`make lake-publish` copies serving outputs from the local lake into the three local object stores used by the kind + Tilt stack: fake-gcs (Go / GCP), SeaweedFS (Python / AWS), and Azurite (.NET / Azure). The script is [`scripts/lake-publish.py`](../scripts/lake-publish.py).

The lake is PV `invdash-lake` in namespace `hcd`, hostPath `/var/lib/invdash/lake` on the kind node. `invdash-dashboard-build` writes `serving/dashboard.json` and `serving/chart_data/` there. The frontend, the facade, and the three backends read bucket `hcd-serving` only, and they read charts at `serving/chart/<T>.json`. Nothing else was copying the lake into that bucket, so the screens kept the last `make local-seed` or `make dash-import` snapshot.

Uploads go only to the same local emulator endpoints as `make dash-import`. The script refuses an endpoint whose host looks like AWS, GCS, or Azure. It does not read cloud credentials, and it does not change `INVDASH_CUTOVER_GATE`, `invdash-sync`, CronJob suspension, or `WATCHLIST_TICKERS`.

## Run order

kubectl context is **`kind-hcd`**. The lake PVC and the backends are in namespace **`hcd`**. The emulators are in namespace `hcd-deps`. Local collector CronJobs run on kind. `invdash-sync` stays suspended. `make lake-publish` is still a manual step after the lake has serving files.

1. Fill the lake. `make collect-seed` downloads the Parquet allowlist. For a fresher day, run the collectors that feed the dashboard, still by hand: `daily-prices`, `hourly-prices`, `news-sentiment`, `regulatory-feeds`, `gov-contracts`, `macro-daily`, `q1-fundamentals`, `short-interest`, `options-daily`, `backfill`, `price-reconcile`, `release-day`, `sec-filings`, and `fund-filings`. `make collect NAME=daily-prices` is the form. `trend-metrics` runs as a follow-up of the jobs that chain it. A finished trigger job writes `serving/dashboard-build/_debounce.json`. The seed allowlist does not include `serving/dashboard.json` or `serving/chart_data/`.
2. Build the serving files. `make collect-dashboard-build` runs CronJob `invdash-dashboard-build`. It writes `serving/dashboard.json`, `serving/chart_data/<T>.json`, and, when the fund inputs are present, `serving/funds/<T>.json` under `/var/lib/invdash/lake`. It does not write `serving/stock/<T>.json`.
3. Forward the emulators. `make pf-emulators` already passes `--context kind-hcd` and forwards the Services in namespace `hcd-deps`. Ports **9000** (SeaweedFS), **4443** (fake-gcs), and **10000** (Azurite) need to be listening. See [`docs/local-ports.md`](local-ports.md).
4. Publish. The lake path is inside the kind node unless `deploy/local/kind-config.yaml` bind-mounts it onto the Mac.

```bash
# context kind-hcd, namespace hcd, node hcd-control-plane
mkdir -p "$HOME/invdash-lake"
docker cp hcd-control-plane:/var/lib/invdash/lake/serving "$HOME/invdash-lake/serving"
LAKE_DIR="$HOME/invdash-lake" make lake-publish
```

When `/var/lib/invdash/lake/serving/dashboard.json` is already visible on the machine that runs make, `LAKE_DIR` can stay unset:

```bash
make lake-publish
```

`LAKE_DIR` defaults to `/var/lib/invdash/lake`. `GCS_EMULATOR_HOST`, `S3_ENDPOINT`, and `AZURE_BLOB_ENDPOINT` override the local addresses the same way `make local-seed` does. Leave them unset when the port forwards are on the default ports. The buckets default to `hcd-serving`.

A successful run prints a source count, then one line per store:

```text
read N objects from the local lake (chart=X stock=Y funds=Z)
published N objects into fake-gcs
published N objects into seaweedfs
published N objects into azurite
```

The count includes `serving/_publish.json`. The three publishes are attempted even if one fails. If any store fails, the command exits non-zero and names the failures.

If `serving/dashboard.json` or `serving/chart_data/<T>.json` is missing, or a chart file has no `price_history` array, the script exits before it writes. The message names `invdash-dashboard-build` (`make collect-dashboard-build`).

## What is copied

Bytes are copied as stored. The script renames keys and does not reshape the JSON. `dashboard-build` writes chart documents with `price_history` (each bar has `date` and `close`; `adj_close` is present when it differs from `close`). The UI reads `price_history` from `GET /api/v1/chart/<T>`, which is `serving/chart/<T>.json`. The contract fixture's `bars` field is a different shape and is rejected.

| Lake file | `hcd-serving` key | When |
| --- | --- | --- |
| `serving/dashboard.json` | `serving/dashboard.json` | required |
| `serving/chart_data/<T>.json` | `serving/chart/<T>.json` | required, at least one ticker |
| `serving/status.json` | `serving/status.json` | copied when the local status feed has written it (`make collect` or `make collect-status`) |
| `serving/stock/<T>.json` | `serving/stock/<T>.json` | copied when the file is already in the lake |
| `serving/funds/<T>.json` | `serving/funds/<T>.json` | copied when `dashboard-build` wrote it |
| `serving/_publish.json` | `serving/_publish.json` | written by this command |

`serving/dashboard.json` must be a JSON object with `tickers` and `generated_at`. Each chart file must be a JSON object with a `price_history` array.

Skipped, even under `serving/`:

- `*.gz` siblings from `write_json_and_gzip`
- parquet files and any `parquet` path segment
- nested keys such as `serving/chart_data/nested/<T>.json`
- keys that contain `_lease` or `_debounce`, including `serving/dashboard-build/`
- `serving/trend_metrics/`, `serving/managers/`, `serving/filings/`, and every `curated/` prefix

`serving/_publish.json` records the copy:

```json
{"source":"lake-publish","origin":"invdash-lake","at":"2026-12-06T21:00:00Z"}
```

`make dash-import` writes `serving/_import.json` with `"source":"dash-import"` instead. The two markers can sit side by side. This command does not delete objects it does not publish, so an older `serving/stock/<T>.json` from `make dash-import` or `make local-seed` stays until something replaces it.

## After a SeaweedFS restart

SeaweedFS keeps `hcd-serving` on an emptyDir. A Tilt restart or a pod recreate wipes that bucket. fake-gcs and Azurite keep their files on the kind node, and the facade can still serve the Python backend, so the UI goes back to whatever SeaweedFS has after the restart (nothing, until the next seed).

Restart the port forwards, then run `make lake-publish` again. The lake on PV `invdash-lake` is still there, so you do not need to re-run the collectors unless the kind node disk was removed (`kind delete cluster` deletes the hostPath). `make local-seed` is still what fills DynamoDB prefs and the sample stock objects. Run it when those are gone, then `make lake-publish` so the dashboard and charts come from the lake again.

## What the screens still will not show from the lake

`invdash-dashboard-build` does not write `serving/stock/<T>.json`. Company pages that read `GET /api/v1/stock/<T>` keep the previous object in `hcd-serving`. `make local-seed` only plants TSLA and SPCX. `deep-dive-collect` still runs on AWS, and building those payloads locally is a follow-up.

`serving/status.json` is copied when the lake has it. Collectors and `make collect-status` write that file; the dashboard build reads it and does not write it. `make lake-publish` then puts the same object on the local emulators, so data health and the account menu can read job freshness from `hcd-serving`. Data health treats the snapshot as stale or missing when status is old or absent. The dashboard page's own stamp comes from `dashboard.json` `generated_at`, and the chart "As of" date comes from the latest `price_history` bar.

The local user prefs watchlist is unchanged. A chart object for a ticker outside that list is in the stores, and the market page does not select it until the prefs change.

## Verify

```bash
curl -s -o /tmp/hcd-dashboard.json -w "%{http_code}\n" http://127.0.0.1/api/v1/dashboard
curl -s -o /tmp/hcd-tsla-chart.json -w "%{http_code}\n" http://127.0.0.1/api/v1/chart/TSLA
```

`generated_at` on the dashboard document should match the lake file. The chart document should have `price_history`, and its newest `date` should match `serving/chart_data/TSLA.json` in the lake. `serving/_publish.json` in each store has `"source":"lake-publish"`.

## Related

- Issue [#114](https://github.com/ram290476/hybrid-cloud-dashboard/issues/114)
- [`docs/invdash-collectors.md`](invdash-collectors.md) for `make collect-dashboard-build`
- [`docs/dash-import.md`](dash-import.md) for the AWS snapshot copy this command replaces on a local lake
- [`docs/local-ports.md`](local-ports.md)
