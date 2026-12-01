# ruff: noqa: E501
"""The 1400 owner adapter for billing a15 opening late items (R8), NOT WIRED (PR-4a, plan §6A.1).

``default_adapters()["1400"]`` still refuses ``ar_release_requires_r8_vat``: nothing in the product constructs this
adapter, so no late item can be recorded. It exists, reviewed and tested with injected fakes, so that PR-4b can wire it
together with the VAT evidence it needs (a late debit or credit moves the VAT subledger; recording one without that
evidence would be wrong). This module is the ONLY place that may import the record functions.

Commands: ``kind`` is ``debit`` or ``credit``; reversal is unsupported (a mistaken item goes to the manual exceptions
review, never scripted away) and ``reverse_opening_late_item`` is never referenced. The actor is the ``--actor-party-id``
the release injects as ``actor_ref``; billing then asks ``HoldingReleaseReader`` whether that party holds the role.

Pre-checks (all refuse before billing is asked, and billing re-checks each in the same transaction): the sealed window
binds ``dual_control = 'off'`` (F-E); the account is not a held partition; a debit's key is not in the sealed manifest
population. Every ``BillingError`` is terminal: ``release`` retries SQLSTATE 40001 only.
"""

from __future__ import annotations

import dataclasses
import re
import types
import typing
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Final, Literal
from uuid import UUID

import sqlalchemy as sa
from dotmac_billing import (
    RecordOpeningLateCreditV1,
    RecordOpeningLateDebitV1,
    get_opening_window,
    get_opening_window_seal,
    record_opening_late_credit,
    record_opening_late_debit,
)
from dotmac_billing.models import BillingDocument, OpeningLateItem
from dotmac_billing.opening_window_queries import get_opening_hold_list
from dotmac_kernel.cache import TenantScope
from dotmac_kernel.money import Currency, Money, MoneyError
from sqlalchemy.orm import Session

from erp_v2.holdings import late_vat
from erp_v2.holdings.attribution import CENSUS_PARTY_KIND, Party
from erp_v2.holdings.errors import HoldingRefused, refuse
from erp_v2.holdings.permissions import HoldingReleaseReader
from erp_v2.holdings.release import OwnerPreview, OwnerReceipt, ReleaseContext
from erp_v2.importer.ar_opening_models import ArOpeningAdmission
from erp_v2.migration_ledger.common import canonical_sha

ACTOR_KEY: Final = "actor_ref"
KINDS: Final = ("debit", "credit")


# --- strict JSON -> billing contract decoding ------------------------------------------------------------------


def _decode(value: Any, tp: Any, path: str) -> Any:
    try:
        return _decode_inner(value, tp, path)
    except HoldingRefused:
        raise
    except (ValueError, TypeError, ArithmeticError, MoneyError) as exc:  # UUID, Enum, datetime, Decimal, Money, ...
        return refuse("invalid_owner_command", f"{path}: {type(exc).__name__}")


_PLAIN_DECIMAL = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")


def _plain_decimal(value: Any, path: str) -> Decimal:
    if not isinstance(value, str) or _PLAIN_DECIMAL.fullmatch(value) is None:
        refuse("invalid_owner_command", f"{path}: plain decimal text expected (no NaN, Infinity or exponent)")
    return Decimal(value)


