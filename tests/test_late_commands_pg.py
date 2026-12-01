"""R8 G1 on real PostgreSQL: late-item owner commands derived from database facts, sealed, and released.

A REAL sealed AR-opening window, the REAL billing a15 commands and the REAL 1400 adapter (the same world as
``test_late_items_pg``). The legacy side is injected as ``LegacyFacts`` (its SQL reader is covered by the pure
``build_docs`` tests); everything else the plan reads comes from the database. Hosted CI only (ERP_TEST_POSTGRES_URL).
"""

from __future__ import annotations

# ruff: noqa: E501
import json
import stat
from datetime import UTC, datetime
from decimal import Decimal as D
from uuid import UUID, uuid4

import pytest
from dotmac_billing.contracts import PartyDocumentSnapshotV1, PostalAddressSnapshotV1
from dotmac_billing.models import OpeningLateItem
from sqlalchemy.orm import Session
from test_ar_opening_pg import _app_admin_provision_grants  # noqa: F401  (hosted-Postgres fixture)
from test_billing_gl_pg import _registries  # noqa: F401  (setting registries)
from test_late_items_pg import Late, _debit_doc
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.billing_gl.models import LateItemVat
from erp_v2.holdings import apply as applying
from erp_v2.holdings import late_commands
from erp_v2.holdings.late_legacy import LegacyDoc, LegacyFacts, LegacyTax
from erp_v2.holdings.models import Holding
from erp_v2.migration_ledger import models as m
from erp_v2.migration_ledger.common import LedgerRefused

SHA = "b" * 64  # the late file sha ``Late.bases`` loads under
FINGERPRINT = "c" * 64
BINDING = late_commands.Binding(SHA, FINGERPRINT)
SELLER = PartyDocumentSnapshotV1("Seller Ltd", PostalAddressSnapshotV1("1 Road", "NG"))
CN_PREFIX = late_commands.UNAPPLIED_CN_PREFIX


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def gap_item(late, key, party_key, amount, *, origin=None, reason="party_gap"):
    """An open 1400 holding item with the detail the register gives it (party, origin, reason)."""
    with Session(late.engine) as db:
        exc = m.MigrationException(
            tenant_id=late.tenant, class_code="E35", legacy_key=key, source_kind="migration_holdings", state="open",
            fingerprint=SHA, source_receipt_sha256=SHA,
            detail={
                "party": {"kind": "customer", "key": party_key}, "reason": reason,
                "origin": None if origin is None else {"class": "E35", "legacy_key": origin},
            },
        )  # fmt: skip
        db.add(exc)
        db.flush()
        db.add(
            Holding(
                tenant_id=late.tenant, exception_id=exc.id, control_code="1400", currency="NGN",
                holding_account_id=late.accounts["1901"], kind="reclass", amount=D(amount), journal_id=uuid4(),
                journal_source_document_id=str(uuid4()), plan_sha256=SHA, planned_by="op", applied_by="op", dual_control=False,
            )
        )  # fmt: skip
        db.commit()


def doc(key, customer, total, tax="7.50", *, credit=False, taxes=None, residual=None):
    total, tax = D(total), D(tax)
    taxes = taxes if taxes is not None else (LegacyTax("VAT7.5", total - tax, D("0.075"), tax),)
    return LegacyDoc(
        key=key, number=f"N-{key}", customer_key=customer, currency="NGN", issued_at=datetime(2025, 12, 1, tzinfo=UTC),
        due_at=datetime(2025, 12, 31, tzinfo=UTC), subtotal=total - tax, tax_total=tax, total=total, is_credit_note=credit,
        residual=D(residual) if residual is not None else total, taxes=taxes, digest=("d" * 63) + str(len(key) % 10),
    )  # fmt: skip


def legacy_of(*docs):
    names = {d.customer_key: f"Customer {d.customer_key[:6]}" for d in docs}
    return LegacyFacts({d.key: d for d in docs}, names, FINGERPRINT)


def plan(late, legacy):
    with applying.read_only_session(late.engine) as db:
        out = late_commands.build_plan(db, late.tenant, legacy=legacy, binding=BINDING, seller=SELLER)
        db.rollback()
    return out


def state(late):
    return (late.journals(), late.count(OpeningLateItem), late.count(LateItemVat))


def refused_with(late, code, command, seal, key):
    before = state(late)
    with pytest.raises(LedgerRefused) as e:
        late.release(key, command, seal_sha256=seal)
    assert e.value.code == code
    assert state(late) == before  # a refused release recorded nothing


