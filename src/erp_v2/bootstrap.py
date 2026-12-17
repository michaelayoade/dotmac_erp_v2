"""ERP v2 product port for the kernel's offline tenant bootstrap (``bootstrap_tenant``).

Design: ``c0-bootstrap-design.md`` (slice A). The kernel owns canonical identity, transaction custody, role admission
and audit; this module owns what the kernel deliberately does not:

* the fixed policy (roles, initial role, the one admitted login/effective-role pair);
* the ERP role posture on the bootstrap connection (the kernel checks SUPERUSER but never BYPASSRLS);
* the **one-time guarantee**: a ``SHARE ROW EXCLUSIVE`` lock on ``public.tenants`` plus a zero-tenant count, checked
  again at every kernel re-validation. The kernel gives neither idempotency nor a "tenant exists" refusal.

ERP stores identity only in kernel tables, so there are no ERP extension tables to census. Nothing here prints or logs
material: refusals carry a code only, and the password is never closed over.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal
from uuid import UUID

import sqlalchemy as sa
from dotmac_kernel import identity_storage
from dotmac_kernel.credential_lifecycle import (
    CredentialAssignmentError,
    CredentialCreateAbsentV1,
    CredentialPolicyViolation,
    CredentialSnapshot,
    CredentialSubjectRef,
)
from dotmac_kernel.identity import normalize_email
from dotmac_kernel.identity_provisioning import BootstrapPolicyV1, BootstrapRoleV1, BootstrapTenantV1
from dotmac_kernel.identity_storage import NewPersonValues
from dotmac_kernel.models import UserCredential

from erp_v2.access import LEGACY_ROLES
from erp_v2.database import connection_role_posture_problems

#: The same value ``access_cli`` writes as ``source_application``.
SOURCE_APPLICATION: Final = "dotmac_erp"
#: The one LOGIN role admitted (``deploy/erp-v2-db/role-closure.sql``): member of ``platform_api``, NOBYPASSRLS.
BOOTSTRAP_LOGIN_ROLE: Final = "erp_v2_platform"
PASSWORD_MIN: Final = 12
PASSWORD_MAX: Final = 256
NAME_MAX: Final = 100  # party_persons.first_name / last_name are String(100) NOT NULL

#: Roles follow ``access_cli``'s naming rule (``slug.replace("_", " ").title()``). ``NEW_ROLES`` are NOT created here;
#: ``access_cli`` creates them empty, on demand.
POLICY: Final = BootstrapPolicyV1(
    allowed_database_role_pairs=((BOOTSTRAP_LOGIN_ROLE, BOOTSTRAP_LOGIN_ROLE),),
    roles=tuple(BootstrapRoleV1(slug, slug.replace("_", " ").title()) for slug in LEGACY_ROLES),
    initial_role_slug="admin",
    tenant_is_active=True,
)

_LOCK_MODE: Final = "ShareRowExclusiveLock"
LOCK_TIMEOUT: Final = "10s"  # a long writer on tenants (an importer mint) must not hang the command


class BootstrapRefusal(Exception):
    """Sanitized refusal. ``code`` is the only content; ``exit_code`` is the CLI's (2 refused, 3 already there)."""

    def __init__(self, code: str, exit_code: int = 2) -> None:
        super().__init__(code)
        self.code = code
        self.exit_code = exit_code


def _material_floor(connection: sa.Connection) -> None:
    """Fixed material-safety floor at trusted callback boundaries (mirrors the kernel's own)."""

    engine = connection.engine
    if engine.hide_parameters is not True or engine.echo is not False or engine.logger.isEnabledFor(logging.DEBUG):
        raise CredentialAssignmentError("bootstrap credential logging configuration refused")


def _posture(connection: sa.Connection) -> tuple[str, str]:
    if connection_role_posture_problems(connection):
        raise BootstrapRefusal("role_posture_refused")
    row = connection.execute(sa.text("SELECT session_user::text, current_user::text")).one()
    return (str(row[0]), str(row[1]))


def _tenant_census(connection: sa.Connection, slug: str) -> tuple[int, bool]:
    """Count every tenant row (soft-deleted and inactive included) and whether ``slug`` is one of them."""

    count, same = connection.execute(
        sa.text("SELECT count(*), coalesce(bool_or(slug = :slug), false) FROM public.tenants"), {"slug": slug}
    ).one()
    return int(count), bool(same)


