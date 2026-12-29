#!/usr/bin/env python3
"""Fill local ConfigMap WATCHLIST_TICKERS from an untracked file.

The committed overlay keeps WATCHLIST_TICKERS empty so a personal watchlist
never lands in git. Tilt, make deploy, and make cluster-up call this helper
so a Tilt reload does not wipe the ConfigMap.

Reads, in order:
  1. WATCHLIST_TICKERS in the process environment, when non-empty
  2. INVDASH_COLLECTORS_ENV, or ~/.config/invdash-collectors.env
  3. deploy/overlays/local/collectors/watchlist.local (gitignored)

Prints no API keys, ARNs, or ticker values except the ConfigMap YAML that
Kubernetes is about to apply. Default is the empty string.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import invdash_collectors as collectors  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
OVERLAY_WATCHLIST = REPO_ROOT / "deploy" / "overlays" / "local" / "collectors" / "watchlist.local"
DEFAULT_ENV_FILE = Path.home() / ".config" / "invdash-collectors.env"
WATCHLIST_LINE = re.compile(r"^(\s*WATCHLIST_TICKERS:\s*).*$", re.MULTILINE)
TICKER_OK = re.compile(r"^[A-Z0-9][A-Z0-9.\-]*$")


class WatchlistError(ValueError):
    pass


def env_file_path(env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    override = (env.get("INVDASH_COLLECTORS_ENV") or "").strip()
    if override:
        return Path(override).expanduser()
    home = (env.get("HOME") or "").strip()
    if home:
        return Path(home) / ".config" / "invdash-collectors.env"
    return DEFAULT_ENV_FILE


def _refuse_unsafe(label: str, value: str) -> str:
    body = value[:-1] if value.endswith("\n") else value
    if "\n" in body or "\r" in value:
        raise WatchlistError(f"{label} contains a newline")
    if "$(" in value or "`" in value:
        raise WatchlistError(f"{label} contains command substitution")
    return value


def parse_env_file(text: str) -> dict[str, str]:
    """Parse KEY=VALUE lines. Same refusal rules as invdash-collectors-secret.sh."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "$(" in line or "`" in line:
            raise WatchlistError("refusing command substitution in the env file")
        if "=" not in line:
            raise WatchlistError("refusing an env file line that is not KEY=VALUE")
        key, val = line.split("=", 1)
        key = key.strip()
        if not key or not key[0].isalpha() or any(ch for ch in key if not (ch.isalnum() or ch == "_")):
            raise WatchlistError("refusing an env file key that is not an uppercase name")
        if key != key.upper():
            raise WatchlistError("refusing an env file key that is not an uppercase name")
        values[key] = val
    return values


def normalize_watchlist(raw: str) -> str:
    text = _refuse_unsafe("WATCHLIST_TICKERS", (raw or "").strip())
    if not text:
        return ""
    symbols = collectors.parse_watchlist(text)
    for symbol in symbols:
        if not TICKER_OK.match(symbol):
            raise WatchlistError("WATCHLIST_TICKERS has a symbol that cannot go in the ConfigMap")
    return ",".join(symbols)


def read_overlay_file(path: Path) -> str:
    if not path.is_file():
        return ""
    text = path.read_text()
    if "$(" in text or "`" in text:
        raise WatchlistError(f"{path.name} contains command substitution")
    stripped = text.strip()
    if not stripped:
        return ""
    first = stripped.splitlines()[0]
    if "=" in first:
        parsed = parse_env_file(text)
        return parsed.get("WATCHLIST_TICKERS", "")
    return stripped.replace("\n", ",")


def source_paths(env: dict | None = None) -> list[Path]:
    env = os.environ if env is None else env
    paths = []
    env_path = env_file_path(env)
    if env_path.is_file():
        paths.append(env_path)
    if OVERLAY_WATCHLIST.is_file():
        paths.append(OVERLAY_WATCHLIST)
    return paths


def resolve_watchlist(env: dict | None = None) -> str:
    env = os.environ if env is None else env
    direct = (env.get("WATCHLIST_TICKERS") or "").strip()
    if direct:
        return normalize_watchlist(direct)
    env_path = env_file_path(env)
    if env_path.is_file():
        parsed = parse_env_file(env_path.read_text())
        from_file = (parsed.get("WATCHLIST_TICKERS") or "").strip()
        if from_file:
            return normalize_watchlist(from_file)
    overlay = read_overlay_file(OVERLAY_WATCHLIST)
    if overlay:
        return normalize_watchlist(overlay)
    return ""


def render_local_configmap(watchlist: str | None = None) -> str:
    value = resolve_watchlist() if watchlist is None else normalize_watchlist(watchlist)
    rendered = collectors.render_configmap(value)
    lines = rendered.splitlines()
    # Kustomize sets namespace hcd. A Tilt apply of this object must match.
    out = []
    inserted = False
    for line in lines:
        out.append(line)
        if not inserted and line.startswith("  name: invdash-collector-config"):
            out.append("  namespace: hcd")
            inserted = True
    return "\n".join(out) + "\n"


def inject_watchlist(stream: str, watchlist: str | None = None) -> str:
    value = resolve_watchlist() if watchlist is None else normalize_watchlist(watchlist)
    quoted = json.dumps(value)
    updated, count = WATCHLIST_LINE.subn(rf"\1{quoted}", stream, count=1)
    if count != 1:
        raise WatchlistError("rendered overlay has no WATCHLIST_TICKERS line to fill")
    return updated


def kustomize_overlay(overlay: str) -> str:
    """Render the local overlay with the same tool Tilt and kubectl already use."""
    import shutil
    import subprocess

    commands = []
    if shutil.which("kubectl"):
        commands.append(["kubectl", "kustomize", overlay])
    if shutil.which("kustomize"):
        commands.append(["kustomize", "build", overlay])
    if not commands:
        raise WatchlistError("kubectl kustomize or kustomize is required to render the local overlay")
    last_error = ""
    for argv in commands:
        proc = subprocess.run(argv, check=False, capture_output=True, text=True)
        if proc.returncode == 0:
            return proc.stdout
        last_error = proc.stderr.strip() or proc.stdout.strip() or argv[0]
    raise WatchlistError(f"could not render {overlay}: {last_error}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local WATCHLIST_TICKERS for the kind ConfigMap")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--sources", action="store_true", help="print untracked source paths, one per line")
    group.add_argument("--configmap", action="store_true", help="print the local ConfigMap YAML")
    group.add_argument("--inject", action="store_true", help="fill WATCHLIST_TICKERS in a YAML stream on stdin")
    group.add_argument("--kustomize", metavar="DIR", help="render DIR with kustomize and fill WATCHLIST_TICKERS")
    args = parser.parse_args(argv)
    try:
        if args.sources:
            for path in source_paths():
                print(path)
            return 0
        if args.configmap:
            sys.stdout.write(render_local_configmap())
            return 0
        if args.kustomize:
            sys.stdout.write(inject_watchlist(kustomize_overlay(args.kustomize)))
            return 0
        sys.stdout.write(inject_watchlist(sys.stdin.read()))
        return 0
    except WatchlistError as exc:
        print(f"invdash local watchlist: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
