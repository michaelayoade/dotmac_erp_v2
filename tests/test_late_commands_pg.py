"""R8 G1 on real PostgreSQL: late-item owner commands derived from database facts, sealed, and released.

A REAL sealed AR-opening window, the REAL billing a15 commands and the REAL 1400 adapter (the same world as
``test_late_items_pg``). The legacy side is injected as ``LegacyFacts`` (its SQL reader is covered by the pure
``build_docs`` tests); everything else the plan reads comes from the database. Hosted CI only (ERP_TEST_POSTGRES_URL).
"""

from __future__ import annotations

# ruff: noqa: E501
import json
import stat
from datetime import UTC, date, datetime
from decimal import Decimal as D
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from ar_opening_support import SNAPSHOT
from dotmac_billing.contracts import PartyDocumentSnapshotV1, PostalAddressSnapshotV1
from dotmac_billing.models import OpeningLateItem
from sqlalchemy.orm import Session
from test_ar_opening_pg import _app_admin_provision_grants  # noqa: F401  (hosted-Postgres fixture)
from test_billing_gl_pg import _registries  # noqa: F401  (setting registries)
from test_late_items_pg import DAY, Late, _debit_doc
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.billing_gl.models import LateBasis, LateBasisLoad, LateItemVat
from erp_v2.holdings import apply as applying
from erp_v2.holdings import late_commands
from erp_v2.holdings.late_legacy import LegacyDoc, LegacyFacts, LegacyTax
from erp_v2.holdings.late_settings import LateCreditSettings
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
    rows = tuple(
        {"customer_key": k, "legal_name": f"Customer {k[:6]}", "trading_name": None, "dotmac_sub_id": None}
        for k in sorted({d.customer_key for d in docs})
    )
    return LegacyFacts({d.key: d for d in docs}, rows, FINGERPRINT)


def plan(late, legacy, **kw):
    with applying.read_only_session(late.engine) as db:
        out = late_commands.build_plan(db, late.tenant, legacy=legacy, binding=BINDING, **kw)
        db.rollback()
    return out


def manifest_of(result):
    return result.manifest([f"{i:04d}.json" for i in range(1, len(result.entries) + 1)])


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
    assert command["original"]["seller"]["legal_name"] == SNAPSHOT.legal_name  # derived from the opening, not typed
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
    assert result.refused == [] and [(n.kind, n.legacy_key, n.reason) for n in result.not_releasable] == [
        ("debit", "late-inv-g2", "already_recorded")
    ]
    (entry,) = result.entries
    facts, command = entry.envelope["facts"], entry.envelope["command"]
    assert entry.kind == "credit" and entry.amount == D("12.00") and command["target_document_id"] == str(target)
    assert command["source_total"]["amount"] == "30.00" and command["source"]["number"] == "N-cn-g2"
    assert facts["expected_absorbed"] == {"VAT7.5": "2.000000"}  # cumulative HALF_EVEN: 12.00 x 5.00 / 30.00
    assert facts["unabsorbable_share"] == {"VAT7.5": "3.000000"}  # F7: the 18.00 left on the note keeps its 1455
    credit_entry = manifest_of(result)["entries"][0]
    assert credit_entry["unabsorbable_share"] == {"VAT7.5": "3.000000"} and credit_entry["overridden"] is False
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
            late_commands.build_plan(db, late.tenant, legacy=legacy_of(), binding=binding)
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


# -------------------------------------------------------------------------------- F3: nothing is silent


