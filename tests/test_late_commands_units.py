"""R8 G1: sealed late-item owner commands, no database.

The envelope (seal, tamper, approved sha), the legacy fact derivation (exact per-treatment tax, residual, refusals), the
release's sealed-command guard and the CLI surface. The database-derived plan and the release that consumes it are in
``test_late_commands_pg.py`` (hosted Postgres).
"""

# ruff: noqa: E501
from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from erp_v2.holdings import attribution, late_commands, late_legacy, release
from erp_v2.holdings import cli as holdings_cli
from erp_v2.migration_ledger.common import LedgerRefused, canonical_sha

TAX_CODES = {
    "t1": SimpleNamespace(code="VAT7.5"),
    "t2": SimpleNamespace(code="VAT2"),
}


def _facts() -> dict:
    return {"kind": "debit", "amount": "107.500000", "exception_key": "k"}


def _command() -> dict:
    return {"kind": "debit", "amount": {"amount": "107.50", "currency": "NGN", "minor_units": 2}}


# ------------------------------------------------------------------------------------------------ the envelope


def test_a_sealed_file_opens_only_with_its_own_seal_and_the_approved_sha() -> None:
    envelope = late_commands.seal(_facts(), _command())
    assert envelope["seal_sha256"] == canonical_sha(
        {"format": late_commands.FORMAT, "facts": _facts(), "command": _command()}
    )
    assert late_commands.open_envelope(envelope, expected_seal=envelope["seal_sha256"]) == envelope
    with pytest.raises(LedgerRefused) as e:
        late_commands.open_envelope(envelope, expected_seal="0" * 64)
    assert e.value.code == "late_command_seal_not_approved"


def test_a_tampered_file_fails_its_seal_whichever_part_is_changed() -> None:
    envelope = late_commands.seal(_facts(), _command())
    approved = envelope["seal_sha256"]
    for mutate in (
        lambda e: e["command"]["amount"].update(amount="1.00"),
        lambda e: e["facts"].update(amount="1.000000"),
        lambda e: e["facts"].update(exception_key="other"),
    ):
        copy = json.loads(json.dumps(envelope))
        mutate(copy)
        with pytest.raises(LedgerRefused) as e:
            late_commands.open_envelope(copy, expected_seal=approved)
        assert e.value.code == "late_command_seal_mismatch"


def test_a_resealed_tamper_is_not_the_approved_seal() -> None:
    envelope = late_commands.seal(_facts(), _command())
    approved = envelope["seal_sha256"]
    command = json.loads(json.dumps(_command()))
    command["amount"]["amount"] = "1.00"
    resealed = late_commands.seal(_facts(), command)
    assert late_commands.open_envelope(resealed, expected_seal=resealed["seal_sha256"])  # internally consistent ...
    with pytest.raises(LedgerRefused) as e:  # ... but not what Michael approved
        late_commands.open_envelope(resealed, expected_seal=approved)
    assert e.value.code == "late_command_seal_not_approved"


def test_an_unsealed_or_malformed_file_is_refused() -> None:
    sha = "a" * 64
    with pytest.raises(LedgerRefused) as e:
        late_commands.open_envelope(_command(), expected_seal=sha)  # a hand-typed command
    assert e.value.code == "owner_command_unsealed"
    envelope = late_commands.seal(_facts(), _command())
    with pytest.raises(LedgerRefused) as e:
        late_commands.open_envelope({**envelope, "extra": 1}, expected_seal=envelope["seal_sha256"])
    assert e.value.code == "late_command_envelope_invalid"
    with pytest.raises(LedgerRefused) as e:
        late_commands.open_envelope(envelope, expected_seal="not-a-sha")
    assert e.value.code == "seal_sha_required"


def test_the_file_bytes_are_canonical_and_deterministic() -> None:
    a = late_commands.seal(_facts(), _command())
    b = late_commands.seal(dict(reversed(list(_facts().items()))), _command())
    assert late_commands.file_bytes(a) == late_commands.file_bytes(b) and late_commands.file_bytes(a).endswith(b"\n")
    assert late_commands.bare_of(a) == _command() and late_commands.bare_of(_command()) == _command()