# ------------------------------------------------------------------------------------------------ a debit


def test_a_debit_is_derived_from_database_and_legacy_facts_sealed_and_released(engine):
    late = Late(engine)
    cust = late.w.k("cust-1")
    gap = late_commands.party_gap_key("NGN", cust)
    gap_item(late, gap, cust, "107.50")
    late.bases(("late_invoice", "late-inv-g1", "VAT7.5", "107.50", "7.50", "7.50", None))
    legacy = legacy_of(doc("late-inv-g1", cust, "107.50"))
    first = plan(late, legacy)
    assert first.refused == [] and [(e.kind, e.exception_key, e.legacy_key, e.amount) for e in first.entries] == [
        ("debit", gap, "late-inv-g1", D("107.50"))
    ]
    assert plan(late, legacy).entries[0].data == first.entries[0].data  # deterministic, byte for byte
    (entry,) = first.entries
    envelope, command = entry.envelope, entry.envelope["command"]
    assert set(envelope) == {"format", "facts", "command", "seal_sha256"}
    assert "actor_ref" not in command and "scope" not in command and command["kind"] == "debit"
    assert (
        command["amount"]["amount"] == "107.50"
        and command["original"]["tax_snapshots"][0]["treatment_code"] == "VAT7.5"
    )
    assert command["source"]["key"] == "late-inv-g1" and command["collection"]["status"] == "unknown_unverified"
    assert UUID(command["command_id"]).version == 5 and command["evidence_digest"] != SHA
    assert command["evidence_ref"].startswith(f"late-bases:{SHA}:")
    out = late.release(gap, envelope, seal_sha256=envelope["seal_sha256"])
    assert out["exception_state"] == "resolved" and out["owner_seal_sha256"] == envelope["seal_sha256"]
    (evidence,) = late.evidence()
    assert evidence.legacy_key == "late-inv-g1" and D(evidence.amount) == D("107.50")
    positions, _ = late.vat(evidence.document_id)
    assert {p.treatment_code: D(p.deferred) for p in positions} == {"VAT7.5": D("7.50")}


def test_a_partly_paid_invoice_is_brought_in_at_its_legacy_residual(engine):
    late = Late(engine)
    cust = late.w.k("cust-1")
    gap = late_commands.party_gap_key("NGN", cust)
    gap_item(late, gap, cust, "100.00")
    late.bases(("late_invoice", "late-inv-g1b", "VAT7.5", "107.50", "7.50", "7.50", None))
    (entry,) = plan(late, legacy_of(doc("late-inv-g1b", cust, "107.50", residual="100.00"))).entries
    assert entry.amount == D("100.00") and entry.envelope["command"]["amount"]["amount"] == "100.00"
    assert entry.envelope["command"]["original"]["grand_total"]["amount"] == "107.50"
    late.release(gap, entry.envelope, seal_sha256=entry.envelope["seal_sha256"])
    (evidence,) = late.evidence()
    assert D(evidence.amount) == D("100.00")


def test_the_manifest_lists_every_entry_with_its_seal_and_the_files_are_private(engine, tmp_path):
    late = Late(engine)
    cust = late.w.k("cust-1")
    gap = late_commands.party_gap_key("NGN", cust)
    gap_item(late, gap, cust, "107.50")
    late.bases(("late_invoice", "late-inv-g1c", "VAT7.5", "107.50", "7.50", "7.50", None))
    result = plan(late, legacy_of(doc("late-inv-g1c", cust, "107.50")))
    manifest = late_commands.write_outputs(result, tmp_path / "out")
    files = sorted(p.name for p in (tmp_path / "out").iterdir())
    assert files == ["0001.json", "manifest.json"]
    for name in files:
        assert stat.S_IMODE((tmp_path / "out" / name).stat().st_mode) == 0o600
    written = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert written == manifest and manifest["entries"][0]["seal_sha256"] == result.entries[0].envelope["seal_sha256"]
    body = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    assert manifest["manifest_sha256"] == late_commands.canonical_sha(body)
    sealed = json.loads((tmp_path / "out" / "0001.json").read_bytes())
    assert sealed == result.entries[0].envelope
    with pytest.raises(FileExistsError):
        late_commands.write_outputs(result, tmp_path / "out")


# ------------------------------------------------------------------------------------------------ a credit


