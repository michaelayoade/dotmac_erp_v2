"""R8 PR-4b on real PostgreSQL: a late debit / credit recorded through the holdings release, with its VAT, against a REAL
sealed AR-opening window (dual_control off) and the REAL billing a15 commands. The adapter is injected explicitly.

Hosted CI only (ERP_TEST_POSTGRES_URL). The release runs as the BYPASSRLS migration owner; the mapper as ``app_user``.
"""

from __future__ import annotations

# ruff: noqa: E501
import dataclasses
import threading
import time
from datetime import UTC, date, datetime
from decimal import Decimal as D
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from dotmac_accounting.contracts import AccountKind, NormalBalance
from dotmac_accounting.models import Account, AccountCategory, JournalEntry, PostedLedgerLine
from dotmac_billing import OpeningLateSourceV1
from dotmac_billing.models import BillingDocument, OpeningLateItem
from dotmac_kernel.models import Party, PartyRoleGrant, PartyType, Role
from sqlalchemy.orm import Session
from test_ar_opening_pg import (  # noqa: F401  (hosted-Postgres fixtures)
    _app_admin_provision_grants,
    _apply,
    _plan,
    _world,
)
from test_billing_gl_pg import _registries, configure  # noqa: F401  (setting registries)
from test_billing_gl_pg import runtime_session as _runtime_session
from test_holdings_a13_opening_pg import _chart, _post
from test_holdings_late_permission import _debit, _encode, _typed_credit
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.billing_gl import cli as gl_cli
from erp_v2.billing_gl import vat_plan
from erp_v2.billing_gl.models import (
    FactPosting,
    LateBasis,
    LateBasisLoad,
    LateItemVat,
    VatMovement,
    VatPosition,
)
from erp_v2.holdings import late_adapter, release
from erp_v2.holdings.errors import HoldingRefused
from erp_v2.holdings.models import Holding
from erp_v2.migration_ledger import models as m

SHA = "b" * 64
NS = ("legacy-snapshot-1", "legacy-erp")
OP = "operator-a"
DAY = date(2026, 1, 20)
ROLE = "opening_late_item_recorder"


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


class BareAdapter(late_adapter.OpeningLateItemAdapter):
    """These tests drive the library release with bare commands. Production requires the sealed file (``requires_seal``,
    G1); the sealed path is covered by ``test_late_commands_pg``."""

    requires_seal = False