def test_the_command_id_is_a_uuid5_over_window_key_and_kind() -> None:
    window = uuid4()
    one = late_commands.command_id(window, "inv-1", "debit")
    assert UUID(one).version == 5 and one == late_commands.command_id(window, "inv-1", "debit")
    assert len({one, late_commands.command_id(window, "inv-1", "credit"), late_commands.command_id(window, "inv-2", "debit"), late_commands.command_id(uuid4(), "inv-1", "debit")}) == 4  # fmt: skip


def test_a_split_credit_part_id_is_seeded_with_the_amount_already_credited() -> None:
    window, target = uuid4(), uuid4()
    first = late_commands.credit_command_id(window, "cn", "item", target, D("0"))
    again = late_commands.credit_command_id(window, "cn", "item", target, D("0.00"))
    later = late_commands.credit_command_id(window, "cn", "item", target, D("107.50"))
    assert first == again and first != later  # a re-planned part on the same target is another command
    assert later != late_commands.credit_command_id(window, "cn", "item", uuid4(), D("107.50"))


def test_the_party_gap_key_is_the_one_attribution_itemises() -> None:
    assert late_commands.party_gap_key("NGN", "cust-9") == attribution._key("partygap", "1400", "NGN", "cust-9")


# ---------------------------------------------------------------------------------------- the legacy derivation


def _invoice(**change) -> dict:
    row = {
        "invoice_id": "inv-1", "invoice_number": "INV-1", "customer_key": "cust-1", "invoice_date": datetime(2026, 1, 5, tzinfo=UTC),
        "due_date": None, "currency_code": "NGN", "subtotal": D("100.00"), "tax_amount": D("7.50"), "total_amount": D("107.50"),
        "invoice_type": "STANDARD",
    }  # fmt: skip
    return {**row, **change}


def _docs(invoices, allocations=(), taxes=(), mapping=None):
    return late_legacy.build_docs(
        list(invoices), list(allocations), list(taxes), TAX_CODES, mapping or {}, {i["invoice_id"] for i in invoices}
    )


def test_the_residual_is_the_total_less_the_legacy_allocations_and_tax_is_as_recorded() -> None:
    allocations = [{"invoice_id": "inv-1", "payment_id": "p", "amount_allocated": D("7.50")}]
    taxes = [("inv-1", "t1", D("60.00"), D("0.075"), D("4.50")), ("inv-1", "t1", D("40.00"), D("0.075"), D("3.00"))]
    doc = _docs([_invoice()], allocations, taxes)["inv-1"]
    assert (doc.total, doc.residual, doc.tax_total, doc.is_credit_note) == (D("107.50"), D("100.00"), D("7.50"), False)
    assert [(t.treatment, t.base, t.rate, t.tax) for t in doc.taxes] == [("VAT7.5", D("100.00"), D("0.075"), D("7.50"))]
    assert doc.issued_at == datetime(2026, 1, 5, tzinfo=UTC) and len(doc.digest) == 64


def test_the_treatment_map_names_the_treatment_exactly_like_the_extract() -> None:
    taxes = [("inv-1", "t1", D("100.00"), D("0.075"), D("7.50"))]
    doc = _docs([_invoice()], taxes=taxes, mapping={"VAT7.5": "VAT-STD"})["inv-1"]
    assert [t.treatment for t in doc.taxes] == ["VAT-STD"]


def test_a_credit_note_is_recognised_by_its_legacy_type() -> None:
    assert _docs([_invoice(invoice_type="credit_note")])["inv-1"].is_credit_note


@pytest.mark.parametrize(
    ("taxes", "invoice", "code"),
    [
        ([("inv-1", "t9", D("100.00"), D("0.075"), D("7.50"))], {}, "late_tax_code_unknown"),
        (
            [("inv-1", "t1", D("60.00"), D("0.075"), D("4.50")), ("inv-1", "t1", D("40.00"), D("0.05"), D("2.00"))],
            {},
            "late_tax_rate_mixed",
        ),
        ([("inv-1", "t1", D("100.00"), D("7.5"), D("7.50"))], {}, "late_tax_rate_unit"),
        ([], {"total_amount": D("107.505")}, "late_amount_not_exact"),
        ([("inv-1", "t1", D("100.00"), D("0.075"), D("7.505"))], {}, "late_amount_not_exact"),
    ],
)
def test_the_legacy_reader_refuses_what_it_cannot_take_exactly(taxes, invoice, code) -> None:
    with pytest.raises(LedgerRefused) as e:
        _docs([_invoice(**invoice)], taxes=taxes)
    assert e.value.code == code


