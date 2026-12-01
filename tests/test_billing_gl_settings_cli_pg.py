"""Settings CLI on real PostgreSQL (hosted CI only): dry-run writes nothing; apply writes, audits and replays as a
no-op; the consumer's own validity checks (VAT accounts, prepayment, holding accounts); the compare-and-set guard; the
freeze once a mapping is in use; and one run through ``main()`` (env switch, registries, private receipt)."""

import json
import stat
import uuid

import pytest
from dotmac_accounting.contracts import AccountClass, AccountKind, NormalBalance
from dotmac_accounting.models import Account, AccountCategory
from dotmac_kernel.audit import AuditEvent
from dotmac_kernel.setting_scopes import SettingScope
from dotmac_kernel.settings_models import SettingDomain
from dotmac_kernel.settings_resolver import SettingChangeContext, stored_at, upsert_by_key
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_billing_gl_pg import _registries  # noqa: F401  (installs the audit / domain registries)
from test_journals_pg import seed
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.billing_gl import settings
from erp_v2.billing_gl import settings_cli as cli
from erp_v2.billing_gl.feature import AUDIT_SETTING_SET
from erp_v2.billing_gl.models import LateBasis, LateBasisLoad, VatPosition
from erp_v2.holdings.models import HoldingAccount

POLICY = "accounting_policy"
HOLD = "migration.holding_account."


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _vat_world(engine):
    """A seeded tenant plus real VAT-style accounts 1440 (output VAT) and 1455 (deferred output VAT)."""
    env = seed(engine, currency="NGN")
    for code, name in (("1440", "Output VAT"), ("1455", "Deferred output VAT")):
        _account(engine, env, code, name)
    return env


def _account(engine, env, code, name, **over):
    with Session(engine) as db:
        category = db.scalar(
            select(AccountCategory.id).where(
                AccountCategory.tenant_id == env.tenant_id, AccountCategory.account_class == AccountClass.LIABILITY
            )
        )
        row = Account(
            tenant_id=env.tenant_id,
            category_id=category,
            code=code,
            name=name,
            kind=over.pop("kind", AccountKind.POSTING),
            normal_balance=NormalBalance.CREDIT,
            **over,
        )
        db.add(row)
        db.commit()
        env.accounts[code] = row.id
        return row.id


def _u():
    return str(uuid.uuid4())


def _vat(env, current="1440", deferral="1455", treatment="standard_rated"):
    return {treatment: {"current": str(env.accounts[current]), "deferral": str(env.accounts[deferral])}}


def _spec(env, value=None, *, domain="billing_gl", key="tax_accounts", **over):
    body = {
        "version": 1,
        "tenant_id": str(env.tenant_id),
        "domain": domain,
        "key": key,
        "value": _vat(env) if value is None else value,
        "evidence_ref": "test",
    }
    body.update(over)
    return cli.parse_spec(json.dumps(body).encode())


def _stored(engine, env, domain="billing_gl", key="tax_accounts"):
    with Session(engine) as db:
        row = stored_at(db, SettingDomain(domain), key, scope=SettingScope.tenant(env.tenant_id))
        return None if row is None else row.raw


def _run(engine, spec, *, write, expected=None):
    if write and expected is None:  # the reviewed plan's current_value_sha256
        expected = _run(engine, spec, write=False)["current_value_sha256"]
    with Session(engine) as db, db.begin():
        out = cli.observe(
            db, spec, write=write, spec_sha256="a" * 64, operator_ref="op", expected_current_sha256=expected
        )
        if not write:
            db.rollback()
    return out


def _events(engine, env):
    with Session(engine) as db:
        return db.scalars(
            select(AuditEvent).where(AuditEvent.tenant_id == env.tenant_id, AuditEvent.action == AUDIT_SETTING_SET)
        ).all()