class Late:
    """One sealed-window world with the chart, a holder of the recorder role and helpers for items, bases and commands."""

    def __init__(self, engine):
        self.engine = engine
        self.w = _world(engine)
        plan, oid = _plan(engine, self.w, "off")
        _apply(engine, self.w, plan, oid, dual=False)
        self.tenant = self.w.tenant
        self.accounts = _chart(engine, self.tenant)
        with Session(engine) as db:
            cat = db.scalar(
                sa.select(AccountCategory).where(
                    AccountCategory.tenant_id == self.tenant, AccountCategory.code == "LIA"
                )
            )
            for code, name in (("1440", "Output VAT"), ("1455", "Deferred output VAT")):
                row = Account(
                    tenant_id=self.tenant, category_id=cat.id, code=code, name=name, kind=AccountKind.POSTING,
                    normal_balance=NormalBalance.CREDIT,
                )  # fmt: skip
                db.add(row)
                db.flush()
                self.accounts[code] = row.id
            self.holder = self._person(db, (ROLE,))
            self.admin = self._person(db, ("admin",))
            db.commit()
        with Session(engine) as db:
            rows = db.execute(
                sa.text(
                    "SELECT source_account_key, billing_account_id FROM erp_ar_opening_admissions WHERE tenant_id = :t"
                ),
                {"t": self.tenant},
            ).all()
        self.account = {key: acct for key, acct in rows}
        self.load_id = None
        self.adapters = {"1400": BareAdapter()}

    def _person(self, db, slugs):
        party = Party(id=uuid4(), tenant_id=self.tenant, party_type=PartyType.person, display_name="P", is_active=True)
        db.add(party)
        db.flush()
        for slug in slugs:
            role = db.scalar(sa.select(Role).where(Role.tenant_id == self.tenant, Role.slug == slug))
            if role is None:
                role = Role(id=uuid4(), tenant_id=self.tenant, slug=slug, name=slug)
                db.add(role)
                db.flush()
            db.add(PartyRoleGrant(tenant_id=self.tenant, party_id=party.id, role_id=role.id))
        db.flush()
        return party.id

    # -- bases ---------------------------------------------------------------------------------------------
    def bases(self, *rows):
        """rows: (kind, key, treatment, total, tax, deferred|None, e38). One generation-1 load."""
        with Session(self.engine) as db:
            load = LateBasisLoad(
                tenant_id=self.tenant, generation=1, extract_items_sha256=SHA, late_file_sha256=SHA, residue_sha256=SHA,
                plan_sha256=SHA, installation_id=NS[0], source_system=NS[1], residue_ar_unowned=0,
                residue_reclass_mismatch=0, residue_manual=0, counts={"carried_rows": 0}, loaded_by="t",
            )  # fmt: skip
            db.add(load)
            db.flush()
            for kind, key, treatment, total, tax, deferred, e38 in rows:
                taxed = D(tax) != 0
                db.add(
                    LateBasis(
                        tenant_id=self.tenant, load_id=load.id, basis_kind=kind, installation_id=NS[0], source_system=NS[1],
                        legacy_key=key, treatment_code=treatment, total=D(total), tax=D(tax), journal_1455=D(tax),
                        remainder=D(tax) if kind == "late_invoice" else None,
                        deferred=None if deferred is None else D(deferred),
                        deferral_account_id=self.accounts["1455"] if taxed else None,
                        current_account_id=self.accounts["1440"] if taxed else None,
                        e38_reason=e38, legacy_ref=key,
                    )
                )  # fmt: skip
            db.commit()
            self.load_id = load.id

    # -- holding items -------------------------------------------------------------------------------------
    def item(self, key, party_key, amount):
        """An open 1400 holding item of ``amount`` (positive: the control exceeds the subledger) for a customer."""
        with Session(self.engine) as db:
            exc = m.MigrationException(
                tenant_id=self.tenant, class_code="E35", legacy_key=key, source_kind="migration_holdings", state="open",
                fingerprint=SHA, source_receipt_sha256=SHA, detail={"party": {"kind": "customer", "key": party_key}},
            )  # fmt: skip
            db.add(exc)
            db.flush()
            db.add(
                Holding(
                    tenant_id=self.tenant, exception_id=exc.id, control_code="1400", currency="NGN",
                    holding_account_id=self.accounts["1901"], kind="reclass", amount=D(amount), journal_id=uuid4(),
                    journal_source_document_id=str(uuid4()), plan_sha256=SHA, planned_by=OP, applied_by=OP, dual_control=False,
                )
            )  # fmt: skip
            db.commit()

    # -- commands ------------------------------------------------------------------------------------------
    def debit(self, customer, key, *, amount="107.50", tax="7.50", total=None, split=None):
        """``split``: ((treatment_code, tax), ...) for the command's snapshots (default: all of ``tax`` on VAT7.5)."""
        total = total or amount
        split = split or (("VAT7.5", tax),)
        base = _debit(self.tenant)
        original = dataclasses.replace(
            base.original,
            issued_at=datetime(2025, 12, 1, tzinfo=UTC),
            document_number=f"INV-{key}",
            subtotal=_money(str(D(total) - D(tax))),
            tax_total=_money(tax),
            grand_total=_money(total),
            tax_snapshots=tuple(
                dataclasses.replace(
                    base.original.tax_snapshots[0], treatment_code=code, tax_amount=_money(amount_), taxable_basis=_money(str(D(total) - D(tax)))
                )
                for code, amount_ in split
            ),
        )  # fmt: skip
        command = dataclasses.replace(
            base, billing_account_id=self.account[self.w.k(customer)], source=OpeningLateSourceV1(*NS, key),
            original=original, amount=_money(amount), command_id=f"cmd-{key}", occurred_at=datetime(2025, 12, 20, tzinfo=UTC),
        )  # fmt: skip
        body = _encode(command)
        body.pop("actor_ref")
        return {"kind": "debit", **body}

    def credit(self, key, target, amount, total, *, cmd=None):
        base = _typed_credit(self.tenant).typed
        command = dataclasses.replace(
            base, source=OpeningLateSourceV1(*NS, key, f"N-{key}"), source_total=_money(total),
            target_document_id=target, amount=_money(amount), command_id=cmd or f"cmd-{key}-{amount}",
            occurred_at=datetime(2026, 1, 10, tzinfo=UTC),
        )  # fmt: skip
        body = _encode(command)
        body.pop("actor_ref")
        return {"kind": "credit", **body}

    # -- run -----------------------------------------------------------------------------------------------
    def release(self, key, command, *, actor=None, adapters=None, **kw):
        return release.release(
            self.engine, self.tenant, key, command, adapters=adapters or self.adapters, operator=OP, on_date=DAY,
            actor_party_id=actor or self.holder, **kw,
        )  # fmt: skip

    # -- reads ---------------------------------------------------------------------------------------------
    def count(self, model):
        with Session(self.engine) as db:
            return db.scalar(sa.select(sa.func.count()).select_from(model).where(model.tenant_id == self.tenant))

    def journals(self):
        return self.count(JournalEntry)

    def vat(self, document_id):
        with Session(self.engine) as db:
            positions = list(
                db.scalars(
                    sa.select(VatPosition).where(
                        VatPosition.tenant_id == self.tenant, VatPosition.document_id == document_id
                    )
                )
            )
            moves = list(
                db.scalars(
                    sa.select(VatMovement).where(
                        VatMovement.tenant_id == self.tenant, VatMovement.position_id.in_([p.id for p in positions])
                    )
                )
            )
        return positions, moves

    def remaining(self, document_id):
        _, moves = self.vat(document_id)
        return sum((D(x.deferral_delta) for x in moves), D(0))

    def net(self, code):
        with Session(self.engine) as db:
            total = db.scalar(
                sa.select(sa.func.coalesce(sa.func.sum(PostedLedgerLine.debit - PostedLedgerLine.credit), 0)).where(
                    PostedLedgerLine.tenant_id == self.tenant, PostedLedgerLine.account_id == self.accounts[code]
                )
            )
        return D(total)

    def evidence(self):
        with Session(self.engine) as db:
            return list(db.scalars(sa.select(LateItemVat).where(LateItemVat.tenant_id == self.tenant)))

    def document_of(self, item_id):
        with Session(self.engine) as db:
            return db.scalar(sa.select(OpeningLateItem.document_id).where(OpeningLateItem.id == item_id))


