"""DR6/B5: the six holding accounts are settings with defaults (hosted PostgreSQL only, ERP_TEST_POSTGRES_URL).

Default names present -> used as they are. Absent -> refuse until each key maps to an existing postable, non-control
account. Nothing creates an account.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from dotmac_accounting.models import Account
from dotmac_kernel.settings_resolver import SettingChangeContext, upsert_by_key
from sqlalchemy.orm import Session
from test_holdings_pg import world
from test_journals_pg import _registries, seed  # noqa: F401  (hosted-Postgres fixtures)
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.holdings.config import DEFAULTS, HOLDING_SPECS, KEY_PREFIX, resolve_config
from erp_v2.holdings.errors import HoldingRefused
from erp_v2.holdings.models import HOLDING_CODES
from erp_v2.ledger_settings import LEDGER_POLICY_DOMAIN


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _resolve(engine, env, params=None):
    with Session(engine) as db:
        return resolve_config(db, env.tenant_id, params or {})


def _rename(engine, env, code, name):
    with Session(engine) as db:
        db.execute(sa.update(Account).where(Account.id == env.accounts[code]).values(name=name))
        db.commit()


def _set(engine, env, code, value):
    with Session(engine) as db:
        upsert_by_key(
            db,
            LEDGER_POLICY_DOMAIN,
            f"{KEY_PREFIX}{code}",
            value,
            tenant_id=env.tenant_id,
            changed_by=SettingChangeContext(reason="test"),
        )
        db.commit()


def test_every_holding_code_has_a_setting_whose_default_is_the_default_name():
    assert set(HOLDING_SPECS) == set(HOLDING_CODES) == set(DEFAULTS)
    assert all(HOLDING_SPECS[c].default == DEFAULTS[c] for c in HOLDING_CODES)


def test_default_names_that_exist_are_used_with_no_setting_written(engine):
    env = world(engine)
    cfg = _resolve(engine, env)
    assert cfg.accounts["2000"].code == "2901" and cfg.accounts["1400"].code == "1901"


def test_missing_default_name_refuses_naming_the_key_until_the_setting_maps_an_existing_account(engine):
    env = world(engine)
    _rename(engine, env, "2901", "Renamed away")
    with pytest.raises(HoldingRefused) as refused:
        _resolve(engine, env)
    assert refused.value.code == "holding_account_invalid" and f"{KEY_PREFIX}2000" in str(refused.value)
    with Session(engine) as db:
        before = db.scalar(sa.select(sa.func.count()).select_from(Account).where(Account.tenant_id == env.tenant_id))
    _set(engine, env, "2000", "2901")  # by code, an existing postable non-control account
    assert _resolve(engine, env).accounts["2000"].id == env.accounts["2901"]
    with Session(engine) as db:  # no account was created
        after = db.scalar(sa.select(sa.func.count()).select_from(Account).where(Account.tenant_id == env.tenant_id))
    assert before == after


def test_a_setting_that_names_a_control_account_or_nothing_refuses(engine):
    env = world(engine)
    _set(engine, env, "2000", "2045")  # a control account
    with pytest.raises(HoldingRefused, match="holding_account_invalid"):
        _resolve(engine, env)
    _set(engine, env, "2000", "No such clearing")
    with pytest.raises(HoldingRefused, match="holding_account_invalid"):
        _resolve(engine, env)


def test_a_run_spec_param_wins_over_the_setting(engine):
    env = world(engine)
    _set(engine, env, "2000", "No such clearing")
    cfg = _resolve(engine, env, {f"{KEY_PREFIX}2000": "2901"})
    assert cfg.accounts["2000"].code == "2901"
