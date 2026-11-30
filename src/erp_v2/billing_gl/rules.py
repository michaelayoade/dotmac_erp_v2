"""Pure dispatch for the live billing -> GL mapper: which accounting facts post, skip, refuse or block, and how.

No database, no billing import. The table is a code constant keyed by (fact_version, effect_kind); an unknown pair
blocks (``unknown_fact_kind``) so a future fact kind can never be silently dropped. To add a mapping (rev 2:
``invoice_issued`` / ``credit_note_issued``) replace one DISPATCH entry and, if it needs new line building, add a
builder to ``BUILDERS``; ``decide`` does not change.

Lane rule L, one line per effect (delta in major units):
  receivable        delta > 0 -> Dr 1400,                 delta < 0 -> Cr 1400
  available_credit  delta > 0 -> Cr prepayment liability, delta < 0 -> Dr prepayment liability
  prepaid_funding   as available_credit on ``ar.prepaid_funding_account`` (T6: unset -> BLOCK)
A lane-only kind must balance. A cash kind carries one residual line on the settlement's source-system cash account.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from uuid import UUID


class Disp(StrEnum):
    POST = "POST"
    SKIP = "SKIP"
    NO_GL = "NO_GL"
    REFUSED = "REFUSED"
    BLOCKED = "BLOCKED"


# Rule actions.
POST: Final = "post"
SKIP_OPENING: Final = "skip_opening"
SKIP_UNWIND: Final = "skip_unwind"
SKIP_LATE: Final = "skip_late"  # R8 PR-4b: a V7 late debit/credit whose VAT evidence the holdings release already wrote
REFUSE: Final = "refuse"
BLOCK: Final = "block"

# Cash counterpart sources.
CASH_SETTLEMENT: Final = "settlement"
CASH_REVERSAL: Final = "reversal"  # only when the reversed fact is settlement-family
CASH_OPENING_REFUND: Final = "opening_refund"

# Reversed fact kinds that are settlement-family (their reversal moves cash).
SETTLEMENT_FAMILY: Final = frozenset({"settlement_accepted", "refund"})


@dataclass(frozen=True, slots=True)
class Rule:
    action: str
    reason: str | None = None
    cash: str | None = None
    predecessor: bool = False
    # False when the fact body must NOT be read (no public getter, or none needed).
    needs_fact: bool = True
    # True when the fact moves cash-basis VAT (rev 2): the mapper supplies ``Env.plan`` with the VAT lines.
    vat: bool = False
    # True for an invoice or credit note: the whole journal comes from ``Env.plan`` (revenue, VAT, receivable).
    document: bool = False


def _post(**kw) -> Rule:
    return Rule(POST, **kw)


DISPATCH: Final = MappingProxyType(
    {
        # V1
        (1, "invoice_issued"): _post(document=True, vat=True),
        (1, "credit_note_issued"): _post(document=True, vat=True),
        (1, "settlement_accepted"): _post(cash=CASH_SETTLEMENT),
        (1, "allocation"): _post(vat=True),
        (1, "deallocation"): _post(vat=True),
        (1, "reallocation"): _post(vat=True),
        (1, "refund"): _post(cash=CASH_SETTLEMENT),
        (1, "reversal"): _post(cash=CASH_REVERSAL, predecessor=True, vat=True),
        # V2 WHT, V3 non-cash: readable through billing a13's public getters (R9), but no GL treatment is defined
        # for them yet: the fact is read (integrity verified) and BLOCKED by name, never dropped.
        (2, "withholding_accepted"): Rule(BLOCK, "wht_mapping_not_built"),
        (2, "withholding_reversed"): Rule(BLOCK, "wht_mapping_not_built"),
        (3, "non_cash_credit_granted"): Rule(BLOCK, "non_cash_credit_mapping_not_built"),
        (3, "non_cash_credit_applied"): Rule(BLOCK, "non_cash_credit_mapping_not_built"),
        (3, "non_cash_credit_application_reversed"): Rule(BLOCK, "non_cash_credit_mapping_not_built"),
        (3, "non_cash_credit_reduced"): Rule(BLOCK, "non_cash_credit_mapping_not_built"),
        # V4 opening cash
        (4, "opening_cash_imported"): Rule(SKIP_OPENING),
        (4, "opening_cash_import_reversed"): Rule(SKIP_UNWIND),
        (4, "opening_cash_applied"): _post(vat=True),
        (4, "cash_credit_draw_reversed"): _post(vat=True),
        (4, "opening_cash_refunded"): _post(cash=CASH_OPENING_REFUND),
        (4, "opening_cash_refund_corrected"): _post(cash=CASH_OPENING_REFUND),
        # V5 opening account
        (5, "opening_account_imported"): Rule(SKIP_OPENING),
        (5, "opening_account_import_reversed"): Rule(SKIP_UNWIND),
        # V6 opening variance: effect-free ledger-lane facts; never decoded, never move a tie (T3).
        (6, "opening_variance_recorded"): Rule(REFUSE, "v6_ledger_lane_unmapped", needs_fact=False),
        (6, "opening_variance_voided"): Rule(REFUSE, "v6_ledger_lane_unmapped", needs_fact=False),
        (6, "opening_variance_recognised"): Rule(REFUSE, "v6_ledger_lane_unmapped", needs_fact=False),
        (6, "opening_variance_position_corrected"): Rule(REFUSE, "v6_ledger_lane_unmapped", needs_fact=False),
        # V7 opening late items (billing a15, R8, PR-4b). A debit or credit is recorded ONLY by the holdings release
        # (its VAT positions, movements and evidence row commit in that same transaction, and the holdings release
        # already journalled control against the holding, C3), so the mapper posts NOTHING for it: it verifies the
        # evidence row and SKIPs. Reversal is unsupported in ERP (a mistaken item goes to the manual exceptions
        # review): it stays BLOCKED by name and never decoded.
        (7, "opening_late_debit_recorded"): Rule(SKIP_LATE),
        (7, "opening_late_credit_applied"): Rule(SKIP_LATE),
        (7, "opening_late_item_reversed"): Rule(BLOCK, "v7_reversal_unsupported", needs_fact=False),
    }
)

UNKNOWN: Final = Rule(BLOCK, "unknown_fact_kind", needs_fact=False)


def rule_for(version: int, kind: str) -> Rule:
    return DISPATCH.get((version, kind), UNKNOWN)


@dataclass(frozen=True, slots=True)
class Effect:
    lane: str
    delta: Decimal  # signed, major units


@dataclass(frozen=True, slots=True)
class AllocRow:
    """One allocation effect: ``delta`` > 0 settles the document, < 0 un-settles it (``offsets_id`` = the original)."""

    id: UUID | None
    document_id: UUID | None
    delta: Decimal
    offsets_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class Plan:
    """VAT/document lines supplied by the mapper, plus what it persists after posting. ``block`` refuses the fact."""

    lines: tuple[Line, ...] = ()
    persist: object | None = None
    block: str | None = None


@dataclass(frozen=True, slots=True)
class FactView:
    """What the decision needs from a decoded fact. No approval fields: V6 is never decoded (T3)."""

    version: int
    kind: str
    fact_id: UUID
    billing_account_id: UUID
    currency: str | None
    occurred_at: datetime
    committed_at: datetime | None = None
    effects: tuple[Effect, ...] = ()
    minor_units: int = 2
    # (treatment, tax) of the fact's applied tax snapshots, for the per-treatment cross-check of the line accounts.
    tax_snapshots: tuple[tuple[str, Decimal], ...] = ()
    # Per-document settled amounts of an allocation-family fact (rev 2 VAT release).
    alloc_rows: tuple[AllocRow, ...] = ()
    # Evidence the mapper uses to find the cash account of settlement-family facts.
    settlement_ids: tuple[UUID, ...] = ()
    reverses_fact_id: UUID | None = None
    source_ref: str = ""


@dataclass(frozen=True, slots=True)
class Line:
    account_ref: str
    debit: Decimal
    credit: Decimal
    description: str


@dataclass(frozen=True, slots=True)
class Env:
    """Pre-resolved context so ``decide`` stays pure."""

    functional_currency: str | None
    receivable_account: str | None
    prepayment_account: str | None
    prepaid_funding_account: str | None
    cash_accounts: dict[str, str] = field(default_factory=dict)
    seal_at: datetime | None = None
    # source_system of every settlement the fact touches (resolved by the mapper).
    settlement_sources: tuple[str, ...] = ()
    # Kind of the reversed fact (reversal only), or None.
    reversed_kind: str | None = None
    # Rev 2: the cash account of an erp_v2.ar receipt is structural; None unless its receipt row did not resolve.
    cash_block: str | None = None
    # Rev 2: the mapper's VAT / document plan for this fact (None for kinds without one).
    plan: Plan | None = None
    # R8 PR-4b: the late-item VAT evidence row for THIS fact and kind exists (the mapper reads it; decide stays pure).
    late_evidence: bool = False


@dataclass(frozen=True, slots=True)
class Decision:
    disposition: Disp
    reason: str | None = None
    lines: tuple[Line, ...] = ()
    persist: object | None = None  # the VAT positions/movements to write once the journal exists


def _block(reason: str) -> Decision:
    return Decision(Disp.BLOCKED, reason)


def _lane_line(effect: Effect, env: Env) -> Line | Decision:
    amount = abs(effect.delta)
    if effect.lane == "receivable":
        account, debit = env.receivable_account, effect.delta > 0
        missing = "receivable_account_unmapped"
    elif effect.lane == "available_credit":
        account, debit = env.prepayment_account, effect.delta < 0
        missing = "prepayment_account_unmapped"
    elif effect.lane == "prepaid_funding":
        account, debit = env.prepaid_funding_account, effect.delta < 0
        missing = "prepaid_funding_unmapped"
    else:
        return _block("unknown_lane")
    if account is None:
        return _block(missing)
    return Line(account, amount if debit else Decimal(0), Decimal(0) if debit else amount, f"billing {effect.lane}")


def _cash_source(rule: Rule, env: Env) -> str | Decision | None:
    """The cash-account key this fact needs, None when it needs no cash line, or a BLOCK."""
    if rule.cash is None:
        return None
    if env.cash_block:
        return _block(env.cash_block)
    if rule.cash == CASH_OPENING_REFUND:
        return "opening_refund"
    if rule.cash == CASH_REVERSAL and env.reversed_kind not in SETTLEMENT_FAMILY:
        return None
    sources = set(env.settlement_sources)
    if not sources:
        return _block("settlement_unresolved")
    if len(sources) > 1:
        return _block("cash_sources_ambiguous")
    return next(iter(sources))


def decide(rule: Rule, view: FactView, env: Env) -> Decision:
    """The disposition of one fact. POST decisions carry the balanced lines; everything else carries a reason."""
    if rule.action == REFUSE:
        return Decision(Disp.REFUSED, rule.reason)
    if rule.action == BLOCK:
        return _block(rule.reason or "blocked")
    if rule.action in (SKIP_OPENING, SKIP_UNWIND):
        if env.seal_at is None or view.committed_at is None:
            return _block("opening_seal_unavailable")
        if view.committed_at <= env.seal_at:
            return Decision(Disp.SKIP, "opening_gl_carried")
        return _block("opening_fact_after_seal" if rule.action == SKIP_OPENING else "opening_unwind_post_seal")
    if rule.action == SKIP_LATE:
        if env.seal_at is None or view.committed_at is None:
            return _block("opening_seal_unavailable")
        if view.committed_at <= env.seal_at:
            return _block("v7_before_seal")  # a V7 fact is a POST-seal item by definition; never SKIPped as opening
        if not env.late_evidence:
            return _block("late_vat_evidence_missing")
        return Decision(Disp.SKIP, "late_item_vat_at_release")
    if rule.action != POST:
        return _block("unknown_fact_kind")
    builder = BUILDERS.get((view.version, view.kind), build_lane_lines)
    return builder(rule, view, env)


DOCUMENT_KINDS: Final = frozenset({"invoice_issued", "credit_note_issued"})


def _functional_check(view: FactView, env: Env) -> Decision | None:
    if env.functional_currency is None:
        return _block("functional_currency_unset")
    if view.currency != env.functional_currency:
        return _block("billing_fx_unsupported")
    return None


def _balanced(lines: list[Line]) -> bool:
    return len(lines) >= 2 and sum((ln.debit - ln.credit for ln in lines), Decimal(0)) == 0


def build_document(rule: Rule, view: FactView, env: Env) -> Decision:
    """An invoice, a credit note, or the exact void of one: the journal is the mapper's plan, nothing else."""
    failed = _functional_check(view, env)
    if failed:
        return failed
    plan = env.plan
    if plan is None or plan.block:
        return _block(plan.block if plan and plan.block else "invoice_mapping_not_built")
    lines = list(plan.lines)
    if not _balanced(lines):
        return _block("lane_effects_unbalanced")
    return Decision(Disp.POST, None, tuple(lines), plan.persist)