def _money(value):
    from dotmac_kernel.money import Currency, Money

    return Money.of(value, Currency("NGN", 2))


def exception_state(late, key):
    with Session(late.engine) as db:
        row = db.scalar(
            sa.select(m.MigrationException).where(
                m.MigrationException.legacy_key == key, m.MigrationException.tenant_id == late.tenant
            )
        )
        return row.state


def test_a_late_debit_records_its_vat_positions_movements_and_evidence_in_one_release(engine):
    late = Late(engine)
    key = "gap-debit-1"
    late.item(key, late.w.k("cust-1"), "107.50")
    late.bases(("late_invoice", "late-inv-1", "VAT7.5", "107.50", "7.50", "7.50", None))
    journals_before = late.journals()
    out = late.release(key, late.debit("cust-1", "late-inv-1"))
    assert out["exception_state"] == "resolved" and out["remaining"] == "0.000000"
    assert late.journals() == journals_before + 1  # ONLY the holding release journal: no VAT journal for a debit
    assert late.net("1400") == D("107.50") and late.net("1901") == D("-107.50")  # Dr control / Cr holding
    (evidence,) = late.evidence()
    assert evidence.kind == "debit" and evidence.legacy_key == "late-inv-1" and D(evidence.amount) == D("107.50")
    positions, moves = late.vat(evidence.document_id)
    (position,) = positions
    assert (position.origin, D(position.deferred), D(position.total), D(position.open_initial)) == (
        "late",
        D("7.50"),
        D("107.50"),
        D("107.50"),
    )
    assert position.source.startswith("opening-late-item:") and position.treatment_code == "VAT7.5"
    (move,) = moves
    assert (move.kind, move.fact_version, move.journal_id, D(move.deferral_delta), move.allocation_ref) == (
        "defer",
        0,
        None,
        D("7.50"),
        "late",
    )
    assert late.remaining(evidence.document_id) == D("7.50")
    with Session(engine) as db:
        document = db.get(BillingDocument, evidence.document_id)
        assert document.authoring_mode == "opening_late_item"
        assert out["owner_receipt_sha256"]
    assert exception_state(late, key) == "resolved"


def test_the_mapper_skips_the_v7_fact_only_behind_its_evidence_and_posts_nothing(engine):
    late = Late(engine)
    key = "gap-debit-m"
    late.item(key, late.w.k("cust-1"), "107.50")
    late.bases(("late_invoice", "late-inv-m", "VAT7.5", "107.50", "7.50", "7.50", None))
    late.release(key, late.debit("cust-1", "late-inv-m"))
    journals = late.journals()
    env = _Env(late.tenant)
    configure(engine, env, history_floor="2025-01-01")
    with runtime_session(engine, env) as db:
        gl_cli.run_once(db, late.tenant, apply=True, enable_once=True, now=datetime(2027, 6, 1, tzinfo=UTC))
    with Session(engine) as db:
        v7 = list(
            db.scalars(
                sa.select(FactPosting).where(FactPosting.tenant_id == late.tenant, FactPosting.fact_version == 7)
            )
        )
    assert [(r.effect_kind, r.disposition, r.reason) for r in v7] == [
        ("opening_late_debit_recorded", "SKIP", "late_item_vat_at_release")
    ]
    assert late.journals() == journals  # enable_once never posts, so this alone proves nothing: now run it LIVE
    configure(engine, env, enabled=True)
    with runtime_session(engine, env) as db:
        live = gl_cli.run_once(db, late.tenant, apply=True, enable_once=False, now=datetime(2027, 6, 2, tzinfo=UTC))
    assert live["tenant_enabled"] is True and live["posted"] == 0 and live["blocked"] == 0
    assert late.journals() == journals  # a LIVE mapper posted no journal for the late item or any other fact
    with Session(engine) as db:
        dispositions = {
            (r.fact_version, r.disposition)
            for r in db.scalars(sa.select(FactPosting).where(FactPosting.tenant_id == late.tenant))
        }
    assert (7, "SKIP") in dispositions and not any(disposition == "POSTED" for _, disposition in dispositions)


class _Env:
    def __init__(self, tenant):
        self.tenant_id = tenant


from contextlib import contextmanager  # noqa: E402


@contextmanager
def runtime_session(engine, env):
    """The suite's runtime-role session, then the session-level tenant GUC it set is cleared: the pooled connection must
    not carry one tenant into the next test's release."""
    with _runtime_session(engine, env) as db:
        try:
            yield db
        finally:
            db.rollback()
            db.execute(sa.text("RESET app.current_tenant"))
            db.commit()


def _debit_doc(late, customer, key, gap_key):
    late.item(gap_key, late.w.k(customer), "107.50")
    late.release(gap_key, late.debit(customer, key))
    (evidence,) = [e for e in late.evidence() if e.legacy_key == key]
    return evidence.document_id


