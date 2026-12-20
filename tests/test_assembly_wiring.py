"""Runtime wiring: full released composition, readiness probes the DB."""

from __future__ import annotations

import subprocess
import sys

from dotmac_kernel.planes import ModulePlane
from route_support import ROOT, subprocess_env

from erp_v2 import readiness
from erp_v2.assembly import assembly

# Selected released versions per mounted module (waves 1-6). A pin bump
# updates this dict, pyproject.toml, uv.lock and EXPECTED_HEADS together.
# Verify publication using release/tag evidence; changelog headings can lag.
EXPECTED_MODULE_VERSIONS = {
    "erp_shell.readiness": None,
    "erp_academy_sync": None,
    "erp_web": None,
    "erp_revenue": None,
    "erp_receivables_producer": None,
    "erp_customers_web": None,
    "erp_revenue_approval": None,
    "erp_supplier_credit_notes": None,
    "erp_legacy_reentry": None,
    "erp_banking": None,
    "erp_payee_bank": None,
    "erp_supplier_payments": None,
    "erp_payroll_payouts": None,
    "erp_staff_loans": None,
    "erp_journals": None,
    "erp_banking_statements": None,
    "erp_banking_reconciliation": None,
    "erp_cash_gl": None,
    "erp_access": None,
    "erp_governance": None,
    "erp_billing_gl": None,
    "erp_holdings": None,
    "erp_payroll": None,
    "erp_payroll_run": None,
    "accounting": "0.1.0a3",
    "ai_operations": "0.1.0a1",
    "analytics": "0.1.0a1",
    "approvals": "0.1.0a10",
    "assets": "0.1.0a1",
    "banking": "0.1.0a1",
    "billing": "0.1.0a18",
    "collections": "0.1.0a1",
    "commercial_agreements": "0.1.0a4",
    "customers": "0.1.0a2",
    "documents": "0.1.0a1",
    "durable_timers": "0.1.0a5",
    "expenses": "0.1.0a2",
    "files": "0.1.0a7",
    "finance": "0.2.0a1",
    "forms": "0.2.0a1",
    "imports": "0.2.0a1",
    "inbox": "0.1.0a3",
    "inventory": "0.2.0a1",
    "numbering": "0.1.0a3",
    "party": "0.1.0a1",
    "payables": "0.1.0a7",
    "payments": "0.1.0a3",
    "payroll": "0.1.0a7",
    "people": "0.1.0a2",
    "procurement": "0.1.0a1",
    "projects": "0.1.0a1",
    "sales": "0.1.0a1",
    "tax": "0.1.0a7",
    "ticketing": "0.1.0a4",
    "workflow_runtime": "0.1.0a1",
}


def test_all_released_modules_mounted_at_released_pins() -> None:
    versions = {getattr(m, "code", getattr(m, "name", "")): getattr(m, "version", None) for m in assembly.modules}
    assert versions == EXPECTED_MODULE_VERSIONS


def test_plane_selections() -> None:
    # Kernel normalizes plane order; compare as sets. files keeps its
    # platform plane (legacy evidence); other selectable modules are
    # tenant-only here.
    selections = {s.module: set(s.planes) for s in assembly.module_planes}
    assert selections == {
        "approvals": {ModulePlane.TENANT},
        "billing": {ModulePlane.TENANT},
        "collections": {ModulePlane.TENANT},
        "durable_timers": {ModulePlane.TENANT},
        "files": {ModulePlane.TENANT, ModulePlane.PLATFORM},
        "numbering": {ModulePlane.TENANT},
        "ticketing": {ModulePlane.TENANT},
    }


def test_tenancy_is_multi() -> None:
    # ERP is multi-tenant (legacy product_assembly.py declares the same).
    assert assembly.tenancy == "multi"


def test_readiness_probe_shell_mode_without_dsn(monkeypatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    ok, _ = readiness.readiness_probe()
    assert ok is True


def test_readiness_probe_fails_when_dsn_declared_but_runtime_missing(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:x@127.0.0.1:1/none")

    def _raise():
        from dotmac_kernel.session_runtime import NoDatabaseRuntimeError

        raise NoDatabaseRuntimeError("unbound")

    monkeypatch.setattr(readiness, "resolve_database_runtime", _raise)
    ok, _ = readiness.readiness_probe()
    assert ok is False


def test_htmx_browser_capability_is_provisioned() -> None:
    """A packaged module surface that needs htmx 2 must not fail the boot."""
    provided = {(c.code, c.contract_version) for c in assembly.browser_capabilities}
    assert ("htmx", 2) in provided


def test_surface_selection_is_an_explicit_literal() -> None:
    """Selection is stated, not derived from the manifests (R0 F1): no packaged
    module surface or API router yet, ERP-local routers and legacy web routers
    named one by one."""
    selection = assembly.surface_selection
    assert selection is not None and not selection.select_all
    assert set(selection.api_routers) == {"erp_shell.readiness", "erp_academy_sync"}
    legacy = {code for code, surface in selection.surfaces if surface == "legacy"}
    assert len(legacy) == 17 and len(selection.surfaces) == 17
    assert {"erp_web", "erp_journals", "erp_payroll_payouts"} <= legacy


def test_production_refuses_an_assembly_without_surface_selection() -> None:
    """Regression guard for #1171: an unset `surface_selection` must not boot in production."""

    code = (
        "from dataclasses import replace\n"
        "from dotmac_kernel import create_app\n"
        "from erp_v2.assembly import assembly\n"
        "create_app(replace(assembly, surface_selection=None))\n"
    )
    done = subprocess.run(  # noqa: S603 - fixed interpreter and fixed source
        [sys.executable, "-c", code],
        cwd=ROOT,
        env=subprocess_env(ENVIRONMENT="production"),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode != 0
    assert "sets no surface_selection" in done.stderr
