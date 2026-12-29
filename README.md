# Hybrid Cloud Dashboard

One operations UI and three backends that serve the same `/api/v1` contract. The source of truth is Hybrid Cloud Architecture v2 (decision D-native, 9 Oct 2026): no managed Kubernetes on the default path.

| Piece | Runtime | Where it runs |
| --- | --- | --- |
| Shared UI | Static JS synced from `ram290476/investor-dashboard` `f6c4c1e` | kind, or the facade in `make demo` |
| Go API | Cloud Run, scale to zero | `backends/go-gcp` |
| Python API | Lambda (arm64 container image, 512 MB, Function URL, no ALB) | `backends/python-aws` |
| .NET API | App Service for Linux, F1, two apps (`dotnet-api-blue` / `dotnet-api-green`) | `backends/dotnet-azure` |
| Facade | Go policy engine locally; Envoy sample in `facade/envoy` | kind + k3s, not EKS/AKS/GKE |
| Sync | `hcd-sync` on the Mac (launchd) | `sync/` |

Blue/green is two layers. Facade weights are per environment (`gcp-go`, `aws-python`, `azure-dotnet`), never per color. The color flip stays inside each environment: a Cloud Run revision, the Lambda aliases `blue` and `green`, or the two F1 apps. The public name is the subdomain `hybridcloud.vellamsetti.com`. DNS is one GoDaddy CNAME to the facade. The facade, not DNS, fails over across the three backends.

## Repo map

```
frontend/                 copied market UI + hybrid.html operations page
contract/openapi.yaml     shared API
contract/fixtures/        serving snapshots and merge vectors
backends/go-gcp           GCP
backends/python-aws       AWS (Lambda container image; uvicorn locally)
backends/dotnet-azure     Azure (JIT Dockerfile; Dockerfile.aot is the cloud publish sketch)
facade/                   cost/perf policy, health, audit log
sync/                     field-level merge across the three object stores
deploy/                   kind config, Kustomize for kind and the local facade
infra/terraform/          Terraform HCL for gcp, aws, azure, and a gated cloudflare sketch
docs/runbooks/public-dns.md   GoDaddy CNAME for hybridcloud.vellamsetti.com
docs/local-ports.md           Host, cluster, and dependency ports for local kind + Tilt
docs/dash-import.md           make dash-import: copy investor-dashboard serving data into the local stores
docs/invdash-mirror.md        make invdash-mirror: local read-only mirror of the investor-dashboard lake
docs/invdash-collectors.md    kind CronJobs that run the investor-dashboard Parquet collectors and sync
docs/stock-payloads.md        per-stock serving JSON built from the local lake for WATCHLIST_TICKERS
```

Section 11 of the architecture copies `apps/web` as zero-build ES modules. The market screens stay that app, synced from investor-dashboard `f6c4c1e` (theme tokens, styles, layout modules, and `safe-storage.js`). `frontend/hybrid.html` is the hybrid operations page and uses the same Industrial Dark tokens (`theme.js`, IBM Plex, `styles.css`).

## Run locally