def test_credits_absorb_the_credit_notes_1455_pro_rata_with_the_remainder_on_the_last_one(engine):
    late = Late(engine)
    late.bases(
        ("late_invoice", "late-inv-2", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("credit_note", "cn-a", "VAT7.5", "30.00", "5.00", "5.00", None),
    )
    target = _debit_doc(late, "cust-2", "late-inv-2", "gap-d2")
    journals = late.journals()
    late.item("gap-c1", late.w.k("cust-2"), "-12.00")
    late.item("gap-c2", late.w.k("cust-2"), "-18.00")
    first = late.release("gap-c1", late.credit("cn-a", target, "12.00", "30.00"))
    assert first["exception_state"] == "resolved"
    assert late.remaining(target) == D("5.50")  # 7.50 less 12 x 5 / 30 = 2.00
    late.release("gap-c2", late.credit("cn-a", target, "18.00", "30.00"))
    assert late.remaining(target) == D("2.50")  # the last credit takes the remainder: 3.00, so 5.00 in all
    credits = sorted((e for e in late.evidence() if e.kind == "credit"), key=lambda e: e.created_at)
    assert [e.absorbed for e in credits] == [{"VAT7.5": "2.000000"}, {"VAT7.5": "3.000000"}]
    assert all(e.target_document_id == target and e.closeout_journal_id is None for e in credits)
    _, moves = late.vat(target)
    reduces = [x for x in moves if x.kind == "credit_reduce"]
    assert [
        (x.fact_version, x.journal_id, D(x.current_delta), x.allocation_ref.startswith("late:")) for x in reduces
    ] == [(0, None, D(0), True)] * 2
    assert sorted(D(x.open_delta) for x in reduces) == [D("-18.00"), D("-12.00")]
    assert late.journals() == journals + 2  # only the two holding-release journals: absorption posts no VAT line
    assert late.net("1455") == 0 and late.net("1440") == 0  # the GL is untouched (C2: subledger-only)
    with pytest.raises(HoldingRefused) as e:  # the note is used up
        late.item("gap-c3", late.w.k("cust-2"), "-1.00")
        late.release("gap-c3", late.credit("cn-a", target, "1.00", "30.00"))
    assert e.value.code == "late_credit_exceeds_note"


def test_a_credit_that_closes_the_target_closes_out_the_leftover_deferral_with_one_journal(engine):
    late = Late(engine)
    late.bases(
        ("late_invoice", "late-inv-3", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("credit_note", "cn-b", "VAT7.5", "107.50", "5.00", "5.00", None),
    )
    target = _debit_doc(late, "cust-3", "late-inv-3", "gap-d3")
    before = late.journals()
    late.item("gap-c3", late.w.k("cust-3"), "-107.50")
    out = late.release("gap-c3", late.credit("cn-b", target, "107.50", "107.50"))
    assert out["exception_state"] == "resolved"
    assert late.journals() == before + 2  # the holding release and the one close-out
    (credit,) = [e for e in late.evidence() if e.kind == "credit"]
    assert credit.closeout_journal_id is not None and credit.absorbed == {"VAT7.5": "5.000000"}
    _, moves = late.vat(target)
    closeouts = [x for x in moves if x.kind == "closeout"]
    assert [(D(x.deferral_delta), D(x.current_delta), x.journal_id) for x in closeouts] == [
        (D("-2.50"), D("2.50"), credit.closeout_journal_id)
    ]
    assert late.remaining(target) == 0
    assert late.net("1455") == D("2.50") and late.net("1440") == D("-2.50")  # Dr 1455 / Cr 1440
    with Session(engine) as db:
        journal = db.get(JournalEntry, credit.closeout_journal_id)
        assert (journal.source_owner, journal.source_document_kind) == ("erp.migration", "late_item_vat_closeout")


def test_preview_refusals_leave_nothing_behind(engine):
    late = Late(engine)
    key = "gap-r"
    late.item(key, late.w.k("cust-1"), "107.50")
    counts = lambda: (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat), late.count(VatPosition))  # noqa: E731
    start = counts()

    def refused(command, code, **kw):
        with pytest.raises(HoldingRefused) as e:
            late.release(key, command, **kw)
        assert e.value.code == code, e.value.code
        assert counts() == start

    refused(late.debit("cust-1", "late-inv-x"), "late_vat_basis_missing")
    late.bases(
        ("late_invoice", "late-inv-e38", "VAT7.5", "107.50", "7.50", None, "unattributable"),
        ("late_invoice", "late-inv-tax", "VAT7.5", "107.50", "7.50", "7.50", None),
    )
    refused(late.debit("cust-1", "late-inv-e38"), "late_vat_basis_e38:unattributable")
    refused(late.debit("cust-1", "late-inv-tax", tax="8.00"), "late_debit_tax_disagrees")  # the basis says 7.50
    refused(late.debit("cust-1", "late-inv-tax", total="108.00", amount="107.50"), "late_debit_tax_disagrees")
    refused(late.debit("cust-1", "inv-1"), "late_debit_key_in_opening_population")  # a key the sealed opening carries


def test_an_admin_without_the_role_is_refused_by_billing_and_nothing_is_recorded(engine):
    from dotmac_billing.errors import BillingRuleViolation

    late = Late(engine)
    key = "gap-p"
    late.item(key, late.w.k("cust-1"), "107.50")
    late.bases(("late_invoice", "late-inv-p", "VAT7.5", "107.50", "7.50", "7.50", None))
    start = (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat), late.count(VatPosition))
    with pytest.raises(BillingRuleViolation) as e:
        late.release(key, late.debit("cust-1", "late-inv-p"), actor=late.admin)
    assert e.value.code == "billing.opening_late_item_permission_denied"
    assert start == (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat), late.count(VatPosition))
    assert exception_state(late, key) == "open"
    late.release(key, late.debit("cust-1", "late-inv-p"))  # the holder of the role passes