def test_documents_not_asked_for_are_not_read() -> None:
    docs = late_legacy.build_docs([_invoice(), _invoice(invoice_id="inv-2")], [], [], TAX_CODES, {}, {"inv-2"})
    assert set(docs) == {"inv-2"}


# ------------------------------------------------------------------------------------ the extract receipt


def test_the_extract_receipt_must_be_ready_with_a_late_section_and_its_shas() -> None:
    good = {
        "ready": True,
        "snapshot_sha256": "1" * 64,
        "legacy_fingerprint_sha256": "2" * 64,
        "cutoff": "2026-01-31",
        "late": {"late_file_sha256": "3" * 64},
    }
    binding, receipt = late_commands.parse_extract_receipt(json.dumps(good).encode())
    assert (binding.late_file_sha256, binding.legacy_fingerprint_sha256) == ("3" * 64, "2" * 64)
    assert late_commands.cutoff_of(receipt).isoformat() == "2026-01-31"
    for bad in (
        {**good, "ready": False},
        {k: v for k, v in good.items() if k != "late"},
        {**good, "snapshot_sha256": "x"},
    ):
        with pytest.raises(LedgerRefused) as e:
            late_commands.parse_extract_receipt(json.dumps(bad).encode())
        assert e.value.code == "invalid_extract_receipt"


# ----------------------------------------------------------------------- the release's sealed-command guard


class _Stop(Exception):
    pass


class _Unsealing:
    control_code = "1400"
    uses_actor = False

    def __init__(self) -> None:
        self.args: dict | None = None

    def unseal(self, db, tenant, **kw):
        self.args = kw
        return {"kind": "debit"}

    def preview(self, db, tenant, *, command):
        self.seen = command
        raise _Stop


@pytest.fixture()
def release_env(monkeypatch):
    exc = SimpleNamespace(id=uuid4())
    item = SimpleNamespace(reclass=SimpleNamespace(control_code="1400"), party="party", exception=exc)
    monkeypatch.setattr(release.governance, "dual_control", lambda db, tenant: False)
    monkeypatch.setattr(release, "lock_item", lambda db, tenant, key: item)
    return item


def _once(adapter, command, **kw):
    return release.release_once(
        None, uuid4(), "k", command, adapters={"1400": adapter}, operator="op", on_date=None, **kw
    )  # type: ignore[arg-type]


def test_a_sealed_command_is_opened_by_the_owner_with_the_approved_seal_and_the_item(release_env) -> None:
    adapter = _Unsealing()
    envelope = late_commands.seal(_facts(), _command())
    with pytest.raises(_Stop):
        _once(adapter, envelope, seal_sha256=envelope["seal_sha256"])
    assert adapter.args["expected_seal"] == envelope["seal_sha256"] and adapter.args["key"] == "k"
    assert adapter.args["item_id"] == release_env.exception.id and adapter.args["command"] is envelope
    assert adapter.seen == {"kind": "debit"}  # the owner is handed the BARE command the seal verified


def test_a_sealed_file_without_its_seal_sha_is_refused_before_the_owner_sees_it(release_env) -> None:
    adapter = _Unsealing()
    with pytest.raises(LedgerRefused) as e:
        _once(adapter, late_commands.seal(_facts(), _command()))
    assert e.value.code == "seal_sha_required" and adapter.args is None


class _Plain:
    control_code = "1400"
    uses_actor = False


def test_an_owner_that_cannot_unseal_refuses_a_seal(release_env) -> None:
    adapter = _Plain()
    with pytest.raises(LedgerRefused) as e:
        _once(adapter, _command(), seal_sha256="a" * 64)
    assert e.value.code == "owner_command_unsealable"


class _Requiring:
    control_code = "1400"
    uses_actor = False
    requires_seal = True

    def preview(self, db, tenant, *, command):
        raise _Stop


