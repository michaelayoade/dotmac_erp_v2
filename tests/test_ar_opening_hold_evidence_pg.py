"""Held-balance evidence on real PostgreSQL (hosted CI only, ERP_TEST_POSTGRES_URL): e2_0041, the append-only table, and
the holdings anchor / per-account positions over the two disjoint populations (C5, C6).

The admit-holds transaction itself (Billing's hold admission plus this row) cannot run on the pinned Billing: every real
hold is unadmittable there (design section 3), so its same-transaction behaviour is covered by the unit tests
(`test_ar_opening_held_balance_units.py`) and the INSERT/read-back SQL is exercised here with the real table.

Order matters: the migration test runs FIRST, because the evidence table is append-only (rows block a downgrade).
"""

from __future__ import annotations

# ruff: noqa: E501, S608
from decimal import Decimal
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest
import sqlalchemy as sa
from alembic import command
from dotmac_kernel.models import Tenant
from sqlalchemy.orm import Session
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.holdings import billing as hbilling
from erp_v2.holdings import plan as planning
from erp_v2.holdings.attribution import Census, CensusParty
from erp_v2.holdings.errors import HoldingRefused
from erp_v2.importer import ar_opening_role as guard
from erp_v2.importer.ar_opening_models import HOLD_TABLE, TABLE, WRITER_ROLE
from erp_v2.migrate import build_config

PREVIOUS_HEAD = "e2_0039_ar_opening_writer_a17"
CENSUS_DIGEST, MANIFEST, SNAPSHOT, PLAN = "c" * 64, "a" * 64, "5" * 64, "b" * 64
WINDOW = uuid5(NAMESPACE_URL, "erp-ar-opening-window:" + PLAN)
DISPOSITION = "sha256:" + "d" * 64
PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _has(conn, role: str, privilege: str) -> bool:
    return bool(
        conn.scalar(
            sa.text("SELECT has_table_privilege(:r, :t, :p)"), {"r": role, "t": f"public.{HOLD_TABLE}", "p": privilege}
        )
    )


def test_a_the_migration_adds_select_for_app_user_only_and_leaves_the_writer_unchanged(engine):
    cfg = build_config(engine.url.render_as_string(hide_password=False))
    with engine.connect() as conn:
        assert {p for p in PRIVILEGES if _has(conn, "app_user", p)} == {"SELECT"}
        for role in ("platform_api", WRITER_ROLE):
            assert not any(_has(conn, role, p) for p in PRIVILEGES), role  # nothing for the runtime API or the writer
        public = conn.scalar(
            sa.text(
                "SELECT count(*) FROM pg_class c CROSS JOIN LATERAL aclexplode(c.relacl) a "
                "WHERE c.oid = to_regclass(:t) AND a.grantee = 0"
            ),
            {"t": f"public.{HOLD_TABLE}"},
        )
        assert public == 0  # no grant to PUBLIC
        assert not any(t[1].endswith(HOLD_TABLE) for t in guard.actual_privileges(conn))
    # The writer's whole privilege closure is identical with and without this migration.
    command.downgrade(cfg, PREVIOUS_HEAD)
    try:
        with engine.connect() as conn:
            assert conn.scalar(sa.text("SELECT to_regclass(:t) IS NULL"), {"t": f"public.{HOLD_TABLE}"})
            before = guard.actual_privileges(conn)
    finally:
        command.upgrade(cfg, "heads")
    with engine.connect() as conn:
        assert guard.actual_privileges(conn) == before
        assert {p for p in PRIVILEGES if _has(conn, "app_user", p)} == {"SELECT"}


def _tenant(engine) -> UUID:
    tenant = uuid4()
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="held evidence"))
        db.commit()
    return tenant


def _set(conn, tenant: UUID) -> None:
    conn.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant)})