@dataclass(frozen=True, slots=True)
class ErpBootstrapProductPort:
    """Material-free immutable process composition; the person's names come from the operator's command line."""

    first_name: str
    last_name: str

    def __post_init__(self) -> None:
        for value in (self.first_name, self.last_name):
            if type(value) is not str or not value.strip() or len(value) > NAME_MAX:
                raise BootstrapRefusal("invalid_name")

    def open(self, connection: sa.Connection, command: BootstrapTenantV1) -> _Operation:
        _material_floor(connection)
        identity = _posture(connection)
        # Serialises concurrent bootstraps and any concurrent tenant insert (for example the importer's tenant mint)
        # until root commit or rollback; plain reads (the tenant resolver) continue. platform_api holds UPDATE on
        # tenants, which is enough for this lock mode.
        try:
            connection.execute(sa.text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            connection.execute(sa.text("LOCK TABLE public.tenants IN SHARE ROW EXCLUSIVE MODE"))
            connection.execute(sa.text("SET LOCAL lock_timeout = 0"))
        except sa.exc.OperationalError as exc:
            if "lock timeout" in str(exc).lower() or "55P03" in str(getattr(exc.orig, "sqlstate", "")):
                raise BootstrapRefusal("tenant_lock_timeout") from None
            raise
        count, same_slug = _tenant_census(connection, command.slug)
        if count:
            raise BootstrapRefusal("already_bootstrapped" if same_slug else "tenant_exists", exit_code=3)
        return _Operation(connection, command, identity, self.first_name, self.last_name)


class _Operation:
    def __init__(
        self,
        connection: sa.Connection,
        command: BootstrapTenantV1,
        identity: tuple[str, str],
        first_name: str,
        last_name: str,
    ) -> None:
        self._connection = connection
        self._command = command
        self._identity = identity
        self._first = first_name
        self._last = last_name
        self._person: NewPersonValues | None = None
        self._person_created = False
        self._credential_command: CredentialCreateAbsentV1 | None = None

    @property
    def policy(self) -> BootstrapPolicyV1:
        return POLICY

    def person_values(self, *, tenant_id: UUID, party_id: UUID, occurred_at: datetime) -> NewPersonValues:
        if self._person is not None:
            raise CredentialAssignmentError("bootstrap product person already selected")
        values = NewPersonValues(
            id=party_id,
            tenant_id=tenant_id,
            email=normalize_email(self._command.owner_email),
            display_name=f"{self._first} {self._last}",
            first_name=self._first,
            last_name=self._last,
            is_active=True,
            custom_fields={},
            created_at=occurred_at,
            updated_at=occurred_at,
        )
        self._person = values
        return values

    def create_person(self, db, *, values: NewPersonValues) -> None:
        if values is not self._person or db.connection() is not self._connection:
            raise CredentialAssignmentError("bootstrap product person binding refused")
        identity_storage.create_person(db, values=values)
        self._person_created = True

    def validate(self, subject: CredentialSubjectRef, secret: str) -> None:
        person = self._person
        if (
            person is None
            or subject.application != SOURCE_APPLICATION
            or subject.principal_kind != "person"
            or subject.principal_ref != str(person.id)
        ):
            raise CredentialPolicyViolation("bootstrap password subject refused")
        if type(secret) is not str or not PASSWORD_MIN <= len(secret) <= PASSWORD_MAX:
            raise CredentialPolicyViolation("bootstrap password policy refused")
        if secret.casefold() == (person.email or "").casefold():
            raise CredentialPolicyViolation("bootstrap password policy refused")

    def _bind_subject(self, command: CredentialCreateAbsentV1) -> NewPersonValues:
        person = self._person
        if (
            person is None
            or command.tenant_ref != str(person.tenant_id)
            or command.target_subject.principal_ref != str(person.id)
            or command.target_subject.application != SOURCE_APPLICATION
            or command.target_subject.principal_kind != "person"
        ):
            raise CredentialAssignmentError("bootstrap product credential subject refused")
        return person

    def create_absent(
        self,
        db,
        command: CredentialCreateAbsentV1,
        *,
        password_hash: str,
        reset_required: Literal[False],
    ) -> CredentialSnapshot:
        if (
            self._credential_command is not None
            or reset_required is not False
            or db.connection() is not self._connection
        ):
            raise CredentialAssignmentError("bootstrap product credential binding refused")
        person = self._bind_subject(command)
        _material_floor(self._connection)
        now = datetime.now(UTC)
        db.add(
            UserCredential(
                id=UUID(command.target_subject.credential_ref),
                tenant_id=person.tenant_id,
                party_id=person.id,
                password_hash=password_hash,
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        self._credential_command = command
        _material_floor(self._connection)
        snapshot = self.observe_credential(self._connection, command)
        if snapshot.password_hash != password_hash:
            raise CredentialAssignmentError("bootstrap product persisted credential differs")
        return snapshot

    def observe_credential(self, connection: sa.Connection, command: CredentialCreateAbsentV1) -> CredentialSnapshot:
        person = self._bind_subject(command)
        if connection is not self._connection or command is not self._credential_command:
            raise CredentialAssignmentError("bootstrap product credential observation refused")
        _material_floor(connection)
        # The whole credential cohort: a selected credential cannot hide another one.
        rows = (
            connection.execute(
                sa.text(
                    "SELECT id, tenant_id, party_id, password_hash FROM public.user_credentials "
                    "WHERE party_id = :party OR id = :credential ORDER BY id"
                ),
                {"party": person.id, "credential": UUID(command.target_subject.credential_ref)},
            )
            .mappings()
            .all()
        )
        if len(rows) != 1:
            raise CredentialAssignmentError("bootstrap product credential cohort differs")
        row = rows[0]
        if (
            row["id"] != UUID(command.target_subject.credential_ref)
            or row["tenant_id"] != person.tenant_id
            or row["party_id"] != person.id
        ):
            raise CredentialAssignmentError("bootstrap product credential differs")
        # ERP's user_credentials has no version column: version 0.
        return CredentialSnapshot(
            command.target_subject, row["password_hash"], 0, is_active=True, is_locked=False, reset_required=False
        )

    def revalidate(self, connection: sa.Connection) -> None:
        if connection is not self._connection:
            raise CredentialAssignmentError("bootstrap product connection changed")
        if _posture(connection) != self._identity:
            raise CredentialAssignmentError("bootstrap product database identity changed")
        held = connection.scalar(
            sa.text(
                "SELECT count(*) FROM pg_catalog.pg_locks WHERE locktype = 'relation' AND granted "
                "AND pid = pg_catalog.pg_backend_pid() AND mode = :mode "
                "AND relation = 'public.tenants'::pg_catalog.regclass"
            ),
            {"mode": _LOCK_MODE},
        )
        if held != 1:
            raise CredentialAssignmentError("bootstrap product tenant lock lost")
        count, same_slug = _tenant_census(connection, self._command.slug)
        # Zero before the kernel inserts the tenant, exactly ours afterwards; never any other tenant.
        if count > 1 or (count == 1 and not same_slug) or (self._person_created and count != 1):
            raise CredentialAssignmentError("bootstrap product tenant census changed")