def test_the_1400_owner_refuses_an_unsealed_command_in_the_library_release(release_env) -> None:
    """F2: the seal requirement lives in the owner, so no caller (CLI, a batch, a test) can skip it."""
    with pytest.raises(LedgerRefused) as e:
        _once(_Requiring(), {"kind": "debit"})
    assert e.value.code == "owner_command_unsealed"
    adapter = release.default_adapters()["1400"]
    assert adapter.requires_seal is True
    for code in ("2000", "1410", "2040", "2045", "prepayment"):
        assert getattr(release.default_adapters()[code], "requires_seal", False) is False


def test_a_real_1400_owner_refuses_a_bare_command_before_it_looks_at_it(release_env) -> None:
    with pytest.raises(LedgerRefused) as e:
        _once(release.default_adapters()["1400"], {"kind": "debit", "amount": "1"}, actor_party_id=uuid4())
    assert e.value.code == "owner_command_unsealed"


# ------------------------------------------------------------------------------------------- the CLI surface


def test_the_cli_late_commands_plan_takes_its_inputs() -> None:
    args = holdings_cli.parser().parse_args(
        [
            "late-commands",
            "plan",
            "--spec",
            "s",
            "--receipt",
            "r",
            "--extract-receipt",
            "x",
            "--organization-id",
            str(uuid4()),
            "--out-dir",
            "d",
        ]
    )
    assert (args.cmd, args.mode, args.treatment_map) == ("late-commands", "plan", None)
    assert ("late-commands", "plan") in holdings_cli._HANDLERS


def test_the_cli_passes_the_seal_sha_through_and_demands_none_for_other_owners(monkeypatch) -> None:
    """The seal requirement is the 1400 owner's (``requires_seal``), not the CLI's: 2000 and 1410 take no seal."""
    monkeypatch.setenv(holdings_cli.APPLY_ENV, "1")
    monkeypatch.setattr(holdings_cli, "_engine", lambda: None)
    seen = {}
    monkeypatch.setattr(holdings_cli.releasing, "release", lambda *a, **kw: seen.update(kw) or {"ready": True})
    spec = {"version": 1, "tenant_id": str(uuid4()), "window_id": str(uuid4()), "capture_date": "2026-01-01",
            "evidence_ref": "e", "params": {}, "receipts": {}}  # fmt: skip
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "spec.json"
        path.write_text(json.dumps(spec))
        command = Path(tmp) / "c.json"
        command.write_text("{}")
        argv = ["release", "--spec", str(path), "--receipt", "r", "--exception", "k", "--owner-command", str(command),
                "--actor-party-id", str(uuid4()), "--operator-ref", "op", "--apply"]  # fmt: skip
        args = holdings_cli.parser().parse_args(argv)
        holdings_cli._do_release(args)
        assert seen["seal_sha256"] is None  # no CLI demand: the owner decides
        args = holdings_cli.parser().parse_args([*argv, "--seal-sha", "a" * 64])
        holdings_cli._do_release(args)
        assert seen["seal_sha256"] == "a" * 64
        with pytest.raises(LedgerRefused) as e:
            holdings_cli._do_release(holdings_cli.parser().parse_args([*argv, "--seal-sha", "nope"]))
        assert e.value.code == "seal_sha_required"


def test_the_treatment_map_is_bound_to_the_extract_receipts_sha(tmp_path) -> None:
    import hashlib

    path = tmp_path / "map.json"
    path.write_text('{"VAT7.5": "VAT-STD"}')
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    assert holdings_cli._treatment_map(path, {"treatment_map_sha256": sha}) == {"VAT7.5": "VAT-STD"}
    assert holdings_cli._treatment_map(None, {"treatment_map_sha256": None}) == {}
    for given, want in ((path, "0" * 64), (path, None)):
        with pytest.raises(LedgerRefused) as e:
            holdings_cli._treatment_map(given, {"treatment_map_sha256": want})
        assert e.value.code == "treatment_map_mismatch"
    with pytest.raises(LedgerRefused) as e:
        holdings_cli._treatment_map(None, {"treatment_map_sha256": sha})
    assert e.value.code == "treatment_map_required"
