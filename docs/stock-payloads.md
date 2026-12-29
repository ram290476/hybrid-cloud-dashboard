# Per-stock serving payloads from the local lake

Hybrido stock pages read three objects from bucket `hcd-serving`:

| Backend key | What the page uses |
| --- | --- |
| `serving/stock/<T>.json` | Overview company fields, Fundamentals, KPIs, and Research (`deep_dive.sections`) |
| `serving/chart/<T>.json` | Price history and the Analysis chart |
| `serving/funds/<T>.json` | The Fund tab |

Nothing in this repo uploaded those keys from the local lake. `make collect-dashboard-build` already writes `serving/dashboard.json`, `serving/chart_data/<T>.json`, and `serving/funds/<T>.json` into the lake. It does not write `serving/stock/<T>.json`. This job fills that gap, and it refreshes fund documents with the same builder.

The builders are the investor-dashboard data-jobs at the `INVDASH_REF` pin (`bc235075f00691979e77e5c077d8a0d4be153e8f`), the same pin as the collector image. This repo does not reimplement them.

- `company_ir.run_serve` writes `serving/stock/<T>.json`. It calls `deep_dive.assemble_deep_dive`, so a catalog that has sections puts `deep_dive` on the document. A catalog with no sections omits `deep_dive`. That matches the AWS serve job.
- `dashboard_build.publish_fund_documents` writes `serving/funds/<T>.json` for tickers the fund map marks as funds, and `serving/managers/<cik>.json` beside them. The fund route reads `serving/funds/<T>.json`. The manager summary the page uses is embedded in that document.

The job does not run `deep-dive-collect` or `fund-profile`. Those still fetch on AWS. It does not read the DynamoDB prefs table. It does not upload.

Chart JSON is not built here. `dashboard-build` writes `serving/chart_data/<T>.json`. The backends serve `serving/chart/<T>.json`. The rename is the lake publisher from issue #114.

## Lake prefixes

Stock, for each watchlist ticker:

| Lake key | Role |
| --- | --- |
| `curated/company_metrics/ticker=<T>/observations.json` | Metric rows. A non-empty `rows` list is enough to build the stock document. |
| `curated/deep_dive/ticker=<T>/observations.json` | Optional. Series collected by deep-dive. Used when present. |
| `manual/deep_dive/<T>.json` | Optional manual series, read by `run_serve` when the file exists. |
| `curated/news_topics/ticker=<T>/topics.json` | Optional news rollup, read by `run_serve` when the file exists. |
| `curated/contracts_rollup/latest.json` | Optional contract series, read by `run_serve` when the file exists. |

The section layout comes from the packaged catalog in the image (`services/data-jobs/src/functions/company_ir/catalog/<T>.json`), not from the lake. `curated/company_metrics/` is one of the prefixes `make collect-seed` downloads. `curated/deep_dive/` is not. A seeded lake still builds Research sections from the catalog plus company-metric rows. Tickers whose catalog has no `deep_dive` sections get metrics only.

Funds, only when `curated/fund_universe/fund_map.json` marks the ticker `kind: fund`:

| Lake key | Role |
| --- | --- |
| `curated/fund_universe/fund_map.json` | Which watchlist symbols are funds. |
| `curated/fund_universe/is_fund/<T>.json` | Optional classification stamp. |
| `curated/fund_holdings/cik=<cik>/fund=<T>/` | N-PORT holdings Parquet. |
| `curated/fund_profile/<T>.json` | Optional Yahoo profile already on the lake. This job does not fetch Yahoo. |
| `curated/manager_holdings/cik=<cik>/` | Optional 13F rows embedded as a summary. |
| `curated/fund_universe/issuer_sectors.json` | Optional sector names on the manager document. |

Chart, written by `dashboard-build`, not by this job:

| Lake key | Role |
| --- | --- |
| `curated/prices_daily/ticker=<T>/` | `price_history` |
| `curated/prices_hourly/ticker=<T>/` | Intraday |
| `serving/trend_metrics/latest/<T>.json` | Trend block |
| `curated/short_interest/`, `curated/options_daily/`, `serving/fundamentals_quarterly.json` | Overlays on the chart document |

## Run order

Context `kind-hcd`, namespace `hcd`. Local collector CronJobs run on kind. `invdash-sync` stays suspended. Set `WATCHLIST_TICKERS` in `~/.config/invdash-collectors.env` so Tilt can keep the ConfigMap filled. `make collect-secrets` still patches the same key.

1. `make collect-seed`, then the collectors you need (`make collect NAME=...`). Company metrics and fund holdings have to be on the lake or the ticker is skipped.
2. `make collect-dashboard-build`. Writes `serving/dashboard.json` and `serving/chart_data/<T>.json`. Also writes `serving/funds/<T>.json` when the fund map has funds.
3. `make collect-stock-payloads`. Writes `serving/stock/<T>.json` for tickers that have company metrics or deep-dive observations, and refreshes `serving/funds/<T>.json` for fund tickers. A ticker with neither observations file is skipped and named on stderr. One skipped or failing ticker does not fail the job.
4. Publish into `hcd-serving`. Issue #114 (PR #115) is still open, so this repo does not include `scripts/lake-publish.py` yet. After that PR merges, run `make pf-emulators`, then `make lake-publish`. That command copies `serving/stock/<T>.json` and `serving/funds/<T>.json` unchanged, and stores `serving/chart_data/<T>.json` at `serving/chart/<T>.json`. No extra mapping is required for the files this job writes. `serving/managers/<cik>.json` is not in that copy set. The fund page reads the embedded summary in `serving/funds/<T>.json`.

Until PR #115 merges, the three emulators keep the last `local-seed` or `dash-import` objects. Running this job updates the lake only.

`invdash-stock-payloads` is `suspend: false` on local kind (`15 8 * * 1`, America/New_York). `invdash-sync` stays suspended. `INVDASH_CUTOVER_GATE` stays `false`. This job does not call the Parquet sync.

## Empty watchlist

An empty `WATCHLIST_TICKERS` exits 1 before any builder is imported:

```
invdash collect stock-payloads needs a watchlist. WATCHLIST_TICKERS is empty. This job does not read the prefs table. ...
```

AWS credentials in the environment do not change that. The process drops `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`, `AWS_PROFILE`, the container-credential variables, and `PREFS_TABLE` before it imports the builders, so a serve call cannot sign a prefs request.

## What a skip looks like

```
stock-payloads skipped NOPE: missing curated/company_metrics observations and curated/deep_dive observations
stock-payloads funds skipped ARKK: fund map marks this ticker as a fund but no serving/funds document was written
stock-payloads stock=1 stock_skipped=1 funds=0 funds_skipped=1
```

The stdout line is a JSON object `{"collector":"stock-payloads","result":...}`. Equities that are not in the fund map are not listed as fund skips. A thrown error for one ticker is reported the same way and the exit code stays 0.