def _original(conn, tenant, key, *, account=None, currency="NGN", census=CENSUS_DIGEST, manifest=MANIFEST) -> UUID:
    account = account or uuid4()
    receipt = uuid4()
    conn.execute(
        sa.text(
            f"INSERT INTO public.{TABLE} (id, tenant_id, source_account_key, currency, billing_account_id, "
            "billing_receipt_id, posting_group_id, window_id, command_digest, manifest_fingerprint, census_sha256, "
            "snapshot_sha256, plan_sha256, applied_by) VALUES (:id, :t, :k, :c, :a, :r, :g, :w, :d, :m, :cs, :ss, :p, 'tester')"
        ),
        {
            "id": uuid4(),
            "t": tenant,
            "k": key,
            "c": currency,
            "a": account,
            "r": receipt,
            "g": uuid4(),
            "w": WINDOW,
            "d": "d" * 64,
            "m": manifest,
            "cs": census,
            "ss": SNAPSHOT,
            "p": PLAN,
        },
    )
    return account


def _held(
    conn,
    tenant,
    key,
    *,
    account=None,
    currency="NGN",
    census=CENSUS_DIGEST,
    manifest=MANIFEST,
    receivable=1000,
    credit=10,
    **over,
) -> UUID:
    account = account or uuid4()
    receipt = uuid4()
    row = {
        "id": uuid4(),
        "t": tenant,
        "k": key,
        "c": currency,
        "a": account,
        "r": receipt,
        "g": uuid4(),
        "w": WINDOW,
        "p": PLAN,
        "cs": census,
        "ss": SNAPSHOT,
        "m": manifest,
        "pd": "e" * 64,
        "d": "f" * 64,
        "disp": DISPOSITION,
        "rec": receivable,
        "cr": credit,
        "by": "maker-1",
        **over,
    }
    conn.execute(
        sa.text(
            f"INSERT INTO public.{HOLD_TABLE} (id, tenant_id, source_account_key, currency, billing_account_id, "
            "billing_receipt_id, posting_group_id, window_id, plan_sha256, census_sha256, snapshot_sha256, "
            "manifest_fingerprint, plan_command_digest, command_digest, disposition_digest, receivable_minor, "
            "credit_minor, applied_by) VALUES (:id, :t, :k, :c, :a, :r, :g, :w, :p, :cs, :ss, :m, :pd, :d, :disp, "
            ":rec, :cr, :by)"
        ),
        row,
    )
    return account


def test_the_evidence_table_is_append_only_unique_and_constrained(engine):
    tenant = _tenant(engine)
    with engine.begin() as conn:
        _set(conn, tenant)
        account = _held(conn, tenant, "k1")
    with engine.connect() as conn:
        for statement in (
            f"UPDATE public.{HOLD_TABLE} SET applied_by = 'x' WHERE tenant_id = :t",
            f"DELETE FROM public.{HOLD_TABLE} WHERE tenant_id = :t",
            f"TRUNCATE public.{HOLD_TABLE}",  # the append-only rule holds against TRUNCATE too
        ):
            with pytest.raises(sa.exc.DBAPIError, match="immutable"), conn.begin():
                _set(conn, tenant)
                conn.execute(sa.text(statement), {"t": tenant})
    bad = (
        {"disp": "sha256:xyz"},  # not a well-formed disposition digest
        {"c": "ngn"},  # currency
        {"pd": "nothex"},  # plan command digest
    )
    for over in bad:
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
            _set(conn, tenant)
            _held(conn, tenant, "kx", **over)
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:  # one row per account
        _set(conn, tenant)
        _held(conn, tenant, "k2", account=account)
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:  # one row per receipt
        _set(conn, tenant)
        existing = conn.scalar(
            sa.text(f"SELECT billing_receipt_id FROM public.{HOLD_TABLE} WHERE tenant_id = :t"), {"t": tenant}
        )
        _held(conn, tenant, "k3", r=existing)


# --- C6: the census anchor reads the originals and the held evidence as two disjoint sets ---------------------------


def _census(*parties, digest=CENSUS_DIGEST) -> Census:
    return Census(
        sha256="9" * 64,
        parties=tuple(CensusParty(*p) for p in parties),
        held=(),
        unattributed=(),
        shared_ar_journal=(),
        digest=digest,
    )


def _anchor(engine, tenant, census, **kw):
    with Session(engine) as db, db.begin():
        db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant)})
        return planning.anchor_census(db, tenant, census, str(WINDOW), **kw)


