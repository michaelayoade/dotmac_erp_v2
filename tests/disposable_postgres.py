"""One gate for every test that creates and drops databases and roles.

Allowed in hosted CI, whose service container is disposable, or against a
loopback server that says it is disposable itself: its ``cluster_name`` must be
``DISPOSABLE_CLUSTER``. That setting is fixed when the server starts, so a URL
pointed by mistake at a real or development database is refused.

Give the marker only to a throwaway container's start command, bound to
127.0.0.1 and with no named volume (``-c cluster_name=erp_v2_disposable_test``).
The checks raise explicitly: pytest keeps ``assert`` alive under ``python -O``
only in test files, not in a helper like this one.
"""

import os

import sqlalchemy as sa

DISPOSABLE_CLUSTER = "erp_v2_disposable_test"


def require_disposable_postgres(admin_url: sa.URL) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return
    if admin_url.host not in {"localhost", "127.0.0.1", "::1"} or admin_url.query:
        raise AssertionError("database tests need a plain loopback address")
    admin = sa.create_engine(admin_url, hide_parameters=True)
    try:
        with admin.connect() as connection:
            name = connection.scalar(sa.text("SELECT current_setting('cluster_name')"))
    finally:
        admin.dispose()
    if name != DISPOSABLE_CLUSTER:
        raise AssertionError("this PostgreSQL server is not marked as a disposable test server")
