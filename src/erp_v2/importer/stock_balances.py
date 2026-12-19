"""Rebuild ``stock_balances`` from the landed movements (importer fix 7, review R6).

``mod_inventory.stock_balances`` is a projection the inventory module owns; the importer writes movements only. Until it
is rebuilt, v2's stock page is empty and every issue fails as "0 available", and a receipt made before the rebuild would
record a wrong running figure for good. So the run packet calls ``rebuild_balances`` ONCE, after the import and BEFORE
anyone can write to stock.

The module's own ``rebuild_balance`` sums the movements of one item at one warehouse. It is safe to repeat and refuses a
negative result. It also refuses an INACTIVE item or warehouse, and it does not touch lot balances. This step therefore
lists the pairs it cannot rebuild instead of failing: inactive with no stock needs nothing; inactive WITH stock must be
named and settled in v1 (re-activated or counted to zero) before the packet goes on. Ids and counts only.

The caller owns the transaction (this step flushes, never commits). The tables enforce tenant row security: a session
without the tenant set sees no rows and would read as an empty, finished rebuild. The step therefore refuses a session
whose tenant setting is not the tenant asked for, returns ``pairs`` (item and warehouse pairs with a movement) and is
never ``complete`` when that is 0. Run it through ``erp_v2.importer.stock_balances_cli``, which binds the database
runtime first and commits only when complete."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class RebuildResult:
    rebuilt: int
    inactive_without_stock: int
    inactive_with_stock: tuple[tuple[str, str], ...]  # (item id, warehouse id): name and settle these in v1
    refused: tuple[tuple[str, str, str], ...]  # (item id, warehouse id, the module's error class)
    pairs: int = 0  # item and warehouse pairs with a movement; the packet compares it with the histories that landed

    @property
    def complete(self) -> bool:
        """Every pair with stock now has its balance, and there was at least one pair to rebuild."""

        return self.pairs > 0 and not self.inactive_with_stock and not self.refused


class TenantNotSet(Exception):
    """The session's tenant setting is not the tenant asked for: row security would hide every row."""


def _require_scope(db: Session, tenant_id: UUID | None) -> None:
    from dotmac_kernel.session_runtime import CANONICAL_TENANT_SETTING
    from sqlalchemy import text

    if tenant_id is None:
        raise TenantNotSet("tenant_required")
    current = db.execute(
        text("SELECT pg_catalog.current_setting(:name, true)"), {"name": CANONICAL_TENANT_SETTING}
    ).scalar()
    if not current or str(current) != str(tenant_id):
        raise TenantNotSet("session_tenant_not_set")


def rebuild_balances(db: Session, *, tenant_id: UUID | None) -> RebuildResult:
    _require_scope(db, tenant_id)
    from dotmac_inventory.models import Item, StockMovement, Warehouse
    from dotmac_inventory.service import InventoryError, rebuild_balance

    pairs = db.execute(
        select(StockMovement.item_id, StockMovement.warehouse_id, func.sum(StockMovement.quantity_delta))
        .where(StockMovement.tenant_id == tenant_id)
        .group_by(StockMovement.item_id, StockMovement.warehouse_id)
    ).all()
    inactive_items = set(
        db.scalars(select(Item.id).where(Item.tenant_id == tenant_id, Item.is_active.is_(False))).all()
    )
    inactive_warehouses = set(
        db.scalars(select(Warehouse.id).where(Warehouse.tenant_id == tenant_id, Warehouse.is_active.is_(False))).all()
    )
    rebuilt = inactive_without_stock = 0
    inactive_with_stock: list[tuple[str, str]] = []
    refused: list[tuple[str, str, str]] = []
    for item_id, warehouse_id, quantity in sorted(pairs, key=lambda r: (str(r[0]), str(r[1]))):
        if item_id in inactive_items or warehouse_id in inactive_warehouses:
            if quantity:
                inactive_with_stock.append((str(item_id), str(warehouse_id)))
            else:
                inactive_without_stock += 1
            continue
        try:
            rebuild_balance(db, tenant_id=tenant_id, item_id=item_id, warehouse_id=warehouse_id)
        except InventoryError as exc:
            refused.append((str(item_id), str(warehouse_id), type(exc).__name__))
            continue
        rebuilt += 1
    db.flush()
    return RebuildResult(rebuilt, inactive_without_stock, tuple(inactive_with_stock), tuple(refused), len(pairs))


__all__ = ["RebuildResult", "TenantNotSet", "rebuild_balances"]
