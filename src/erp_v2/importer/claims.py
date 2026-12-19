"""Expense claims: the per-claim status basis, the history steps and the paid-claim check (design c0-status-words 3).

The v1 word alone does not decide where a claim lands: the map also reads the amount to pay, the amount paid and where
the claim came from. Everything here is a pure function of the v1 rows (read through the importer's source connection),
so the same decision feeds three places that must agree:

* the claim pairing (a lookup map: every claim lands as ``draft`` first, because v2's own triggers refuse new lines to a
  claim that has left draft, with the decision facts v2 has a place for);
* the status walk after the lines landed (``transitions``: draft -> final word through the moves the database allows);
* the check after the import: no v1 paid claim in a payable v2 state.

Fail-closed: an exact word is needed (no trimming, no case folding); an unknown or empty word, an amount that is not a
number where it decides, or anything the design leaves refused, is a named refusal and never lands. Nothing here posts
to the ledger. Only counts and the v1 facts v2 has a column for (the reason text, two dates) are carried.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any, Final

import sqlalchemy as sa

STATUS_MAP: Final = "claim_status_basis"
LANDED_MAP: Final = "claim_landed"
ACTION_MAP: Final = "claim_action_basis"
CLAIM_TABLE: Final = "mod_expenses.expense_claims"

# named refusals (design 3.3, 3.7, 7.1)
REASON_SUB_DRAFT: Final = "claim_sub_transport_draft"
REASON_NET_MISSING: Final = "claim_net_payable_missing"
REASON_PAID_UNAVAILABLE: Final = "claim_paid_state_unavailable"
REASON_STATUS_UNKNOWN: Final = "claim_status_unknown"
REASON_AMOUNT_INVALID: Final = "claim_amount_invalid"
REASON_NOT_LANDED: Final = "claim_not_landed"
# Amounts v2's own checks refuse (ck_expense_claims_positive_claimed, ck_expense_claims_nonnegative_approved,
# ck_expense_claim_lines_positive_claimed, ck_expense_claim_lines_approved): the whole claim is refused by name, with
# its lines and history, rather than landing as a claim with a line missing (review M4).
REASON_CLAIM_AMOUNT_LIMITS: Final = "claim_amount_outside_limits"
REASON_LINE_AMOUNT_LIMITS: Final = "claim_line_amount_outside_limits"
# SUBMITTED / PENDING_APPROVAL claims are meant to go through Starter's own submit step (design 3.3), which records a
# policy check that needs the receipt files; those are not in this batch, so the step cannot be run truthfully yet.
REASON_SUBMIT_STEP: Final = "claim_submit_step_needs_receipts"
REASON_ACTION_NOT_STATUS: Final = "claim_action_not_status_change"
REASON_ACTION_NOT_FINISHED: Final = "claim_action_not_finished"
REASON_ACTION_UNKNOWN: Final = "claim_action_unknown"
# counted, not refused (design 3.3)
COUNT_EXPIRED: Final = "claim_expired_as_cancelled"
COUNT_APPROVED_SETTLED: Final = "claim_approved_settled"
# v1 keeps one action row per claim and type and reuses it when a claim is sent again, so its created_at is the first
# attempt: a claim sent more than once may carry an earlier date on a step than the step really had (review M3).
COUNT_FIRST_ATTEMPT: Final = "claim_step_time_first_attempt"

SOURCE_SUB: Final = "sub"
ACTOR_NOT_RECORDED: Final = "not recorded in v1"

# the v2 word of every landed claim at insert, and the walk to its final word (database moves only)
INITIAL: Final = "draft"
PATHS: Final[Mapping[str, tuple[str, ...]]] = {
    "draft": (),
    "cancelled": ("cancelled",),
    "rejected": ("submitted", "rejected"),
    "approved": ("submitted", "approved"),
    "approval_withdrawn": ("submitted", "approved", "approval_withdrawn"),
}

# v1 action type -> the v2 word the claim reached (design 7.1). Posting, linking an advance and making a supplier
# invoice are not status changes. MARK_PAID reaches v1's PAID, which v2 has no word for yet.
ACTION_TO_STATUS: Final[Mapping[str, str]] = {
    "SUBMIT": "submitted",
    "APPROVE": "approved",
    "REJECT": "rejected",
    "WITHDRAW_APPROVAL": "approval_withdrawn",
    "CANCEL": "cancelled",
    "RESUBMIT": "draft",  # v1 resubmit_claim: a rejected claim goes back to draft
    "EXPIRE": "cancelled",  # the claim itself lands cancelled (EXPIRED)
}
ACTIONS_NOT_STATUS: Final = frozenset({"POST_GL", "LINK_ADVANCE", "CREATE_SUPPLIER_INVOICE"})
ACTION_PAID: Final = "MARK_PAID"
ACTION_FINISHED: Final = "COMPLETED"

_SAME_WORD: Final[Mapping[str, str]] = {
    "REJECTED": "rejected",
    "CANCELLED": "cancelled",
    "APPROVAL_WITHDRAWN": "approval_withdrawn",
}


@dataclass(frozen=True)
class ClaimDecision:
    """Where one v1 claim goes: a v2 word (``final``) or a named refusal, and the count it adds to, if any."""

    final: str | None = None
    refusal: str | None = None
    count: str | None = None


def _number(value: Any) -> Decimal | None:
    """None for a missing value; ValueError for text that is not a finite number (never guessed)."""

    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("not a number") from exc
    if not number.is_finite():
        raise ValueError("not a finite number")
    return number


def owed(net: Decimal, paid: Decimal | None, balance: Decimal | None) -> Decimal:
    """What is still to pay on an approved claim: v1's own balance when it has one, else net less paid."""

    return balance if balance is not None else net - (paid or Decimal(0))


