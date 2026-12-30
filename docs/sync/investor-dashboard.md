# Investor-dashboard sync log

Shared market UI is copied from `ram290476/investor-dashboard` `main`. The next sync starts after the latest entry.

## 2026-12-29 — `06468a2`

Reviewed `86164ff05a5292d68b0ac8258eea966a0b5b6a4a..06468a2bba69ec2842287a441f35fdf545321172` (two commits). The previous recorded source is `86164ff` (#129).

**Upstream:** `06468a2bba69ec2842287a441f35fdf545321172`.

**Ported:** the watchlist copy in `frontend/account-settings.js`. Adding a ticker no longer says history backfills automatically. The toast, the add-field hint, and the settings footer now say price history starts on the next backfill, within about 15 minutes, and that adding a ticker does not start a collector immediately. `frontend/settings-model.test.js` uses the trigger label `Every 15 minutes` in the data-refresh label test. `frontend/settings-scroll.test.js` asserts the new hint and footer. `INVDASH_REF` stays `bc235075f00691979e77e5c077d8a0d4be153e8f`.

**Skipped:**

- `a4f04d4f0088e0dde7b425e412ff588533b9e77d` — "Lower the AWS monthly budget cap to $15 (refs #345) (#346)". `README.md`, `docs/architecture-infrastructure.md`, `docs/operations.md`, `infra/terraform/README.md`, `infra/terraform/variables.tf`, `infra/terraform/terraform.tfvars.example`, `infra/terraform/modules/observability/main.tf`, and `infra/terraform/tests/plan_time_count.tftest.hcl` set that account's monthly AWS Budgets cap to 15 USD. This repo has none of those investor-dashboard files. `infra/terraform/aws` is the Python Lambda Function URL, an S3 serving bucket, a DynamoDB prefs table, a Cognito user pool, and the GitHub OIDC role `hcd-github-actions`. It has no AWS Budgets resource. The GCP, Azure, Cloudflare, and lab roots do not declare one either. Nothing was applied.
- `06468a2` data-jobs, Terraform, and investor-dashboard docs. `services/data-jobs/scripts/local_collect.py` and `local_follow.py` drop the ticker-added trigger from q1-fundamentals, short-interest, backfill, sec-filings, and fund-filings. `backfill.py` queues watchlist symbols with no checkpoint on a scheduled run. `status_feed.py` labels BACKFILL `Every 15 minutes`. `yahoo.py`, `observability.py`, and `prefs_api.py` update comments. Tests cover the new scan and the removed rules. `infra/terraform/variables.tf` and `plan_time_count.tftest.hcl` remove those five ticker-added rules. `docs/architecture-infrastructure.md`, `docs/operations.md`, `docs/runbooks/hybrido-local-parquet.md`, `README.md`, and `.github/workflows/deploy.yml` describe that account. This repo does not vendor those files. The collector image stays on the pin above. The kube-native `ticker-added` CronJob still runs the five Parquet collectors for a new `WATCHLIST_TICKERS` symbol. `scripts/local_status_feed.py` still labels BACKFILL `When a ticker is added`, matching `status_feed.py` at `bc23507`.
- Design-ref HTML under `frontend/design-ref/ai-generated/` still has the old footer sentence. investor-dashboard `design/ai-generated/*.dc.html` did not change in these two commits, so those snapshots stay as they are.

**`INVDASH_REF` stays.** Moving the pin to `06468a2` would also check out every commit since `bc23507`, including `8db067a`'s local job runner. The pin is one tree, so the backfill watchlist scan cannot be taken alone. On this cluster a collector pod has no AWS credentials and no prefs table. At `bc23507`, `local_collect.py run backfill --event '{"source":"schedule"}'` with an empty `WATCHLIST_TICKERS` finishes idle. At `06468a2` the same run calls `watchlist_tickers()`, falls through to a DynamoDB scan, and exits 1 with `NoCredentialsError`. `backfill` is not in `WATCHLIST_JOBS`, so the wrapper would not stop that run first. The 15-minute backfill CronJob would stop working on the current empty-watchlist path. `hcd-sync` does not import investor-dashboard, but the collectors would not keep working, so the pin stays. Do not apply investor-dashboard Terraform from this repo.

**Ticker-added check.** Upstream, a ticker add now starts only `q2-company-ir-collect` and `deep-dive-collect`. This repo did not take that change, because the pin stayed. The facade routes `/api/v1/prefs` and does not start collectors. `hcd-sync` merges prefs tickers and does not start collectors. At that sync, Tilt applied the collector CronJobs and did not unsuspend them. The UI `onTickerAdded` callback selects the ticker and refreshes dashboard data. The kube-native chain from #125 still assumes a new `WATCHLIST_TICKERS` symbol starts q1-fundamentals, short-interest, backfill, sec-filings, and fund-filings, and it records handled symbols in `_hybrido/watchlist-seen.json`. That chain matches the pin, not the new upstream rules. At that sync, `invdash-backfill` (`*/15 * * * *`) and `invdash-ticker-added` (`*/10 * * * *`) stayed `suspend: true`. While they stayed suspended, a ticker added in the UI or in `WATCHLIST_TICKERS` did not get local price history unless someone ran a collector by hand. Nothing was unsuspended in that sync.

**Hybrid behavior kept:** `frontend/hybrid.html`, local `config.json` dev auth (`authMode: dev`, `DEV_INJECT_TOKEN`), the facade, and `hcd-sync` are unchanged.

**Reverted at Ram's request (#137).** The watchlist wording ported from `06468a2` in #132 was reverted. `frontend/account-settings.js` toast, add-field hint, and footer, plus `frontend/settings-model.test.js` and `frontend/settings-scroll.test.js`, are back to their pre-#132 text (for example, "Its history will backfill automatically."). The next sync must not re-port that copy. The recorded sync point stays `06468a2bba69ec2842287a441f35fdf545321172`. #134 and #136 stay intact.

Issue #131.

## 2026-12-16 — `86164ff`

Reviewed `61f6deab000fcf7d73a5039554292347760cdef8..86164ff05a5292d68b0ac8258eea966a0b5b6a4a` (one commit). The previous recorded source is `61f6dea` (#127).

**Upstream:** `86164ff05a5292d68b0ac8258eea966a0b5b6a4a` — "Show NVDA margin rates beside the dollar cards (refs #356) (#357)".

**Ported:** the NVDA sample row in `docs/deep-dive-plan/README.md`. The deleted line matched this file. The new row is the quarter ended 2026-10-25 (FY2027 Q3): revenue $115.844B, gross margin 74.8%, operating margin 66.9%, and a company-level `growth_margin` section (#356). No shared UI module, design asset, theme, or frontend utility. `INVDASH_REF` stays `bc235075f00691979e77e5c077d8a0d4be153e8f`.

The Research page already draws these cards when a served document contains them. `frontend/deep-dive.js` does not branch on the ticker. A `growth_margin` section is assembled as `headline-card` panels (the same path as every archetype other than `segment_revenue_mix`). `formatMetricValue` prints `unit: "ratio"` as a percent, so 0.7482 renders as 74.8%. The chip map sends the catalog title `Margin rates` to `Margins`. `panel.notes` renders the section note, and `hide_when_empty` drops a panel with no reported value. `frontend/deep-dive.test.js` already covers that card (percent, QoQ, YoY, sparkline, pattern label, pending review, closed quarterly detail with a ratio cell). The pinned assembler at `bc23507` already implements `deep_dive.derived` with `op: "ratio"` and lists `growth_margin` as an archetype, so no renderer change is waiting on this commit.

**Skipped:**

- `services/data-jobs/src/functions/company_ir/catalog/NVDA.json` adds a `derived` block (`gross_margin` = `gross_profit` / `revenue_gaap`, `operating_margin` = `operating_income` / `revenue_gaap`, both `op: "ratio"`) and a `margins` section (`archetype: "growth_margin"`, `hide_when_empty: true`). This repo does not vendor the catalog. The section layout comes from the catalog inside the collector image.
- `services/data-jobs/tests/test_deep_dive.py` asserts those ratios for the recorded quarters through 2027Q3 (gross margin 0.7482, operating margin 0.6692, dollar deceleration cleared, rate card still proposed). This repo has no copy of that test.
- `docs/deep-dive.md` adds one sentence that NVIDIA uses the same `growth_margin` section for the quarter ended Oct 25, 2026. This repo has no `docs/deep-dive.md`. The #113 sync skipped the same file.

**`INVDASH_REF` stays.** The catalog reaches the collectors only when the pin moves. Moving it to `86164ff` would also check out every commit since `bc23507`, including `8db067a`'s local job runner (`--follow`, `--own-events`, `ticker-added`, `sync-tickers`, `due`, `--include-json-jobs`). #127 left that bump as a follow-up and said those flags stay unwired. This catalog commit does not make that bump safer, and there is no way to take `NVDA.json` alone: the pin is one tree. The rates are not produced until a later pin that includes both the existing ratio assembler and this catalog. When that bump happens, point it at `86164ff05a5292d68b0ac8258eea966a0b5b6a4a` (the #127 target `61f6dea` is now behind this commit) and still do not point CronJobs at those flags. Do not apply investor-dashboard Terraform from this repo.

**Hybrid behavior kept:** `frontend/hybrid.html`, local `config.json` dev auth (`authMode: dev`, `DEV_INJECT_TOKEN`), the facade, and `hcd-sync` are unchanged.

Issue #128.

## 2026-12-15 — `61f6dea`

Reviewed `edf22a0b1d7c89fa27f7c9340c0f08e61867ec6c..61f6deab000fcf7d73a5039554292347760cdef8` (five commits). The previous recorded source is `edf22a0` (#113).

**Upstream:** `61f6deab000fcf7d73a5039554292347760cdef8`.

**Ported:** no shared UI, design assets, themes, or frontend utilities. No collector, seed, sync, or facade code. `docs/invdash-collectors.md` notes that `8db067a`'s local chain is not in the pinned image and that the kube-native jobs stay the counterpart. `INVDASH_REF` stays `bc235075f00691979e77e5c077d8a0d4be153e8f`.

**Skipped:**

- `db24c4170191292fb06560a3a112b59c3b94fbd8` — "Set SEC_USER_AGENT default contact to tagged investordashboard email" (#341). The only edit is `services/data-jobs/src/app/http_client.py`: the `SEC_USER_AGENT` fallback becomes `invdash-collector ram.vellamsetti+investordashboard@mail.grokbot.com`. This repo does not vendor `http_client.py`. Collector Jobs still refuse to start `sec-filings`, `fund-filings`, `q2-company-ir-extract`, and `q2-company-ir-collect` when `SEC_USER_AGENT` is unset, so the fallback is unused on this cluster. The string arrives when `INVDASH_REF` moves.
- `d6af6d8f6c1b2ffeb2f506b4a8d6d8f4b87c8687` — "Name Inspector-flagged OS packages in the jobs image upgrade" (#342). The edit is `infra/docker/Dockerfile` on `public.ecr.aws/lambda/python:3.12-arm64`, adding `gpgme`, `sqlite-libs`, `glibc`, and `krb5-libs` to the second `dnf` upgrade. This repo's collector image is `deploy/collectors/Dockerfile` (`python:3.12-slim-bookworm`). It downloads the investor-dashboard tree and does not build that Lambda Dockerfile. A pin move does not apply those package names.
- `4142c0d2d567f3b77eb3d9394c08d834480e4f4f` — "Record AWS Config continuously because daily items cost more" (#351, refs #349). `docs/architecture-infrastructure.md`, `infra/terraform/README.md`, `infra/terraform/modules/audit_logging/main.tf`, and `infra/terraform/tests/security_hub_fixes.tftest.hcl` set that account's Config recorder to `CONTINUOUS` and keep `all_supported` plus global IAM types. This repo has neither doc. `infra/terraform/aws` is the Python Lambda Function URL, an S3 serving bucket, a DynamoDB prefs table, a Cognito user pool, and the GitHub OIDC role `hcd-github-actions`. It has no Config recorder. The GCP, Azure, Cloudflare, and lab roots do not declare one either.
- `8db067a32f3ce3925b68b14cf70170c6383c7810` — "Run all data jobs on Hybrido behind default-false flags" (#352, refs #347). Evaluated against `scripts/invdash_collectors.py`, `scripts/invdash-collect-job.sh`, `scripts/invdash_lake_seed.py`, and the kube-native Job Finished equivalent. No adapter. See below.
- `61f6deab000fcf7d73a5039554292347760cdef8` — "Suspend GuardDuty in place and drop nine low-score alarms" (#355, refs #354). `docs/architecture-infrastructure.md`, `docs/operations.md`, `infra/terraform/**`, and `services/data-jobs/tests/test_alarm_audit_tf.py` plus `test_security_cost_tf.py` record a detector suspend and nine alarm deletions in that account. This repo has neither doc and no GuardDuty detector, alarm module, or those tests. The AWS root listed above does not declare them.

### `8db067a` local jobs

The commit makes the six JSON jobs runnable from `local_collect.py` (they leave `AWS_JSON_JOBS` and become `JSON_JOBS`), adds `local_follow.py` (`--follow`, `--own-events`, `ticker-added`, `sync-tickers`, `due`), and adds `sync_parquet_to_lake.py --include-json-jobs`. It also adds default-false Terraform flags, a Roles Anywhere write module, a `SKIP_HYBRIDO_DEPLOY_JOB_INVOKE` guard on investor-dashboard `.github/workflows/deploy.yml`, and `release_day.one_offs_enabled()`. The Terraform, the deploy workflow, `docs/architecture-infrastructure.md`, `infra/terraform/README.md`, and `docs/runbooks/hybrido-local-parquet.md` describe that account. This repo has none of those files. `release_day.py` is not vendored.

What this repo already runs, at the current pin:

- The 16 Parquet collectors go through `local_collect.py run`. fund-profile, deep-dive-collect, and q2-company-ir-collect call the handlers directly, because `local_collect.py run` on this pin cannot start `AWS_JSON_JOBS`. On the local overlay those CronJobs run; `invdash-sync` stays `suspend: true`.
- Follow-ups are one level (release-day, then trend-metrics). A finished collector writes `serving/dashboard-build/_debounce.json`. The dashboard-build CronJob publishes when that marker is set. ticker-added compares `WATCHLIST_TICKERS` with `_hybrido/watchlist-seen.json` and runs five collectors. The status feed rewrites `serving/status.json` in the lake. Nothing is published to EventBridge.
- `INVDASH_Q2_EXTRACT_ENABLED` stays false, so a local Q2C run does not start extract while Dash's `job:Q2C?partial` rule can still start it. The entrypoint removes `SCHEDULER_ROLE_ARN`, so release-day does not create `at()` schedules. `INVDASH_CUTOVER_GATE` stays false. The Parquet sync uploads the 23 prefixes. `--include-serving-json` is only `make collect-sync-serving-json`. `serving/dashboard.json` stays off that upload.

Calling the new flags against this pin would fail: `local_collect.py` here has no `--follow`, and `sync_parquet_to_lake.py` has no `--include-json-jobs`. After a pin move, still leave them unwired until a cutover change says otherwise. `--follow` would also start status-feed and dashboard-build, and `--own-events` would start extract, while the AWS rules are still the writers. `--include-json-jobs` uploads `serving/dashboard.json`, `serving/status.json`, and raw prefixes. Upstream `sync-tickers` stores `.hybrido/seen-tickers.json`; this repo keeps `_hybrido/watchlist-seen.json`. Upstream ticker-added also runs q2-company-ir-collect and deep-dive-collect. Those two stay on their own local CronJobs here. The seed allowlist in `scripts/invdash_lake_seed.py` stays the 23 Parquet prefixes. `EXTRA_PARQUET_PREFIXES` (`curated/release_links`) is part of `--include-json-jobs` and is not seeded.

`deploy/collectors/Dockerfile` still asserts `len(data['collectors'])==16`. At `8db067a` the 16 Parquet collectors stay in `collectors` and the JSON jobs move to `json_jobs`, so that assert still passes. `run` without `--follow` still prints `{collector, result}`.

**Follow-up (not this sync):** move `INVDASH_REF` to `61f6deab000fcf7d73a5039554292347760cdef8` in the Makefile, `deploy/collectors/Dockerfile`, and `scripts/invdash_collectors.py` when the image should pick up `http_client.py` and the new scripts. Do not point CronJobs at `--follow`, `--own-events`, `ticker-added`, `sync-tickers`, `due`, or `--include-json-jobs` in that bump. `d6af6d8` still needs a separate decision if the Lambda base image is ever built here. Do not apply the investor-dashboard Terraform from this repo.

**Hybrid behavior kept:** `frontend/hybrid.html`, local `config.json` dev auth (`authMode: dev`, `DEV_INJECT_TOKEN`), the facade, and `hcd-sync` are unchanged.

Issue #126.

## 2026-12-09 — `edf22a0`

Reviewed `bc235075f00691979e77e5c077d8a0d4be153e8f..edf22a0b1d7c89fa27f7c9340c0f08e61867ec6c` (one commit). The previous recorded source is `bc23507` (#105).

**Upstream:** `edf22a0b1d7c89fa27f7c9340c0f08e61867ec6c` — "Show margin rates when a dollar series hides a turn" (investor-dashboard #344, refs #343).

**Ported:** `frontend/deep-dive.js` abbreviates the catalog title `margin rates` to `Margins` and formats quarterly-table cells whose column unit is `ratio` or `percent` with `formatDeepValue`, so a 0.5284 ratio renders as 52.8% in the closed details table. `frontend/deep-dive.test.js` covers that chip and a gross-margin headline card (percent, QoQ, YoY, sparkline, inflection label, pending review, closed quarterly detail). `docs/deep-dive-plan/README.md` records the recomputed MRVL quarter (ended 2026-10-31) and the derived gross and operating margin rates.

**Skipped:**

- `services/data-jobs/src/functions/company_ir/catalog/MRVL.json` and `services/data-jobs/tests/test_deep_dive.py` declare the `gross_margin` and `operating_margin` ratios and assemble them at serve time. This repo does not vendor those files. They arrive when `INVDASH_REF` moves to `edf22a0` or later. The pin stays `bc235075f00691979e77e5c077d8a0d4be153e8f`.
- `docs/deep-dive.md` adds one sentence on catalog `derived` ratios. This repo has no `docs/deep-dive.md`. The only mention is this log noting the skip.

**Hybrid behavior kept:** `frontend/hybrid.html`, local `config.json` dev auth (`authMode: dev`, `DEV_INJECT_TOKEN`), the facade, and `hcd-sync` are unchanged.

Issue #112.

## 2026-12-03 — `e1b2995`

Reviewed `1e6d5c045006c89bd66f2c21624ded9df597ef6c..e1b2995ba3e2ee4cad3671261c710ea4a87d1e77` (one commit). The previous sync stopped at `1e6d5c0` (#77).

**Upstream:** `e1b2995ba3e2ee4cad3671261c710ea4a87d1e77` — "Record the Dec 1 AWS cost cuts in Terraform (refs #337) (#338)".

**Ported:** nothing. The commit does not touch shared UI, design assets, themes, or utilities.

**Skipped:**

- `docs/architecture-infrastructure.md` and `infra/terraform/README.md` rewrite the investor-dashboard account's FedRAMP notes, cost table, and module list for the December 2026 cuts: Security Hub stays on without the NIST SP 800-53 Rev 5 standard, Inspector scans ECR only, GuardDuty paid features and the S3 malware plan are off, the lake and the us-west-2 bucket default to SSE-S3 (`AES256`), and cross-region replication is removed. This repo has neither file. `docs/operations.md` does not exist here either.
- `infra/terraform/main.tf`, `infra/terraform/variables.tf`, and `infra/terraform/modules/{audit_logging,data_lake,kms,security_services}/main.tf` record those cuts in that account's Terraform (Config recorder `DAILY`, lake and replica encryption `AES256`, replication and the us-west-2 replica key forgotten with `destroy = false`, GuardDuty features `DISABLED`, malware plan and NIST subscription removed, Inspector `resource_types = ["ECR"]`, canary default 60 minutes). `services/data-jobs/tests/test_security_cost_tf.py` asserts that HCL. This repo's AWS root (`infra/terraform/aws`) is the Python Lambda Function URL, an S3 serving bucket, a DynamoDB prefs table, a Cognito user pool, and the GitHub OIDC role `hcd-github-actions`. It has no CloudTrail trail, no GuardDuty detector, no data-lake bucket, no KMS replica, and no audit-logging or security-services module. The GCP, Azure, Cloudflare, and lab roots do not declare those resources either.
- `services/data-jobs/src/app/lake.py` changes only the module docstring: the lake default is SSE-S3 (`AES256`) since the December 2026 cut, callers still pass no encryption arguments, and objects written before 2026-12-01 stay SSE-KMS under the data key. This repo has no `services/data-jobs` package and no `lake.py`. The three backends serve dashboard, status, chart, and prefs fixtures.
- `docs/invdash-mirror.md` (#95) is this repo's read-only mirror, not a copy of those files. It still allows `kms:Decrypt` on the data key because objects written before 2026-12-01 stay SSE-KMS. The mirror only downloads; it does not set encryption. That sentence stays accurate, so the doc is unchanged. Open PR #97 (`cursor/invdash-local-collectors-74fe`) does not vendor `lake.py` or the investor-dashboard Terraform. It builds collectors from a pinned investor-dashboard tree, and `docs/invdash-collectors.md` on that branch already says the parquet upload uses `--sse AES256`. That branch is not edited here.

**Hybrid behavior kept:** `frontend/hybrid.html`, local `config.json` dev auth (`authMode: dev`, `DEV_INJECT_TOKEN`), the facade, and `hcd-sync` are unchanged.

Issue #98.

## 2026-11-18 — `1e6d5c0`

Reviewed `28afeecd94e2a789010930da5b1d84a185d2f447..1e6d5c045006c89bd66f2c21624ded9df597ef6c` (one commit). The previous sync stopped at `28afeec` (#75).

**Upstream:** `1e6d5c045006c89bd66f2c21624ded9df597ef6c` — "Collect every catalog ticker and add the November Deep Dive cards. (#336)".

**Ported:** four `SECTION_SHORT_LABELS` entries in `frontend/deep-dive.js` (`gross profit` → `GP`, `net income` → `Net income`, `gross profit and net income` → `GP & net income`, `gross profit, operating income, and net income` → `GP, op. income, NI`). `frontend/deep-dive.test.js` asserts those chip labels and adds "net income card shows a narrower loss and hides when empty". The renderer already draws headline cards, QoQ and YoY, pattern labels, pending review, and `hide_when_empty`, so no other shared module changed.

**Skipped:**

- `services/data-jobs/**`: company IR catalogs (`AAPL` gross profit; `AMZN`, `EVGO`, `GOOG`, and `QS` net income; `MRVL` and `PLTR` gross profit and net income; `NVDA` gross profit, operating income, and net income; `QS` operating-income narrower-loss note), `company_ir.py` (`eps_diluted` stays a reported quarter and collect leads with every packaged catalog ticker, then the watchlist, capped), `deep_dive.py` (a negative latest value rewrites a growth flag as a narrower loss; collect uses the catalog set unless the event names tickers), and `tests/test_company_metrics_collector.py` plus `tests/test_deep_dive.py`. This repo has no company-IR catalog, collector, or deep-dive assembler. The three backends serve dashboard, status, chart, and prefs fixtures. They do not emit these November sections.
- `docs/deep-dive.md`: the sentence only describes the investor-dashboard data-jobs collect set (catalog tickers first, then the watchlist, capped at 25). This repo has no `deep-dive-collect` job and no `docs/deep-dive.md`.

**Hybrid behavior kept:** `frontend/hybrid.html`, local `config.json` dev auth (`authMode: dev`, `DEV_INJECT_TOKEN`), the facade, and `hcd-sync` are unchanged.

Issue #76.

## 2026-11-14 — `28afeec`

Reviewed `f9805e45c75ad7b09f438ff77cc38e7fbeb12e67..28afeecd94e2a789010930da5b1d84a185d2f447` (three commits). The previous sync stopped at `f9805e4` (#73).

**Upstream:** `28afeecd94e2a789010930da5b1d84a185d2f447`.

**Ported:** `6e20ad7` adds a Research rendering test for two November pattern cards (EVgo gross profit inflection to growth, Alphabet operating income inflection to decline plus sustained deceleration). The cards stay pending review, the quarterly detail stays closed, and a `hide_when_empty` card with no reported value is left off the page. The test lives in `frontend/deep-dive.test.js`. The renderer already draws headline cards from a `deep_dive` payload, so no shared module changed.

**Skipped:**

- `6e20ad7` also edits investor-dashboard `services/data-jobs`: `company_ir/catalog/EVGO.json`, `company_ir/catalog/GOOG.json`, and `tests/test_deep_dive.py`. This repo has no company IR catalog and no deep-dive assembler. The three backends serve dashboard, status, chart, and prefs fixtures. They do not emit a gross-profit or operating-income section.
- `635594c` debounce in `dashboard_build.py` (and `test_dashboard_build.py`) coalesces EventBridge "Job Finished" events into a pending flag and lets a weekday schedule publish the lake snapshot. `news_sentiment.py` (and `test_news_sentiment.py`) keeps one curated article object per day and skips unchanged `news_daily` partitions. This repo has no `services/data-jobs` package, no lake reader, and no news curator. `backends/python-aws` is the dashboard API.
- `635594c` and `28afeec` edit investor-dashboard AWS Terraform and the docs that describe that account: CloudTrail Insights off, write-only lake data events, one `resources.ARN` field selector shared by `starts_with` and `not_starts_with` (deploy `43372765461` rejected a repeated field), Glacier after 90 days, GuardDuty S3 data events left `DISABLED`, malware scanning limited to `raw/company_ir/` and `raw/fund_filings/`. `test_security_cost_tf.py` asserts that HCL. This repo's AWS root (`infra/terraform/aws`) is the Python Lambda Function URL, an S3 serving bucket, a DynamoDB prefs table, a Cognito user pool, and the GitHub OIDC role `hcd-github-actions`. It has no CloudTrail trail, no GuardDuty detector, no data-lake bucket, and no audit-logging or security-services module. The GCP, Azure, Cloudflare, and lab roots do not declare those resources either. `docs/architecture-infrastructure.md`, `docs/operations.md`, and `infra/terraform/README.md` do not exist here; the prose only documents the skipped account.

**Hybrid behavior kept:** `frontend/hybrid.html`, local `config.json` dev auth (`authMode: dev`, `DEV_INJECT_TOKEN`), the facade, and `hcd-sync` are unchanged.

Issue #74.

## 2026-10-29 — `f9805e4`

Reviewed `9721ca33048f5fae9710aa2d8814fea4b3ca153d..f9805e45c75ad7b09f438ff77cc38e7fbeb12e67` (one commit). The previous sync stopped at `9721ca3` (#71).

**Upstream:** `f9805e45c75ad7b09f438ff77cc38e7fbeb12e67` — "Remove legacy invdash-config-recorder role and default VPC/SG Terraform (#327) (#328)".

**Files:** `infra/terraform/modules/audit_logging/main.tf`, `infra/terraform/modules/security_services/main.tf`, `infra/terraform/tests/plan_time_count.tftest.hcl`, `infra/terraform/tests/security_hub_fixes.tftest.hcl`.

**Ported:** nothing.

**Skipped:** the commit deletes investor-dashboard's unused `${name}-config-recorder` IAM role (and its `AWS_ConfigRole` attachment and delivery policy) and forgets an adopted default security group after that account's default VPC was deleted. This repo has no counterpart. `infra/terraform/aws` declares the Python Lambda Function URL, the S3 serving bucket, the DynamoDB prefs table, a Cognito user pool, and the GitHub OIDC role `hcd-github-actions`. There is no Config recorder, no `aws_vpc` / `aws_default_security_group`, and no audit-logging or security-services module. The GCP, Azure, Cloudflare, and lab roots do not declare those resources either.

**Hybrid behavior kept:** `frontend/hybrid.html`, local `config.json` dev auth (`authMode: dev`, `DEV_INJECT_TOKEN`), the facade, and `hcd-sync` are unchanged.

Issue #72.
