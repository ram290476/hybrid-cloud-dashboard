# Local kind loop. `tilt up` rebuilds the three backends, the facade, and the UI.
docker_build(
    "localhost:5001/hcd-go-gcp",
    ".",
    dockerfile = "backends/go-gcp/Dockerfile",
    only = ["backends/go-gcp", "libs", "contract"],
)
docker_build(
    "localhost:5001/hcd-python-aws",
    ".",
    dockerfile = "backends/python-aws/Dockerfile",
    only = ["backends/python-aws", "contract"],
)
docker_build(
    "localhost:5001/hcd-dotnet-azure",
    ".",
    dockerfile = "backends/dotnet-azure/Dockerfile",
    only = ["backends/dotnet-azure", "contract"],
)
docker_build(
    "localhost:5001/hcd-facade",
    ".",
    dockerfile = "facade/Dockerfile",
    only = ["facade", "libs/devjwt", "libs/otellog", "frontend"],
)
docker_build(
    "localhost:5001/hcd-frontend",
    ".",
    dockerfile = "frontend/Dockerfile",
    only = ["frontend", "deploy/base/frontend"],
)

# Local watchlist. The committed ConfigMap keeps WATCHLIST_TICKERS empty.
# This helper reads ~/.config/invdash-collectors.env (or INVDASH_COLLECTORS_ENV)
# or the gitignored file deploy/overlays/local/collectors/watchlist.local and
# injects that value into the rendered overlay so a Tilt reload does not wipe it.
# Missing files mean the empty default. See docs/invdash-collectors.md.
_watch_sources = str(local(
    ["python3", "scripts/invdash_local_watchlist.py", "--sources"],
    quiet = True,
)).split("\n")
for _src in _watch_sources:
    _src = _src.strip()
    if _src:
        watch_file(_src)

# kustomize() registers the overlay files with Tilt. The applied YAML is the
# same render with WATCHLIST_TICKERS filled from the untracked local file.
# Tilt rejects a second ConfigMap of the same name, so the value is injected
# into the kustomize output instead of applied twice.
_ = kustomize("deploy/overlays/local")
k8s_yaml(blob(str(local(
    ["python3", "scripts/invdash_local_watchlist.py", "--kustomize", "deploy/overlays/local"],
    quiet = True,
))))
k8s_resource("facade", port_forwards = "8080:8080")
k8s_resource("lgtm", port_forwards = "3000:3000", extra_pod_selectors = [{"app": "lgtm"}])
# Green stays at 0 replicas until a color flip. tilt ci must not wait for those pods.
k8s_resource("go-gcp-green", pod_readiness = "ignore")
k8s_resource("python-aws-green", pod_readiness = "ignore")
k8s_resource("dotnet-azure-green", pod_readiness = "ignore")
local_resource(
    "hcd-sync",
    cmd = "bash -c 'set -a; source scripts/hcd-sync-env.sh; set +a; cd sync && HCD_SYNC_ONCE=1 go run ./cmd/hcd-sync -once'",
    deps = ["sync", "libs/merge", "scripts/hcd-sync-env.sh"],
)

# Parquet collectors. The image downloads the pinned investor-dashboard tree
# during the build. CronJobs do not bind a port; 8080 stays the facade forward.
# INVDASH_REF is a build arg so a new pin changes the Tilt image tag. Override it
# with the INVDASH_REF environment variable. Keep the default in step with the
# Makefile and deploy/collectors/Dockerfile.
INVDASH_REF = os.getenv("INVDASH_REF", "bc235075f00691979e77e5c077d8a0d4be153e8f")
docker_build(
    "localhost:5001/hcd-data-jobs",
    ".",
    dockerfile = "deploy/collectors/Dockerfile",
    build_args = {"INVDASH_REF": INVDASH_REF},
    only = [
        "deploy/collectors/Dockerfile",
        "scripts/invdash_collectors.py",
        "scripts/invdash_lake_seed.py",
        "scripts/local_status_feed.py",
        "scripts/invdash-mirror.py",
    ],
)