def is_settled(status: Any, net: Any, paid: Any, balance: Any) -> bool:
    """The raw v1 facts of a paid claim: status PAID, or APPROVED with a recorded net amount and nothing left to pay.
    Read from the facts, never from ``decide``: when paid claims get a v2 word of their own the refusal goes away, and
    this check must still find them."""

    if status == "PAID":
        return True
    if status != "APPROVED":
        return False
    try:
        net_amount, paid_amount, balance_due = _number(net), _number(paid), _number(balance)
    except ValueError:
        return False  # refused as an invalid amount: never lands
    return net_amount is not None and owed(net_amount, paid_amount, balance_due) <= 0


def decide(status: Any, source_system: Any, net: Any, paid: Any, balance: Any) -> ClaimDecision:
    """The design 3.3 map for one claim. ``status`` is matched exactly; an unknown or empty word is refused."""

    if status == "DRAFT":
        # Sub builds a claim privately before its explicit submit: v1 never shows it, so v2 must not.
        return ClaimDecision(refusal=REASON_SUB_DRAFT) if source_system == SOURCE_SUB else ClaimDecision("draft")
    if status in ("SUBMITTED", "PENDING_APPROVAL"):
        return ClaimDecision(refusal=REASON_SUBMIT_STEP)
    if status in _SAME_WORD:
        return ClaimDecision(_SAME_WORD[status])
    if status == "EXPIRED":
        return ClaimDecision("cancelled", count=COUNT_EXPIRED)
    if status == "PAID":
        return ClaimDecision(refusal=REASON_PAID_UNAVAILABLE)
    if status == "APPROVED":
        try:
            net_amount, paid_amount, balance_due = _number(net), _number(paid), _number(balance)
        except ValueError:
            return ClaimDecision(refusal=REASON_AMOUNT_INVALID)
        if net_amount is None:
            return ClaimDecision(refusal=REASON_NET_MISSING)  # the amount to pay was never recorded
        if owed(net_amount, paid_amount, balance_due) <= 0:  # nothing left to pay: the same as PAID
            return ClaimDecision(refusal=REASON_PAID_UNAVAILABLE, count=COUNT_APPROVED_SETTLED)
        return ClaimDecision("approved")
    return ClaimDecision(refusal=REASON_STATUS_UNKNOWN)


def _instant(value: Any) -> datetime | None:
    """A v1 date or timestamp as a v2 instant; a bare date is read as the start of that day in UTC (date only: v1
    holds no time). Text is read as ISO 8601; anything else is not carried (None), never guessed."""

    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value) if len(value) > 10 else date.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=UTC)
    return None


def _read(source: sa.Connection) -> list[Mapping[str, Any]]:
    return list(
        source.execute(
            sa.text(
                "SELECT claim_id, status, source_system, net_payable_amount, amount_paid, balance_due, "
                "rejection_reason, approved_on, status_changed_at, total_claimed_amount, total_approved_amount "
                "FROM expense_claim"
            )
        ).mappings()
    )


def _key(value: Any) -> Any:
    return value.hex if hasattr(value, "hex") and not isinstance(value, bytes | str) else value