def test_a_vat_failure_rolls_the_item_the_release_journal_and_the_holding_row_back(engine, monkeypatch):
    from erp_v2.holdings import late_vat

    late = Late(engine)
    key = "gap-f"
    late.item(key, late.w.k("cust-1"), "107.50")
    late.bases(("late_invoice", "late-inv-f", "VAT7.5", "107.50", "7.50", "7.50", None))
    start = (
        late.journals(),
        late.count(OpeningLateItem),
        late.count(LateItemVat),
        late.count(VatPosition),
        late.count(Holding),
    )
    monkeypatch.setattr(late_vat, "_evidence", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("forced")))
    with pytest.raises(RuntimeError, match="forced"):
        late.release(key, late.debit("cust-1", "late-inv-f"))
    assert start == (
        late.journals(),
        late.count(OpeningLateItem),
        late.count(LateItemVat),
        late.count(VatPosition),
        late.count(Holding),
    )
    monkeypatch.undo()
    late.release(key, late.debit("cust-1", "late-inv-f"))  # the item was never half-recorded: it releases cleanly
    assert late.count(LateItemVat) == 1


def test_an_owner_delta_that_differs_from_the_preview_rolls_everything_back(engine, monkeypatch):
    late = Late(engine)
    key = "gap-delta"
    late.item(key, late.w.k("cust-1"), "107.50")
    late.bases(("late_invoice", "late-inv-delta", "VAT7.5", "107.50", "7.50", "7.50", None))
    start = (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat), late.count(VatPosition))
    monkeypatch.setattr(late_adapter.OpeningLateItemAdapter, "_late_ledger", lambda self, db, tenant, accounts: D(0))
    with pytest.raises(HoldingRefused) as e:
        late.release(key, late.debit("cust-1", "late-inv-delta"))
    assert e.value.code == "owner_delta_mismatch"
    assert start == (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat), late.count(VatPosition))


def test_party_resolution_is_per_tenant(engine):
    late = Late(engine)
    other = Late(engine)  # a second tenant that has its OWN admissions (its own account ids)
    adapter = late_adapter.OpeningLateItemAdapter()
    account = late.account[late.w.k("cust-1")]
    with Session(engine) as db:
        assert adapter._party(db, late.tenant, account).key == late.w.k("cust-1")
        with pytest.raises(HoldingRefused) as e:
            adapter._party(db, other.tenant, account)  # another tenant has no admission for this account
        assert e.value.code == "late_party_unresolved"
        db.execute(
            sa.text(
                "INSERT INTO erp_ar_opening_admissions (id, tenant_id, source_account_key, currency, billing_account_id, "
                "billing_receipt_id, posting_group_id, window_id, command_digest, manifest_fingerprint, census_sha256, "
                "snapshot_sha256, plan_sha256, applied_by) SELECT gen_random_uuid(), :o, 'OTHER-KEY', currency, billing_account_id, "
                "gen_random_uuid(), gen_random_uuid(), window_id, command_digest, manifest_fingerprint, census_sha256, "
                "snapshot_sha256, plan_sha256, 'tester' FROM erp_ar_opening_admissions WHERE tenant_id = :t AND billing_account_id = :a"
            ),
            {"o": other.tenant, "t": late.tenant, "a": account},
        )  # the SAME account id under the other tenant, with a different key
        assert adapter._party(db, other.tenant, account).key == "OTHER-KEY"
        assert adapter._party(db, late.tenant, account).key == late.w.k("cust-1")  # each tenant sees only its own
        db.rollback()


def test_a_v7_fact_without_evidence_blocks_in_the_mapper_and_the_database_refuses_its_skip(engine):
    from dotmac_billing import record_opening_late_debit
    from dotmac_billing.errors import BillingError

    from erp_v2.holdings.late_adapter import parse_command

    late = Late(engine)

    class Anyone:  # a test-only reader: it models a caller that bypassed the holdings release
        def holds(self, *, scope, actor_ref, code):
            return True

    cmd = parse_command(late.tenant, {**late.debit("cust-1", "late-bare"), "actor_ref": str(late.holder)})
    with Session(engine) as db:
        db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(late.tenant)})
        try:
            record_opening_late_debit(db, scope=cmd.scope, command=cmd.typed, permissions=Anyone())
        except BillingError as exc:  # pragma: no cover - diagnostic
            raise AssertionError(exc.code) from exc
        db.commit()
    env = _Env(late.tenant)
    configure(engine, env, history_floor="2025-01-01")
    with runtime_session(engine, env) as db:
        gl_cli.run_once(db, late.tenant, apply=True, enable_once=True, now=datetime(2027, 6, 1, tzinfo=UTC))
    with Session(engine) as db:
        (row,) = db.scalars(
            sa.select(FactPosting).where(FactPosting.tenant_id == late.tenant, FactPosting.fact_version == 7)
        ).all()
    assert (row.disposition, row.reason) == ("BLOCKED", "late_vat_evidence_missing")


