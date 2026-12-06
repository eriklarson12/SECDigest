"""Assert production serves the API a commit describes (roadmap 18.1).

Heroku auto-deploys `main` and once skipped a release with CI green. This compares the
deployed `/openapi.json` with the schema `dump_openapi` built from the commit, polling while
the release rolls out. A fetch error counts as "not yet": the dyno restarts mid-release.

Stdlib only, so the workflow runs it without installing requirements.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from collections.abc import Callable
from typing import Any

Schema = dict[str, Any]
METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


def _operations(schema: Schema) -> dict[str, Any]:
    return {
        f"{method.upper()} {path}": operation
        for path, item in schema.get("paths", {}).items()
        for method, operation in item.items()
        if method in METHODS
    }


def _components(schema: Schema) -> dict[str, Any]:
    return schema.get("components", {}).get("schemas", {})


def _compare(kind: str, expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    lines = [f"{kind} missing from production: {key}" for key in sorted(expected.keys() - actual.keys())]
    lines += [f"{kind} only in production: {key}" for key in sorted(actual.keys() - expected.keys())]
    lines += [
        f"{kind} differs: {key}"
        for key in sorted(expected.keys() & actual.keys())
        if expected[key] != actual[key]
    ]
    return lines


def describe_drift(expected: Schema, actual: Schema) -> list[str]:
    """Empty when the documents are equal; otherwise one line per difference."""
    if expected == actual:
        return []
    lines = _compare("operation", _operations(expected), _operations(actual))
    lines += _compare("schema", _components(expected), _components(actual))
    if not lines:
        keys = sorted(k for k in expected.keys() | actual.keys() if expected.get(k) != actual.get(k))
        lines.append(f"documents differ outside operations and schemas: {', '.join(keys)}")
    return lines


def fetch_schema(url: str, timeout: float = 30) -> Schema:
    request = urllib.request.Request(url, headers={"User-Agent": "secdigest-deploy-check"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def wait_for_match(
    expected: Schema,
    fetch: Callable[[], Schema],
    wait: float,
    interval: float,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    """Polls until production matches or `wait` runs out. Returns the last drift, empty on a match."""
    deadline = clock() + wait
    while True:
        try:
            drift = describe_drift(expected, fetch())
        except Exception as exc:
            drift = [f"could not read production schema: {exc!r}"]
        if not drift:
            return []
        remaining = deadline - clock()
        if remaining <= 0:
            return drift
        print(f"not deployed yet ({drift[0]}{', …' if len(drift) > 1 else ''}); retrying", flush=True)
        sleep(min(interval, remaining))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Assert production serves this commit's API.")
    parser.add_argument("expected", help="schema written by scripts/dump_openapi.py")
    parser.add_argument("--url", required=True, help="production /openapi.json")
    parser.add_argument("--wait", type=float, default=0, help="seconds to keep polling (default 0)")
    parser.add_argument("--interval", type=float, default=30, help="seconds between polls (default 30)")
    args = parser.parse_args(argv)

    with open(args.expected, encoding="utf-8") as handle:
        expected = json.load(handle)

    drift = wait_for_match(expected, lambda: fetch_schema(args.url), args.wait, args.interval)
    if drift:
        print(f"production at {args.url} does not serve this commit's API:", file=sys.stderr)
        for line in drift:
            print(f"  {line}", file=sys.stderr)
        return 1
    print(f"production at {args.url} serves this commit's API")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