def test_plan_is_a_dry_run_and_apply_writes_audits_and_replays_as_a_noop(engine):
    env = _vat_world(engine)
    spec = _spec(env)
    out = _run(engine, spec, write=False)
    assert out["change"] == "create" and out["current_value_sha256"] == cli.ABSENT and _stored(engine, env) is None
    out = _run(engine, spec, write=True)
    assert out["change"] == "create" and _stored(engine, env) == spec.value
    assert set(out) == {"setting", "change", "changes", "value_sha256", "current_value_sha256"}
    assert out["setting"] == "billing_gl.tax_accounts" and str(env.accounts["1440"]) not in json.dumps(out)
    (event,) = _events(engine, env)
    assert str(env.accounts["1440"]) not in json.dumps(event.details)
    again = _run(engine, spec, write=True)
    assert again["change"] == "unchanged" and again["changes"] is False and len(_events(engine, env)) == 1
    other = _spec(env, {"zero_rated": _vat(env)["standard_rated"]})
    assert _run(engine, other, write=True)["change"] == "update"


def test_the_stored_value_must_still_match_the_reviewed_plan(engine):
    env = _vat_world(engine)
    spec = _spec(env)
    reviewed = _run(engine, spec, write=False)["current_value_sha256"]  # "absent" at review time
    _run(engine, _spec(env, {"exempt": _vat(env)["standard_rated"]}), write=True)  # someone writes meanwhile
    with pytest.raises(cli.SettingsRefusal, match="current_changed_since_review"):
        _run(engine, spec, write=True, expected=reviewed)
    with pytest.raises(cli.SettingsRefusal, match="expected_current_sha256_required"):
        with Session(engine) as db, db.begin():
            cli.observe(db, spec, write=True, spec_sha256="a" * 64, operator_ref="op")
    assert _stored(engine, env) == {"exempt": _vat(env)["standard_rated"]}


@pytest.mark.parametrize(
    ("build", "code"),
    [
        (lambda env: _vat(env, "1440", "1440"), "vat_accounts_identical"),
        (lambda env: _vat(env, treatment="standard"), "unknown_treatment"),
        (lambda env: _vat(env, "1440", "2000"), "vat_account_reserved"),  # the AP control account
        (lambda env: _vat(env, "1400", "1455"), "vat_account_reserved"),  # the AR control account
        (lambda env: _vat(env, "1440", "AR"), "vat_account_reserved"),  # a migration holding account (default name)
        (lambda env: _vat(env, "1440", "PRE"), "vat_account_reserved"),  # the prepayment liability account
        (lambda env: {"standard_rated": {"current": str(uuid.uuid4()), "deferral": "x"}}, "invalid_value"),
        (lambda env: {"standard_rated": {"current": _u(), "deferral": _u()}}, "account_not_found"),
    ],
)  # fmt: skip
def test_vat_accounts_must_be_real_distinct_unreserved_accounts_of_a_known_treatment(engine, build, code):
    env = _vat_world(engine)
    _account(engine, env, "1901", "AR migration clearing")
    _account(engine, env, "2105", "Customer prepayments")
    env.accounts["AR"], env.accounts["PRE"] = env.accounts["1901"], env.accounts["2105"]
    with pytest.raises(cli.SettingsRefusal, match=code):
        _run(engine, _spec(env, build(env)), write=True)
    assert _stored(engine, env) is None


def test_a_non_postable_vat_account_refuses(engine):
    env = _vat_world(engine)
    _account(engine, env, "1999", "Header", kind=AccountKind.CONTROL, posting_allowed=False)
    with pytest.raises(cli.SettingsRefusal, match="account_not_postable"):
        _run(engine, _spec(env, _vat(env, "1440", "1999")), write=True)
    assert _stored(engine, env) is None


def test_the_prepayment_setting_resolves_to_one_postable_unreserved_account(engine):
    env = _vat_world(engine)
    _account(engine, env, "2105", "Customer prepayments")
    spec = _spec(env, "Customer prepayments", domain=POLICY, key="ar.prepayment_liability_account")
    assert _run(engine, spec, write=True)["change"] == "create"
    assert _stored(engine, env, POLICY, "ar.prepayment_liability_account") == "Customer prepayments"
    for bad, code in (("2000", "prepayment_account_reserved"), ("No such account", "account_ref_invalid")):
        with pytest.raises(cli.SettingsRefusal, match=code):
            _run(engine, _spec(env, bad, domain=POLICY, key="ar.prepayment_liability_account"), write=True)


