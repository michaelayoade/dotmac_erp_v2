"""F1 (R8 PR-4a, Michael ruling b): ERP's own permission reader for billing's opening-late-item permission.

Billing's ``ActorPermissionReader`` documents wiring over ``authorize_party``. That would give the power to every ERP
tenant ``admin`` (billing's default role), an unapproved widening. This reader answers ONE question instead: is the
named actor an active person of the tenant holding the ERP role ``opening_late_item_recorder``? That role is
created empty and has no default holder. Any other permission code is refused, so the a14 withholding codes are
denied by construction.

It never calls ``authorize_party`` (no catalogue exists in a holdings CLI process, finding F-D) and takes the party
share lock through ``identity_guard.active_holder(lock=True)``, so a concurrent suspension is serialised.
"""

from __future__ import annotations

from typing import Final
from uuid import UUID

from dotmac_billing.commands import OPENING_LATE_ITEM_PERMISSION
from dotmac_kernel.cache import TenantScope
from sqlalchemy.orm import Session

from erp_v2.access import HOLDING_LATE_ITEM_RECORD, PERMISSION_SPECS
from erp_v2.identity_guard import active_holder

# The role slugs come from the ERP permission's own spec, so the reader cannot drift from the profile.
LATE_ITEM_ROLES: Final = next(s for s in PERMISSION_SPECS if s.code == HOLDING_LATE_ITEM_RECORD).default_roles


class HoldingReleaseReader:
    """Structurally satisfies billing's ``ActorPermissionReader`` (``holds(scope=, actor_ref=, code=)``)."""

    def __init__(self, db: Session) -> None:
        self._db = db

    def holds(self, *, scope: object, actor_ref: str, code: str) -> bool:
        if code != OPENING_LATE_ITEM_PERMISSION or not isinstance(scope, TenantScope):
            return False
        try:
            party_id = UUID(actor_ref)
        except (ValueError, TypeError, AttributeError):
            return False
        if str(party_id) != actor_ref:  # canonical lower-case form only: the audit text and the check agree
            return False
        return active_holder(self._db, scope.tenant_id, party_id, LATE_ITEM_ROLES, lock=True)
