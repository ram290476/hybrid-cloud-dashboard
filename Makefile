.PHONY: test test-go test-python test-dotnet test-node demo dev-token contract-test terraform-validate images cluster-up cluster-down deploy local-seed dash-import lake-publish invdash-mirror pf-emulators pf-gateway sync-status lint collect collect-list collect-list-image collect-seed collect-sync collect-sync-dry-run collect-sync-serving-json collect-ls collect-dashboard-build collect-ticker-added collect-stock-payloads collect-status collect-secrets collect-render

export PATH := $(HOME)/.dotnet:$(PATH)
DOTNET ?= dotnet

test: test-go test-python test-dotnet test-node contract-test

test-go:
	cd libs/merge && go test ./...
	cd libs/otellog && go test ./...
	cd facade && go test ./...
	cd backends/go-gcp && go test ./...
	cd sync && go test ./...

test-python:
	python3 -m pytest backends/python-aws/tests scripts/test_local_seed.py scripts/test_dash_import.py scripts/test_lake_publish.py scripts/test_invdash_mirror.py scripts/test_invdash_collectors.py scripts/test_local_status_feed.py -q

test-dotnet:
	$(DOTNET) test backends/dotnet-azure/tests/DashboardApi.Tests/DashboardApi.Tests.csproj --nologo

