"""Route-composition controls over the EFFECTIVE route set (R0 F-A compensation).

Kernel a111 refuses a duplicate `(method, path)` and reserved paths only over
`APIRoute` entries in `app.routes`; on FastAPI 0.140 included routers are lazy
`_IncludedRouter` entries it skips, so a shadowing route would pass its check. These
tests run the same refusals over the effective set until the kernel does. They do not
patch the kernel.
"""

from __future__ import annotations

from collections import Counter

from route_support import effective_route_rows

RESERVED_PREFIXES = ("/health", "/docs", "/redoc", "/openapi.json", "/static", "/api")

#: Routes the kernel (or the readiness feature it mounts) owns under the reserved paths.
#: Keyed `(path, name)`: FastAPI adds HEAD beside GET on the docs routes.
KERNEL_OWNED = {
    ("/health", "health"),
    ("/health/ready", "health_ready"),
    ("/openapi.json", "openapi"),
    ("/openapi.json", "platform_openapi_document"),
    ("/docs", "swagger_ui_html"),
    ("/docs/oauth2-redirect", "swagger_ui_redirect"),
    ("/redoc", "redoc_html"),
}

#: Non-web (JSON API) prefixes this product serves besides the kernel's own.
API_PREFIXES = ("/integration/academy-sync",)


def _owned(row: tuple[str, str, str]) -> bool:
    return (row[1], row[2]) in KERNEL_OWNED


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def test_no_duplicate_method_and_path() -> None:
    counts = Counter((method, path) for method, path, _ in effective_route_rows())
    assert [key for key, n in counts.items() if n > 1] == []


def test_reserved_paths_belong_to_the_kernel() -> None:
    stray = [
        row
        for row in effective_route_rows()
        if any(_under(row[1], prefix) for prefix in RESERVED_PREFIXES) and not _owned(row)
    ]
    assert stray == []


def test_nothing_under_platform() -> None:
    # `platform_surface_enabled=False`: ERP serves no platform plane.
    assert [row for row in effective_route_rows() if _under(row[1], "/platform")] == []


def test_api_routes_are_not_web_surface_routes() -> None:
    api = [row for row in effective_route_rows() if not row[2].startswith("web:")]
    outside = [row for row in api if not _owned(row) and not any(_under(row[1], p) for p in API_PREFIXES)]
    assert outside == []
    # And a web-surface name never rides an API path.
    web_on_api = [
        row
        for row in effective_route_rows()
        if row[2].startswith("web:")
        and (_owned(row) or any(_under(row[1], p) for p in (*RESERVED_PREFIXES, *API_PREFIXES)))
    ]
    assert web_on_api == []
