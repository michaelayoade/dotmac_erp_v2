"""Effective route set of the ERP app, built with the web surface ON (R0 F-A).

Why a subprocess: `erp_v2.assembly` reads the environment at import. CI exports no
`DATABASE_URL`, so an in-process import mounts no web surface and serves only
`/health` and `/openapi.json`; the committed snapshot would then be hollow. The app is
built here with a fixed environment: a dummy DSN (engine construction opens no
connection; the port is unroutable and nothing connects), web ON, a stable docs policy.

Why a duck-typed walk: on FastAPI 0.140 `include_router` stores a lazy `_IncludedRouter`
in `app.routes`, which kernel a111's `route_inventory` and `_validate_route_collisions`
skip (`isinstance(route, APIRoute)`). The walk below mirrors the kernel's
`_effective_route_contexts` (an object exposing `effective_route_contexts()` yields its
flattened, prefix-aware routes; anything else is a route), so it counts the same set on
FastAPI 0.115 and 0.140. It compensates until the kernel itself walks the effective set.
"""

from __future__ import annotations

import functools
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Dummy DSN for building the app only: documentation-range host, never connected.
DUMMY_DSN = "postgresql+psycopg://snapshot@192.0.2.1:1/none"

APP_ENV = {
    "DATABASE_URL": DUMMY_DSN,
    "ERP_WEB_ENABLED": "true",
    "ENVIRONMENT": "test",
}

# Owner/source DSNs are refused in a runtime process (erp_v2.database).
_STRIPPED = ("MIGRATION_DATABASE_URL", "LEGACY_DATABASE_URL", "PLATFORM_DATABASE_URL")

_WALK = """
import json
from erp_v2.main import app

rows = []
for route in app.routes:
    contexts = getattr(route, "effective_route_contexts", None)
    for ctx in contexts() if callable(contexts) else (route,):
        for method in sorted(getattr(ctx, "methods", None) or ()):
            rows.append([method, ctx.path, ctx.name])
print("ROWS:" + json.dumps(rows))
"""


def subprocess_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIPPED}
    env.update(APP_ENV)
    env.update(overrides)
    return env


@functools.cache
def effective_route_rows(environment: str = "test") -> tuple[tuple[str, str, str], ...]:
    """Every effective `(method, path, name)` in mount order, duplicates KEPT.

    `environment` selects the kernel docs policy (and any production-only mount):
    `test` is the committed snapshot, `production` is checked against it.
    """

    done = subprocess.run(  # noqa: S603 - fixed interpreter and fixed source
        [sys.executable, "-c", _WALK],
        cwd=ROOT,
        env=subprocess_env(ENVIRONMENT=environment),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, f"route walk failed: {done.stderr[-2000:]}"
    line = next(line for line in done.stdout.splitlines() if line.startswith("ROWS:"))
    return tuple((m, p, n) for m, p, n in json.loads(line[len("ROWS:") :]))


def route_inventory_rows(environment: str = "test") -> list[tuple[str, str, str]]:
    """Sorted, deduplicated `(method, path, name)`, the snapshot's shape."""

    return sorted(set(effective_route_rows(environment)))