def _lines_outside_limits(source: sa.Connection) -> set[Any]:
    """Claims with a line v2 would refuse: claimed not above 0, approved below 0, or approved above claimed."""

    return {
        _key(row[0])
        for row in source.execute(
            sa.text(
                "SELECT DISTINCT claim_id FROM expense_claim_item WHERE claimed_amount IS NULL OR claimed_amount <= 0 "
                "OR approved_amount < 0 OR approved_amount > claimed_amount"
            )
        ).all()
    }


def amount_refusal(claimed: Any, approved: Any) -> str | None:
    """The refusal for a claim's own totals: claimed must be above 0 and approved, when there is one, not below 0."""

    try:
        claimed_amount, approved_amount = _number(claimed), _number(approved)
    except ValueError:
        return REASON_AMOUNT_INVALID
    if claimed_amount is None or claimed_amount <= 0 or (approved_amount is not None and approved_amount < 0):
        return REASON_CLAIM_AMOUNT_LIMITS
    return None


def decisions(source: sa.Connection) -> dict[Any, tuple[ClaimDecision, Mapping[str, Any]]]:
    """Every v1 claim: its decision and the row it was made from, by claim id (UUID objects as 32-character hex)."""

    out: dict[Any, tuple[ClaimDecision, Mapping[str, Any]]] = {}
    bad_lines = _lines_outside_limits(source)
    for row in _read(source):
        decision = decide(
            row["status"], row["source_system"], row["net_payable_amount"], row["amount_paid"], row["balance_due"]
        )
        if decision.refusal is None:  # a claim already refused keeps its own reason
            refusal = amount_refusal(row["total_claimed_amount"], row["total_approved_amount"])
            if refusal is None and _key(row["claim_id"]) in bad_lines:
                refusal = REASON_LINE_AMOUNT_LIMITS
            if refusal is not None:
                decision = ClaimDecision(refusal=refusal)  # refused, so it adds to no landed count
        out[_key(row["claim_id"])] = (decision, row)
    return out


def _resent_claims(source: sa.Connection) -> set[Any]:
    """Claims with an approval step of a later submission round (sent more than once)."""

    return {
        _key(row[0])
        for row in source.execute(
            sa.text(
                "SELECT claim_id FROM expense_claim_approval_step GROUP BY claim_id HAVING max(submission_round) > 1"
            )
        ).all()
    }


def decided_at(final: str | None, row: Mapping[str, Any]) -> datetime | None:
    """The moment of the decision v1 stamped on the claim: an approval date for an approved claim, the moment the status
    last changed for a rejected, withdrawn or cancelled one (expired included)."""

    if final == "approved":
        return _instant(row["approved_on"])
    if final in ("rejected", "approval_withdrawn", "cancelled"):
        return _instant(row["status_changed_at"])
    return None


def claim_status_basis(source: sa.Connection) -> tuple[dict[Any, dict[str, Any]], dict[str, int]]:
    """Per v1 claim: what it lands with (always ``draft``, and the v1 facts v2 has a column for) or a named refusal.

    The decision facts follow what v1 itself stamps: the reason of a rejection or a withdrawal (v1 keeps both in one
    column), the date of the decision (an approval date for an approved claim; the moment the status last changed for
    a rejected or withdrawn one) and the cancellation moment (expired claims included). ``final`` is the word the
    status walk takes the claim to. Counts: expired claims landing cancelled and approved claims with nothing left to
    pay (refused with the paid ones)."""

    mapping: dict[Any, dict[str, Any]] = {}
    counts = {COUNT_EXPIRED: 0, COUNT_APPROVED_SETTLED: 0, COUNT_FIRST_ATTEMPT: 0}
    resent = _resent_claims(source)
    for key, (decision, row) in decisions(source).items():
        if decision.refusal is None and key in resent:
            counts[COUNT_FIRST_ATTEMPT] += 1
        if decision.count is not None:
            counts[decision.count] += 1
        if decision.refusal is not None:
            mapping[key] = {"_refusal": decision.refusal}
            continue
        final = decision.final
        reason = row["rejection_reason"] if final in ("rejected", "approval_withdrawn") else None
        mapping[key] = {
            "status": INITIAL,
            "final": final,
            "decision_reason": reason,
            "decided_at": decided_at(final, row) if final != "cancelled" else None,
            "cancelled_at": _instant(row["status_changed_at"]) if final == "cancelled" else None,
        }
    return mapping, counts


