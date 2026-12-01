"""DR7/B6 settings CLI on real PostgreSQL (hosted CI only): dry-run writes nothing, apply writes, audits, replays as a
no-op, and refuses unknown / non-postable accounts and values the spec validator rejects."""

import json
import uuid

import pytest
from dotmac_accounting.contracts import AccountKind, NormalBalance
from dotmac_accounting.models import Account
from dotmac_kernel.audit import AuditEvent
from dotmac_kernel.setting_scopes import SettingScope
from dotmac_kernel.settings_resolver import stored_at
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_billing_gl_pg import _registries  # noqa: F401  (installs the audit / domain registries)
from test_journals_pg import seed
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.billing_gl import settings
from erp_v2.billing_gl import settings_cli as cli
from erp_v2.billing_gl.feature import AUDIT_SETTING_SET


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _spec(env, **over):
    body = {
        "version": 1,
        "tenant_id": str(env.tenant_id),
        "domain": "billing_gl",
        "key": "tax_accounts",
        "value": {"standard": {"current": str(env.accounts["1500"]), "deferral": str(env.accounts["2000"])}},
        "evidence_ref": "test",
    }
    body.update(over)
    return cli.parse_spec(json.dumps(body).encode())


def _stored(engine, env):
    with Session(engine) as db:
        row = stored_at(db, settings.DOMAIN, "tax_accounts", scope=SettingScope.tenant(env.tenant_id))
        return None if row is None else row.raw


def _run(engine, spec, *, write):
    with Session(engine) as db, db.begin():
        out = cli.observe(db, spec, write=write, spec_sha256="a" * 64, operator_ref="op")
        if not write:
            db.rollback()
    return out


def test_plan_is_a_dry_run_and_apply_writes_audits_and_replays_as_a_noop(engine):
    env = seed(engine, currency="NGN")
    spec = _spec(env)
    out = _run(engine, spec, write=False)
    assert out["change"] == "create" and _stored(engine, env) is None
    out = _run(engine, spec, write=True)
    assert out["change"] == "create" and _stored(engine, env) == spec.value
    assert set(out) == {"setting", "change", "changes", "value_sha256"} and out["setting"] == "billing_gl.tax_accounts"
    assert str(env.accounts["1500"]) not in json.dumps(out)
    with Session(engine) as db:
        events = db.scalars(
            select(AuditEvent).where(AuditEvent.tenant_id == env.tenant_id, AuditEvent.action == AUDIT_SETTING_SET)
        ).all()
        assert len(events) == 1
        assert str(env.accounts["1500"]) not in json.dumps(events[0].details)
    again = _run(engine, spec, write=True)
    assert again["change"] == "unchanged" and again["changes"] is False
    with Session(engine) as db:
        count = len(
            db.scalars(
                select(AuditEvent).where(AuditEvent.tenant_id == env.tenant_id, AuditEvent.action == AUDIT_SETTING_SET)
            ).all()
        )
    assert count == 1
    changed = _spec(
        env, value={"standard": {"current": str(env.accounts["1500"]), "deferral": str(env.accounts["4000"])}}
    )
    assert _run(engine, changed, write=True)["change"] == "update"


def test_unknown_account_and_non_postable_account_refuse_and_write_nothing(engine):
    env = seed(engine, currency="NGN")
    ghost = {"standard": {"current": str(uuid.uuid4()), "deferral": str(env.accounts["2000"])}}
    with pytest.raises(cli.SettingsRefusal, match="account_not_found"):
        _run(engine, _spec(env, value=ghost), write=True)
    with Session(engine) as db:  # an account the owner cannot post to (inserted so: flag updates are guarded)
        category = db.scalar(select(Account.category_id).where(Account.id == env.accounts["1500"]))
        header = Account(
            tenant_id=env.tenant_id,
            category_id=category,
            code="1999",
            name="Header",
            kind=AccountKind.CONTROL,
            normal_balance=NormalBalance.DEBIT,
            posting_allowed=False,
        )
        db.add(header)
        db.commit()
        header_id = header.id
    with pytest.raises(cli.SettingsRefusal, match="account_not_postable"):
        _run(
            engine,
            _spec(env, value={"standard": {"current": str(header_id), "deferral": str(env.accounts["2000"])}}),
            write=True,
        )
    assert _stored(engine, env) is None


@pytest.mark.parametrize(
    "value",
    [
        [],  # not an object
        {"standard": {"current": "not-a-uuid", "deferral": "x"}},
        {"standard": {"current": str(uuid.uuid4())}},  # lacks deferral
    ],
)
def test_values_the_kernel_validator_rejects_are_refused(engine, value):
    env = seed(engine, currency="NGN")
    with pytest.raises(cli.SettingsRefusal, match="invalid_value"):
        _run(engine, _spec(env, value=value), write=True)
    assert _stored(engine, env) is None


def test_inactive_or_missing_tenant_refuses(engine):
    env = seed(engine, currency="NGN")
    spec = _spec(env, tenant_id=str(uuid.uuid4()))
    with pytest.raises(cli.SettingsRefusal, match="tenant_missing_or_inactive"):
        _run(engine, spec, write=True)