Process mode (no cluster). Needs Go, Python 3.12 or 3.13, and the .NET 10 SDK. A Mac system Python 3.14 does not have these packages. Use [uv](https://docs.astral.sh/uv/) with 3.13 (`backends/python-aws/.python-version`):

```bash
uv python install 3.13
uv venv --python 3.13
uv pip install fastapi uvicorn boto3 mangum pytest httpx
make demo
```

`make test` uses whichever `python3` is on `PATH`. Point that at the 3.13 venv before running it. CI installs the same packages on Python 3.12.

Open http://127.0.0.1:8080/hybrid.html . The facade probes the three APIs, routes `/api`, and prints one JSON audit line per request. `DEV_INJECT_TOKEN=1` lets the browser call the API with the local HMAC issuer `http://localhost/dev-auth`.

```bash
make dev-token
make test
```

`make dev-token` prints only the token.

Kind on the Mac mini (OrbStack, cluster name `hcd`, registry `localhost:5001`):

```bash
make cluster-up          # kind + local registry + Envoy Gateway + kubectl apply -k deploy/overlays/local
tilt up                  # wait until the emulators and the blue APIs are up
make pf-emulators
make local-seed          # sets dummy AWS creds itself and seeds fake-gcs, SeaweedFS, DynamoDB, and Azurite
make contract-test
```

To load the investor-dashboard serving snapshot into the same three local stores, point `DASH_BUCKET` at that bucket and export the AWS profile and region. Nothing in the repo names the bucket, the profile, or an account. The import lists and gets objects only. It does not write to AWS.

```bash
export DASH_BUCKET=<investor-dashboard serving bucket>
export AWS_PROFILE=<profile with read access>
export AWS_REGION=<bucket region>
make pf-emulators
make dash-import
```

`make dash-import` copies `serving/dashboard.json`, `serving/status.json`, `serving/chart_data/*.json` (stored locally as `serving/chart/*.json`), `serving/stock/*.json`, and `serving/funds/*.json` into `hcd-serving` on SeaweedFS (`127.0.0.1:9000`), fake-gcs (`127.0.0.1:4443`), and Azurite (`127.0.0.1:10000`). It skips `*.gz`, parquet, `_lease`, and `_debounce` objects. `S3_ENDPOINT`, `GCS_EMULATOR_HOST`, and `AZURE_BLOB_ENDPOINT` override those local addresses the same way `make local-seed` does.

A full write-up, including prerequisites, the `chart_data` → `chart` rename, verification, and troubleshooting, is in [`docs/dash-import.md`](docs/dash-import.md).

`make lake-publish` is the local-lake path into the same three stores. It reads `LAKE_DIR` (default `/var/lib/invdash/lake` on PV `invdash-lake`) and copies `serving/dashboard.json`, `serving/status.json` (written by the local status feed), and `serving/chart_data/*.json` (stored as `serving/chart/*.json`) into `hcd-serving`. It writes `serving/_publish.json` so the copy is distinct from a dash-import. It refuses AWS, GCS, and Azure endpoints and does not use cloud credentials. Run the collectors by hand, then `make collect-dashboard-build`, then `make lake-publish`. `make collect-status` rebuilds `serving/status.json` on demand. After a SeaweedFS restart, run `make lake-publish` again. The steps, the kind context `kind-hcd`, and the files the dashboard build does not write (`serving/stock/<T>.json`) are in [`docs/lake-publish.md`](docs/lake-publish.md).

`make invdash-mirror` is a separate read-only copy for the Mac mini. It syncs `curated/macro_daily/`, `curated/release_calendar/`, `curated/releases/`, `serving/trend_metrics/`, and `serving/dashboard.json` into `/Users/ram/invdash-mirror` (override with `INVDASH_MIRROR_DIR`), keeping each S3 key as stored. The bucket name comes from `INVDASH_BUCKET`. The profile defaults to `invdash-mirror-ro`, and the region defaults to `us-west-1`. The sync writes a staging tree and flips the `current` symlink only after that tree is complete. It does not listen on a port. Host port 8080 stays reserved for Tilt. Keychain setup, the IAM policy template, and the launchd job are in [`docs/invdash-mirror.md`](docs/invdash-mirror.md).

The Parquet collectors are CronJobs on the kind cluster. On the local overlay every `invdash-*` CronJob except `invdash-sync` runs (`suspend: false`), including the ticker-added trigger. `invdash-sync` stays suspended, and `INVDASH_CUTOVER_GATE` stays `false`. AWS schedules stay on. The jobs write a shared lake volume at `/var/lib/invdash/lake`. `make collect NAME=daily-prices` still runs one collector by hand. `make collect-list`, `make collect-seed`, `make collect-sync-dry-run`, and `make collect-sync` list the catalog, seed the lake, and upload Parquet. The collector image is pinned to an investor-dashboard commit (`INVDASH_REF`). Jobs that read the watchlist need `WATCHLIST_TICKERS` and exit 1 with a clear message when it is empty, because the cluster has no prefs table. Put the list in untracked `~/.config/invdash-collectors.env`; Tilt and `make deploy` copy it into the ConfigMap so a reload does not clear it. Setup, the America/New_York schedule, and the Roles Anywhere sync are in [`docs/invdash-collectors.md`](docs/invdash-collectors.md). `make invdash-mirror` is unchanged.

`tilt up` re-applies the local manifests and recreates the `hcd-deps` pods. SeaweedFS, DynamoDB, Firestore, and Cosmos keep data in memory or on an emptyDir, so a seed that ran before Tilt is wiped on those, and `make pf-emulators` forwards bound to the old pods stop. fake-gcs and Azurite keep their files on the kind node, so a pod restart keeps those two. Seed only after Tilt has created the emulator pods. If a later Tilt restart rolls the pods, run `make pf-emulators` again, then `make local-seed` (and `make dash-import` when SeaweedFS was recreated).

The Go and Python `/readyz` probes create the GCS bucket, the S3 bucket, and the DynamoDB prefs table when they are missing, the same way the .NET probe creates its blob container. That lets the APIs become Ready on a fresh emulator. Fixture objects still come from `make local-seed`.

`make cluster-up` is safe to re-run when the cluster already exists. `make cluster-down` deletes the kind cluster and the `kind-registry` container.

kind does not implement Service type LoadBalancer. The Envoy proxy Service is NodePort `30080`, and `deploy/local/kind-config.yaml` publishes that on the Mac as port 80, so `http://127.0.0.1/` is the Gateway and the market dashboard. The local overlay mounts `deploy/overlays/local/app/config.local.json` as `/config.json` on the frontend and the facade: `apiBaseUrl` is `/api/v1` (same origin) and `authMode` is `dev`, so the page does not use Cognito. The facade injects the local HMAC token when the browser sends no `Authorization` header. `/hybrid.html` on Tilt's port 8080 is the routing page. A missing `/config.json` is a 404, not the HTML shell. A cluster created before the port mapping does not pick it up until `make cluster-down && make cluster-up`. Until then, or if port 80 is already taken:

```bash
make pf-gateway
```

That forwards the Envoy Service in namespace `envoy-gateway-system` (Envoy Gateway creates it there, not in `hcd`) to `127.0.0.1:8088`. Tilt's facade forward on 8080 skips the Gateway.

`make pf-emulators` forwards host ports that stay off the process-mode API ports (facade 8080, Go 8081, Python 8082, .NET 8083):

| Service | Host | In cluster |
| --- | --- | --- |
| SeaweedFS (`svc/minio`) | 9000 | 9000 |
| fake-gcs | 4443 | 4443 |
| Azurite | 10000 | 10000 |
| DynamoDB Local | 8000 | 8000 |
| Firestore emulator | 8787 | 8080 |
| Cosmos gateway / health / explorer | 18081 / 18080 / 11234 | 8081 / 8080 / 1234 |

A full list of host, in-cluster, and dependency ports, including the Mac host 8080/8081 reservation, is in [`docs/local-ports.md`](docs/local-ports.md).

`make sync-status` sources `scripts/hcd-sync-env.sh` before the one-shot sync.

Emulators live in `hcd-deps`: SeaweedFS (S3). The Deployment is `seaweedfs`; Services are `seaweedfs` and `minio` (the alias setup-plan commands use). fake-gcs-server, Azurite, DynamoDB Local, the Firestore emulator, and the Cosmos emulator `vnext-latest` (linux/arm64 and amd64). MinIO is not used.

Local Kubernetes names are not the cloud names. Deployments are `go-gcp-blue`, `python-aws-blue`, and `dotnet-azure-blue` (green deployments exist at 0 replicas). Services are `go-gcp`, `python-aws`, and `dotnet-azure`, so `kubectl exec deploy/python-aws` does not match; use `deploy/python-aws-blue`. The pods still run uvicorn. In AWS the same app is one Lambda function, `py-api`, with aliases `blue` and `green`. Each alias has a Function URL. `reserved_concurrent_executions` defaults to **0**, so a mistaken apply cannot serve traffic until that value is raised.

The Go pods set `STORAGE_EMULATOR_HOST` and `FIRESTORE_EMULATOR_HOST` (host `firestore.hcd-deps.svc.cluster.local:8080`). The Python pods set `AWS_ENDPOINT_URL_S3` to `http://minio.hcd-deps.svc.cluster.local:9000`. The .NET pods set `AZURE_STORAGE_CONNECTION` and the same value as `Storage__ConnectionString` (the API reads either). They also set `Cosmos__Endpoint`, `Cosmos__Database`, and `Cosmos__Container` so a setup-plan `printenv` sees them. The Cosmos client is not wired; prefs stay on the blob `prefs/<sub>.json`.

`hcd-sync` polls the three object stores for `prefs/<sub>.json` and merges with the shared Go library. On the Mac:

```bash
cp sync/launchd/com.ram.hcd-sync.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.ram.hcd-sync.plist
```

VS Code: open `hybrid-cloud-dashboard.code-workspace`. Tasks wrap the make targets. Launch configs cover Delve, debugpy, and coreclr.

## Deploy each cloud

Terraform is the infrastructure tool. Every root sets `required_version >= 1.6.0`. CI installs HashiCorp Terraform 1.9.8, checks format, validates each root, and runs the AWS plan-time budget test. Do not apply from this repo until the new accounts exist.

```bash
make terraform-validate
```

| Root | What a later apply would create |
| --- | --- |
| `infra/terraform/gcp` | Cloud Run `go-api` (min instances 0), two buckets, Firestore database `hcd`, Workload Identity pool, budget only when `billing_account` is set |
| `infra/terraform/aws` | Lambda function `py-api` (ARM64 container image, aliases `blue` and `green`, Function URL on each alias, `reserved_concurrent_executions` default **0**), S3, DynamoDB, Cognito pool, GitHub OIDC role for `ram290476/hybrid-cloud-dashboard`, monthly COST budget (`monthly_budget_usd`, default **15**) with email at 80% actual and 100% forecasted when `budget_emails` is set |
| `infra/terraform/azure` | Linux F1 plan, two web apps, storage, Cosmos with `free_tier_enabled`, user-assigned identity |
| `infra/terraform/cloudflare` | No Cloudflare objects unless `enable_cloudflare_dns` is true (default **false**). Output `facade_hostname` is the GoDaddy CNAME target. Load Balancing is not defined |
| `infra/terraform/labs` | EKS / AKS / GKE sketches. Not referenced by the cloud roots |

The AWS monthly budget defaults to **$15 USD**. Set `budget_emails` to a list of recipient addresses in an untracked tfvars file or `-var` when a later apply is allowed. The default is empty, so validate and plan stay notification-less and no real email is committed. Leave `budget_emails` empty to keep the budget without alerts, the same way the GCP root skips its budget when `billing_account` is empty.

GitHub Actions (`.github/workflows/ci.yml`) runs the tests, `terraform fmt`, `terraform validate`, and the AWS plan-time budget test with HashiCorp Terraform 1.9.8. Actions are pinned to commit SHAs. `release.yml` is `workflow_dispatch` only and exits before any cloud call until the OIDC variable for that cloud is set. No cloud keys are stored.

Auth in the cloud is a new Cognito pool in a new AWS account. `AUTH_MODE=cognito` returns 401 until `COGNITO_ISSUER` exists. Local mode is `AUTH_MODE=dev`.

## What is stubbed

- Cognito JWKS validation. The dev HMAC token is the working local issuer.
- Firestore, Cosmos query, and DynamoDB are not the sync transport. Each backend reads and writes the prefs document at `prefs/<sub>.json` in its object store, and `hcd-sync` merges those objects. Python also mirrors that document in DynamoDB. A read merges the object and the Dynamo row with the same field-level HLC rules, so a stale Dynamo item cannot hide the synced object. `Cosmos__*` on the .NET Deployment is present for local inspection only.
- OpenTelemetry SDKs are not linked into the three processes yet. JSON logs and the response headers (`x-backend-env`, `x-backend-lang`, `x-backend-runtime`, `x-app-color`, `x-app-version`, `x-data-version`) are. The collector and Grafana LGTM manifests are in `deploy/overlays/local/observability`. Point `OTEL_EXPORTER_OTLP_ENDPOINT` at the collector when the SDK lands. Grafana Cloud stays the free-tier destination for real accounts.
- .NET Native AOT (`Dockerfile.aot`) is not the local image. Local kind uses the JIT SDK image, per section 9.4.2.
- The AWS root calls `infra/terraform/aws/modules/lambda-url`. Local kind does not run Lambda. `python-aws-blue` stays a uvicorn Deployment on port 8080. The cloud image is `backends/python-aws/Dockerfile.lambda` (Mangum). The facade cloud endpoint for `aws-python` is the active alias Function URL (`blue_function_url` or `green_function_url`).

## Public DNS

`hybridcloud.vellamsetti.com` is a subdomain CNAME at GoDaddy. The target is the facade hostname from `terraform -chdir=infra/terraform/cloudflare output facade_hostname`. Nameservers stay at GoDaddy. TLS terminates at the facade on a certificate for that subdomain. Cross-backend failover is the facade policy, not DNS. Cloudflare Load Balancing and DNS round-robin are a future option and are not configured. Steps are in [`docs/runbooks/public-dns.md`](docs/runbooks/public-dns.md).

## Decisions still open

- AWS runtime is Lambda. Aliases `blue` and `green` are the color flip. Pin `blue_version` or `green_version` to keep one color on an older published version.
- The new AWS account id for Cognito. Do not reuse `308639168050`. Every account id, token, and billing account in this repo is a placeholder.
- Cosmos and the Firestore emulator are the heavy local pods. Drop them from the deps overlay if the 24 GB Mac is tight; the APIs still serve fixtures from memory.
