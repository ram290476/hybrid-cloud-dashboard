#!/bin/bash
# Apply one collector, seed, or sync Job on kind-hcd.
# The image is the one already on cronjob/invdash-sync, so a Tilt tag and a
# kind-loaded :dev tag both work. NAME is required. This script does not run
# the test suite.
set -euo pipefail
set +x

name="${1:-}"
timeout="${2:-3600}"
context="kind-hcd"

if [ -z "$name" ]; then
  echo "usage: make collect NAME=daily-prices" >&2
  exit 1
fi

if ! image="$(kubectl --context "$context" -n hcd get cronjob invdash-sync -o jsonpath='{.spec.jobTemplate.spec.template.spec.containers[0].image}')"; then
  echo "kubectl --context ${context} could not read cronjob/invdash-sync. Run tilt up or make deploy." >&2
  exit 1
fi
if [ -z "$image" ]; then
  echo "cronjob/invdash-sync has no image. Run tilt up or make deploy." >&2
  exit 1
fi

root="$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)"

# Fail before creating the Job when this collector reads the watchlist and the
# ConfigMap has none. The pod has no AWS credentials, so it cannot fall back to
# the prefs table. The value is read from the ConfigMap, not from this shell.
watchlist="$(kubectl --context "$context" -n hcd get configmap invdash-collector-config -o jsonpath='{.data.WATCHLIST_TICKERS}' 2>/dev/null || true)"
WATCHLIST_TICKERS="$watchlist" python3 "$root/scripts/invdash_collectors.py" watchlist-check "$name"
job="invdash-manual-${name}"
manifest="$(mktemp)"
trap 'rm -f "$manifest"' EXIT

python3 "$root/scripts/invdash_collectors.py" job "$name" --image "$image" > "$manifest"
kubectl --context "$context" -n hcd delete job "$job" --ignore-not-found
kubectl --context "$context" apply -f "$manifest"
if ! kubectl --context "$context" -n hcd wait --for=condition=complete "job/${job}" --timeout="${timeout}s"; then
  kubectl --context "$context" -n hcd logs "job/${job}" || true
  exit 1
fi