def test_holding_settings_apply_the_consumers_checks(engine):
    env = _vat_world(engine)
    _account(engine, env, "2901", "AP migration clearing")
    _account(engine, env, "2902", "Employee liabilities migration clearing")
    ok = _spec(env, "2901", domain=POLICY, key=f"{HOLD}2000")
    assert _run(engine, ok, write=True)["change"] == "create" and _stored(engine, env, POLICY, f"{HOLD}2000") == "2901"
    cases = (
        ("2000", f"{HOLD}1410", "holding_account_reserved"),  # a control account cannot hold
        ("1455", f"{HOLD}1410", "holding_account_reserved"),  # a tax-role account cannot hold
        ("No such clearing", f"{HOLD}1410", "account_ref_invalid"),
        ("2902", f"{HOLD}1410", "holding_account_shared"),  # shares 2040's default account, not an allowed group
    )
    for value, key, code in cases:
        with pytest.raises(cli.SettingsRefusal, match=code):
            _run(engine, _spec(env, value, domain=POLICY, key=key), write=True)
    # an allowed sharing group (2040 and 2045 may share one account)
    assert _run(engine, _spec(env, "2902", domain=POLICY, key=f"{HOLD}2045"), write=True)["change"] == "create"


def test_an_update_of_a_mapping_in_use_refuses_but_a_first_create_does_not(engine):
    env = _vat_world(engine)
    _account(engine, env, "1456", "Other deferred VAT")
    first = _spec(env)
    assert _run(engine, first, write=True)["change"] == "create"
    with Session(engine) as db:
        upsert_by_key(
            db, settings.DOMAIN, "enabled", True, tenant_id=env.tenant_id, changed_by=SettingChangeContext(reason="t")
        )
        db.commit()
    with pytest.raises(cli.SettingsRefusal, match="settings_change_after_use"):
        _run(engine, _spec(env, _vat(env, "1440", "1456")), write=True)
    assert _stored(engine, env) == first.value
    fresh = _vat_world(engine)  # a tenant with nothing yet may still create
    assert _run(engine, _spec(fresh), write=True)["change"] == "create"


def _frozen_update_refuses(engine, env, code="settings_change_after_use"):
    first = _spec(env)
    assert _run(engine, first, write=True)["change"] == "create"
    _account(engine, env, "1456", "Other deferred VAT")
    with pytest.raises(cli.SettingsRefusal, match=code):
        _run(engine, _spec(env, _vat(env, "1440", "1456")), write=True)
    assert _stored(engine, env) == first.value


def test_an_existing_vat_position_freezes_updates(engine):
    env = _vat_world(engine)
    with Session(engine) as db:
        db.add(
            VatPosition(
                tenant_id=env.tenant_id, document_id=uuid.uuid4(), treatment_code="standard_rated", origin="native",
                total=100, deferred=0, open_initial=0, source="test",
            )
        )  # fmt: skip
        db.commit()
    _frozen_update_refuses(engine, env)


def test_an_existing_late_basis_freezes_updates(engine):
    env = _vat_world(engine)
    sha = "b" * 64
    with Session(engine) as db:
        load = LateBasisLoad(
            tenant_id=env.tenant_id, generation=1, extract_items_sha256=sha, late_file_sha256=sha, residue_sha256=sha,
            plan_sha256=sha, installation_id="legacy-snapshot-1", source_system="legacy-erp", residue_ar_unowned=0,
            residue_reclass_mismatch=0, residue_manual=0, counts={}, loaded_by="t",
        )  # fmt: skip
        db.add(load)
        db.flush()
        db.add(
            LateBasis(
                tenant_id=env.tenant_id, load_id=load.id, basis_kind="credit_note", installation_id="legacy-snapshot-1",
                source_system="legacy-erp", legacy_key="cn-1", treatment_code="standard_rated", total=107.5, tax=3,
                journal_1455=3, remainder=None, deferred=3, deferral_account_id=env.accounts["1455"],
                current_account_id=env.accounts["1440"], e38_reason=None, finance_override_sha256=None,
                legacy_ref="cn-1",
            )
        )  # fmt: skip
        db.commit()
    _frozen_update_refuses(engine, env)