def claim_landed(source: sa.Connection) -> dict[Any, Any]:
    """Rewrite map for the rows that hang on a claim (lines, ...): the claim's own id when it lands, else a named
    refusal ``claim_not_landed`` (never a raw database error)."""

    out: dict[Any, Any] = {}
    for key, (decision, _row) in decisions(source).items():
        out[key] = {"_refusal": REASON_NOT_LANDED} if decision.refusal is not None else key
    return out


def claim_action_basis(source: sa.Connection) -> dict[Any, dict[str, Any]]:
    """Per v1 claim action: the v2 word the claim reached, or a named refusal. Only FINISHED actions are steps."""

    made = decisions(source)
    landed = {key for key, (decision, _row) in made.items() if decision.refusal is None}
    out: dict[Any, dict[str, Any]] = {}
    for row in source.execute(
        sa.text("SELECT action_id, claim_id, action_type, status, created_at FROM expense_claim_action")
    ).mappings():
        action_type, key = row["action_type"], _key(row["claim_id"])
        if key not in landed:
            entry: dict[str, Any] = {"_refusal": REASON_NOT_LANDED}
        elif row["status"] != ACTION_FINISHED:
            entry = {"_refusal": REASON_ACTION_NOT_FINISHED}
        elif action_type in ACTION_TO_STATUS:
            word = ACTION_TO_STATUS[action_type]
            entry = {"to_status": word, "occurred_at": step_time(word, made[key], row["created_at"])}
        elif action_type in ACTIONS_NOT_STATUS:
            entry = {"_refusal": REASON_ACTION_NOT_STATUS}
        elif action_type == ACTION_PAID:
            entry = {"_refusal": REASON_PAID_UNAVAILABLE}
        else:
            entry = {"_refusal": REASON_ACTION_UNKNOWN}
        out[_key(row["action_id"])] = entry
    return out


def step_time(word: str, made: tuple[ClaimDecision, Mapping[str, Any]], created_at: Any) -> Any:
    """When a history step happened (review M3). The step that reaches the claim's own final word takes the claim's
    decision date; every other step keeps the action row's created_at. When the decision date is empty, or is the same
    day as created_at, created_at is kept (it also has the time)."""

    decision, row = made
    if word != decision.final or word == "draft":
        return created_at
    moment = decided_at(word, row)
    first = _instant(created_at)
    if moment is None or (first is not None and first.date() == moment.date()):
        return created_at
    return moment


def final_statuses(source: sa.Connection) -> dict[Any, str]:
    """Claim id -> the v2 word the status walk takes it to, for the claims that land (the walk reads this, so it can
    never disagree with the pairing)."""

    return {
        key: decision.final
        for key, (decision, _row) in decisions(source).items()
        if decision.refusal is None and decision.final is not None
    }


def paid_claims_in_payable_state(source: sa.Connection, dest: sa.Connection, tenant_hex: str | None) -> int:
    """Check after the import (design 3.5): v1 paid claims (and approved claims with nothing left to pay) that stand in
    a payable v2 state. Must be 0. Counts only. ``approved`` is the only payable word in v2 (design 3.2)."""

    settled = [
        _key(row["claim_id"])
        for row in _read(source)
        if is_settled(row["status"], row["net_payable_amount"], row["amount_paid"], row["balance_due"])
    ]
    if not settled:
        return 0
    total = 0
    for start in range(0, len(settled), 10000):
        query = sa.text(
            f"SELECT count(*) FROM {CLAIM_TABLE} WHERE status = 'approved' AND id IN :ids"  # noqa: S608
            + (" AND tenant_id = :tenant" if tenant_hex is not None else "")
        ).bindparams(sa.bindparam("ids", expanding=True))
        params: dict[str, Any] = {"ids": settled[start : start + 10000]}
        if tenant_hex is not None:
            params["tenant"] = tenant_hex
        total += int(dest.execute(query, params).scalar_one())
    return total


__all__ = [
    "ACTION_MAP",
    "ACTOR_NOT_RECORDED",
    "CLAIM_TABLE",
    "COUNT_APPROVED_SETTLED",
    "COUNT_EXPIRED",
    "INITIAL",
    "LANDED_MAP",
    "PATHS",
    "STATUS_MAP",
    "ClaimDecision",
    "claim_action_basis",
    "claim_landed",
    "claim_status_basis",
    "decide",
    "final_statuses",
    "is_settled",
    "owed",
    "paid_claims_in_payable_state",
]
