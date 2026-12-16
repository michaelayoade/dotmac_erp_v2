"""ar_opening_cli: fail-closed boundary (no database needed)."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from erp_v2.importer import ar_opening_cli as cli

TENANT = UUID("00000000-0000-0000-0000-0000000000aa")


def _argv(command, tmp_path, *extra):
    return [
        command,
        "--manifest",
        str(tmp_path / "m.json"),
        "--snapshot-file",
        str(tmp_path / "s.bin"),
        "--receipt",
        str(tmp_path / "r.json"),
        "--cutoff",
        "2025-12-31T23:59:59+00:00",
        "--captured-at",
        "2026-11-20T08:00:00+00:00",
        "--occurred-at",
        "2026-11-20T09:00:00+00:00",
        *extra,
    ]


def test_apply_and_mint_refuse_without_the_explicit_apply_flag(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("ERP_AR_OPENING_APPLY", raising=False)
    for command in ("apply", "mint"):
        assert cli.main(_argv(command, tmp_path)) == 2
        assert not (tmp_path / "r.json").exists()  # refused before any receipt or database action
    assert "refused" in capsys.readouterr().out


def test_receipt_is_created_0600_and_never_overwritten(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("LEGACY_DATABASE_URL", raising=False)
    assert cli.main(_argv("census", tmp_path)) == 2  # no operator database material
    receipt = tmp_path / "r.json"
    assert "refusal" in json.loads(receipt.read_text())
    assert stat.S_IMODE(receipt.stat().st_mode) == 0o600
    assert cli.main(_argv("census", tmp_path)) == 2  # the second run cannot clobber the first receipt


def test_plan_and_apply_need_authority_refs_and_apply_needs_the_fence(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ERP_AR_OPENING_APPLY", "1")
    assert cli.main(_argv("plan", tmp_path)) == 2
    assert json.loads((tmp_path / "r.json").read_text())["refusal"] == "authority_refs_required"
    (tmp_path / "r.json").unlink()
    code = cli.main(
        _argv("apply", tmp_path, "--migration-authority-ref", "dotmac-debt-register v1", "--source-authority-ref", "x")
    )
    assert code == 2 and json.loads((tmp_path / "r.json").read_text())["refusal"] == "coupled_watermark_required"


def test_the_cli_no_longer_creates_customers_or_numbers_them() -> None:
    assert not hasattr(cli, "customer_account_number") and not hasattr(cli, "mint_customers_and_accounts")
    source = (Path(cli.__file__)).read_text()
    assert "LEG-" not in source and "CustomerAccount(" not in source and "ALLOW_OPEN_VARIANCES" not in source


def test_non_uuid_legacy_customer_key_is_customer_not_imported() -> None:
    with pytest.raises(cli.OperatorRefusal, match="customer_not_imported"):
        cli.wave4_account_id(None, scope=SimpleNamespace(tenant_id=TENANT), legacy_customer_key="cust-1")


def test_window_dual_control_read_back_must_equal_the_policy() -> None:
    with pytest.raises(cli.OperatorRefusal, match="window_dual_control_differs_from_policy"):
        cli._verify_window_dual_control(SimpleNamespace(dual_control="off"), "on")
    cli._verify_window_dual_control(SimpleNamespace(dual_control="off"), "off")


def test_plan_sha_binds_the_manifest_and_every_command_digest() -> None:
    a = cli.plan_sha256("f" * 64, {"1": "a" * 64, "2": "b" * 64})
    assert a == cli.plan_sha256("f" * 64, {"2": "b" * 64, "1": "a" * 64})
    assert a != cli.plan_sha256("e" * 64, {"1": "a" * 64, "2": "b" * 64})
    assert a != cli.plan_sha256("f" * 64, {"1": "a" * 64, "2": "c" * 64})
    variance = [{"partition": "c", "source_key": "i", "basis": "stored_balance", "amount_minor": 5}]
    assert cli.plan_sha256("f" * 64, {"1": "a" * 64}, variance) != cli.plan_sha256("f" * 64, {"1": "a" * 64}, [])
    assert cli.plan_sha256("f" * 64, {}, [], "on") != cli.plan_sha256("f" * 64, {}, [], "off")  # dual_control is bound
    assert cli.plan_sha256("f" * 64, {}, [], "on", "a" * 64) != cli.plan_sha256("f" * 64, {}, [], "on", "b" * 64)


def test_attribution_sha_is_canonical_and_changes_with_any_edit():
    from erp_v2.importer.ar_attribution import attribution_sha256

    a = {"parties": [{"customer": "c", "gl_minor": 1}], "held": []}
    assert attribution_sha256(a) == attribution_sha256({"held": [], "parties": [{"gl_minor": 1, "customer": "c"}]})
    assert attribution_sha256(a) != attribution_sha256({"parties": [{"customer": "c", "gl_minor": 2}], "held": []})


def _typed_args(command, tmp_path, *, drop=()):
    argv = _argv(command, tmp_path)
    for flag in drop:
        i = argv.index(flag)
        del argv[i : i + 2]
    return cli.build_parser().parse_args(argv)


def test_b10_plan_and_apply_with_the_same_values_carry_identical_inputs(tmp_path) -> None:
    plan_args = _typed_args("plan", tmp_path)
    apply_args = _typed_args("apply", tmp_path)
    assert (plan_args.captured_at, plan_args.occurred_at) == (apply_args.captured_at, apply_args.occurred_at)
    assert plan_args.captured_at == "2026-11-20T08:00:00+00:00"
    manifest = SimpleNamespace(candidate_revision="a" * 40, source_database="db", snapshot_sha256="b" * 64)

    def capture(a):
        params = {
            "cutoff": a.cutoff,
            "captured_at": a.captured_at,
            "source_schema_heads": "",
            "source_authority_ref": "ref",
        }
        return cli._capture(manifest, params)

    assert capture(plan_args) == capture(apply_args)
    other = cli.build_parser().parse_args([*_argv("plan", tmp_path)[:-1], "2026-11-21T09:00:00+00:00"])
    assert other.occurred_at != plan_args.occurred_at


@pytest.mark.parametrize("flag", ["--captured-at", "--occurred-at"])
@pytest.mark.parametrize("command", ["plan", "apply"])
def test_b10_omitting_either_timestamp_refuses(tmp_path, flag, command) -> None:
    with pytest.raises(SystemExit) as exc:
        _typed_args(command, tmp_path, drop=(flag,))
    assert exc.value.code == 2


def test_b10_main_refuses_a_missing_or_offsetless_timestamp_before_any_receipt(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ERP_AR_OPENING_APPLY", "1")
    argv = _argv("plan", tmp_path)
    missing = [a for a in argv]
    del missing[missing.index("--occurred-at") : missing.index("--occurred-at") + 2]
    with pytest.raises(SystemExit):
        cli.main(missing)
    naive = [*argv[:-1], "2026-11-20T09:00:00"]
    with pytest.raises(SystemExit):
        cli.main(naive)
    assert not (tmp_path / "r.json").exists()


@pytest.mark.parametrize(
    ("preview_ok", "unresolved", "want", "why"),
    [(True, [], 0, None), (False, [], 3, None), (True, [{"kind": "memo_or_batch"}], 3, "opening_variances_unresolved")],
    ids=["clean", "blockers", "unresolved-variance"],
)
def test_c1_plan_exits_3_when_plan_ok_is_false_and_says_why(
    tmp_path, monkeypatch, capsys, preview_ok, unresolved, want, why
) -> None:
    plan = {
        "preview_ok": preview_ok,
        "unresolved_variances": unresolved,
        "plan_ok": preview_ok and not unresolved,
    }
    monkeypatch.setattr(cli, "_run", lambda args: dict(plan))
    argv = _argv("plan", tmp_path, "--migration-authority-ref", "ref", "--source-authority-ref", "ref")
    assert cli.main(argv) == want
    out = capsys.readouterr().out
    assert ("unresolved variance" in out) == (why is not None)
    assert json.loads((tmp_path / "r.json").read_text()).get("not_ok_because") == why