def test_h3_originals_and_held_evidence_together_equal_the_census(engine):
    tenant = _tenant(engine)
    with engine.begin() as conn:
        _set(conn, tenant)
        _original(conn, tenant, "orig")
        held = _held(conn, tenant, "held", receivable=1000, credit=10)
    census = _census(("orig", "NGN", 500, 500, 0), ("held", "NGN", 990, 1000, 10))
    assert _anchor(engine, tenant, census) == MANIFEST
    assert _anchor(engine, tenant, census, held_listed={str(held)}) == MANIFEST


def test_h3_a_listed_hold_without_evidence_is_held_unresolved_not_a_census_difference(engine):
    tenant = _tenant(engine)
    with engine.begin() as conn:
        _set(conn, tenant)
        _original(conn, tenant, "orig")
    census = _census(("orig", "NGN", 500, 500, 0), ("held", "NGN", 990, 1000, 10))
    with pytest.raises(HoldingRefused) as unresolved:
        _anchor(engine, tenant, census, held_listed={str(uuid4())})
    assert unresolved.value.code == "held_unresolved"
    with pytest.raises(HoldingRefused) as differs:  # without the sealed list the set difference still refuses
        _anchor(engine, tenant, census)
    assert differs.value.code == "admissions_differ_from_census"


def test_h3_an_account_in_both_populations_a_foreign_census_or_manifest_or_amounts_refuse(engine):
    census = _census(("orig", "NGN", 500, 500, 0), ("held", "NGN", 990, 1000, 10))

    def refused(code, build, held_listed=None):
        tenant = _tenant(engine)
        with engine.begin() as conn:
            _set(conn, tenant)
            build(conn, tenant)
        with pytest.raises(HoldingRefused) as raised:
            _anchor(engine, tenant, census, held_listed=held_listed)
        assert raised.value.code == code, code

    shared = uuid4()
    refused(
        "admission_in_both_populations",
        lambda c, t: (_original(c, t, "orig", account=shared), _held(c, t, "held", account=shared)),
    )
    refused(  # the same (key, currency) in both
        "admission_in_both_populations", lambda c, t: (_original(c, t, "orig"), _held(c, t, "orig"))
    )
    refused("census_sha_mismatch", lambda c, t: (_original(c, t, "orig"), _held(c, t, "held", census="0" * 64)))
    refused(
        "manifest_fingerprint_not_unique",
        lambda c, t: (_original(c, t, "orig"), _held(c, t, "held", manifest="1" * 64)),
    )
    refused(
        "held_evidence_differs_from_census",
        lambda c, t: (_original(c, t, "orig"), _held(c, t, "held", receivable=1001, credit=10)),
    )
    refused("held_evidence_differs_from_census", lambda c, t: (_original(c, t, "orig"), _held(c, t, "held", credit=11)))
    tenant = _tenant(engine)  # nothing admitted at all
    with pytest.raises(HoldingRefused) as empty:
        _anchor(engine, tenant, census)
    assert empty.value.code == "ar_admissions_missing"


# --- C6: per-account positions cover both populations ----------------------------------------------------------------


def _positions(engine, tenant, monkeypatch, amounts):
    import dotmac_billing

    def current(db, *, scope, request):
        receivable, credit = amounts[str(request.billing_account_id)]

        def money(minor):
            return SimpleNamespace(amount=Decimal(minor).scaleb(-2))

        position = SimpleNamespace(
            completeness="complete",
            collectible_receivable=money(receivable),
            available_non_cash_credit=money(0),
            available_credit=money(credit),
            prepaid_funding=money(0),
        )
        return SimpleNamespace(position=position)

    monkeypatch.setattr(
        hbilling.A13Billing, "_window", lambda self, db, scope, window_id: SimpleNamespace(window_id=WINDOW)
    )
    monkeypatch.setattr(dotmac_billing, "get_current_receivable_position", current)
    monkeypatch.setattr(  # the request is only carried to `current`: no billing constructor shape is assumed
        dotmac_billing,
        "GetCurrentReceivablePositionV1",
        lambda scope, account, currency: SimpleNamespace(billing_account_id=account),
    )
    with Session(engine) as db:
        try:
            return dict(hbilling.A13Billing(tenant).account_positions(db))
        finally:
            db.rollback()