def test_every_basis_key_and_every_open_item_is_accounted_for_exactly_once(engine):
    late = Late(engine)
    c1, c2, c3 = (late.w.k(n) for n in ("cust-1", "cust-2", "cust-3"))
    late.bases(
        ("late_invoice", "inv-c1", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("late_invoice", "inv-c2", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("late_invoice", "inv-bad", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("credit_note", "cn-noitem", "VAT7.5", "30.00", "5.00", "5.00", None),
    )
    _debit_doc(late, "cust-2", "inv-c2", "gap-c2-d")  # recorded already: not releasable, by design
    gap_item(late, late_commands.party_gap_key("NGN", c1), c1, "107.50")
    gap_item(late, "partition:other", c3, "10.00")  # an open item no basis refers to
    legacy = legacy_of(
        doc("inv-c1", c1, "107.50"), doc("inv-c2", c2, "107.50"), doc("inv-bad", c3, "107.50"),
        doc("cn-noitem", c2, "30.00", "5.00", credit=True),
    )  # fmt: skip
    result = plan(late, legacy)
    manifest = manifest_of(result)
    basis = manifest["coverage"]["basis"]
    expected = {("debit", "inv-c1"), ("debit", "inv-c2"), ("debit", "inv-bad"), ("credit", "cn-noitem")}
    assert [(b["kind"], b["legacy_key"]) for b in basis] == sorted(expected)  # each key once, none missing
    assert {(b["legacy_key"]): (b["outcome"], b["reasons"]) for b in basis} == {
        "inv-c1": ("entry", []),
        "inv-c2": ("not_releasable", ["already_recorded"]),
        "inv-bad": ("refused", ["late_item_missing"]),
        "cn-noitem": ("not_releasable", ["credit_note_basis_without_item"]),
    }
    open_items = {late_commands.party_gap_key("NGN", c1), "partition:other"}  # the resolved gap-c2-d is not open
    items = manifest["coverage"]["items"]
    assert [i["exception_key"] for i in items] == sorted(open_items)
    assert {i["exception_key"]: i["status"] for i in items} == {
        late_commands.party_gap_key("NGN", c1): "fully_planned",
        "partition:other": "item_without_basis",
    }
    assert manifest["refused_by_code"] == {"late_item_missing": 1} and manifest["tax_refusals"] == {}
    assert manifest["settings"] == LateCreditSettings().body()


def test_a_changed_setting_is_a_different_manifest(engine):
    late = Late(engine)
    cust = late.w.k("cust-1")
    gap_item(late, late_commands.party_gap_key("NGN", cust), cust, "107.50")
    late.bases(("late_invoice", "inv-s", "VAT7.5", "107.50", "7.50", "7.50", None))
    legacy = legacy_of(doc("inv-s", cust, "107.50"))
    default = manifest_of(plan(late, legacy))
    same = manifest_of(plan(late, legacy, settings=LateCreditSettings()))
    other = manifest_of(plan(late, legacy, settings=LateCreditSettings(order="issued_at_desc,id")))
    assert default["manifest_sha256"] == same["manifest_sha256"] != other["manifest_sha256"]
    with pytest.raises(LedgerRefused) as e:
        plan(late, legacy, settings=LateCreditSettings(target_rule="whichever"))
    assert e.value.code == "late_credit_setting_invalid"


# ------------------------------------------------------------------------------------ F1: overridden keys


def override_load(late, *rows):
    """A generation-2 (Finance override) load: rows (key, treatment, total, tax, deferred, sha)."""
    with Session(late.engine) as db:
        load = LateBasisLoad(
            tenant_id=late.tenant, generation=2, extract_items_sha256=SHA, late_file_sha256=SHA, residue_sha256=SHA,
            plan_sha256=SHA, installation_id="legacy-snapshot-1", source_system="legacy-erp", residue_ar_unowned=0,
            residue_reclass_mismatch=0, residue_manual=0, counts={}, loaded_by="t",
        )  # fmt: skip
        db.add(load)
        db.flush()
        for key, treatment, total, tax, deferred, sha in rows:
            db.add(
                LateBasis(
                    tenant_id=late.tenant, load_id=load.id, basis_kind="late_invoice", installation_id="legacy-snapshot-1",
                    source_system="legacy-erp", legacy_key=key, treatment_code=treatment, total=D(total), tax=D(tax),
                    journal_1455=D(tax), remainder=D(tax), deferred=D(deferred),
                    deferral_account_id=late.accounts["1455"], current_account_id=late.accounts["1440"],
                    e38_reason=None, finance_override_sha256=sha, legacy_ref=key,
                )
            )  # fmt: skip
        db.commit()


def test_an_overridden_key_shows_its_evidence_and_a_non_zero_difference_is_refused(engine):
    late = Late(engine)
    c1, c2 = late.w.k("cust-1"), late.w.k("cust-2")
    for cust in (c1, c2):
        gap_item(late, late_commands.party_gap_key("NGN", cust), cust, "107.50")
    late.bases(
        ("late_invoice", "inv-ov", "VAT7.5", "107.50", "7.50", None, "credit_note_1455_inconsistent"),
        ("late_invoice", "inv-ov2", "VAT7.5", "107.50", "7.50", None, "credit_note_1455_inconsistent"),
    )
    ev = "a" * 64
    override_load(
        late, ("inv-ov", "VAT7.5", "107.50", "7.50", "7.50", ev), ("inv-ov2", "VAT7.5", "107.50", "7.50", "5.00", ev)
    )
    result = plan(late, legacy_of(doc("inv-ov", c1, "107.50"), doc("inv-ov2", c2, "107.50")))
    assert [r.code for r in result.refused] == ["late_override_difference_nonzero"]  # inv-ov2: 5.00 against 7.50
    assert [r.legacy_key for r in result.refused] == ["inv-ov2"]
    (entry,) = manifest_of(result)["entries"]
    assert entry["legacy_key"] == "inv-ov" and entry["overridden"] is True and entry["override_sha256"] == [ev]
    envelope = result.entries[0].envelope
    out = late.release(
        entry["exception_key"], envelope, seal_sha256=envelope["seal_sha256"]
    )  # the balanced one releases
    assert out["exception_state"] == "resolved"


# ----------------------------------------------------------------------------- F4: credits, settings, splits


def test_two_notes_take_two_targets_and_a_third_has_none_left(engine):
    late = Late(engine)
    late.bases(
        ("late_invoice", "inv-m1", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("late_invoice", "inv-m2", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("credit_note", "cn-m1", "VAT7.5", "30.00", "5.00", "5.00", None),
        ("credit_note", "cn-m2", "VAT7.5", "20.00", "3.00", "3.00", None),
        ("credit_note", "cn-m3", "VAT7.5", "10.00", "1.00", "1.00", None),
    )
    d1 = _debit_doc(late, "cust-2", "inv-m1", "gap-m-d1")
    d2 = _debit_doc(late, "cust-2", "inv-m2", "gap-m-d2")
    cust = late.w.k("cust-2")
    for note, amount in (("cn-m1", "-12.00"), ("cn-m2", "-10.00"), ("cn-m3", "-5.00")):
        gap_item(
            late, f"held:1400:NGN:{note}", cust, amount, origin=f"{CN_PREFIX}{note}", reason="ar_unapplied_credit_note"
        )
    legacy = legacy_of(
        doc("cn-m1", cust, "30.00", "5.00", credit=True), doc("cn-m2", cust, "20.00", "3.00", credit=True),
        doc("cn-m3", cust, "10.00", "1.00", credit=True), doc("inv-m1", cust, "107.50"), doc("inv-m2", cust, "107.50"),
    )  # fmt: skip
    result = plan(late, legacy)
    targets = {e.legacy_key: e.envelope["command"]["target_document_id"] for e in result.entries}
    assert set(targets) == {"cn-m1", "cn-m2"} and set(targets.values()) == {str(d1), str(d2)}  # one credit per target
    (refused,) = result.refused
    assert refused.legacy_key == "cn-m3" and refused.code.startswith("late_credit_no_open_target")
    for e in result.entries:
        late.release(e.exception_key, e.envelope, seal_sha256=e.envelope["seal_sha256"])
    assert {x.legacy_key for x in late.evidence() if x.kind == "credit"} == {"cn-m1", "cn-m2"}


def test_a_second_credit_of_the_same_note_continues_the_cumulative_shares(engine):
    late = Late(engine)
    late.bases(
        ("late_invoice", "inv-p", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("credit_note", "cn-p", "VAT7.5", "30.00", "5.00", "5.00", None),
    )
    _debit_doc(late, "cust-2", "inv-p", "gap-p-d")
    cust = late.w.k("cust-2")
    legacy = legacy_of(doc("cn-p", cust, "30.00", "5.00", credit=True), doc("inv-p", cust, "107.50"))
    gap_item(late, "held:1400:NGN:cn-p-1", cust, "-12.00", origin=f"{CN_PREFIX}cn-p", reason="ar_unapplied_credit_note")
    (first,) = plan(late, legacy).entries
    assert first.envelope["facts"]["expected_absorbed"] == {"VAT7.5": "2.000000"}
    late.release(first.exception_key, first.envelope, seal_sha256=first.envelope["seal_sha256"])
    gap_item(late, "held:1400:NGN:cn-p-2", cust, "-18.00", origin=f"{CN_PREFIX}cn-p", reason="ar_unapplied_credit_note")
    (second,) = plan(late, legacy).entries
    assert second.envelope["facts"]["expected_absorbed"] == {"VAT7.5": "3.000000"}  # the rest, after the 2.00 absorbed
    assert second.envelope["facts"]["unabsorbable_share"] == {"VAT7.5": "0.000000"}
    assert second.envelope["command"]["command_id"] != first.envelope["command"]["command_id"]
    late.release(second.exception_key, second.envelope, seal_sha256=second.envelope["seal_sha256"])
    assert sorted(x.absorbed["VAT7.5"] for x in late.evidence() if x.kind == "credit") == ["2.000000", "3.000000"]


def credit_world(late, amount, total="150.00", tax="5.00"):
    late.bases(
        ("late_invoice", "inv-w1", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("late_invoice", "inv-w2", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("credit_note", "cn-w", "VAT7.5", total, tax, tax, None),
    )
    _debit_doc(late, "cust-2", "inv-w1", "gap-w-d1")
    _debit_doc(late, "cust-2", "inv-w2", "gap-w-d2")
    cust = late.w.k("cust-2")
    gap_item(
        late, "held:1400:NGN:cn-w", cust, f"-{amount}", origin=f"{CN_PREFIX}cn-w", reason="ar_unapplied_credit_note"
    )
    return legacy_of(
        doc("cn-w", cust, total, tax, credit=True), doc("inv-w1", cust, "107.50"), doc("inv-w2", cust, "107.50")
    )


def test_a_credit_larger_than_every_open_invoice_stays_in_holding_unless_it_may_be_split(engine):
    late = Late(engine)
    legacy = credit_world(late, "150.00")
    result = plan(late, legacy)
    assert result.entries == [] and result.refused[0].code.startswith("late_credit_no_open_target")
    result = plan(late, legacy, settings=LateCreditSettings(split_across_targets=True))
    assert [e.amount for e in result.entries] == [D("107.50"), D("42.50")]
    left = [
        (e.envelope["facts"]["remaining_after_part"], e.envelope["facts"]["unabsorbable_share"]) for e in result.entries
    ]
    assert left == [
        ({"VAT7.5": "1.420000"}, None),
        ({"VAT7.5": "0.000000"}, {"VAT7.5": "0.000000"}),
    ]  # final part only (L3)
    absorbed = [e.envelope["facts"]["expected_absorbed"]["VAT7.5"] for e in result.entries]
    assert absorbed == ["3.580000", "1.420000"]  # cumulative HALF_EVEN: 107.50 x 5 / 150 = 3.58, then the rest
    assert len({e.envelope["command"]["command_id"] for e in result.entries}) == 2  # one command id per part
    first, second = result.entries
    assert (
        late.release(first.exception_key, first.envelope, seal_sha256=first.envelope["seal_sha256"])["exception_state"]
        == "open"
    )
    out = late.release(second.exception_key, second.envelope, seal_sha256=second.envelope["seal_sha256"])
    assert out["exception_state"] == "resolved"
    assert sorted(x.absorbed["VAT7.5"] for x in late.evidence() if x.kind == "credit") == ["1.420000", "3.580000"]


def test_the_hold_rule_keeps_every_late_credit_in_holding(engine):
    late = Late(engine)
    result = plan(late, credit_world(late, "12.00", "30.00"), settings=LateCreditSettings(target_rule="hold"))
    assert result.entries == [] and result.refused == []  # by policy, so listed as not releasable (L4)
    assert [(n.kind, n.legacy_key, n.reason) for n in result.not_releasable if n.kind == "credit"] == [
        ("credit", "cn-w", "held_by_setting")
    ]


# ---------------------------------------------------------------------------- held account, seller


def test_a_refusal_of_the_owner_preview_such_as_a_held_account_is_listed_not_hidden(engine):
    late = Late(engine)
    c1, c2 = late.w.k("cust-1"), late.w.k("cust-2")
    for cust in (c1, c2):
        gap_item(late, late_commands.party_gap_key("NGN", cust), cust, "107.50")
    late.bases(
        ("late_invoice", "inv-h1", "VAT7.5", "107.50", "7.50", "7.50", None),
        ("late_invoice", "inv-h2", "VAT7.5", "107.50", "7.50", "7.50", None),
    )

    class Held(type(late_commands.wired_adapter())):
        def preview(self, db, tenant, *, command, context=None):
            if command["source"]["key"] == "inv-h1":
                late_commands.refuse("late_account_held")  # what _precheck raises for a held opening partition
            return super().preview(db, tenant, command=command, context=context)

    result = plan(late, legacy_of(doc("inv-h1", c1, "107.50"), doc("inv-h2", c2, "107.50")), adapter=Held())
    assert [(r.legacy_key, r.code) for r in result.refused] == [("inv-h1", "late_account_held")]
    assert [e.legacy_key for e in result.entries] == ["inv-h2"]


def test_the_seller_is_the_openings_and_a_different_stated_one_is_refused(engine):
    late = Late(engine)
    cust = late.w.k("cust-1")
    gap_item(late, late_commands.party_gap_key("NGN", cust), cust, "107.50")
    late.bases(("late_invoice", "inv-sl", "VAT7.5", "107.50", "7.50", "7.50", None))
    legacy = legacy_of(doc("inv-sl", cust, "107.50"))
    assert plan(late, legacy, seller=SNAPSHOT).entries  # stated and equal to the opening's: accepted
    with pytest.raises(LedgerRefused) as e:
        plan(late, legacy, seller=SELLER)
    assert e.value.code == "seller_differs_from_opening"


# ---------------------------------------------------------------------- F11: the legacy SQL reader, the CLI


@pytest.fixture
def legacy_schema(engine):
    """A throwaway legacy schema with the columns the readers select (the extract's, the census loaders', the line taxes)."""
    with engine.begin() as conn:
        for schema in ("ar", "gl", "tax", "legacy_c"):
            assert not conn.scalar(
                sa.text("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = :s)"), {"s": schema}
            )
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
        conn.exec_driver_sql(
            "CREATE TABLE gl.account (account_id uuid PRIMARY KEY, organization_id uuid, deferral_pair_account_id uuid);"
            "CREATE TABLE tax.tax_code (tax_code_id uuid PRIMARY KEY, organization_id uuid, tax_code varchar(30), "
            "tax_type varchar(10), tax_collected_account_id uuid);"
            "CREATE TABLE gl.journal_entry (journal_entry_id uuid PRIMARY KEY, organization_id uuid, currency_code varchar(3), "
            "status varchar(10), posting_date date, reversal_journal_id uuid);"
            "CREATE TABLE gl.posted_ledger_line (ledger_line_id uuid PRIMARY KEY, organization_id uuid, journal_entry_id uuid, "
            "account_id uuid, posting_date date, debit_amount numeric, credit_amount numeric, source_module varchar, "
            "source_document_type varchar, source_document_id uuid);"
            "CREATE TABLE ar.invoice (invoice_id uuid PRIMARY KEY, organization_id uuid, invoice_number varchar, "
            "customer_id text, invoice_date date, due_date date, currency_code varchar(3), subtotal numeric, "
            "tax_amount numeric, total_amount numeric, balance_due numeric, status varchar, "
            "invoice_type varchar DEFAULT 'STANDARD', dotmac_sub_id text, splynx_id text, journal_entry_id uuid);"
            "CREATE TABLE ar.customer_payment (payment_id uuid PRIMARY KEY, organization_id uuid, customer_id text, "
            "gross_amount numeric, payment_date date, reference varchar, currency_code varchar(3), "
            "exchange_rate numeric, functional_currency_amount numeric, status varchar, "
            "dotmac_sub_id text, splynx_id text, journal_entry_id uuid);"
            "CREATE TABLE ar.invoice_line (line_id uuid PRIMARY KEY, invoice_id uuid, line_number int, tax_code_id uuid, "
            "tax_amount numeric);"
            "CREATE TABLE ar.invoice_line_tax (line_tax_id uuid PRIMARY KEY, line_id uuid, tax_code_id uuid, "
            "base_amount numeric, tax_rate numeric, tax_amount numeric, sequence int);"
            "CREATE TABLE ar.payment_allocation (allocation_id uuid PRIMARY KEY, payment_id uuid, invoice_id uuid, "
            "allocated_amount numeric, discount_taken numeric, write_off_amount numeric, allocation_date date);"
            "CREATE TABLE legacy_c.customer (customer_id text, legal_name text, trading_name text, dotmac_sub_id text)"
        )
    yield
    with engine.begin() as conn:
        for schema in ("ar", "gl", "tax", "legacy_c"):
            conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")


def legacy_engine(engine):
    return sa.create_engine(engine.url, connect_args={"options": "-c search_path=legacy_c,public"})


def seed_legacy(engine, org, customer, invoice_id, note_id=None):
    collected, deferral, tax_id = uuid4(), uuid4(), uuid4()
    with engine.begin() as conn:
        x = conn.execute
        x(
            sa.text("INSERT INTO gl.account VALUES (:a, :o, :d), (:d, :o, NULL)"),
            {"a": collected, "o": org, "d": deferral},
        )
        x(
            sa.text("INSERT INTO tax.tax_code VALUES (:t, :o, 'VAT7.5', 'VAT', :a)"),
            {"t": tax_id, "o": org, "a": collected},
        )
        payment, journal = uuid4(), uuid4()
        x(
            sa.text("INSERT INTO gl.journal_entry VALUES (:j, :o, 'NGN', 'POSTED', DATE '2025-12-05', NULL)"),
            {"j": journal, "o": org},
        )
        x(
            sa.text(
                "INSERT INTO ar.customer_payment VALUES (:p, :o, :c, 7.50, DATE '2025-12-05', 'R1', 'NGN', NULL, 7.50, 'PAID', NULL, NULL, :j)"
            ),
            {"p": payment, "o": org, "c": customer, "j": journal},
        )
        x(
            sa.text(
                "INSERT INTO ar.payment_allocation VALUES (gen_random_uuid(), :p, :i, 7.50, 0, 0, DATE '2025-12-06')"
            ),
            {"p": payment, "i": invoice_id},
        )
        x(
            sa.text(
                "INSERT INTO ar.invoice VALUES (:i, :o, 'INV-L1', :c, DATE '2025-12-01', DATE '2025-12-31', 'NGN', 100.00, "
                "7.50, 107.50, 107.50, 'POSTED', 'STANDARD', NULL, NULL, NULL)"
            ),
            {"i": invoice_id, "o": org, "c": customer},
        )
        line = uuid4()
        x(
            sa.text("INSERT INTO ar.invoice_line VALUES (:l, :i, 1, :t, 7.50)"),
            {"l": line, "i": invoice_id, "t": tax_id},
        )
        x(
            sa.text("INSERT INTO ar.invoice_line_tax VALUES (gen_random_uuid(), :l, :t, 100.00, 0.075, 7.50, 1)"),
            {"l": line, "t": tax_id},
        )
        x(sa.text("INSERT INTO legacy_c.customer VALUES (:c, 'Legacy Customer Ltd', NULL, NULL)"), {"c": customer})
        if note_id:
            x(
                sa.text(
                    "INSERT INTO ar.invoice VALUES (:i, :o, 'CN-L1', :c, DATE '2025-12-02', NULL, 'NGN', 18.00, 2.00, 20.00, "
                    "20.00, 'POSTED', 'CREDIT_NOTE', NULL, NULL, NULL)"
                ),
                {"i": note_id, "o": org, "c": customer},
            )


def test_the_legacy_reader_derives_identity_residual_and_recorded_tax(engine, legacy_schema):
    from erp_v2.holdings import late_legacy

    org, other = uuid4(), uuid4()
    inv, note = str(uuid4()), str(uuid4())
    seed_legacy(engine, org, "cust-x", inv, note)
    with legacy_engine(engine).connect() as conn:
        conn.execute(sa.text("SET TRANSACTION READ ONLY"))
        facts = late_legacy.read(conn, org, date(2026, 1, 31), {}, {inv, note})
        wrong = late_legacy.read(conn, other, date(2026, 1, 31), {}, set())
        conn.rollback()
    d, n = facts.docs[inv], facts.docs[note]
    assert (d.number, d.customer_key, d.total, d.residual, d.tax_total, d.is_credit_note) == (
        "INV-L1", "cust-x", D("107.50"), D("100.00"), D("7.50"), False,
    )  # fmt: skip
    assert [(t.treatment, t.base, t.rate, t.tax) for t in d.taxes] == [("VAT7.5", D("100.00"), D("0.075"), D("7.50"))]
    assert d.due_at == datetime(2025, 12, 31, tzinfo=UTC) and n.is_credit_note and n.due_at is None
    assert facts.customer_rows[0]["legal_name"] == "Legacy Customer Ltd"
    assert facts.fingerprint_sha256 != wrong.fingerprint_sha256  # another organization is another fingerprint (F10)


def test_the_cli_plans_then_releases_entry_one_with_its_seal_and_the_receipt_carries_it(
    engine, legacy_schema, tmp_path, monkeypatch
):
    from erp_v2.holdings import cli as holdings_cli
    from erp_v2.holdings import late_legacy
    from erp_v2.holdings import release as releasing

    late = Late(engine)
    cust, org, inv = late.w.k("cust-1"), uuid4(), str(uuid4())
    gap = late_commands.party_gap_key("NGN", cust)
    gap_item(late, gap, cust, "100.00")
    late.bases(("late_invoice", inv, "VAT7.5", "107.50", "7.50", "7.50", None))
    seed_legacy(engine, org, cust, inv)
    with legacy_engine(engine).connect() as conn:
        conn.execute(sa.text("SET TRANSACTION READ ONLY"))
        fingerprint = late_legacy.read(conn, org, date(2025, 12, 31), {}, {inv}).fingerprint_sha256
        conn.rollback()
    with Session(engine) as db:
        snapshot = db.scalar(
            sa.text("SELECT DISTINCT snapshot_sha256 FROM erp_ar_opening_admissions WHERE tenant_id = :t"),
            {"t": late.tenant},
        )
    extract = tmp_path / "extract.json"
    extract.write_text(json.dumps({
        "ready": True, "snapshot_sha256": snapshot, "legacy_fingerprint_sha256": fingerprint, "cutoff": "2025-12-31",
        "treatment_map_sha256": None, "late": {"late_file_sha256": SHA},
    }))  # fmt: skip
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({
        "version": 1, "tenant_id": str(late.tenant), "window_id": str(uuid4()), "capture_date": "2025-12-31",
        "evidence_ref": "e", "params": {}, "receipts": {},
    }))  # fmt: skip
    monkeypatch.setattr(holdings_cli, "_engine", lambda: engine)
    monkeypatch.setattr(holdings_cli.cli_common, "legacy_engine", lambda: legacy_engine(engine))
    monkeypatch.delenv("ERP_SELLER_LEGAL_NAME", raising=False)
    out = tmp_path / "out"
    rc = holdings_cli.main([
        "late-commands", "plan", "--spec", str(spec), "--receipt", str(tmp_path / "plan.json"), "--operator-ref", "op",
        "--extract-receipt", str(extract), "--organization-id", str(org), "--out-dir", str(out),
    ])  # fmt: skip
    assert rc == 0
    receipt = json.loads((tmp_path / "plan.json").read_text())
    manifest = json.loads((out / "manifest.json").read_text())
    assert receipt["manifest_sha256"] == manifest["manifest_sha256"] and (receipt["debits"], receipt["refused"]) == (
        1,
        0,
    )
    (entry,) = manifest["entries"]
    assert entry["amount"] == "100.000000" and entry["overridden"] is False
    original = releasing.release
    monkeypatch.setattr(releasing, "release", lambda *a, **kw: original(*a, on_date=DAY, **kw))
    monkeypatch.setenv(holdings_cli.APPLY_ENV, "1")

    def release(seal, receipt_name):
        return holdings_cli.main([
            "release", "--spec", str(spec), "--receipt", str(tmp_path / receipt_name), "--operator-ref", "op", "--apply",
            "--exception", entry["exception_key"], "--owner-command", str(out / entry["file"]), "--seal-sha", seal,
            "--actor-party-id", str(late.holder),
        ])  # fmt: skip

    assert release("0" * 64, "bad.json") == 2  # not the approved seal: nothing recorded
    assert json.loads((tmp_path / "bad.json").read_text())["refusal"] == "late_command_seal_not_approved"
    assert late.count(LateItemVat) == 0
    assert release(entry["seal_sha256"], "ok.json") == 0
    done = json.loads((tmp_path / "ok.json").read_text())
    assert done["owner_seal_sha256"] == entry["seal_sha256"] and done["exception_state"] == "resolved"
    assert late.count(LateItemVat) == 1