def _decode_inner(value: Any, tp: Any, path: str) -> Any:
    origin, args = typing.get_origin(tp), typing.get_args(tp)
    if origin in (typing.Union, types.UnionType):
        if value is None and type(None) in args:
            return None
        members = [a for a in args if a is not type(None)]
        if len(members) == 1:
            return _decode(value, members[0], path)
        refuse("invalid_owner_command", f"{path}: ambiguous union")
    if origin is Literal:
        if value not in args or type(value) is not type(next(a for a in args if a == value)):
            refuse("invalid_owner_command", f"{path}: unsupported value")
        return value
    if origin is tuple:
        if not isinstance(value, list):
            refuse("invalid_owner_command", f"{path}: array expected")
        return tuple(_decode(v, args[0], f"{path}[]") for v in value)
    if tp is Money:
        if not isinstance(value, dict) or set(value) != {"amount", "currency", "minor_units"}:
            refuse("invalid_owner_command", f"{path}: money needs amount, currency, minor_units")
        if not isinstance(value["amount"], str) or type(value["minor_units"]) is not int:
            refuse("invalid_owner_command", f"{path}: money amount is text")
        return Money(_plain_decimal(value["amount"], path), Currency(str(value["currency"]), value["minor_units"]))
    if tp is Decimal:
        return _plain_decimal(value, path)
    if tp is datetime:
        if not isinstance(value, str):
            refuse("invalid_owner_command", f"{path}: ISO datetime expected")
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            refuse("invalid_owner_command", f"{path}: timezone required")
        return moment
    if tp is UUID:
        return UUID(str(value))
    if isinstance(tp, type) and issubclass(tp, Enum):
        return tp(value)
    if tp in (str, int, bool):
        if type(value) is not tp:
            refuse("invalid_owner_command", f"{path}: {tp.__name__} expected")
        return value
    if dataclasses.is_dataclass(tp):
        if not isinstance(value, dict):
            refuse("invalid_owner_command", f"{path}: object expected")
        hints = typing.get_type_hints(tp)
        fields = {f.name: f for f in dataclasses.fields(tp)}
        unknown = set(value) - set(fields)
        required = {
            n
            for n, f in fields.items()
            if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING
        }
        if unknown or required - set(value):
            refuse("invalid_owner_command", f"{path}: unexpected or missing fields")
        return tp(**{n: _decode(value[n], hints[n], f"{path}.{n}") for n in value})
    refuse("invalid_owner_command", f"{path}: unsupported type")
    return None


def debit_command(**fields: Any) -> RecordOpeningLateDebitV1:
    """Construct the typed debit command (this module is the only one that names the billing command types)."""
    return RecordOpeningLateDebitV1(**fields)


def credit_command(**fields: Any) -> RecordOpeningLateCreditV1:
    return RecordOpeningLateCreditV1(**fields)


@dataclasses.dataclass(frozen=True, slots=True)
class LateCommand:
    kind: str
    typed: RecordOpeningLateDebitV1 | RecordOpeningLateCreditV1
    scope: TenantScope


def parse_command(tenant: UUID, command: Mapping[str, Any]) -> LateCommand:
    """The owner command, strictly typed. ``scope`` and ``actor_ref`` are supplied by ERP, never read from the file."""
    body = dict(command)
    kind = body.pop("kind", None)
    if kind not in KINDS:
        refuse("invalid_owner_command", "kind must be debit or credit (reversal is unsupported)")
    if body.pop("scope", None) is not None:
        refuse("invalid_owner_command", "scope is not part of the command")
    actor = body.pop(ACTOR_KEY, None)
    if not isinstance(actor, str) or not actor:
        refuse("actor_party_required", "the release names no actor party")
    scope = TenantScope(tenant)
    cls = RecordOpeningLateDebitV1 if kind == "debit" else RecordOpeningLateCreditV1
    hints = typing.get_type_hints(cls)
    fields = {f.name for f in dataclasses.fields(cls)} - {"scope", ACTOR_KEY}
    if set(body) != fields:
        refuse("invalid_owner_command", "the command fields do not match the billing command")
    typed = cls(scope=scope, actor_ref=actor, **{n: _decode(body[n], hints[n], n) for n in fields})  # type: ignore[arg-type]
    return LateCommand(kind, typed, scope)


# --- the adapter ----------------------------------------------------------------------------------------------


