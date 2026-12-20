"""Adoption of durable-timers a5 and approvals a10: typed-claim binding and the admin permissions."""

from __future__ import annotations

from dotmac_kernel.prerequisites import OUTBOX_TYPED_CLAIM_V1

from erp_v2.assembly import assembly
from erp_v2.migration_bindings import ASSEMBLY_PREREQUISITE_BINDINGS

TIMERS_PERMISSIONS = {
    "durable_timers.jobs.manage",
    "durable_timers.jobs.read",
    "durable_timers.jobs.run",
}


def test_typed_claim_is_bound_once_to_the_pinned_kernel_revision() -> None:
    bound = [b for b in ASSEMBLY_PREREQUISITE_BINDINGS if b.prerequisite == OUTBOX_TYPED_CLAIM_V1.name]
    assert len(bound) == 1
    assert bound[0].provider_revision == "0037_definer_search_path_pg_temp"
    assert bound[0].provider_owner == "kernel"


def test_every_module_prerequisite_has_a_binding() -> None:
    bound = {b.prerequisite for b in ASSEMBLY_PREREQUISITE_BINDINGS}
    required = {
        name
        for module in assembly.modules
        for attr in ("requires", "tenant_requires", "platform_requires", "runtime_requires")
        for name in getattr(module, attr, ()) or ()
    }
    assert OUTBOX_TYPED_CLAIM_V1.name in required
    assert required - bound == set()


def test_timers_permissions_are_declared_for_admin_only() -> None:
    specs = {
        spec.code: tuple(spec.default_roles)
        for module in assembly.modules
        for spec in getattr(module, "permissions", ()) or ()
        if spec.code.startswith("durable_timers.")
    }
    assert set(specs) == TIMERS_PERMISSIONS
    assert all(roles == ("admin",) for roles in specs.values())
