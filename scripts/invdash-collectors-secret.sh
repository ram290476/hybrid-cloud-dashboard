#!/bin/bash
# Create the collector Secrets from the environment or the macOS Keychain.
# Prints secret names and key names only. Does not print secret values.
set -euo pipefail
set +x
umask 077

dry=0
if [ "${1:-}" = "--dry-run" ]; then
  dry=1
elif [ -n "${1:-}" ]; then
  echo "usage: invdash-collectors-secret.sh [--dry-run]" >&2
  exit 2
fi

ctx="kind-hcd"
ns="${KUBE_NAMESPACE:-hcd}"
env_file="${INVDASH_COLLECTORS_ENV:-${HOME:-}/.config/invdash-collectors.env}"

load_env_file() {
  [ -f "$env_file" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      ""|\#*) continue ;;
    esac
    case "$line" in
      *'$('*|*'`'*)
        echo "refusing command substitution in the env file" >&2
        exit 1
        ;;
    esac
    key="${line%%=*}"
    val="${line#*=}"
    case "$key" in
      [A-Z]*) ;;
      *)
        echo "refusing an env file key that is not an uppercase name" >&2
        exit 1
        ;;
    esac
    case "$val" in
      *$'\n'*)
        echo "refusing ${key} because the value contains a newline" >&2
        exit 1
        ;;
    esac
    if [ -z "${!key-}" ]; then
      export "${key}=${val}"
    fi
  done < "$env_file"
}

has_value() {
  local name="$1"
  if [ -n "${!name-}" ]; then
    return 0
  fi
  if [ "$(uname -s)" = "Darwin" ] && command -v security >/dev/null 2>&1; then
    local account service
    case "$name" in
      INVDASH_MIRROR_ACCESS_KEY_ID)
        account="invdash-mirror-ro"
        service="invdash-mirror-access-key-id"
        ;;
      INVDASH_MIRROR_SECRET_ACCESS_KEY)
        account="invdash-mirror-ro"
        service="invdash-mirror-secret-access-key"
        ;;
      *)
        account="invdash"
        service="invdash-collector-${name}"
        ;;
    esac
    if security find-generic-password -a "$account" -s "$service" >/dev/null 2>&1; then
      return 0
    fi
  fi
  return 1
}

read_value() {
  local name="$1"
  if [ -n "${!name-}" ]; then
    printf "%s" "${!name}"
    return 0
  fi
  if [ "$(uname -s)" = "Darwin" ] && command -v security >/dev/null 2>&1; then
    local account service
    case "$name" in
      INVDASH_MIRROR_ACCESS_KEY_ID)
        account="invdash-mirror-ro"
        service="invdash-mirror-access-key-id"
        ;;
      INVDASH_MIRROR_SECRET_ACCESS_KEY)
        account="invdash-mirror-ro"
        service="invdash-mirror-secret-access-key"
        ;;
      *)
        account="invdash"
        service="invdash-collector-${name}"
        ;;
    esac
    security find-generic-password -a "$account" -s "$service" -w
    return 0
  fi
  return 1
}

load_env_file

api_keys=(
  API_KEY_ALPACA_KEY_ID
  API_KEY_ALPACA_SECRET_KEY
  API_KEY_FINNHUB
  API_KEY_ALPHA_VANTAGE
  API_KEY_MASSIVE
  API_KEY_API_DATA_GOV
  API_KEY_SAM_GOV
  API_KEY_FRED
  API_KEY_FINRA_CLIENT_ID
  API_KEY_FINRA_CLIENT_SECRET
  API_KEY_BLS
  API_KEY_BEA
  API_KEY_CENSUS
  SEC_USER_AGENT
)

present_names() {
  local name
  local found=""
  for name in "$@"; do
    if has_value "$name"; then
      found="${found} ${name}"
    fi
  done
  printf "%s" "${found# }"
}

apply_env_secret() {
  local secret_name="$1"
  shift
  local names=("$@")
  local present
  present="$(present_names "${names[@]}")"
  if [ -z "$present" ]; then
    echo "skip secret ${secret_name} (no values)"
    return 1
  fi
  echo "secret ${secret_name} keys:${present// /, }"
  if [ "$dry" = 1 ]; then
    return 0
  fi
  local tmp name value
  tmp="$(mktemp)"
  # shellcheck disable=SC2064
  trap "rm -f ${tmp}" RETURN
  for name in $present; do
    value="$(read_value "$name")"
    case "$value" in
      *$'\n'*)
        echo "refusing ${name} because the value contains a newline" >&2
        exit 1
        ;;
    esac
    printf "%s=%s\n" "$name" "$value" >> "$tmp"
  done
  kubectl --context "$ctx" -n "$ns" create secret generic "$secret_name" \
    --from-env-file="$tmp" \
    --dry-run=client -o yaml | kubectl --context "$ctx" apply -f -
  rm -f "$tmp"
  trap - RETURN
  return 0
}