def test_the_release_lock_and_the_mappers_document_lock_exclude_each_other(engine):
    """The release takes its document locks on a dedicated connection BEFORE its snapshot; the mapper's ``load_doc`` waits."""
    late = Late(engine)
    document = uuid4()
    key = vat_plan.vat_lock_key(late.tenant, document)
    held, finished = threading.Event(), []

    def mapper():
        held.wait(5)
        with Session(engine) as db:
            db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(late.tenant)})
            vat_plan.load_doc(db, late.tenant, document)  # takes the same advisory lock first
            finished.append(time.monotonic())
            db.rollback()

    thread = threading.Thread(target=mapper)
    thread.start()
    with release.advisory_locks(engine, [key]):
        held.set()
        time.sleep(1.0)
        assert finished == []  # the mapper is still waiting
        released = time.monotonic()
    thread.join(10)
    assert finished and finished[0] >= released
    with release.advisory_locks(engine, []):  # no keys: no connection is taken
        pass


def test_a_release_without_an_actor_is_refused_before_anything_is_recorded(engine):
    late = Late(engine)
    key = "gap-a"
    late.item(key, late.w.k("cust-1"), "107.50")
    with pytest.raises(HoldingRefused) as e:
        release.release(
            late.engine,
            late.tenant,
            key,
            late.debit("cust-1", "late-a"),
            adapters=late.adapters,
            operator=OP,
            on_date=DAY,
        )
    assert e.value.code == "actor_party_required" and late.count(OpeningLateItem) == 0
    assert UUID(str(late.holder))


def _as(engine, late, role, sql, params):
    """One read as ``role`` (``None`` = the migration owner itself) with the tenant set, then back to the owner."""
    with engine.connect() as conn:
        try:
            if role:
                conn.execute(sa.text(f"SET ROLE {role}"))
            conn.execute(sa.text("SELECT set_config('app.current_tenant', :t, false)"), {"t": str(late.tenant)})
            return conn.execute(sa.text(sql), params).scalar()
        finally:
            conn.rollback()
            conn.execute(sa.text("RESET ROLE"))
            conn.execute(sa.text("RESET app.current_tenant"))
            conn.commit()


def test_post_seal_room_and_exposure_read_as_the_runtime_role_and_as_the_holdings_login(engine):
    """With late items present after the seal (a15): room and exposure of a document WITH a late posting group and one
    WITHOUT, as ``app_user`` (the runtime role) and as the holdings-CLI login, and a role without SELECT on the late
    items fails closed."""
    from dotmac_billing import get_document_exposure
    from dotmac_kernel.cache import TenantScope

    late = Late(engine)
    late.bases(("late_invoice", "late-inv-room", "VAT7.5", "107.50", "7.50", "7.50", None))
    late.item("gap-room", late.w.k("cust-1"), "107.50")
    late.release("gap-room", late.debit("cust-1", "late-inv-room"))
    (evidence,) = late.evidence()
    with Session(engine) as db:
        carried = db.scalar(
            sa.select(BillingDocument.id).where(
                BillingDocument.tenant_id == late.tenant, BillingDocument.authoring_mode == "imported_open_item"
            )
        )
    room = "SELECT mod_billing.opening_invoice_room(:d, :t)"
    for document in (evidence.document_id, carried):  # with and without a late posting group on the account
        as_runtime = _as(engine, late, "app_user", room, {"d": document, "t": late.tenant})
        as_owner = _as(engine, late, None, room, {"d": document, "t": late.tenant})
        assert as_runtime is not None and D(as_runtime) == D(as_owner)
    assert D(_as(engine, late, "app_user", room, {"d": evidence.document_id, "t": late.tenant})) == D("107.50")
    for role in ("app_user", None):
        with Session(engine) as db:
            db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(late.tenant)})
            if role:
                db.execute(sa.text(f"SET LOCAL ROLE {role}"))
            exposure = get_document_exposure(db, scope=TenantScope(late.tenant), document_id=evidence.document_id)
            assert D(exposure.collectible_receivable.amount) == D("107.50")
            db.rollback()
    with (
        engine.begin() as conn
    ):  # a role that cannot read the late items fails closed rather than reading a partial room
        conn.execute(sa.text("DROP ROLE IF EXISTS late_noread"))
        conn.execute(sa.text("CREATE ROLE late_noread NOLOGIN"))
        conn.execute(sa.text("GRANT USAGE ON SCHEMA mod_billing TO late_noread"))
        conn.execute(sa.text("GRANT SELECT ON ALL TABLES IN SCHEMA mod_billing TO late_noread"))
        conn.execute(sa.text("REVOKE SELECT ON mod_billing.opening_late_items FROM late_noread"))
        conn.execute(sa.text("GRANT late_noread TO CURRENT_USER"))
    try:
        with pytest.raises(sa.exc.DBAPIError, match="permission denied"):
            _as(engine, late, "late_noread", room, {"d": evidence.document_id, "t": late.tenant})
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text("DROP OWNED BY late_noread"))
            conn.execute(sa.text("DROP ROLE late_noread"))