def test_h4_account_positions_include_the_held_accounts_as_a_disjoint_population(engine, monkeypatch):
    tenant = _tenant(engine)
    with engine.begin() as conn:
        _set(conn, tenant)
        orig = _original(conn, tenant, "orig")
        held = _held(conn, tenant, "held")
    got = _positions(engine, tenant, monkeypatch, {str(orig): (500, 0), str(held): (1000, 10)})
    assert got == {("orig", "NGN"): hbilling.Position(500, 0, 0, 0), ("held", "NGN"): hbilling.Position(1000, 0, 10, 0)}


def test_h4_an_account_or_key_in_both_populations_or_a_held_row_on_another_window_refuses(engine, monkeypatch):
    def seeded(build):
        tenant = _tenant(engine)
        with engine.begin() as conn:
            _set(conn, tenant)
            accounts = build(conn, tenant)
        return tenant, {str(a): (1, 1) for a in accounts}

    shared = uuid4()
    for code, build in (
        (
            "admission_in_both_populations",
            lambda c, t: [_original(c, t, "a", account=shared), _held(c, t, "b", account=shared)],
        ),
        ("account_positions_key_duplicate", lambda c, t: [_original(c, t, "a"), _held(c, t, "a")]),
        ("admission_window_mismatch", lambda c, t: [_original(c, t, "a"), _held(c, t, "b", w=uuid4())]),
    ):
        tenant, amounts = seeded(build)
        with pytest.raises(HoldingRefused) as raised:
            _positions(engine, tenant, monkeypatch, amounts)
        assert raised.value.code == code, code


# --- C5: the CLI's own INSERT and read-back (`pause.insert_hold_evidence`) against the real table ---------------------


def _evidence(**over) -> dict:
    row = {
        "billing_account_id": str(uuid4()),
        "billing_receipt_id": str(uuid4()),
        "posting_group_id": str(uuid4()),
        "window_id": str(WINDOW),
        "plan_sha256": PLAN,
        "census_sha256": CENSUS_DIGEST,
        "snapshot_sha256": SNAPSHOT,
        "manifest_fingerprint": MANIFEST,
        "plan_command_digest": "e" * 64,
        "command_digest": "f" * 64,
        "disposition_digest": DISPOSITION,
        "source_account_key": "held-key",
        "currency": "NGN",
        "receivable_minor": 1000,
        "credit_minor": 10,
    }
    return {**row, **over}


def _insert(engine, tenant, evidence):
    from erp_v2.importer import ar_opening_pause as pause

    with Session(engine) as db, db.begin():
        db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant)})
        return pause.insert_hold_evidence(db, tenant_id=tenant, evidence=evidence, applied_by="maker-1")


def _count(engine, tenant) -> int:
    with engine.connect() as conn:
        return conn.scalar(sa.text(f"SELECT count(*) FROM public.{HOLD_TABLE} WHERE tenant_id = :t"), {"t": tenant})


def test_c5_insert_hold_evidence_inserts_reads_back_replays_and_exposes_a_conflict(engine):
    tenant = _tenant(engine)
    first = _evidence()
    assert _insert(engine, tenant, first) == first  # inserted, and the read-back is exactly the evidence
    assert _count(engine, tenant) == 1
    assert _insert(engine, tenant, first) == first  # an exact replay adds no second row
    assert _count(engine, tenant) == 1
    other = _evidence(billing_account_id=first["billing_account_id"], billing_receipt_id=str(uuid4()))
    assert _insert(engine, tenant, other) != other  # ON CONFLICT DO NOTHING: the persisted row is the first one,
    assert _insert(engine, tenant, other) == first  # so the CLI's `persisted == evidence` check refuses it
    assert _count(engine, tenant) == 1


def test_z_the_downgrade_refuses_while_evidence_rows_exist(engine):
    tenant = _tenant(engine)
    _insert(engine, tenant, _evidence())
    cfg = build_config(engine.url.render_as_string(hide_password=False))
    with pytest.raises(RuntimeError, match="refusing to drop"):
        command.downgrade(cfg, PREVIOUS_HEAD)
    with engine.connect() as conn:  # nothing was dropped
        assert conn.scalar(sa.text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"public.{HOLD_TABLE}"})