applied=0

if apply_env_secret invdash-collector-keys "${api_keys[@]}"; then
  applied=1
fi

if apply_env_secret invdash-bucket-name INVDASH_BUCKET; then
  applied=1
fi

ra_names=(INVDASH_RA_TRUST_ANCHOR_ARN INVDASH_RA_PROFILE_ARN INVDASH_WRITE_ROLE_ARN)
ra_present="$(present_names "${ra_names[@]}")"
ra_count="$(printf "%s" "$ra_present" | wc -w | tr -d " ")"
if [ "$ra_count" = 0 ]; then
  echo "skip secret invdash-ra-config (no values)"
elif [ "$ra_count" != 3 ]; then
  echo "invdash-ra-config needs INVDASH_RA_TRUST_ANCHOR_ARN, INVDASH_RA_PROFILE_ARN, and INVDASH_WRITE_ROLE_ARN together" >&2
  exit 1
elif apply_env_secret invdash-ra-config "${ra_names[@]}"; then
  applied=1
fi

if [ -n "${INVDASH_RA_CERT_FILE:-}" ] || [ -n "${INVDASH_RA_KEY_FILE:-}" ]; then
  if [ -z "${INVDASH_RA_CERT_FILE:-}" ] || [ -z "${INVDASH_RA_KEY_FILE:-}" ]; then
    echo "set both INVDASH_RA_CERT_FILE and INVDASH_RA_KEY_FILE" >&2
    exit 1
  fi
  if [ ! -s "$INVDASH_RA_CERT_FILE" ] || [ ! -s "$INVDASH_RA_KEY_FILE" ]; then
    echo "the certificate and private key files must exist and be non-empty" >&2
    exit 1
  fi
  echo "secret invdash-ra-cert keys: certificate private-key"
  if [ "$dry" = 0 ]; then
    kubectl --context "$ctx" -n "$ns" create secret generic invdash-ra-cert \
      --from-file="certificate=${INVDASH_RA_CERT_FILE}" \
      --from-file="private-key=${INVDASH_RA_KEY_FILE}" \
      --dry-run=client -o yaml | kubectl --context "$ctx" apply -f -
  fi
  applied=1
else
  echo "skip secret invdash-ra-cert (no values)"
fi

mirror_present="$(present_names INVDASH_MIRROR_ACCESS_KEY_ID INVDASH_MIRROR_SECRET_ACCESS_KEY)"
mirror_count="$(printf "%s" "$mirror_present" | wc -w | tr -d " ")"
if [ "$mirror_count" = 0 ]; then
  echo "skip secret invdash-mirror-ro (no values)"
elif [ "$mirror_count" != 2 ]; then
  echo "invdash-mirror-ro needs both INVDASH_MIRROR_ACCESS_KEY_ID and INVDASH_MIRROR_SECRET_ACCESS_KEY" >&2
  exit 1
else
  # Volume keys are access-key-id and secret-access-key, matching the seed mount.
  echo "secret invdash-mirror-ro keys: access-key-id secret-access-key"
  if [ "$dry" = 0 ]; then
    tmp="$(mktemp)"
    trap "rm -f ${tmp}" RETURN
    printf "access-key-id=%s\n" "$(read_value INVDASH_MIRROR_ACCESS_KEY_ID)" > "$tmp"
    printf "secret-access-key=%s\n" "$(read_value INVDASH_MIRROR_SECRET_ACCESS_KEY)" >> "$tmp"
    kubectl --context "$ctx" -n "$ns" create secret generic invdash-mirror-ro \
      --from-env-file="$tmp" \
      --dry-run=client -o yaml | kubectl --context "$ctx" apply -f -
    rm -f "$tmp"
    trap - RETURN
  fi
  applied=1
fi

if has_value WATCHLIST_TICKERS; then
  echo "configmap invdash-collector-config key: WATCHLIST_TICKERS"
  if [ "$dry" = 0 ]; then
    patch="$(WATCHLIST_TICKERS="$(read_value WATCHLIST_TICKERS)" python3 -c 'import json,os; print(json.dumps({"data":{"WATCHLIST_TICKERS":os.environ["WATCHLIST_TICKERS"]}}))')"
    kubectl --context "$ctx" -n "$ns" patch configmap invdash-collector-config --type merge -p "$patch"
  fi
else
  # Not an error: the Secrets above are still useful. The jobs that read the
  # watchlist refuse to run, with a clear message, until the ConfigMap has one.
  echo "warning: WATCHLIST_TICKERS is not set. If ConfigMap invdash-collector-config has none either, the collectors that read the watchlist will refuse to run. Set WATCHLIST_TICKERS (comma-separated symbols) in ${env_file} and run make collect-secrets again." >&2
fi

if [ "$dry" = 1 ]; then
  exit 0
fi
if [ "$applied" = 0 ]; then
  echo "no collector secrets were created; set values in the environment or ${env_file}" >&2
  exit 1
fi