test-node:
	node --test frontend/*.test.js
	@set -e; for f in frontend/*.js frontend/*.mjs; do \
	  case "$$f" in *.test.js) ;; *) node --check "$$f" ;; esac; \
	done

dev-token:
	@python3 scripts/dev_token.py

contract-test:
	python3 scripts/contract-test.py

demo:
	bash scripts/demo.sh

local-seed:
	python3 scripts/local-seed.py

# Read-only copy of investor-dashboard serving/ into the local emulators.
# DASH_BUCKET, AWS_PROFILE, and AWS_REGION come from the environment.
dash-import:
	python3 scripts/dash-import.py

# Copy lake serving outputs into the three local emulators. No cloud credentials.
# LAKE_DIR defaults to /var/lib/invdash/lake. See docs/lake-publish.md.
lake-publish:
	python3 scripts/lake-publish.py

# Read-only mirror of investor-dashboard lake prefixes onto the local disk.
# INVDASH_BUCKET is required. AWS_PROFILE defaults to invdash-mirror-ro.
# AWS_REGION defaults to us-west-1.
invdash-mirror:
	python3 scripts/invdash-mirror.py

# Parquet collectors on kind cluster hcd. Schedules live in
# deploy/overlays/local/collectors. Host port 8080 stays the facade.
collect-list:
	python3 scripts/invdash_collectors.py list

collect-list-image:
	docker run --rm --entrypoint python3 hcd-data-jobs:ci services/data-jobs/scripts/local_collect.py list

collect-render:
	python3 scripts/invdash_collectors.py render deploy/overlays/local/collectors

collect-secrets:
	bash scripts/invdash-collectors-secret.sh

# NAME is required. The recipe is a script so the shell command "test" cannot
# be read as the test target. The script reads the image from the live CronJob.
collect:
	bash scripts/invdash-collect-job.sh "$(NAME)" "$(TIMEOUT)"

collect-seed:
	@$(MAKE) collect NAME=seed TIMEOUT=21600

collect-sync:
	@$(MAKE) collect NAME=sync TIMEOUT=7200

collect-sync-dry-run:
	@$(MAKE) collect NAME=sync-dry-run TIMEOUT=7200

# Cutover upload of the JSON allowlist. The Job stays blocked while
# INVDASH_CUTOVER_GATE is false. This target does not disable AWS schedules.
collect-sync-serving-json:
	@$(MAKE) collect NAME=sync-serving-json TIMEOUT=7200

collect-ls:
	@$(MAKE) collect NAME=ls TIMEOUT=300

# Local stand-ins for the EventBridge rules. dashboard-build publishes when a
# finished collector left it pending. ticker-added runs the ticker-added
# collectors for symbols new in WATCHLIST_TICKERS. Neither uploads anything.
collect-dashboard-build:
	@$(MAKE) collect NAME=dashboard-build TIMEOUT=3600

collect-ticker-added:
	@$(MAKE) collect NAME=ticker-added TIMEOUT=21600

# Per-stock serving JSON from the lake. Writes serving/stock/<T>.json (with
# deep_dive) and serving/funds/<T>.json. Does not upload. See docs/stock-payloads.md.
.PHONY: collect-stock-payloads
collect-stock-payloads:
	@$(MAKE) collect NAME=stock-payloads TIMEOUT=3600

# Rebuild serving/status.json in the local lake. No CronJob: AWS status-feed
# has no schedule. The Job does not upload and does not open the cutover gate.
collect-status:
	@$(MAKE) collect NAME=status-feed TIMEOUT=600

# Lake-only JSON collectors. Local CronJobs run on kind; these targets run one Job.
# They write to the invdash-lake PVC and do not upload. See docs/invdash-collectors.md.
.PHONY: collect-fund-profile collect-deep-dive-collect collect-q2-company-ir-collect
collect-fund-profile:
	@$(MAKE) collect NAME=fund-profile TIMEOUT=120

collect-deep-dive-collect:
	@$(MAKE) collect NAME=deep-dive-collect TIMEOUT=300

collect-q2-company-ir-collect:
	@$(MAKE) collect NAME=q2-company-ir-collect TIMEOUT=1800

sync-status:
	@set -a && . ./scripts/hcd-sync-env.sh && set +a && cd sync && HCD_SYNC_ONCE=1 go run ./cmd/hcd-sync -once

# HashiCorp Terraform is the infrastructure tool. Each root sets
# required_version >= 1.6.0. CI installs Terraform 1.9.8. Validate only.
# Build the images CI checks. No registry push and no deploy.
# INVDASH_REF pins the investor-dashboard tree inside hcd-data-jobs.
# The default is investor-dashboard main after pull request 340 merged.
INVDASH_REF ?= bc235075f00691979e77e5c077d8a0d4be153e8f
TIMEOUT ?= 3600
images:
	docker build -f facade/Dockerfile -t hcd-facade:ci .
	docker build -f backends/go-gcp/Dockerfile -t hcd-go-gcp:ci .
	docker build -f deploy/collectors/Dockerfile --build-arg INVDASH_REF=$(INVDASH_REF) -t hcd-data-jobs:ci .
	docker run --rm --entrypoint python3 -e PYTHONPATH=/opt/hcd hcd-data-jobs:ci -c "import invdash_collectors"

# The data-jobs image tag follows INVDASH_REF (dev-<first 12 chars>), so a new
# pin gives a new tag. deploy always runs docker build; with a warm layer cache
# that is quick, and it also picks up edits to the copied scripts. It loads the
# tag into kind, then rewrites the data-jobs image in the rendered overlay to
# that tag before applying, so `make deploy INVDASH_REF=<sha>` works without
# regenerating the manifests. Tilt uses its own tag; make collect reads
# whichever tag the CronJob is running.
DATA_JOBS_IMAGE ?= localhost:5001/hcd-data-jobs
DATA_JOBS_TAG ?= dev-$(shell printf '%s' '$(INVDASH_REF)' | tr -c 'A-Za-z0-9._-' '-' | cut -c1-12)
deploy:
	@set -eu; \
	img="$(DATA_JOBS_IMAGE):$(DATA_JOBS_TAG)"; \
	raw="$$(mktemp)"; pinned="$$(mktemp)"; \
	trap 'rm -f "$$raw" "$$pinned"' EXIT; \
	docker build -f deploy/collectors/Dockerfile --build-arg INVDASH_REF=$(INVDASH_REF) -t "$$img" .; \
	kind load docker-image "$$img" --name hcd; \
	kubectl --context kind-hcd kustomize deploy/overlays/local | python3 scripts/invdash_local_watchlist.py --inject > "$$raw"; \
	sed "s|$(DATA_JOBS_IMAGE):[A-Za-z0-9._-]*|$$img|g" "$$raw" > "$$pinned"; \
	kubectl --context kind-hcd apply -f "$$pinned"

terraform-validate:
	terraform fmt -check -recursive infra/terraform
	@set -e; for dir in infra/terraform/gcp infra/terraform/aws infra/terraform/azure infra/terraform/cloudflare infra/terraform/aws/modules/lambda-url infra/terraform/labs/eks infra/terraform/labs/aks infra/terraform/labs/gke; do \
	  echo "== $$dir"; \
	  terraform -chdir=$$dir init -backend=false -input=false -lockfile=readonly >/tmp/hcd-tf-init.log; \
	  terraform -chdir=$$dir validate; \
	done
	terraform -chdir=infra/terraform/aws test

cluster-up:
	@if ! docker inspect kind-registry >/dev/null 2>&1; then \
	  docker run -d --name kind-registry --restart=always -p 127.0.0.1:5001:5000 registry:2; \
	else \
	  docker start kind-registry >/dev/null; \
	fi
	@if kind get clusters 2>/dev/null | grep -qx hcd; then \
	  echo "kind cluster hcd already exists; leaving it in place"; \
	else \
	  kind create cluster --name hcd --config deploy/local/kind-config.yaml; \
	fi
	@docker network connect kind kind-registry >/dev/null 2>&1 || true
	@for node in $$(kind get nodes --name hcd); do \
	  docker exec "$$node" mkdir -p /etc/containerd/certs.d/localhost:5001; \
	  printf '%s\n' '[host."http://kind-registry:5000"]' | docker exec -i "$$node" cp /dev/stdin /etc/containerd/certs.d/localhost:5001/hosts.toml; \
	done
	helm --kube-context kind-hcd upgrade --install eg oci://docker.io/envoyproxy/gateway-helm --namespace envoy-gateway-system --create-namespace
	kubectl --context kind-hcd kustomize deploy/overlays/local | python3 scripts/invdash_local_watchlist.py --inject | kubectl --context kind-hcd apply -f -

cluster-down:
	kind delete cluster --name hcd || true
	docker rm -f kind-registry || true

pf-emulators:
	kubectl --context kind-hcd -n hcd-deps port-forward svc/minio 9000:9000 &
	kubectl --context kind-hcd -n hcd-deps port-forward svc/fake-gcs 4443:4443 &
	kubectl --context kind-hcd -n hcd-deps port-forward svc/azurite 10000:10000 &
	kubectl --context kind-hcd -n hcd-deps port-forward svc/dynamodb 8000:8000 &
	kubectl --context kind-hcd -n hcd-deps port-forward svc/firestore 8787:8080 &
	kubectl --context kind-hcd -n hcd-deps port-forward svc/cosmos 18081:8081 18080:8080 11234:1234 &

pf-gateway:
	kubectl --context kind-hcd -n envoy-gateway-system port-forward svc/$$(kubectl --context kind-hcd -n envoy-gateway-system get svc -l gateway.envoyproxy.io/owning-gateway-name=hcd -o jsonpath='{.items[0].metadata.name}') 8088:80

lint:
	gofmt -w libs facade backends/go-gcp sync
	python3 -m compileall -q backends/python-aws/src
