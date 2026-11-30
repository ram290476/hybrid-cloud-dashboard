.PHONY: test test-go test-python test-dotnet test-node demo dev-token contract-test terraform-validate images cluster-up cluster-down local-seed dash-import invdash-mirror pf-emulators pf-gateway sync-status lint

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
	python3 -m pytest backends/python-aws/tests scripts/test_local_seed.py scripts/test_dash_import.py scripts/test_invdash_mirror.py -q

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

# Read-only mirror of investor-dashboard lake prefixes onto the local disk.
# INVDASH_BUCKET is required. AWS_PROFILE defaults to invdash-mirror-ro.
# AWS_REGION defaults to us-west-1.
invdash-mirror:
	python3 scripts/invdash-mirror.py

sync-status:
	@set -a && . ./scripts/hcd-sync-env.sh && set +a && cd sync && HCD_SYNC_ONCE=1 go run ./cmd/hcd-sync -once

# HashiCorp Terraform is the infrastructure tool. Each root sets
# required_version >= 1.6.0. CI installs Terraform 1.9.8. Validate only.
# Build the two images whose Dockerfiles copy libs/otellog. No registry push.
images:
	docker build -f facade/Dockerfile -t hcd-facade:ci .
	docker build -f backends/go-gcp/Dockerfile -t hcd-go-gcp:ci .

terraform-validate:
	@set -e; for dir in infra/terraform/gcp infra/terraform/aws infra/terraform/azure infra/terraform/cloudflare infra/terraform/aws/modules/lambda-url infra/terraform/labs/eks infra/terraform/labs/aks infra/terraform/labs/gke; do \
	  echo "== $$dir"; \
	  terraform -chdir=$$dir init -backend=false -input=false -lockfile=readonly >/tmp/hcd-tf-init.log; \
	  terraform -chdir=$$dir validate; \
	done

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
	helm upgrade --install eg oci://docker.io/envoyproxy/gateway-helm --namespace envoy-gateway-system --create-namespace
	kubectl apply -k deploy/overlays/local

cluster-down:
	kind delete cluster --name hcd || true
	docker rm -f kind-registry || true

pf-emulators:
	kubectl -n hcd-deps port-forward svc/minio 9000:9000 &
	kubectl -n hcd-deps port-forward svc/fake-gcs 4443:4443 &
	kubectl -n hcd-deps port-forward svc/azurite 10000:10000 &
	kubectl -n hcd-deps port-forward svc/dynamodb 8000:8000 &
	kubectl -n hcd-deps port-forward svc/firestore 8787:8080 &
	kubectl -n hcd-deps port-forward svc/cosmos 18081:8081 18080:8080 11234:1234 &

pf-gateway:
	kubectl -n envoy-gateway-system port-forward svc/$$(kubectl -n envoy-gateway-system get svc -l gateway.envoyproxy.io/owning-gateway-name=hcd -o jsonpath='{.items[0].metadata.name}') 8088:80

lint:
	gofmt -w libs facade backends/go-gcp sync
	python3 -m compileall -q backends/python-aws/src
