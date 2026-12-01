"""``holdings_late_credit`` settings are editable through the settings CLI, and a stored value changes the late-commands
manifest and its sha. Hosted CI only (ERP_TEST_POSTGRES_URL)."""

from __future__ import annotations

import pytest
from dotmac_kernel.audit_actions import AuditActionRegistry, install_audit_actions
from dotmac_kernel.features import FeatureManifest
from dotmac_kernel.setting_domains import SettingDomainRegistry, install_setting_domains
from dotmac_kernel.setting_scopes import ScopeKindRegistry, SettingScope, install_scope_kinds
from dotmac_kernel.setting_value_types import SettingValueTypeRegistry, install_setting_value_types
from dotmac_kernel.settings_resolver import stored_at
from sqlalchemy.orm import Session
from test_ar_opening_pg import _app_admin_provision_grants  # noqa: F401  (hosted-Postgres fixture)
from test_late_commands_pg import doc, gap_item, legacy_of, manifest_of, plan
from test_late_items_pg import Late
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.billing_gl import settings_cli as cli
from erp_v2.billing_gl.feature import billing_gl_feature
from erp_v2.holdings import late_commands, late_settings
from erp_v2.holdings.feature import holdings_feature
from erp_v2.journals.routes import journals_web_feature

DOMAIN = "holdings_late_credit"
SHA = "a" * 64


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


@pytest.fixture(autouse=True, scope="module")
def _registries():
    manifests = [journals_web_feature, billing_gl_feature, holdings_feature, FeatureManifest(name="kernel_stub")]
    install_audit_actions(AuditActionRegistry.from_manifests(manifests))
    install_setting_domains(SettingDomainRegistry.from_manifests(manifests))
    install_setting_value_types(SettingValueTypeRegistry.from_manifests(manifests))
    install_scope_kinds(ScopeKindRegistry.from_manifests(manifests))


def spec_of(late, key, value):
    return cli.SettingSpecInput(late.tenant, DOMAIN, key, value, "ticket-1")


def observe(engine, spec, *, write, expected=None):
    with Session(engine) as db, db.begin():
        return cli.observe(db, spec, write=write, spec_sha256=SHA, operator_ref="op", expected_current_sha256=expected)


def stored(engine, late, key):
    with Session(engine) as db:
        row = stored_at(db, late_settings.DOMAIN, key, scope=SettingScope.tenant(late.tenant))
        return None if row is None else row.raw


def test_the_three_keys_are_set_through_the_cli_with_plan_apply_and_compare_and_set(engine):
    late = Late(engine)
    for key, value in (("target_rule", "hold"), ("order", "issued_at_desc,id"), ("split_across_targets", True)):
        spec = spec_of(late, key, value)
        report = observe(engine, spec, write=False)
        assert (report["change"], stored(engine, late, key)) == ("create", None)  # a plan writes nothing
        assert observe(engine, spec, write=True, expected="absent")["change"] == "create"
        assert stored(engine, late, key) in (value, str(value).lower())  # the kernel stores a bool as 'true'
        assert observe(engine, spec, write=True, expected=report["value_sha256"])["change"] == "unchanged"
    other = spec_of(late, "target_rule", "oldest_open_covering")
    with pytest.raises(cli.SettingsRefusal) as e:  # reviewed against another stored value
        observe(engine, other, write=True, expected="absent")
    assert str(e.value) == "current_changed_since_review"
    current = observe(engine, other, write=False)["current_value_sha256"]
    assert observe(engine, other, write=True, expected=current)["change"] == "update"
    assert stored(engine, late, "target_rule") == "oldest_open_covering"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("target_rule", "whichever"),
        ("order", "newest"),
        ("split_across_targets", "yes"),
        ("split_across_targets", 1),
        ("target_rule", True),
    ],
)
def test_an_untyped_or_unknown_value_is_refused_and_nothing_is_stored(engine, key, value):
    late = Late(engine)
    with pytest.raises(cli.SettingsRefusal) as e:
        observe(engine, spec_of(late, key, value), write=True, expected="absent")
    assert str(e.value) == "invalid_value" and stored(engine, late, key) is None


def test_after_a_late_credit_only_the_default_may_still_be_created_and_nothing_may_change(engine, monkeypatch):
    late = Late(engine)
    monkeypatch.setattr(cli, "_late_credit_in_use", lambda db, tenant: True)
    # absent means the default is in force: a first create of any other value is a policy change (M1)
    for key, value in (("target_rule", "hold"), ("order", "issued_at_desc,id"), ("split_across_targets", True)):
        spec = spec_of(late, key, value)
        with pytest.raises(cli.SettingsRefusal) as e:  # refused already in the plan
            observe(engine, spec, write=False)
        assert str(e.value) == "settings_change_after_use"
        with pytest.raises(cli.SettingsRefusal) as e:
            observe(engine, spec, write=True, expected="absent")
        assert str(e.value) == "settings_change_after_use" and stored(engine, late, key) is None
    # a first create of the default changes nothing, so it is allowed
    default = spec_of(late, "target_rule", "oldest_open_covering")
    assert observe(engine, default, write=False)["change"] == "create"
    assert observe(engine, default, write=True, expected="absent")["change"] == "create"
    assert (
        observe(engine, spec_of(late, "split_across_targets", False), write=True, expected="absent")["change"]
        == "create"
    )
    # and from there any change is refused
    changed = spec_of(late, "target_rule", "hold")
    with pytest.raises(cli.SettingsRefusal) as e:
        observe(engine, changed, write=False)
    assert str(e.value) == "settings_change_after_use" and stored(engine, late, "target_rule") == "oldest_open_covering"


def test_before_any_late_credit_a_first_create_of_any_valid_value_is_allowed(engine):
    late = Late(engine)
    assert observe(engine, spec_of(late, "target_rule", "hold"), write=True, expected="absent")["change"] == "create"


def test_a_stored_setting_changes_the_manifest_and_its_sha(engine):
    late = Late(engine)
    cust = late.w.k("cust-1")
    gap_item(late, late_commands.party_gap_key("NGN", cust), cust, "107.50")
    late.bases(("late_invoice", "inv-set", "VAT7.5", "107.50", "7.50", "7.50", None))
    legacy = legacy_of(doc("inv-set", cust, "107.50"))
    default = manifest_of(plan(late, legacy))
    assert default["settings"] == late_settings.LateCreditSettings().body()
    observe(engine, spec_of(late, "target_rule", "hold"), write=True, expected="absent")
    observe(engine, spec_of(late, "split_across_targets", True), write=True, expected="absent")
    stored_manifest = manifest_of(plan(late, legacy))  # no settings passed: read from the stored values
    assert stored_manifest["settings"] == {
        "holdings.late_credit.target_rule": "hold",
        "holdings.late_credit.order": "issued_at,id",
        "holdings.late_credit.split_across_targets": True,
    }
    assert stored_manifest["manifest_sha256"] != default["manifest_sha256"]
