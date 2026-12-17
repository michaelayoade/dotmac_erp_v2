"""One-off operator command: create the first tenant and its one admin through the kernel's bootstrap.

    python -m erp_v2.bootstrap_cli tenant --slug dotmac --name "Dotmac Technologies" \\
        --admin-email ops@example.com --admin-first-name Ada --admin-last-name Admin \\
        (--password-file /private/pw | --password-stdin) \\
        --receipt /private/bootstrap-receipt.json --operator-ref <who>

    python -m erp_v2.bootstrap_cli check [--receipt R.json | --slug dotmac]    # read-only, no password

Rules (design ``c0-bootstrap-design.md``, slice A):

* The password is never argv and never env: ``--password-file`` (0600-or-tighter regular file owned by the caller, not
  a symlink) or ``--password-stdin`` (prompted twice on a TTY). It is read only after the read-only pre-check passes.
* The DSN is the environment variable ``ERP_BOOTSTRAP_DATABASE_URL`` only, popped on read, and must log in as
  ``erp_v2_platform``. The serving, owner, platform and legacy DSNs must be absent from the process.
* The receipt (0600, created ``O_EXCL`` before any database work) carries ids and codes, never the email, password,
  hash or DSN. ``created`` is announced only after ``platform_session`` exits, i.e. after the physical commit.
* Refusals print a code only.

Exit codes: 0 created, 2 refused, 3 a tenant already exists (nothing written), 4 outcome unknown (the failure came
after the kernel returned, at commit; run ``check`` to learn the truth).

Never run this inside the serving container: that process carries ``DATABASE_URL`` and this command refuses it.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from erp_v2.bootstrap import (
    BOOTSTRAP_LOGIN_ROLE,
    NAME_MAX,
    PASSWORD_MAX,
    BootstrapRefusal,
)

EXIT_CREATED: Final = 0
EXIT_REFUSED: Final = 2
EXIT_EXISTS: Final = 3
EXIT_UNKNOWN: Final = 4

DSN_ENV: Final = "ERP_BOOTSTRAP_DATABASE_URL"
FORBIDDEN_ENV: Final = ("DATABASE_URL", "PLATFORM_DATABASE_URL", "MIGRATION_DATABASE_URL", "LEGACY_DATABASE_URL")
APPLICATION_NAME: Final = "dotmac-erp-v2-bootstrap"
#: The login the DSN must authenticate as. Module-level so a test can aim the command at a wrong identity and prove
#: the port and the kernel refuse it; production code never changes it.
REQUIRED_LOGIN: Final = BOOTSTRAP_LOGIN_ROLE

SLUG_RE: Final = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_PASSWORD_FILE_MAX_BYTES: Final = 1024
_POSTGRES_BACKENDS: Final = frozenset({"postgresql"})


class OutcomeUnknown(Exception):
    """The kernel returned, then commit (or the ``platform_session`` exit) failed: state must be checked."""


@dataclass(frozen=True, slots=True)
class TenantCommand:
    slug: str
    name: str
    admin_email: str = field(repr=False)
    first_name: str = field(repr=False)
    last_name: str = field(repr=False)
    operator_ref: str


# --------------------------------------------------------------------------- input validation


def _clean_text(value: str | None, maximum: int, code: str) -> str:
    if (
        type(value) is not str
        or not value.strip()
        or len(value) > maximum
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise BootstrapRefusal(code)
    return value.strip()


def validate_command(args: argparse.Namespace) -> TenantCommand:
    from dotmac_kernel.identity import normalize_email

    slug = args.slug
    if type(slug) is not str or not SLUG_RE.fullmatch(slug):
        raise BootstrapRefusal("invalid_slug")
    name = _clean_text(args.name, 120, "invalid_tenant_name")
    raw_email = _clean_text(args.admin_email, 320, "invalid_email")
    email = normalize_email(raw_email)
    local, _, domain = email.partition("@")
    if email.count("@") != 1 or not local or not domain or any(ch.isspace() for ch in email) or len(email) > 320:
        raise BootstrapRefusal("invalid_email")
    first = _clean_text(args.admin_first_name, NAME_MAX, "invalid_name")
    last = _clean_text(args.admin_last_name, NAME_MAX, "invalid_name")
    operator = _clean_text(args.operator_ref, 120, "invalid_operator_ref")
    return TenantCommand(slug, name, email, first, last, operator)


# --------------------------------------------------------------------------- materials


def read_materials(environ: dict[str, str] | None = None) -> str:
    """Return the bootstrap DSN (popped from the environment) or refuse. No DSN text ever leaves this function."""

    env = os.environ if environ is None else environ
    if any(name in env for name in FORBIDDEN_ENV):
        raise BootstrapRefusal("forbidden_database_materials")
    raw = env.pop(DSN_ENV, "")
    if not raw or not raw.strip():
        raise BootstrapRefusal("database_materials_required")
    import sqlalchemy as sa

    try:
        url = sa.make_url(raw.strip())
        backend = url.get_backend_name()
    except Exception:  # unparseable DSN text must not appear anywhere
        raise BootstrapRefusal("postgresql_required") from None
    if backend not in _POSTGRES_BACKENDS:
        raise BootstrapRefusal("postgresql_required")
    if url.username != REQUIRED_LOGIN:
        raise BootstrapRefusal("wrong_database_login")
    return raw.strip()


def _engine(url: str):
    import sqlalchemy as sa

    return sa.create_engine(
        url,
        echo=False,
        hide_parameters=True,
        connect_args={"application_name": APPLICATION_NAME, "connect_timeout": 5},
    )


# --------------------------------------------------------------------------- password input


def _normalize_password(text: str) -> str:
    if text.endswith("\n"):
        text = text[:-1]
    if not text or len(text) > PASSWORD_MAX or "\n" in text or "\r" in text:
        raise BootstrapRefusal("invalid_password_input")
    return text


def read_password_file(path: Path) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)  # a FIFO must not block the open
    except OSError:
        raise BootstrapRefusal("password_file_refused") from None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or not 0 < info.st_size <= _PASSWORD_FILE_MAX_BYTES
        ):
            raise BootstrapRefusal("password_file_refused")
        raw = os.read(fd, _PASSWORD_FILE_MAX_BYTES + 1)
    finally:
        os.close(fd)
    try:
        return _normalize_password(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise BootstrapRefusal("invalid_password_input") from None


def read_password_stdin() -> str:
    if sys.stdin.isatty():
        first = getpass.getpass("Admin password: ")
        second = getpass.getpass("Repeat admin password: ")
        if first != second:
            raise BootstrapRefusal("password_mismatch")
        return _normalize_password(first)
    return _normalize_password(sys.stdin.read(_PASSWORD_FILE_MAX_BYTES + 1))


# --------------------------------------------------------------------------- database steps


def _precheck(url: str, slug: str) -> tuple[str, str] | None:
    """Read-only: refuse (before any password is read) when the database is not an empty tenant table."""

    import sqlalchemy as sa

    from erp_v2.bootstrap import _posture, _tenant_census

    engine = _engine(url)
    try:
        try:
            with engine.connect() as connection:
                connection.execute(sa.text("SET TRANSACTION READ ONLY"))
                identity = _posture(connection)
                count, same_slug = _tenant_census(connection, slug)
        except sa.exc.SQLAlchemyError:
            raise BootstrapRefusal("database_unavailable") from None
    finally:
        engine.dispose()
    if count:
        raise BootstrapRefusal("already_bootstrapped" if same_slug else "tenant_exists", exit_code=EXIT_EXISTS)
    return identity


def _recheck(url: str, slug: str) -> BootstrapRefusal | None:
    """After a failure that carried no refusal code (the kernel may wrap it): name a lost race or a bad role."""

    try:
        _precheck(url, slug)
    except BootstrapRefusal as refusal:
        return refusal
    except Exception:
        return None
    return None


def _refusal_in_chain(exc: BaseException) -> BootstrapRefusal | None:
    seen: set[int] = set()
    cursor: BaseException | None = exc
    while cursor is not None and id(cursor) not in seen:
        if isinstance(cursor, BootstrapRefusal):
            return cursor
        seen.add(id(cursor))
        cursor = cursor.__cause__ or cursor.__context__
    return None


def _create(url: str, command: TenantCommand, password: str) -> dict[str, str]:
    """Bind the runtime strictly, install the provisioning assembly, create, and return receipt fields.

    Returns only after ``platform_session`` has exited (the physical commit). An exception before the kernel returned
    is a refusal (nothing committed); one after is ``OutcomeUnknown``.
    """

    from dotmac_kernel.audit_actions import AuditActionRegistry, install_audit_actions
    from dotmac_kernel.identity_provisioning import (
        BootstrapTenantV1,
        IdentityProvisioningAssemblyV1,
        bootstrap_tenant,
        install_identity_provisioning,
    )
    from dotmac_kernel.session_runtime import DatabaseRuntime, bind_database_runtime

    from erp_v2.assembly_modules import PACKAGED_MODULES
    from erp_v2.bootstrap import SOURCE_APPLICATION, ErpBootstrapProductPort
    from erp_v2.features import ERP_FEATURES

    engine = _engine(url)
    result = None
    try:
        runtime = DatabaseRuntime(engine=engine, platform_engine=engine)
        # Strict binding BEFORE anything can import dotmac_kernel.db (the reference runtime).
        bind_database_runtime(runtime, required=True)
        install_audit_actions(AuditActionRegistry.from_manifests((*ERP_FEATURES, *PACKAGED_MODULES)))
        install_identity_provisioning(
            IdentityProvisioningAssemblyV1(
                runtime=runtime,
                source_application=SOURCE_APPLICATION,
                product=ErpBootstrapProductPort(command.first_name, command.last_name),
            )
        )
        try:
            with runtime.platform_session() as db:
                result = bootstrap_tenant(
                    db,
                    BootstrapTenantV1(slug=command.slug, name=command.name, owner_email=command.admin_email),
                    password=password,
                )
        except Exception as exc:
            if result is not None:
                raise OutcomeUnknown from exc
            refusal = _refusal_in_chain(exc) or _recheck(url, command.slug)
            raise (refusal or BootstrapRefusal("bootstrap_refused")) from None
    finally:
        engine.dispose()
    assignment = result.assignment
    return {
        "tenant_id": str(result.tenant_id),
        "slug": result.slug,
        "owner_party_id": str(result.owner_party_id),
        "credential_id": assignment.command.target_subject.credential_ref,
        "correlation_ref": assignment.command.correlation_ref,
        "authority_evidence_ref": assignment.authority.authority_evidence_ref,
        "audit_ref": assignment.audit_ref,
    }


def _read_tenants(url: str) -> list[str]:
    import sqlalchemy as sa

    from erp_v2.bootstrap import _posture

    engine = _engine(url)
    try:
        try:
            with engine.connect() as connection:
                connection.execute(sa.text("SET TRANSACTION READ ONLY"))
                _posture(connection)
                return [
                    str(row[0]) for row in connection.execute(sa.text("SELECT slug FROM public.tenants ORDER BY slug"))
                ]
        except sa.exc.SQLAlchemyError:
            raise BootstrapRefusal("database_unavailable") from None
    finally:
        engine.dispose()


# --------------------------------------------------------------------------- receipt


def _reserve_receipt(path: Path) -> int:
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)


def _write_receipt(fd: int, payload: dict[str, object]) -> None:
    with os.fdopen(fd, "w") as stream:
        json.dump(payload, stream, indent=2, sort_keys=True)
        stream.write("\n")


def _now() -> str:
    return datetime.now(UTC).isoformat()


# --------------------------------------------------------------------------- commands


def _tenant(args: argparse.Namespace) -> int:
    try:
        fd = _reserve_receipt(args.receipt)
    except OSError:
        print("bootstrap refused: receipt_path")
        return EXIT_REFUSED
    receipt: dict[str, object] = {
        "outcome": "refused",
        "refusal_code": None,
        "slug": args.slug if isinstance(args.slug, str) and SLUG_RE.fullmatch(args.slug) else None,
        "operator_ref": args.operator_ref
        if isinstance(args.operator_ref, str) and len(args.operator_ref) <= 120
        else None,
        "database_role": None,  # the observed current_user, set once the precheck has seen it
        "started_at": _now(),
    }
    code = EXIT_REFUSED
    password: str | None = None
    try:
        command = validate_command(args)
        url = read_materials()
        identity = _precheck(url, command.slug)
        receipt["database_role"] = identity[1] if identity else None
        password = read_password_file(args.password_file) if args.password_file else read_password_stdin()
        created = _create(url, command, password)
        receipt.update(created)
        receipt["outcome"] = "created"
        code = EXIT_CREATED
    except BootstrapRefusal as refusal:
        receipt["refusal_code"] = refusal.code
        code = refusal.exit_code
    except OutcomeUnknown:
        receipt["outcome"] = "unknown"
        receipt["refusal_code"] = "outcome_unknown"
        code = EXIT_UNKNOWN
    except Exception:
        receipt["refusal_code"] = "bootstrap_refused"
        code = EXIT_REFUSED
    finally:
        del password
        receipt["finished_at"] = _now()
        _write_receipt(fd, receipt)
    if code == EXIT_CREATED:
        root = os.environ.get("PLATFORM_ROOT_DOMAIN", "").strip()
        hint = f" host={receipt['slug']}.{root}" if root else ""
        print(f"bootstrap created: slug={receipt['slug']} tenant_id={receipt['tenant_id']}{hint}")
    elif code == EXIT_UNKNOWN:
        print("bootstrap outcome unknown: run `check`; see private receipt")
    else:
        print(f"bootstrap refused: {receipt['refusal_code']}")
    return code


def _check(args: argparse.Namespace) -> int:
    slug = args.slug
    try:
        if args.receipt is not None:
            info = os.stat(args.receipt, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                raise BootstrapRefusal("receipt_refused")
            recorded = json.loads(args.receipt.read_text()).get("slug")
            slug = recorded if isinstance(recorded, str) else slug
        if slug is not None and not SLUG_RE.fullmatch(slug):
            raise BootstrapRefusal("invalid_slug")
        slugs = _read_tenants(read_materials())
    except BootstrapRefusal as refusal:
        print(f"bootstrap check refused: {refusal.code}")
        return EXIT_REFUSED
    except (OSError, ValueError):
        print("bootstrap check refused: receipt_refused")
        return EXIT_REFUSED
    except Exception:
        print("bootstrap check refused: bootstrap_refused")
        return EXIT_REFUSED
    if not slugs:
        status = "none"
    elif slug is not None and slug in slugs:
        status = "already_bootstrapped"
    else:
        status = "tenant_exists"
    print(f"bootstrap check: status={status} tenants={len(slugs)} slugs={','.join(slugs)}")
    return EXIT_CREATED


# --------------------------------------------------------------------------- entry


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m erp_v2.bootstrap_cli", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    tenant = sub.add_parser("tenant", help="create the first tenant and one admin", allow_abbrev=False)
    tenant.add_argument("--slug", required=True)
    tenant.add_argument("--name", required=True)
    tenant.add_argument("--admin-email", required=True)
    tenant.add_argument("--admin-first-name", required=True)
    tenant.add_argument("--admin-last-name", required=True)
    source = tenant.add_mutually_exclusive_group(required=True)
    source.add_argument("--password-file", type=Path)
    source.add_argument("--password-stdin", action="store_true")
    tenant.add_argument("--receipt", required=True, type=Path)
    tenant.add_argument("--operator-ref", required=True)
    check = sub.add_parser("check", help="read-only: report tenant count and slugs", allow_abbrev=False)
    check.add_argument("--receipt", type=Path, help="a previous tenant-run receipt (its slug is compared)")
    check.add_argument("--slug")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return _check(args) if args.command == "check" else _tenant(args)


if __name__ == "__main__":
    raise SystemExit(main())
