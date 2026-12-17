"""Bootstrap CLI and product port: argument surface, password input, materials, receipts, policy. No database."""

import io
import json
import logging
import os
import stat
from types import SimpleNamespace
from uuid import uuid4

import pytest

from erp_v2 import access, bootstrap
from erp_v2 import bootstrap_cli as cli

SENTINEL_PASSWORD = "Sentinel-Pw-7c1d9e-NEVER-PRINT"  # noqa: S105 - test sentinel, never a real secret
SENTINEL_EMAIL = "sentinel.owner@example.test"
DSN = "postgresql+psycopg://erp_v2_platform@db.example.test:5432/erp_v2"


def write_password(tmp_path, text=SENTINEL_PASSWORD + "\n", mode=0o600, name="pw"):
    path = tmp_path / name
    path.write_bytes(text.encode())
    path.chmod(mode)
    return path


def base_argv(tmp_path, *, receipt="receipt.json"):
    return [
        "tenant",
        "--slug",
        "dotmac",
        "--name",
        "Dotmac Technologies",
        "--admin-email",
        SENTINEL_EMAIL,
        "--admin-first-name",
        "Ada",
        "--admin-last-name",
        "Admin",
        "--receipt",
        str(tmp_path / receipt),
        "--operator-ref",
        "ops-1",
    ]


def argv(tmp_path, *, receipt="receipt.json", stdin=False):
    source = ["--password-stdin"] if stdin else ["--password-file", str(write_password(tmp_path))]
    return [*base_argv(tmp_path, receipt=receipt), *source]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in (*cli.FORBIDDEN_ENV, cli.DSN_ENV, "ERP_BOOTSTRAP_PASSWORD", "PLATFORM_ROOT_DOMAIN"):
        monkeypatch.delenv(name, raising=False)


# --------------------------------------------------------------------------- argument surface


def test_no_password_option_except_file_and_stdin():
    parser = cli.build_parser()
    tenant = parser._subparsers._group_actions[0].choices["tenant"]
    options = {opt for action in tenant._actions for opt in action.option_strings}
    assert {o for o in options if "password" in o} == {"--password-file", "--password-stdin"}
    assert "--password" not in options


def test_abbreviated_password_flag_is_refused(tmp_path):
    with pytest.raises(SystemExit):
        cli.main([*base_argv(tmp_path), "--password", "x"])


def test_password_sources_are_mutually_exclusive_and_required(tmp_path):
    with pytest.raises(SystemExit):
        cli.main(base_argv(tmp_path))
    with pytest.raises(SystemExit):
        cli.main([*argv(tmp_path), "--password-stdin"])


def test_environment_password_is_never_read(tmp_path, monkeypatch):
    monkeypatch.setenv("ERP_BOOTSTRAP_PASSWORD", SENTINEL_PASSWORD)
    monkeypatch.setattr(cli, "read_materials", lambda: DSN)
    monkeypatch.setattr(cli, "_precheck", lambda url, slug: None)
    monkeypatch.setattr(cli, "_create", lambda url, command, password: pytest.fail("created from the environment"))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert cli.main(argv(tmp_path, stdin=True)) == 2  # empty stdin is refused; the env sentinel was not used


# --------------------------------------------------------------------------- password file


def test_password_file_strips_exactly_one_trailing_newline(tmp_path):
    assert cli.read_password_file(write_password(tmp_path, "abcdefghijklm\n")) == "abcdefghijklm"
    assert cli.read_password_file(write_password(tmp_path, "abcdefghijklm", name="p2")) == "abcdefghijklm"


@pytest.mark.parametrize("text", ["abc\n\n", "abc\r\n", "ab\ncdefghijklmn\n", "abc\rdef", ""])
def test_password_file_refuses_embedded_newlines_and_empty(tmp_path, text):
    with pytest.raises(bootstrap.BootstrapRefusal):
        cli.read_password_file(write_password(tmp_path, text))


def test_password_file_refuses_too_long(tmp_path):
    with pytest.raises(bootstrap.BootstrapRefusal):
        cli.read_password_file(write_password(tmp_path, "x" * (bootstrap.PASSWORD_MAX + 1)))
    assert cli.read_password_file(write_password(tmp_path, "x" * bootstrap.PASSWORD_MAX, name="max"))


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644, 0o660])
def test_password_file_refuses_group_or_world_access(tmp_path, mode):
    with pytest.raises(bootstrap.BootstrapRefusal):
        cli.read_password_file(write_password(tmp_path, mode=mode))