def test_applied_holdings_freeze_the_prepayment_key_and_pin_the_holding_key(engine):
    env = _vat_world(engine)
    _account(engine, env, "2105", "Customer prepayments")
    _account(engine, env, "2106", "Other prepayments")
    _account(engine, env, "2901", "AP migration clearing")
    _account(engine, env, "2903", "Other AP clearing")
    key = "ar.prepayment_liability_account"
    assert _run(engine, _spec(env, "Customer prepayments", domain=POLICY, key=key), write=True)["change"] == "create"
    assert _run(engine, _spec(env, "2901", domain=POLICY, key=f"{HOLD}2000"), write=True)["change"] == "create"
    with Session(engine) as db:  # a holdings run persisted its resolved accounts
        db.add(HoldingAccount(tenant_id=env.tenant_id, control_code="2000", holding_account_id=env.accounts["2901"],
                              plan_sha256="c" * 64))  # fmt: skip
        db.commit()
    with pytest.raises(cli.SettingsRefusal, match="settings_change_after_use"):
        _run(engine, _spec(env, "Other prepayments", domain=POLICY, key=key), write=True)
    with pytest.raises(cli.SettingsRefusal, match="holding_account_pinned"):
        _run(engine, _spec(env, "2903", domain=POLICY, key=f"{HOLD}2000"), write=True)
    assert _stored(engine, env, POLICY, f"{HOLD}2000") == "2901"
    assert _run(engine, _spec(env, "2903", domain=POLICY, key=f"{HOLD}1410"), write=True)["change"] == "create"


def test_missing_tenant_refuses(engine):
    env = _vat_world(engine)
    with pytest.raises(cli.SettingsRefusal, match="tenant_missing_or_inactive"):
        _run(engine, _spec(env, tenant_id=str(uuid.uuid4())), write=False)


def test_main_plan_then_apply_with_a_private_names_only_receipt(engine, tmp_path, monkeypatch):
    env = _vat_world(engine)
    body = _spec(env)
    spec_path = tmp_path / "s.json"
    spec_path.write_text(
        json.dumps(
            {
                "version": 1,
                "tenant_id": str(env.tenant_id),
                "domain": "billing_gl",
                "key": "tax_accounts",
                "value": body.value,
                "evidence_ref": "main test",
            }
        )
    )
    import hashlib

    sha = hashlib.sha256(spec_path.read_bytes()).hexdigest()
    url = engine.url.render_as_string(hide_password=False)
    for name in ("DATABASE_URL", "PLATFORM_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)

    monkeypatch.setenv("MIGRATION_DATABASE_URL", url)
    plan_receipt = tmp_path / "plan.json"
    assert cli.main(["plan", "--spec", str(spec_path), "--receipt", str(plan_receipt)]) == 0
    assert stat.S_IMODE(plan_receipt.stat().st_mode) == 0o600
    plan = json.loads(plan_receipt.read_text())
    assert plan["change"] == "create" and plan["current_value_sha256"] == cli.ABSENT and _stored(engine, env) is None

    monkeypatch.setenv("MIGRATION_DATABASE_URL", url)
    refused = tmp_path / "no-switch.json"  # apply without ERP_SETTINGS_APPLY writes nothing and creates no receipt
    monkeypatch.delenv("ERP_SETTINGS_APPLY", raising=False)
    args = ["apply", "--spec", str(spec_path), "--approved-spec-sha256", sha, "--operator-ref", "op",
            "--expected-current-sha256", plan["current_value_sha256"]]  # fmt: skip
    assert cli.main([*args, "--receipt", str(refused)]) == 2 and not refused.exists()

    monkeypatch.setenv("ERP_SETTINGS_APPLY", "1")
    monkeypatch.setenv("MIGRATION_DATABASE_URL", url)
    applied = tmp_path / "apply.json"
    assert cli.main([*args, "--receipt", str(applied)]) == 0
    text = applied.read_text()
    assert json.loads(text)["change"] == "create" and _stored(engine, env) == body.value
    assert str(env.tenant_id) not in text and str(env.accounts["1440"]) not in text
    assert len(_events(engine, env)) == 1

    monkeypatch.setenv("MIGRATION_DATABASE_URL", url)
    stale = tmp_path / "stale.json"  # a replayed apply with the old review is refused: the value moved on
    assert cli.main([*args, "--receipt", str(stale)]) == 2
    assert json.loads(stale.read_text())["refusal"] == "current_changed_since_review"
