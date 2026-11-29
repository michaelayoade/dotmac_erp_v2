"""Committed route inventory (R0 F1/F2).

`surface_selection` keeps a NEW module, router set or surface from mounting, but
a route added inside an already-selected feature mounts. A pin bump that adds,
removes or renames a mounted route fails here, in the pin PR.

The inventory is the EFFECTIVE route set with the web surface on (see
`route_support`): the kernel's own `route_inventory` skips FastAPI 0.140's lazy
`_IncludedRouter` entries and CI has no `DATABASE_URL`, so it would see two rows.
The floors below stop this test from going hollow again.

To update after a deliberate change, copy the JSON printed by the failure into
`tests/route_inventory.json` and review the diff.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from route_support import route_inventory_rows

SNAPSHOT = Path(__file__).with_name("route_inventory.json")

LOGIN_PAGE = ["GET", "/login", "web:staff_admin:erp_web:legacy:login_page"]


def test_inventory_is_not_hollow() -> None:
    actual = [list(row) for row in route_inventory_rows()]
    web = [row for row in actual if row[2].startswith("web:")]
    assert len(web) >= 140, f"only {len(web)} web rows: the web surface is not mounted"
    assert LOGIN_PAGE in actual
    assert ["GET", "/health", "health"] in actual
    assert ["POST", "/integration/academy-sync/completions", "receive_completion"] in actual


def test_mounted_routes_match_the_committed_snapshot() -> None:
    actual = [list(row) for row in route_inventory_rows()]
    expected = json.loads(SNAPSHOT.read_text())
    if actual != expected:
        added = [row for row in actual if row not in expected]
        removed = [row for row in expected if row not in actual]
        pytest.fail(
            f"route inventory changed: +{len(added)} -{len(removed)}\n"
            f"ADDED: {json.dumps(added)}\nREMOVED: {json.dumps(removed)}\n"
            f"FULL:{json.dumps(actual)}"
        )


DOCS_ROWS = {
    ("GET", "/docs", "swagger_ui_html"),
    ("GET", "/docs/oauth2-redirect", "swagger_ui_redirect"),
    ("GET", "/openapi.json", "openapi"),
    ("GET", "/redoc", "redoc_html"),
    ("HEAD", "/docs", "swagger_ui_html"),
    ("HEAD", "/docs/oauth2-redirect", "swagger_ui_redirect"),
    ("HEAD", "/openapi.json", "openapi"),
    ("HEAD", "/redoc", "redoc_html"),
}


def test_production_routes_are_the_snapshot_without_docs() -> None:
    """Production is not left unsnapshotted: it differs from the committed (test) set only by the
    docs policy. The 8 docs GET/HEAD rows go; the kernel's `platform_openapi_document` stays."""
    expected = {tuple(row) for row in json.loads(SNAPSHOT.read_text())}
    assert DOCS_ROWS <= expected
    expected = (expected - DOCS_ROWS) | {("GET", "/openapi.json", "platform_openapi_document")}
    assert set(route_inventory_rows("production")) == expected
