"""Admin-permission census (design H1): everything the bootstrap's one ``admin`` grant can do, pinned.

Runtime authorization is ``PermissionSpec.default_roles`` (the kernel default is ``("admin",)``), so the first admin
holds every composed permission whose ``default_roles`` include ``admin``, not only ERP's three. This test pins that
list as a literal: a module bump or a new ERP permission that widens ``admin`` turns it red and gets reviewed, and the
PR body shows the list to the approver.

If this fails after a pin change, the failure message prints the exact additions and removals; update the literal only
after the widening has been reviewed.
"""

from erp_v2 import access
from erp_v2.assembly import assembly

#: Reviewed 2026-12-20 at the versions LOCKED in uv.lock (kernel a112, billing a18, durable-timers a5). Sorted.
#: durable-timers a5 declares jobs.read/run/manage (tenant-wide job control, every module's jobs) with admin as the
#: default role; the adoption PR names this widening. No route or runner uses them yet.
ADMIN_HELD_PERMISSIONS = (
    "billing.opening_late_item.record",
    "billing.withholding.freeze",
    "billing.withholding.release",
    "durable_timers.jobs.manage",
    "durable_timers.jobs.read",
    "durable_timers.jobs.run",
    "erp.finance.payables.write",
    "erp.payroll.manage",
    "erp.web.access",
)


def admin_held() -> set[str]:
    held: set[str] = set()
    for module in assembly.modules:
        for spec in getattr(module, "permissions", ()) or ():
            if "admin" in tuple(spec.default_roles):
                held.add(spec.code)
    return held


def test_admin_held_permissions_equal_the_pinned_list():
    actual = admin_held()
    expected = set(ADMIN_HELD_PERMISSIONS)
    assert actual == expected, f"admin gained {sorted(actual - expected)}; admin lost {sorted(expected - actual)}"
    assert list(ADMIN_HELD_PERMISSIONS) == sorted(ADMIN_HELD_PERMISSIONS)


def test_admin_holds_none_of_the_finance_or_payroll_approval_powers():
    assert not access.NEW_PERMISSION_CODES & admin_held()


def test_bootstrap_grants_admin_only_never_a_new_role():
    from erp_v2 import bootstrap

    assert bootstrap.POLICY.initial_role_slug == "admin"
    assert not {role.slug for role in bootstrap.POLICY.roles} & set(access.NEW_ROLES)