def test_password_file_refuses_symlink_directory_and_oversize(tmp_path):
    real = write_password(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(bootstrap.BootstrapRefusal):
        cli.read_password_file(link)
    with pytest.raises(bootstrap.BootstrapRefusal):
        cli.read_password_file(tmp_path)
    big = write_password(tmp_path, "x" * 2000, name="big")
    with pytest.raises(bootstrap.BootstrapRefusal):
        cli.read_password_file(big)
    with pytest.raises(bootstrap.BootstrapRefusal):
        cli.read_password_file(tmp_path / "missing")


def test_password_file_refuses_foreign_owner(tmp_path, monkeypatch):
    path = write_password(tmp_path)
    real_euid = os.geteuid()
    monkeypatch.setattr(cli.os, "geteuid", lambda: real_euid + 1)
    with pytest.raises(bootstrap.BootstrapRefusal):
        cli.read_password_file(path)


# --------------------------------------------------------------------------- stdin


def test_stdin_tty_prompts_twice_and_mismatch_refuses(monkeypatch):
    answers = iter([SENTINEL_PASSWORD, SENTINEL_PASSWORD])
    calls = []
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": calls.append(prompt) or next(answers))
    assert cli.read_password_stdin() == SENTINEL_PASSWORD
    assert len(calls) == 2
    answers = iter([SENTINEL_PASSWORD, SENTINEL_PASSWORD + "x"])
    with pytest.raises(bootstrap.BootstrapRefusal):
        cli.read_password_stdin()


def test_stdin_non_tty_reads_once(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(SENTINEL_PASSWORD + "\n"))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": pytest.fail("prompted on a pipe"))
    assert cli.read_password_stdin() == SENTINEL_PASSWORD


# --------------------------------------------------------------------------- materials


@pytest.mark.parametrize("name", cli.FORBIDDEN_ENV)
def test_forbidden_database_materials_refuse(name):
    with pytest.raises(bootstrap.BootstrapRefusal, match="forbidden_database_materials"):
        cli.read_materials({name: "postgresql://x@h/d", cli.DSN_ENV: DSN})


def test_missing_or_non_postgres_dsn_refuses():
    for env in ({}, {cli.DSN_ENV: "  "}, {cli.DSN_ENV: "sqlite:///x.db"}, {cli.DSN_ENV: "not a url"}):
        with pytest.raises(bootstrap.BootstrapRefusal):
            cli.read_materials(env)


def test_wrong_login_refuses():
    with pytest.raises(bootstrap.BootstrapRefusal, match="wrong_database_login"):
        cli.read_materials({cli.DSN_ENV: "postgresql+psycopg://erp_owner@db.example.test/erp_v2"})


def test_dsn_is_popped_from_the_environment(monkeypatch):
    monkeypatch.setenv(cli.DSN_ENV, DSN)
    assert cli.read_materials() == DSN
    assert cli.DSN_ENV not in os.environ


# --------------------------------------------------------------------------- inputs


def ns(**over):
    base = {
        "slug": "dotmac",
        "name": "Dotmac",
        "admin_email": "Ada@Example.test",
        "admin_first_name": "Ada",
        "admin_last_name": "Admin",
        "operator_ref": "ops-1",
    }
    base.update(over)
    return SimpleNamespace(**base)


def test_valid_command_normalizes_email():
    assert cli.validate_command(ns()).admin_email == "ada@example.test"


@pytest.mark.parametrize("slug", ["", "Dotmac", "-a", "a-", "a.b", "a_b", "x" * 64, "a b"])
def test_slug_refusals(slug):
    with pytest.raises(bootstrap.BootstrapRefusal, match="invalid_slug"):
        cli.validate_command(ns(slug=slug))


def test_slug_boundaries():
    assert cli.validate_command(ns(slug="a")).slug == "a"
    assert cli.validate_command(ns(slug="x" * 63)).slug == "x" * 63


@pytest.mark.parametrize("email", ["", "a", "a@", "@b", "a@b@c", "a b@c.test", "a" * 320 + "@c.test"])
def test_email_refusals(email):
    with pytest.raises(bootstrap.BootstrapRefusal, match="invalid_email"):
        cli.validate_command(ns(admin_email=email))


@pytest.mark.parametrize("field", ["admin_first_name", "admin_last_name"])
@pytest.mark.parametrize("value", ["", "  ", "x" * 101, "a\nb"])
def test_name_refusals(field, value):
    with pytest.raises(bootstrap.BootstrapRefusal, match="invalid_name"):
        cli.validate_command(ns(**{field: value}))


def test_name_boundaries_and_operator_ref():
    assert cli.validate_command(ns(admin_first_name="x" * 100)).first_name == "x" * 100
    for bad in ("", " ", "y" * 121):
        with pytest.raises(bootstrap.BootstrapRefusal, match="invalid_operator_ref"):
            cli.validate_command(ns(operator_ref=bad))


# --------------------------------------------------------------------------- receipt


def stub_success(monkeypatch):
    monkeypatch.setattr(cli, "read_materials", lambda: DSN)
    monkeypatch.setattr(cli, "_precheck", lambda url, slug: ("erp_v2_platform", "erp_v2_platform"))
    created = {
        "tenant_id": str(uuid4()),
        "slug": "dotmac",
        "owner_party_id": str(uuid4()),
        "credential_id": str(uuid4()),
        "correlation_ref": str(uuid4()),
        "authority_evidence_ref": "evidence-1",
        "audit_ref": str(uuid4()),
    }
    monkeypatch.setattr(cli, "_create", lambda url, command, password: dict(created))
    return created


def test_existing_receipt_blocks_before_any_database_call(tmp_path, monkeypatch, capsys):
    (tmp_path / "receipt.json").write_text("{}")
    monkeypatch.setattr(cli, "read_materials", lambda: pytest.fail("materials read"))
    assert cli.main(argv(tmp_path)) == 2
    assert (tmp_path / "receipt.json").read_text() == "{}"
    assert "receipt_path" in capsys.readouterr().out


def test_receipt_is_0600_and_identity_free_on_success(tmp_path, monkeypatch, capsys):
    created = stub_success(monkeypatch)
    monkeypatch.setenv("PLATFORM_ROOT_DOMAIN", "erp.example.test")
    assert cli.main(argv(tmp_path)) == 0
    path = tmp_path / "receipt.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    receipt = json.loads(path.read_text())
    assert receipt["outcome"] == "created" and receipt["tenant_id"] == created["tenant_id"]
    assert receipt["database_role"] == "erp_v2_platform" and receipt["operator_ref"] == "ops-1"
    assert {"started_at", "finished_at", "audit_ref", "credential_id", "correlation_ref"} <= set(receipt)
    out = capsys.readouterr().out
    assert "dotmac.erp.example.test" in out
    for text in (path.read_text(), out):
        assert SENTINEL_PASSWORD not in text and SENTINEL_EMAIL not in text and "postgresql" not in text


# --------------------------------------------------------------------------- policy constants


def test_policy_constants_are_pinned():
    policy = bootstrap.POLICY
    assert tuple(role.slug for role in policy.roles) == access.LEGACY_ROLES == ("admin", "staff")
    assert [role.name for role in policy.roles] == ["Admin", "Staff"]
    assert policy.initial_role_slug == "admin"
    assert policy.allowed_database_role_pairs == (("erp_v2_platform", "erp_v2_platform"),)
    assert policy.tenant_is_active is True
    assert not {role.slug for role in policy.roles} & set(access.NEW_ROLES)
    assert bootstrap.SOURCE_APPLICATION == "dotmac_erp"
    assert (bootstrap.PASSWORD_MIN, bootstrap.PASSWORD_MAX) == (12, 256)


def operation(email=SENTINEL_EMAIL):
    from dotmac_kernel.identity_provisioning import BootstrapTenantV1

    command = BootstrapTenantV1(slug="dotmac", name="Dotmac", owner_email=email)
    return bootstrap._Operation(object(), command, ("a", "a"), "Ada", "Admin")


def subject(op, **over):
    from datetime import UTC, datetime

    from dotmac_kernel.credential_lifecycle import CredentialSubjectRef

    values = op.person_values(tenant_id=uuid4(), party_id=uuid4(), occurred_at=datetime.now(UTC))
    fields = {
        "application": "dotmac_erp",
        "principal_kind": "person",
        "principal_ref": str(values.id),
        "credential_ref": str(uuid4()),
    }
    fields.update(over)
    return values, CredentialSubjectRef(**fields)


def test_person_values_are_single_use_and_normalized():
    op = operation("Ada@Example.TEST")
    values, _ = subject(op)
    assert values.email == "ada@example.test" and values.display_name == "Ada Admin" and values.is_active
    with pytest.raises(Exception, match="already selected"):
        subject(op)


def test_validate_boundaries():
    from dotmac_kernel.credential_lifecycle import CredentialPolicyViolation

    op = operation()
    _, ref = subject(op)
    op.validate(ref, "x" * 12)
    op.validate(ref, "x" * 256)
    for bad in ("x" * 11, "x" * 257, "", SENTINEL_EMAIL.upper(), 12345678901234):
        with pytest.raises(CredentialPolicyViolation):
            op.validate(ref, bad)  # type: ignore[arg-type]
    for over in ({"application": "other"}, {"principal_kind": "api_key"}, {"principal_ref": str(uuid4())}):
        fresh = operation()
        _, wrong = subject(fresh, **over)
        with pytest.raises(CredentialPolicyViolation):
            fresh.validate(wrong, "x" * 12)


def test_port_refuses_bad_names():
    for first, last in (("", "x"), ("x", " "), ("x" * 101, "y")):
        with pytest.raises(bootstrap.BootstrapRefusal):
            bootstrap.ErpBootstrapProductPort(first, last)


# --------------------------------------------------------------------------- material-free outcomes


def assert_material_free(tmp_path, capsys, caplog):
    out = capsys.readouterr()
    texts = [out.out, out.err, caplog.text]
    receipt = tmp_path / "receipt.json"
    if receipt.exists():
        texts.append(receipt.read_text())
    for text in texts:
        assert SENTINEL_PASSWORD not in text and SENTINEL_EMAIL not in text and "postgresql" not in text


def test_success_and_refusals_never_print_material(tmp_path, monkeypatch, capsys, caplog):
    caplog.set_level(logging.INFO)
    stub_success(monkeypatch)
    assert cli.main(argv(tmp_path)) == 0
    assert_material_free(tmp_path, capsys, caplog)

    def refuse(code, exit_code=2):
        def fail(*args):
            raise bootstrap.BootstrapRefusal(code, exit_code)

        return fail

    cases = [
        ("_precheck", refuse("tenant_exists", 3), 3),
        ("_precheck", refuse("role_posture_refused"), 2),
        ("_create", refuse("bootstrap_refused"), 2),
        ("_create", lambda *a: (_ for _ in ()).throw(RuntimeError(SENTINEL_PASSWORD + SENTINEL_EMAIL + DSN)), 2),
        ("_create", lambda *a: (_ for _ in ()).throw(cli.OutcomeUnknown()), 4),
    ]
    for n, (target, replacement, expected) in enumerate(cases):
        stub_success(monkeypatch)
        monkeypatch.setattr(cli, target, replacement)
        assert cli.main(argv(tmp_path, receipt=f"r{n}.json")) == expected
        receipt = json.loads((tmp_path / f"r{n}.json").read_text())
        assert receipt["outcome"] in {"refused", "unknown"}
        assert_material_free(tmp_path, capsys, caplog)
        for text in (capsys.readouterr().out, (tmp_path / f"r{n}.json").read_text()):
            assert SENTINEL_PASSWORD not in text and SENTINEL_EMAIL not in text


def test_forbidden_env_refusal_writes_only_a_code(tmp_path, monkeypatch, capsys, caplog):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:" + SENTINEL_PASSWORD + "@h/d")
    monkeypatch.setenv(cli.DSN_ENV, DSN)
    assert cli.main(argv(tmp_path)) == 2
    receipt = json.loads((tmp_path / "receipt.json").read_text())
    assert receipt["refusal_code"] == "forbidden_database_materials"
    assert_material_free(tmp_path, capsys, caplog)


def test_password_is_read_only_after_the_precheck(tmp_path, monkeypatch):
    stub_success(monkeypatch)
    monkeypatch.setattr(
        cli, "_precheck", lambda url, slug: (_ for _ in ()).throw(bootstrap.BootstrapRefusal("tenant_exists", 3))
    )
    monkeypatch.setattr(cli, "read_password_file", lambda path: pytest.fail("password read after a refusal"))
    assert cli.main(argv(tmp_path)) == 3
