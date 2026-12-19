"""``python -m erp_v2.importer.stock_balances_cli``: rebuild ``stock_balances`` once, after the import (review C7).

The inventory module imports ``dotmac_kernel.db``, which builds a database connection from application settings the
moment it is imported. In a plain process that fails ("Could not parse SQLAlchemy URL") or, with ``DATABASE_URL`` set,
opens a SECOND connection. So this command does what ``erp_v2.bootstrap_cli`` does: it builds ONE engine from ONE named
variable, seals the kernel runtime strictly (``bind_database_runtime(runtime, required=True)``) BEFORE anything imports
``dotmac_kernel.db``, scopes one session to the tenant, rebuilds, and commits only when the rebuild is complete.

How this differs from ``bootstrap_cli`` and its rule H4 (docs/deployment.md): H4 forbids the bootstrap on a flip or
import destination because it CREATES a tenant, and the import already minted that tenant. This command creates no
tenant, no row outside ``stock_balances`` and nothing else; it needs the imported tenant to exist and is meant for an
import destination, once, after the import and before v2 opens. It keeps every guard bootstrap has that applies: the
DSN comes from one variable (popped on read), the process must not carry the other database variables, the engine hides
parameters, the login must not bypass row security, and nothing but counts is printed or written.

Exit codes: 0 complete and committed, 2 refused (nothing written), 4 incomplete (rolled back; counts say why).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Final
from uuid import UUID

DSN_ENV: Final = "ERP_STOCK_REBUILD_DATABASE_URL"
FORBIDDEN_ENV: Final = ("DATABASE_URL", "PLATFORM_DATABASE_URL", "MIGRATION_DATABASE_URL", "LEGACY_DATABASE_URL")
APPLICATION_NAME: Final = "dotmac-erp-v2-stock-balances"
EXIT_DONE: Final = 0
EXIT_REFUSED: Final = 2
EXIT_INCOMPLETE: Final = 4


class Refusal(Exception):
    """Sanitized refusal: the code is the only content."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def read_dsn(environ: dict[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    if any(name in env for name in FORBIDDEN_ENV):
        raise Refusal("forbidden_database_materials")
    raw = env.pop(DSN_ENV, "")
    if not raw or not raw.strip():
        raise Refusal("database_materials_required")
    import sqlalchemy as sa

    try:
        backend = sa.make_url(raw.strip()).get_backend_name()
    except Exception:  # unparseable DSN text must not appear anywhere
        raise Refusal("postgresql_required") from None
    if backend != "postgresql":
        raise Refusal("postgresql_required")
    return raw.strip()


def _run(url: str, tenant_id: UUID) -> dict[str, object]:
    import sqlalchemy as sa
    from dotmac_kernel.session_runtime import DatabaseRuntime, bind_database_runtime

    from erp_v2.database import connection_role_posture_problems

    engine = sa.create_engine(
        url,
        echo=False,
        hide_parameters=True,
        connect_args={"application_name": APPLICATION_NAME, "connect_timeout": 5},
    )
    try:
        runtime = DatabaseRuntime(engine=engine, platform_engine=engine)
        # Strict binding BEFORE anything can import dotmac_kernel.db (the inventory module does).
        bind_database_runtime(runtime, required=True)
        from erp_v2.importer.stock_balances import TenantNotSet, rebuild_balances

        db = runtime.session_factory()
        try:
            with runtime.tenant_scope(db, tenant_id):
                if connection_role_posture_problems(db.connection()):
                    raise Refusal("role_posture_refused")
                try:
                    result = rebuild_balances(db, tenant_id=tenant_id)
                except TenantNotSet as exc:
                    raise Refusal(str(exc)) from None
                committed = result.complete
                if committed:
                    db.commit()
                else:
                    db.rollback()
        finally:
            db.close()
    except sa.exc.SQLAlchemyError:
        raise Refusal("database_unavailable") from None
    finally:
        engine.dispose()
    return {
        "pairs": result.pairs,
        "rebuilt": result.rebuilt,
        "inactive_without_stock": result.inactive_without_stock,
        "inactive_with_stock": len(result.inactive_with_stock),
        "refused": len(result.refused),
        "complete": result.complete,
        "committed": committed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="erp_v2.importer.stock_balances_cli", description=__doc__)
    parser.add_argument("--tenant-id", required=True, type=UUID)
    parser.add_argument("--receipt", required=True, type=Path, help="new counts-only receipt file (mode 600)")
    args = parser.parse_args(argv)
    try:
        if args.receipt.exists():
            raise Refusal("receipt_exists")
        url = read_dsn()
        body = _run(url, args.tenant_id)
    except Refusal as refusal:
        print(json.dumps({"refused": refusal.code}, sort_keys=True))
        return EXIT_REFUSED
    from erp_v2.importer.history_cutoff import write_private_json

    try:
        body["receipt_sha256"] = write_private_json(args.receipt, body)
    except OSError as exc:
        body["receipt_error"] = type(exc).__name__
    print(json.dumps(body, sort_keys=True))
    return EXIT_DONE if body["committed"] else EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())
