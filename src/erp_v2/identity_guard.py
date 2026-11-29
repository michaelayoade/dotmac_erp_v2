"""The one ERP-side reader of ``party_role_grants`` for out-of-request processes.

``active_holder`` answers "is this party an active person of this tenant holding at least one of these roles",
and nothing else. A suspended person never counts as a holder.

Why this is not ``dotmac_kernel.deps.authorize_party`` (finding F-D): ``authorize_party`` resolves a permission code
through the process's installed permission catalogue, and raises ``UndeclaredPermissionError`` when none is installed.
The ERP CLIs (payee bulk, legacy AP settled/recognize, holdings) are such processes: no catalogue is installed there.
Installing ERP's catalogue just to ask one question would widen what a CLI imports and does, so this helper takes the
role slugs directly (callers derive them from ``PERMISSION_SPECS`` default_roles or name a fixed role) and uses the
kernel's exact arithmetic (``_holds_any_role``): grant joined to role on (tenant, role), both scoped to the tenant,
role slug in the given set. On top of that it requires the party to be an active person of the tenant, in the same
statement as the grant read, after taking the party lock.

Locking: with ``lock=True`` the party row is read ``FOR SHARE``. The kernel's ``set_party_active`` takes the party
``FOR UPDATE``, so a concurrent suspension either completes before this read (we see ``is_active = False``) or waits
until our transaction ends. PostgreSQL refuses ``FOR SHARE`` inside a READ ONLY transaction, so plan mode passes
``lock=False`` and apply re-checks with ``lock=True``.

Operational note: the share lock is held until the caller's transaction ends, so a long CLI apply makes that
approver's web login (FOR UPDATE) and any suspension of them wait until the apply commits. This is intended.
"""

from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID

import sqlalchemy as sa
from dotmac_kernel.models import Party, PartyRoleGrant, PartyType, Role
from sqlalchemy.orm import Session


def active_holder(db: Session, tenant_id: UUID, party_id: UUID, role_slugs: Iterable[str], *, lock: bool) -> bool:
    """True only for an active person of ``tenant_id`` holding any of ``role_slugs``. Fails closed on no roles."""

    slugs = tuple(sorted(set(role_slugs)))
    if not slugs:
        return False
    party_query = (
        sa.select(Party.id)
        .where(Party.tenant_id == tenant_id)
        .where(Party.id == party_id)
        .where(Party.party_type == PartyType.person)
        .where(Party.is_active.is_(True))
    )
    if lock:
        party_query = party_query.with_for_update(read=True, of=Party)
    if db.scalar(party_query) is None:
        return False
    granted = db.scalar(
        sa.select(PartyRoleGrant.id)
        .join(Role, (Role.id == PartyRoleGrant.role_id) & (Role.tenant_id == PartyRoleGrant.tenant_id))
        .join(Party, (Party.id == PartyRoleGrant.party_id) & (Party.tenant_id == PartyRoleGrant.tenant_id))
        .where(PartyRoleGrant.tenant_id == tenant_id)
        .where(PartyRoleGrant.party_id == party_id)
        .where(Role.tenant_id == tenant_id)
        .where(Role.slug.in_(slugs))
        .where(Party.is_active.is_(True))
        .limit(1)
    )
    return granted is not None


__all__ = ["active_holder"]
