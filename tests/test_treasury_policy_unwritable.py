"""admin (and everyone) cannot write the treasury_policy setting through the ERP.

Bank file generation is OFF by default and only provisioning code (not a route, not a role) can turn it
on. This pins that: no mounted route writes settings, no permission names settings, admin/staff grants are
unchanged, and the only setting writer in the ERP source never touches the treasury_policy domain.
"""

from __future__ import annotations

import pathlib
import re
from dataclasses import replace

from dotmac_kernel import create_app

from erp_v2 import access
from erp_v2.assembly import assembly
from erp_v2.disbursement import policy

SRC = pathlib.Path(__file__).resolve().parent.parent / "src" / "erp_v2"


def test_no_mounted_route_writes_settings():
    app = create_app(replace(assembly, web_enabled=True, database_runtime=None, require_database_runtime=False))
    writers = [
        (route.path, sorted(route.methods))
        for route in app.routes
        if "setting" in getattr(route, "path", "").lower()
        and set(getattr(route, "methods", None) or ()) - {"GET", "HEAD", "OPTIONS"}
    ]
    assert writers == []


def test_admin_and_staff_hold_no_settings_permission_and_nothing_names_one():
    (profile,) = assembly.role_grant_profiles
    for role in ("admin", "staff"):
        held = {g.permission_code for g in profile.grants if g.role_code == role}
        assert not any("setting" in code or "treasury" in code for code in held), (role, held)
    assert not any("setting" in spec.code for spec in access.PERMISSION_SPECS)
    for module in assembly.modules:
        for spec in getattr(module, "permissions", ()):
            if "setting" in spec.code and policy.TREASURY_POLICY_DOMAIN in spec.code:
                raise AssertionError(spec.code)


# Every source file that can write a setting row, with EXACTLY the (domain, key) pairs it may write. Adding a writer or
# a key is a reviewed edit of this table. No entry may ever name the treasury_policy domain.
_HOLDING_KEYS = {
    ("accounting_policy", f"migration.holding_account.{c}")
    for c in ("1400", "2000", "2040", "2045", "1410", "prepayment")
}
SETTINGS_WRITERS = {
    "journals/policy.py": {("accounting_policy", "functional_currency")},
    "importer/minting.py": {("accounting_policy", "functional_currency")},  # the import's direct domain_settings insert
    "billing_gl/settings_cli.py": {
        ("billing_gl", "tax_accounts"),
        ("accounting_policy", "ar.prepayment_liability_account"),
        *_HOLDING_KEYS,
        ("holdings_late_credit", "target_rule"),
        ("holdings_late_credit", "order"),
        ("holdings_late_credit", "split_across_targets"),
    },
}  # fmt: skip
# NOTE: the key sets for journals/policy.py and importer/minting.py are DECLARATIVE (what those files are reviewed to
# write); only the CLI's row is checked against code (its imported ALLOWED), so a change there needs a reviewed
# edit here.
# Files that merely NAME the table (a copy-wave mapping of table names); they write no key.
SETTINGS_TABLE_MENTIONS = {"importer/waves.py"}
_WRITER_PATTERN = re.compile(
    r"\b(upsert_by_key|ensure_by_key|clear_by_key|reencrypt_secrets)\b|\bDomainSetting\(|\bdomain_settings\b"
)


def _scanned_writers() -> dict[str, str]:
    writers = {}
    for path in SRC.rglob("*.py"):
        if "migrations" in path.parts:
            continue
        text = path.read_text()
        if _WRITER_PATTERN.search(text):
            writers[str(path.relative_to(SRC))] = text
    return writers


def test_only_the_listed_files_write_settings_and_never_the_treasury_domain():
    writers = _scanned_writers()
    assert set(writers) - SETTINGS_TABLE_MENTIONS == set(SETTINGS_WRITERS)
    treasury = str(policy.TREASURY_POLICY_DOMAIN)
    for name, keys in SETTINGS_WRITERS.items():
        assert treasury not in {domain for domain, _ in keys}, name
        assert "treasury_policy" not in writers[name] and policy.BANK_FILE_KEY not in writers[name], name
    for path in SRC.rglob("*.py"):
        text = path.read_text()
        if "BANK_FILE_KEY" in text or "TREASURY_POLICY_DOMAIN" in text:
            assert path.name in {"policy.py", "routes.py"}, path  # read-only users of the spec


def test_the_settings_cli_allow_list_is_exactly_its_row_in_the_writer_table():
    from erp_v2.billing_gl import settings_cli

    assert set(settings_cli.ALLOWED) == SETTINGS_WRITERS["billing_gl/settings_cli.py"]
    assert policy.TREASURY_POLICY_DOMAIN.value not in {domain for domain, _ in settings_cli.ALLOWED}


def test_the_settings_cli_refuses_the_treasury_key_behaviourally():
    import json
    from uuid import uuid4

    import pytest

    from erp_v2.billing_gl import settings_cli

    raw = json.dumps(
        {
            "version": 1,
            "tenant_id": str(uuid4()),
            "domain": policy.TREASURY_POLICY_DOMAIN.value,
            "key": policy.BANK_FILE_KEY,
            "value": True,
            "evidence_ref": "x",
        }
    ).encode()
    with pytest.raises(settings_cli.SettingsRefusal, match="setting_not_allow_listed"):
        settings_cli.parse_spec(raw)


def test_the_setting_defaults_off_and_is_a_boolean():
    assert policy.BANK_FILE_SPEC.default is False
    assert str(policy.BANK_FILE_SPEC.value_type) == "boolean" or policy.BANK_FILE_SPEC.value_type.value == "boolean"