def test_the_restricted_opening_writer_is_revoked_after_the_seal_and_reaches_none_of_the_late_tables(engine):
    late = Late(engine)
    with engine.connect() as c:
        members = c.execute(
            sa.text(
                "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member WHERE r.rolname = 'erp_billing_opening_writer'"
            )
        ).scalar()
        assert members == 0  # the writer is a member of NOTHING (not app_user, not the owner): it cannot act post-seal
        for table in (
            "public.erp_billing_vat_late_basis_loads",
            "public.erp_billing_vat_late_bases",
            "public.erp_billing_late_item_vat",
            "mod_billing.opening_late_items",
        ):
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert (
                    c.execute(
                        sa.text("SELECT has_table_privilege('erp_billing_opening_writer', :t, :p)"),
                        {"t": table, "p": privilege},
                    ).scalar()
                    is False
                ), (table, privilege)
    assert late.holder is not None


def test_the_deferral_tie_holds_through_every_late_item_and_fails_on_a_perturbation(engine):
    from erp_v2.billing_gl import vat_tie
    from erp_v2.migration_ledger import register

    late = Late(engine)
    late.bases(
        ("late_invoice", "late-inv-t", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("credit_note", "cn-t", "VAT7.5", "107.50", "5.00", "5.00", None),
    )
    _post(engine, late.tenant, late.accounts, "1455", D("-2.50"))  # the legacy GL: 7.50 of invoice less 5.00 of note

    def tie():
        with Session(engine) as db:
            out = vat_tie.parts(db, late.tenant)
            reasons = vat_tie.check(db, late.tenant)
            db.rollback()
        return out, reasons

    parts, reasons = tie()
    assert parts["ok"] and reasons == [] and parts["late_invoices_not_admitted"] == D("7.50")
    assert "vat_deferral_tie" in register.AS_IS_V1_CHECKS and callable(register.AS_IS_V1_CHECKS["vat_deferral_tie"])
    late.item("gap-t-d", late.w.k("cust-1"), "107.50")
    late.release("gap-t-d", late.debit("cust-1", "late-inv-t"))
    parts, reasons = tie()
    assert parts["ok"] and parts["positions_r"] == D("7.50") and parts["late_invoices_not_admitted"] == 0
    late.item("gap-t-c", late.w.k("cust-1"), "-50.00")
    target = late.evidence()[0].document_id
    late.release("gap-t-c", late.credit("cn-t", target, "50.00", "107.50"))
    parts, _ = tie()
    assert parts["ok"] and parts["credit_note_absorbed"] == D("2.33")  # 50 x 5.00 / 107.50, half-even
    late.item("gap-t-c2", late.w.k("cust-1"), "-57.50")
    late.release(
        "gap-t-c2", late.credit("cn-t", target, "57.50", "107.50")
    )  # closes the document: the close-out journal
    parts, reasons = tie()
    assert parts["ok"] and reasons == [] and parts["positions_r"] == 0 and parts["gl_net_credit"] == 0
    _post(engine, late.tenant, late.accounts, "1455", D("-0.01"))  # a stray cent on the deferral account
    parts, reasons = tie()
    assert not parts["ok"] and reasons == ["vat_deferral_tie_failed"]
    assert vat_tie.main is not None


def test_a_tenant_with_no_vat_history_has_nothing_to_tie(engine):
    from erp_v2.billing_gl import vat_tie

    late = Late(engine)
    with Session(engine) as db:
        assert vat_tie.check(db, late.tenant) == [] and vat_tie.report(db, late.tenant) == {
            "applicable": False,
            "ok": True,
        }
        db.rollback()
    late.bases(("late_invoice", "x", "VAT7.5", "107.50", "7.50", "7.50", None))
    with Session(engine) as db:
        assert vat_tie.check(db, late.tenant) == [
            "vat_deferral_tie_failed"
        ]  # loaded, GL empty: the base has no GL behind it
        db.rollback()


def test_the_default_1400_adapter_refuses_a_bare_command_and_records_nothing(engine):
    """G1 (F2): the wired 1400 owner takes only a sealed command; a hand-typed one is refused in the library release."""
    late = Late(engine)
    late.item("gap-default", late.w.k("cust-1"), "107.50")
    late.bases(("late_invoice", "late-inv-default", "VAT7.5", "107.50", "7.50", "7.50", None))
    start = (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat))
    with pytest.raises(HoldingRefused) as e:
        release.release(
            engine, late.tenant, "gap-default", late.debit("cust-1", "late-inv-default"),
            operator=OP, on_date=DAY, actor_party_id=late.holder,
        )  # fmt: skip
    assert e.value.code == "owner_command_unsealed"
    assert start == (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat))