def test_a_credit_takes_the_oldest_open_invoice_that_can_absorb_it_and_the_release_matches_the_facts(engine):
    late = Late(engine)
    late.bases(
        ("late_invoice", "late-inv-g2", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("credit_note", "cn-g2", "VAT7.5", "30.00", "5.00", "5.00", None),
    )
    target = _debit_doc(late, "cust-2", "late-inv-g2", "gap-g2-d")
    cust = late.w.k("cust-2")
    gap_item(late, "held:1400:NGN:cn-g2", cust, "-12.00", origin=f"{CN_PREFIX}cn-g2", reason="ar_unapplied_credit_note")
    legacy = legacy_of(doc("cn-g2", cust, "30.00", "5.00", credit=True), doc("late-inv-g2", cust, "107.50"))
    result = plan(late, legacy)
    assert [(r.kind, r.legacy_key, r.code) for r in result.refused] == [
        ("debit", "late-inv-g2", "late_item_already_recorded")
    ]
    (entry,) = result.entries
    facts, command = entry.envelope["facts"], entry.envelope["command"]
    assert entry.kind == "credit" and entry.amount == D("12.00") and command["target_document_id"] == str(target)
    assert command["source_total"]["amount"] == "30.00" and command["source"]["number"] == "N-cn-g2"
    assert facts["expected_absorbed"] == {"VAT7.5": "2.000000"}  # cumulative HALF_EVEN: 12.00 x 5.00 / 30.00
    late.release("held:1400:NGN:cn-g2", entry.envelope, seal_sha256=entry.envelope["seal_sha256"])
    (credit,) = [e for e in late.evidence() if e.kind == "credit"]
    assert credit.absorbed == facts["expected_absorbed"] and credit.target_document_id == target
    assert late.remaining(target) == D("5.50")


# ------------------------------------------------------------------------------------------- refusals


def test_the_plan_refuses_what_it_cannot_derive_and_never_guesses(engine):
    late = Late(engine)
    c1, c2, c3 = (late.w.k(n) for n in ("cust-1", "cust-2", "cust-3"))
    for cust in (c1, c2, c3):
        gap_item(late, late_commands.party_gap_key("NGN", cust), cust, "107.50")
    gap_item(
        late,
        "held:1400:NGN:cn-missing",
        c1,
        "-10.00",
        origin=f"{CN_PREFIX}cn-missing",
        reason="ar_unapplied_credit_note",
    )
    gap_item(
        late, "held:1400:NGN:cn-total", c2, "-10.00", origin=f"{CN_PREFIX}cn-total", reason="ar_unapplied_credit_note"
    )
    late.bases(
        ("late_invoice", "inv-total", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("late_invoice", "inv-swap", "VAT7.5", "107.50", "5.00", "5.00", None),
        ("late_invoice", "inv-swap", "VAT2", "107.50", "2.50", "2.50", None),
        ("late_invoice", "inv-e38", "VAT7.5", "107.50", "7.50", None, "credit_note_1455_inconsistent"),
        ("credit_note", "cn-total", "VAT7.5", "30.00", "5.00", "5.00", None),
    )
    swapped = (
        LegacyTax("VAT7.5", D("100.00"), D("0.075"), D("2.50")),
        LegacyTax("VAT2", D("100.00"), D("0.02"), D("5.00")),
    )
    legacy = legacy_of(
        doc("inv-total", c1, "110.00"),  # the basis says 107.50
        doc("inv-swap", c2, "107.50", taxes=swapped),  # same 7.50 in all, split the other way round
        doc("inv-e38", c3, "107.50"),
        doc("cn-missing", c1, "30.00", "5.00", credit=True),
        doc("cn-total", c2, "40.00", "5.00", credit=True),  # the basis says 30.00
    )
    before = state(late)
    result = plan(late, legacy)
    assert result.entries == []
    assert {(r.kind, r.legacy_key): r.code for r in result.refused} == {
        ("debit", "inv-total"): "late_debit_tax_disagrees",
        ("debit", "inv-swap"): "late_debit_tax_disagrees",
        ("debit", "inv-e38"): "late_vat_basis_e38:credit_note_1455_inconsistent",
        ("credit", "cn-missing"): "late_vat_basis_missing",
        ("credit", "cn-total"): "late_credit_source_total_differs",
    }
    assert state(late) == before  # read only


def test_a_plan_refuses_a_legacy_snapshot_or_late_file_other_than_the_loaded_one(engine):
    late = Late(engine)
    late.bases(("late_invoice", "inv-x", "VAT7.5", "107.50", "7.50", "7.50", None))
    for binding, code in (
        (late_commands.Binding("e" * 64, FINGERPRINT), "late_file_not_loaded"),
        (late_commands.Binding(SHA, "f" * 64), "legacy_fingerprint_mismatch"),
    ):
        with applying.read_only_session(engine) as db, pytest.raises(LedgerRefused) as e:
            late_commands.build_plan(db, late.tenant, legacy=legacy_of(), binding=binding, seller=SELLER)
        assert e.value.code == code


def test_a_debit_without_an_open_party_gap_item_or_a_positive_residual_is_refused(engine):
    late = Late(engine)
    c1, c2 = late.w.k("cust-1"), late.w.k("cust-2")
    gap_item(late, late_commands.party_gap_key("NGN", c2), c2, "50.00")
    late.bases(
        ("late_invoice", "inv-noitem", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("late_invoice", "inv-big", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("late_invoice", "inv-paid", "VAT7.5", "107.50", "7.50", "7.50", None),
    )
    result = plan(
        late,
        legacy_of(
            doc("inv-noitem", c1, "107.50"),
            doc("inv-big", c2, "107.50"),
            doc("inv-paid", c2, "107.50", residual="0.00"),
        ),
    )
    assert {r.legacy_key: r.code for r in result.refused} == {
        "inv-noitem": "late_item_missing",
        "inv-big": "late_item_amount_invalid",  # 107.50 does not fit the item's 50.00
        "inv-paid": "late_debit_residual_invalid",
    }
    assert result.entries == []


# -------------------------------------------------------------------------------------------- tampering


def test_a_tampered_or_mismatched_file_is_refused_at_release_and_records_nothing(engine):
    late = Late(engine)
    c1, c2 = late.w.k("cust-1"), late.w.k("cust-2")
    gap1, gap2 = (late_commands.party_gap_key("NGN", c) for c in (c1, c2))
    gap_item(late, gap1, c1, "107.50")
    gap_item(late, gap2, c2, "107.50")
    late.bases(("late_invoice", "late-inv-t", "VAT7.5", "107.50", "7.50", "7.50", None))
    (entry,) = plan(late, legacy_of(doc("late-inv-t", c1, "107.50"))).entries
    envelope = entry.envelope
    seal = envelope["seal_sha256"]

    def altered(mutate):
        copy = json.loads(json.dumps(envelope))
        mutate(copy)
        return copy

    refused_with(
        late, "late_command_seal_mismatch", altered(lambda e: e["command"]["amount"].update(amount="1.00")), seal, gap1
    )
    refused_with(
        late, "late_command_seal_mismatch", altered(lambda e: e["facts"].update(amount="1.000000")), seal, gap1
    )
    # re-sealed: internally consistent, so only the approved seal (or the database facts) can catch it
    command = json.loads(json.dumps(envelope["command"]))
    command["amount"]["amount"] = "100.00"
    resealed = late_commands.seal(envelope["facts"], command)
    refused_with(late, "late_command_seal_not_approved", resealed, seal, gap1)
    refused_with(late, "late_command_facts_mismatch", resealed, resealed["seal_sha256"], gap1)
    facts = json.loads(json.dumps(envelope["facts"]))
    facts["basis"]["sha256"] = "0" * 64
    refused_with(
        late,
        "late_command_basis_changed",
        (r := late_commands.seal(facts, envelope["command"])),
        r["seal_sha256"],
        gap1,
    )
    facts = json.loads(json.dumps(envelope["facts"]))
    facts["legacy_total"] = "110.000000"
    refused_with(
        late,
        "late_command_total_mismatch",
        (r := late_commands.seal(facts, envelope["command"])),
        r["seal_sha256"],
        gap1,
    )
    # another customer's item, a missing or unsealed command
    refused_with(late, "late_command_other_item", envelope, seal, gap2)
    with pytest.raises(LedgerRefused) as e:
        late.release(gap1, envelope)  # no approved seal sha
    assert e.value.code == "seal_sha_required"
    refused_with(late, "owner_command_unsealed", envelope["command"], seal, gap1)  # a hand-typed command
    # the untouched file still releases
    out = late.release(gap1, envelope, seal_sha256=seal)
    assert out["exception_state"] == "resolved" and late.count(LateItemVat) == 1