def build_lane_lines(rule: Rule, view: FactView, env: Env) -> Decision:
    if rule.document or (rule.cash == CASH_REVERSAL and env.reversed_kind in DOCUMENT_KINDS):
        return build_document(rule, view, env)
    plan = env.plan if rule.vat else None
    if plan is not None and plan.block:
        return _block(plan.block)
    vat_lines = list(plan.lines) if plan is not None else []
    effects = tuple(e for e in view.effects if e.delta != 0)
    if not effects and not vat_lines:
        return Decision(Disp.NO_GL, "lane_neutral")
    failed = (
        _functional_check(view, env)
        if effects
        else (_block("functional_currency_unset") if env.functional_currency is None else None)
    )
    if failed:
        return failed
    lines: list[Line] = []
    for effect in effects:
        built = _lane_line(effect, env)
        if isinstance(built, Decision):
            return built
        lines.append(built)
    source = _cash_source(rule, env)
    if isinstance(source, Decision):
        return source
    net = sum((ln.debit - ln.credit for ln in lines), Decimal(0))
    if source is not None and net != 0:
        account = env.cash_accounts.get(source)
        if account is None:
            return _block("cash_account_unmapped")
        lines.append(
            Line(
                account,
                -net if net < 0 else Decimal(0),
                net if net > 0 else Decimal(0),
                f"billing cash {source}",
            )
        )
    elif net != 0:
        return _block("lane_effects_unbalanced")
    lines += vat_lines
    if not _balanced(lines):
        return _block("lane_effects_unbalanced")
    return Decision(Disp.POST, None, tuple(lines), plan.persist if plan is not None else None)


# Per-(version, kind) line builders for kinds that need more than the lane rule (rev 2 invoice kinds).
BUILDERS: Final[dict[tuple[int, str], Callable[[Rule, FactView, Env], Decision]]] = {}