def test_a_command_whose_tax_split_differs_from_the_basis_is_refused_per_treatment(engine):
    """M1: the totals agree (7.50) but the split does not; Billing would store one split and ERP's positions another."""
    late = Late(engine)
    key = "gap-m1"
    late.item(key, late.w.k("cust-1"), "107.50")
    late.bases(
        ("late_invoice", "late-inv-two", "VAT7.5", "107.50", "5.00", "5.00", None),
        ("late_invoice", "late-inv-two", "VAT2", "107.50", "2.50", "2.50", None),
    )
    start = (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat), late.count(VatPosition))

    def refused(**kw):
        with pytest.raises(HoldingRefused) as e:
            late.release(key, late.debit("cust-1", "late-inv-two", **kw))
        assert e.value.code == "late_debit_tax_disagrees"
        assert start == (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat), late.count(VatPosition))

    refused(split=(("VAT7.5", "2.50"), ("VAT2", "5.00")))  # swapped between the two treatments: same total
    refused(split=(("VAT7.5", "7.50"),))  # everything on one treatment: same total
    refused(split=(("OTHER", "5.00"), ("VAT2", "2.50")))  # a different code: same total
    late.release(key, late.debit("cust-1", "late-inv-two", split=(("VAT7.5", "5.00"), ("VAT2", "2.50"))))
    (evidence,) = late.evidence()
    positions, _ = late.vat(evidence.document_id)
    assert {p.treatment_code: D(p.deferred) for p in positions} == {"VAT7.5": D("5.00"), "VAT2": D("2.50")}


def test_a_credits_declared_note_total_must_equal_the_loaded_legacy_note(engine):
    """M2: a 107.50 note declared as 50.00 would absorb its WHOLE 5.00 deferral for a 50.00 credit (pro-rata: 2.33)."""
    late = Late(engine)
    late.bases(
        ("late_invoice", "late-inv-m2", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("credit_note", "cn-m2", "VAT7.5", "107.50", "5.00", "5.00", None),
    )
    target = _debit_doc(late, "cust-2", "late-inv-m2", "gap-m2-d")
    late.item("gap-m2-c", late.w.k("cust-2"), "-50.00")
    start = (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat))
    with pytest.raises(HoldingRefused) as e:
        late.release("gap-m2-c", late.credit("cn-m2", target, "50.00", "50.00"))  # the probe: total declared as 50.00
    assert e.value.code == "late_credit_source_total_differs"
    assert start == (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat))
    late.release("gap-m2-c", late.credit("cn-m2", target, "50.00", "107.50"))  # declared honestly
    (credit,) = [e for e in late.evidence() if e.kind == "credit"]
    assert credit.absorbed == {"VAT7.5": "2.330000"}  # 50.00 x 5.00 / 107.50, not 5.00


def test_the_mapper_and_the_release_cannot_hang_each_other(engine):
    """H1: the mapper holds a 1400 row lock across a page and then waits for the document advisory lock; the release holds
    that advisory lock on its idle dedicated connection and waits for 1400. PostgreSQL cannot see this cycle, so the release
    bounds every wait: it gives up (terminal, nothing recorded) and the mapper proceeds."""
    late = Late(engine)
    late.bases(
        ("late_invoice", "late-inv-h1", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("credit_note", "cn-h1", "VAT7.5", "107.50", "5.00", "5.00", None),
    )
    target = _debit_doc(late, "cust-2", "late-inv-h1", "gap-h1-d")
    late.item("gap-h1-c", late.w.k("cust-2"), "-12.00")
    command = late.credit("cn-h1", target, "12.00", "107.50")
    start = (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat))
    ready, outcome = threading.Event(), {}

    def mapper():
        with Session(engine) as db:
            db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(late.tenant)})
            db.execute(
                sa.select(Account.id).where(Account.id == late.accounts["1400"]).with_for_update()
            )  # a page's lock
            ready.set()
            time.sleep(1.5)  # the release has taken the advisory lock on its dedicated connection by now
            began = time.monotonic()
            vat_plan.lock_document(db, late.tenant, target)  # waits for the release's idle connection
            outcome["waited"] = time.monotonic() - began
            db.rollback()

    thread = threading.Thread(target=mapper)
    thread.start()
    assert ready.wait(10)
    began = time.monotonic()
    with pytest.raises(HoldingRefused) as e:
        late.release("gap-h1-c", command, lock_timeout="2s")
    assert e.value.code == "release_lock_timeout" and time.monotonic() - began < 20
    thread.join(20)
    assert not thread.is_alive() and "waited" in outcome  # the mapper's lock was granted once the release gave up
    assert start == (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat))
    late.release("gap-h1-c", command)  # nothing was half-recorded: it releases cleanly afterwards
    assert late.count(LateItemVat) == start[2] + 1


def test_a_failed_unlock_invalidates_the_lock_connection_instead_of_pooling_it():
    calls = []

    class Conn:
        def execution_options(self, **kw):
            return self

        def execute(self, statement, params=None):
            text = str(statement)
            calls.append(text)
            if "pg_advisory_unlock" in text:
                raise RuntimeError("unlock failed")

        def invalidate(self):
            calls.append("invalidate")

        def close(self):
            calls.append("close")

    class Engine:
        def connect(self):
            return Conn()

    with pytest.raises(RuntimeError, match="unlock failed"), release.advisory_locks(Engine(), ["k"]):
        pass
    assert calls[-2:] == ["invalidate", "close"]
