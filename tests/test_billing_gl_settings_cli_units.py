"""DR7/B6 settings CLI: the parts that need no database (spec parsing, allow-list, refusals before any connection)."""

import json
import stat
from uuid import uuid4

import pytest

from erp_v2.billing_gl import settings_cli as cli

T = str(uuid4())
VALUE = {"standard": {"current": str(uuid4()), "deferral": str(uuid4())}}


def _spec(**over):
    body = {
        "version": 1,
        "tenant_id": T,
        "domain": "billing_gl",
        "key": "tax_accounts",
        "value": VALUE,
        "evidence_ref": "register v2483",
    }
    body.update(over)
    return json.dumps(body).encode()


def test_a_well_formed_spec_for_the_allow_listed_key_parses():
    spec = cli.parse_spec(_spec())
    assert spec.name == "billing_gl.tax_accounts" and spec.value == VALUE


@pytest.mark.parametrize(
    "over",
    [
        {"key": "enabled"},  # real billing_gl key, not allow-listed
        {"domain": "accounting_policy", "key": "ar.prepayment_liability_account"},
        {"key": 5},
    ],
)
def test_any_other_setting_is_refused_without_echoing_the_key(over):
    with pytest.raises(cli.SettingsRefusal) as e:
        cli.parse_spec(_spec(**over))
    assert str(e.value) == "setting_not_allow_listed"


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b"{", "invalid_spec_json"),
        (b'{"version":1,"version":1}', "duplicate_json_key"),
        (json.dumps({"version": 1}).encode(), "invalid_spec_schema"),
        (_spec(version=2), "invalid_spec_schema"),
        (_spec(tenant_id=T.upper()), "invalid_tenant_id"),
        (_spec(evidence_ref=" "), "evidence_ref_required"),
        (_spec(evidence_ref="x" * 256), "evidence_ref_required"),
    ],
)
def test_malformed_specs_refuse_with_a_stable_code(raw, code):
    with pytest.raises(cli.SettingsRefusal) as e:
        cli.parse_spec(raw)
    assert str(e.value) == code


def test_value_sha_is_canonical():
    assert cli.value_sha256({"a": 1, "b": 2}) == cli.value_sha256({"b": 2, "a": 1})


def test_apply_without_the_explicit_env_switch_is_refused_and_writes_no_receipt(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ERP_SETTINGS_APPLY", raising=False)
    spec = tmp_path / "s.json"
    spec.write_bytes(_spec())
    receipt = tmp_path / "r.json"
    code = cli.main(["apply", "--spec", str(spec), "--receipt", str(receipt), "--approved-spec-sha256", "0" * 64])
    assert code == 2 and not receipt.exists()
    assert "refused" in capsys.readouterr().out


def test_plan_without_database_materials_refuses_in_a_private_receipt_naming_no_value(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    spec = tmp_path / "s.json"
    spec.write_bytes(_spec())
    receipt = tmp_path / "r.json"
    assert cli.main(["plan", "--spec", str(spec), "--receipt", str(receipt)]) == 2
    assert stat.S_IMODE(receipt.stat().st_mode) == 0o600
    body = json.loads(receipt.read_text())
    assert body["refusal"] == "operator_database_materials_required"
    out = capsys.readouterr().out
    assert T not in out and VALUE["standard"]["current"] not in out and T not in receipt.read_text()


def test_serving_database_materials_are_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "postgresql://u@192.0.2.1/db")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u@192.0.2.1/db")
    spec = tmp_path / "s.json"
    spec.write_bytes(_spec())
    receipt = tmp_path / "r.json"
    assert cli.main(["plan", "--spec", str(spec), "--receipt", str(receipt)]) == 2
    assert json.loads(receipt.read_text())["refusal"] == "serving_database_materials_forbidden"