class OpeningLateItemAdapter:
    """The 1400 owner of billing a15 late items, with their VAT, in the release transaction (plan 6A.4).

    There is NO constructor parameter: the permission reader is always ``HoldingReleaseReader`` (L5), so no caller can
    wire a laxer reader."""

    control_code = "1400"
    uses_actor = True  # release_once injects ``actor_ref`` (the --actor-party-id) into the command
    requires_seal = True  # a 1400 owner command is a sealed file from ``late-commands plan``, never hand-typed
    wants_context = True  # and the posting day, clock and operator (the close-out journal)

    # -- locks (pure, from the raw command; taken by ``release.release`` before the snapshot) ---------------
    def lock_keys(self, tenant: UUID, command: Mapping[str, Any]) -> list[str]:
        from erp_v2.holdings import late_commands

        return late_vat.lock_keys(tenant, late_commands.bare_of(command))  # a sealed file locks what its command locks

    def planned_shares(
        self, db: Session, tenant: UUID, typed: RecordOpeningLateCreditV1,
        planned: tuple[Decimal, Mapping[str, Decimal]] | None = None,
    ) -> dict[str, Decimal]:  # fmt: skip
        """The 1455 shares a credit would absorb (read only): the release's own cumulative HALF_EVEN ``vat.shares``,
        so ``late-commands plan`` and its release-time check never carry a second implementation."""
        return late_vat.credit_shares(db, tenant, typed, planned)[0]

    def prior_credits(self, db: Session, tenant: UUID, key: str) -> tuple[Decimal, dict[str, Decimal]]:
        """What recorded credits of one legacy note already absorbed (amount, shares per treatment). Read only."""
        return late_vat._prior_credits(db, tenant, key)

    # -- sealed owner commands (G1): ``late-commands plan`` writes them, the release opens them ------------
    def unseal(
        self, db: Session, tenant: UUID, *, key: str, item_id: UUID, party: Party | None, command: Mapping[str, Any],
        expected_seal: str,
    ) -> Mapping[str, Any]:  # fmt: skip
        """The bare owner command of a sealed file, after the seal, the approved seal sha and every database fact of the
        file are verified in THIS transaction. Any difference refuses (``late_command_*``)."""
        from erp_v2.holdings import late_commands

        envelope = late_commands.open_envelope(command, expected_seal=expected_seal)
        return late_commands.verify_facts(db, tenant, key=key, item_id=item_id, party=party, envelope=envelope)

    # -- checks -----------------------------------------------------------------------------------------
    def _account_id(self, db: Session, tenant: UUID, cmd: LateCommand) -> UUID:
        typed = cmd.typed
        if isinstance(typed, RecordOpeningLateDebitV1):
            return typed.billing_account_id
        document = db.scalar(
            sa.select(BillingDocument.billing_account_id).where(
                BillingDocument.tenant_id == tenant, BillingDocument.id == typed.target_document_id
            )
        )
        return document or refuse("late_target_unresolved")

    def _precheck(self, db: Session, tenant: UUID, cmd: LateCommand) -> UUID:
        scope = cmd.scope
        window = get_opening_window(db, scope=scope)
        if window is None:
            refuse("late_window_missing")
        if get_opening_window_seal(db, scope=scope) is None:
            refuse("late_window_not_sealed")
        if window.dual_control != "off":
            refuse("late_dual_control_on", "opening late items need the window's dual_control to be off (F-E)")
        account = self._account_id(db, tenant, cmd)
        if account in get_opening_hold_list(db, scope=scope):
            refuse("late_account_held")
        if isinstance(cmd.typed, RecordOpeningLateDebitV1) and any(
            item.source_invoice_key == cmd.typed.source.key for item in getattr(window.manifest, "receivables", ())
        ):
            refuse("late_debit_key_in_opening_population")
        return account

    def _admissions(self, db: Session, tenant: UUID, *, account: UUID | None = None, key: str | None = None):
        query = sa.select(ArOpeningAdmission).where(ArOpeningAdmission.tenant_id == tenant)
        if account is not None:
            query = query.where(ArOpeningAdmission.billing_account_id == account)
        if key is not None:
            query = query.where(ArOpeningAdmission.source_account_key == key)
        return list(db.scalars(query))

    def _party(self, db: Session, tenant: UUID, account: UUID) -> Party:
        keys = [row.source_account_key for row in self._admissions(db, tenant, account=account)]
        if len(keys) != 1:
            refuse("late_party_unresolved", "the account is not exactly one admitted opening customer")
        return Party(CENSUS_PARTY_KIND, keys[0])

    @staticmethod
    def _bind_tenant(db: Session, tenant: UUID) -> None:
        """Billing's tenant-plane reads require the session tenant to equal the scope's (transaction-local)."""
        db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant)})

    # -- HoldingOwnerAdapter ----------------------------------------------------------------------------
    def preview(
        self, db: Session, tenant: UUID, *, command: Mapping[str, Any], context: ReleaseContext | None = None
    ) -> OwnerPreview:
        cmd = parse_command(tenant, command)
        self._bind_tenant(db, tenant)
        account = self._precheck(db, tenant, cmd)
        if cmd.kind == "debit":
            late_vat.preview_debit(db, tenant, cmd.typed)
        else:
            late_vat.preview_credit(db, tenant, cmd.typed)
        amount = cmd.typed.amount.amount
        delta = amount if cmd.kind == "debit" else -amount  # GL-signed: a debit adds receivable, a credit removes it
        return OwnerPreview(self._party(db, tenant, account), delta, {"kind": cmd.kind, "account": str(account)})

    def execute(
        self,
        db: Session,
        tenant: UUID,
        *,
        command: Mapping[str, Any],
        preview: OwnerPreview,
        context: ReleaseContext | None = None,
    ) -> OwnerReceipt:
        if context is None:
            refuse("release_context_required")
        cmd = parse_command(tenant, command)
        self._bind_tenant(db, tenant)
        self._precheck(db, tenant, cmd)
        reader = HoldingReleaseReader(db)
        if cmd.kind == "debit":
            rows = late_vat.preview_debit(db, tenant, cmd.typed)
            item = record_opening_late_debit(db, scope=cmd.scope, command=cmd.typed, permissions=reader)  # type: ignore[arg-type]
            written = late_vat.record_debit(db, tenant, cmd.typed, item, rows)
        else:
            taken, rows = late_vat.credit_shares(db, tenant, cmd.typed)
            item = record_opening_late_credit(db, scope=cmd.scope, command=cmd.typed, permissions=reader)  # type: ignore[arg-type]
            written = late_vat.record_credit(db, tenant, cmd.typed, item, taken, rows, context)
        return OwnerReceipt(canonical_sha({"item_id": str(item.item_id), "evidence_sha256": written.evidence_sha256}))

    def _late_ledger(self, db: Session, tenant: UUID, accounts: list[UUID]) -> Decimal:
        """The late-item component of the party's receivable, GL-signed (the sum of its late items' signed deltas).

        Billing's current-position read needs READ COMMITTED, which this REPEATABLE READ release cannot give, so the
        post-condition ``actual delta == preview delta`` is checked on what an item changes: the late ledger. The
        carried and settled parts are proved by ``holding verify`` (R1) after the release."""
        if not accounts:
            return Decimal(0)
        total = db.scalar(
            sa.select(sa.func.coalesce(sa.func.sum(OpeningLateItem.receivable_delta), 0)).where(
                OpeningLateItem.tenant_id == tenant, OpeningLateItem.billing_account_id.in_(accounts)
            )
        )
        return Decimal(total)

    def party_subledger(self, db: Session, tenant: UUID, party: Party) -> Decimal:
        accounts = [row.billing_account_id for row in self._admissions(db, tenant, key=party.key)]
        return self._late_ledger(db, tenant, accounts)

    def subledger_total(self, db: Session, tenant: UUID) -> Decimal:
        accounts = [row.billing_account_id for row in self._admissions(db, tenant)]
        return self._late_ledger(db, tenant, accounts)
