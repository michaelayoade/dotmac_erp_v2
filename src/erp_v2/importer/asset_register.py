"""The asset register WITHOUT values (importer fix 7; design c0-asset-stock-design 3.5, "now, without Finance").

v1 ``fa.asset`` becomes ``mod_assets.assets`` (the register: code, name, kind, state, condition, serial, tag, site) and
v1 ``hr.asset_assignment`` becomes ``mod_assets.asset_assignments`` (who holds it). This module holds the pure rules, so
the import maps and the reconciliation judge an asset the same way.

What is NOT here, by design: cost, depreciation, impairment, revaluation and book value. The locked Starter schema keeps
them in ``mod_finance.asset_books``, which only the opening-book step may fill from Finance's signed list. An asset in
the register with no book is the "held, no values yet" state: the depreciation run reads books only, so such an asset
can never be charged. v1's value columns are not dropped and not refused: they are COUNTED per asset as "waiting for the
signed list" (``asset_values_waiting_for_signed_list``) and stay in the v1 archive. Nothing here reads an amount into a
reason, a count or a receipt: counts, codes and names only.

Rules, each a named refusal or a counted condition (both reach the census and the gate):

* a blank or over-long asset code or name cannot be a register entry (refused by name);
* a serial number or tag that two landing assets share is identity for neither: it is withheld from both and counted,
  the assets still land (the register is not shorter because a serial was typed twice); a blank one lands as absent;
* an asset with two active assignments has no single holder: both assignments are refused by name, never one chosen;
* an active assignment that carries an end date contradicts itself: refused by name;
* an assignment that is closed in v1 without an end date lands without one and is counted (v1 never records an end
  date for a transfer);
* a custodian recorded on the asset with no active assignment, or different from the active assignment's employee, is
  counted: v2 holds the holder only as an assignment, and none is invented.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Final

import sqlalchemy as sa

from erp_v2.importer import status_maps

CODE_MAX: Final = 40  # mod_assets.assets.code is String(40)
NAME_MAX: Final = 200  # mod_assets.assets.name is String(200)
IDENTIFIER_MAX: Final = 120  # serial_number and tag are String(120)

# Named refusals (stable codes; ``transform_queue:<code>`` in the census and the gate).
REASON_CODE: Final = "asset_code_unusable"
REASON_NAME: Final = "asset_name_unusable"
REASON_TWO_ACTIVE: Final = "asset_assignment_two_active_for_one_asset"
REASON_ACTIVE_WITH_END: Final = "asset_assignment_active_with_end_date"
REASON_KIND_UNAVAILABLE: Final = "asset_kind_unavailable"  # reconciliation only: the category is absent or has no code
REASON_ASSET_NOT_LANDED: Final = "asset_not_landed"  # reconciliation only: named by the foreign key guard
REASON_CUSTODIAN_NOT_LANDED: Final = "asset_custodian_not_landed"  # reconciliation only: the person is no party

# Counted conditions of the register (never refusals, never values).
COUNT_VALUES_WAITING: Final = "asset_values_waiting_for_signed_list"  # any money figure or depreciation start date
COUNT_COST_MISSING: Final = "asset_cost_missing_waiting_for_signed_list"  # no cost figure in v1 at all
COUNT_SERIAL_WITHHELD: Final = "asset_serial_withheld_duplicate"
COUNT_TAG_WITHHELD: Final = "asset_tag_withheld_duplicate"
COUNT_LOCATION_NO_SITE: Final = "asset_location_reference_without_site"  # lands as an id; the site name waits
COUNT_PARENT_LINK: Final = "asset_parent_link_not_carried"  # v2 has no component hierarchy
COUNT_HOLDER_NO_ASSIGNMENT: Final = "asset_holder_without_active_assignment"
COUNT_HOLDER_DIFFERS: Final = "asset_holder_differs_from_active_assignment"
# Merged states (the v2 word hides a v1 distinction): counted so the later book step reads v1's word, never v2's state.
COUNT_FULLY_DEPRECIATED: Final = "asset_fully_depreciated_lands_in_service"  # nothing left to depreciate
COUNT_IN_STORE: Final = "asset_in_store_lands_registered"  # v2 has no "in the store" distinction
COUNT_UNDER_REPAIR: Final = "asset_under_repair_lands_out_of_service"  # repair, not fault
MERGED_STATE_COUNTS: Final = {
    "FULLY_DEPRECIATED": COUNT_FULLY_DEPRECIATED,
    "IN_STORE": COUNT_IN_STORE,
    "UNDER_REPAIR": COUNT_UNDER_REPAIR,
}
ASSET_COUNTS: Final = (
    COUNT_VALUES_WAITING,
    COUNT_COST_MISSING,
    COUNT_SERIAL_WITHHELD,
    COUNT_TAG_WITHHELD,
    COUNT_LOCATION_NO_SITE,
    COUNT_PARENT_LINK,
    COUNT_HOLDER_NO_ASSIGNMENT,
    COUNT_HOLDER_DIFFERS,
    *MERGED_STATE_COUNTS.values(),
)
COUNT_CLOSED_WITHOUT_END: Final = "asset_assignment_closed_without_end_date"
ASSIGNMENT_COUNTS: Final = (COUNT_CLOSED_WITHOUT_END,)

ASSET_TABLE: Final = "mod_assets.assets"
ASSIGNMENT_TABLE: Final = "mod_assets.asset_assignments"
ASSET_MAP_NAME: Final = "asset_register_basis"
ASSIGNMENT_MAP_NAME: Final = "asset_assignment_basis"

# v1 columns that hold a value figure. A figure is a non-zero amount; the depreciation start date is a value input too
# (Finance's list carries it). Counted per asset, over EVERY source asset: the signed list covers them all.
COST_COLUMNS: Final = ("acquisition_cost", "functional_currency_cost")
MONEY_COLUMNS: Final = (
    *COST_COLUMNS,
    "residual_value",
    "accumulated_depreciation",
    "net_book_value",
    "revalued_amount",
    "impairment_loss",
)
DATE_COLUMNS: Final = ("depreciation_start_date",)
VALUE_COLUMNS: Final = (*MONEY_COLUMNS, *DATE_COLUMNS)

ACTIVE_WORD: Final = "ISSUED"  # the one v1 assignment status that is a current holder
CLOSED_WORDS: Final = ("RETURNED", "TRANSFERRED", "LOST")

# The mod_finance tables a book, a depreciation charge or a consequence would land in (reconciliation: all stay empty).
# v1's own depreciation runs are refused by name (``depreciation_run_not_migrated``) and must stay empty too.
VALUE_TABLES: Final = (
    "mod_finance.depreciation_runs",
    "mod_finance.asset_books",
    "mod_finance.depreciation_lines",
    "mod_finance.accounting_events",
    "mod_finance.accounting_consequences",
    "mod_finance.accounting_consequence_lines",
)


def key_of(value: object) -> Any:
    """One spelling for an id, as the executor's map lookup reads it: 32 lowercase hex characters for a UUID (object or
    dashed text), any other value unchanged."""

    if isinstance(value, uuid.UUID):
        return value.hex
    if isinstance(value, str) and len(value) == 36 and value.count("-") == 4:
        return value.replace("-", "").lower()
    return value


def _text(value: object) -> str | None:
    """A trimmed text value; blank is absent."""

    if value is None:
        return None
    text = str(value).strip()
    return text or None


# v1 ignores these five as serial numbers (placeholders, not identity): here they are blank too.
PLACEHOLDER_SERIALS: Final = frozenset({"nil", "n/a", "na", "none", "null"})


def _serial(value: object) -> str | None:
    text = _text(value)
    return None if text is not None and text.lower() in PLACEHOLDER_SERIALS else text


def _day(value: object) -> str | None:
    """A date as ISO text, whatever the driver returned (date, datetime or text)."""

    if value is None:
        return None
    iso = getattr(value, "isoformat", None)
    return str(iso())[:10] if callable(iso) else str(value)[:10]


def _nonzero(value: object) -> bool:
    """Whether a v1 figure holds something: NULL and zero hold nothing, an unreadable value holds something."""

    if value is None:
        return False
    try:
        return Decimal(str(value)) != 0
    except (InvalidOperation, ValueError):
        return True


# --- reading --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceAsset:
    key: Any
    code: object
    name: object
    status: object
    serial: str | None
    tag: str | None
    location: object
    parent: object
    custodian: Any
    values_waiting: bool
    cost_missing: bool
    category: Any = None
    acquired: object = None


@dataclass(frozen=True)
class SourceAssignment:
    key: Any
    asset: Any
    employee: Any
    status: object
    returned_on: object
    condition_on_issue: object = None
    condition_on_return: object = None
    issued_on: object = None
    expected_return: object = None
    transfer_from: Any = None


def read_assets(source: sa.Connection) -> list[SourceAsset]:
    """Every v1 asset in key order. ``SELECT *`` on the bare table name (the source search_path holds the legacy
    schemas): a column the extract lacks reads as NULL, so a thin extract is judged, not refused for its shape."""

    out: list[SourceAsset] = []
    for row in source.execute(sa.text("SELECT * FROM asset")).mappings():
        data = dict(row)
        out.append(
            SourceAsset(
                key=key_of(data.get("asset_id")),
                code=data.get("asset_number"),
                name=data.get("asset_name"),
                status=data.get("status"),
                serial=_serial(data.get("serial_number")),
                tag=_text(data.get("barcode")),
                location=data.get("location_id"),
                parent=data.get("parent_asset_id"),
                custodian=key_of(data.get("custodian_employee_id")),
                values_waiting=any(_nonzero(data.get(c)) for c in MONEY_COLUMNS)
                or any(data.get(c) is not None for c in DATE_COLUMNS),
                cost_missing=not any(_nonzero(data.get(c)) for c in COST_COLUMNS),
                category=key_of(data.get("category_id")),
                acquired=data.get("acquisition_date"),
            )
        )
    return sorted(out, key=lambda a: str(a.key))


def read_assignments(source: sa.Connection) -> list[SourceAssignment]:
    out: list[SourceAssignment] = []
    for row in source.execute(sa.text("SELECT * FROM asset_assignment")).mappings():
        data = dict(row)
        out.append(
            SourceAssignment(
                key=key_of(data.get("assignment_id")),
                asset=key_of(data.get("asset_id")),
                employee=key_of(data.get("employee_id")),
                status=data.get("status"),
                returned_on=data.get("returned_on"),
                condition_on_issue=data.get("condition_on_issue"),
                condition_on_return=data.get("condition_on_return"),
                issued_on=data.get("issued_on"),
                expected_return=data.get("expected_return_date"),
                transfer_from=key_of(data.get("transfer_from_assignment_id")),
            )
        )
    return sorted(out, key=lambda a: str(a.key))


# --- the assets -----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AssetVerdict:
    refusal: str | None  # the named reason the lookup reports; None: the lookup does not refuse the row
    blocked: bool  # the asset will NOT land (a lookup refusal, or the executor's own state map refuses it)
    serial: str | None = None
    tag: str | None = None
    serial_withheld: bool = False
    tag_withheld: bool = False
    values_waiting: bool = False
    cost_missing: bool = False
    location: bool = False
    parent_link: bool = False
    holder_without_assignment: bool = False
    holder_differs: bool = False
    merged_state: str | None = None  # the count code of a v1 state that lands merged with another


def _state_word(status: object) -> str | None:
    return status_maps.ASSET_STATE_MAPPED.get(status) if isinstance(status, str) else None


def _shared(assets: Sequence[SourceAsset], attribute: str) -> frozenset[Any]:
    """The source keys of landing assets that share a serial (or tag), case-insensitively with another landing asset."""

    groups: dict[str, list[Any]] = defaultdict(list)
    for asset in assets:
        value = getattr(asset, attribute)
        if value is not None:
            groups[value.upper()].append(asset.key)
    return frozenset(k for keys in groups.values() if len(keys) > 1 for k in keys)


def judge_assets(
    assets: Sequence[SourceAsset], assignments: Sequence[SourceAssignment] = ()
) -> dict[Any, AssetVerdict]:
    """Verdict per asset key, over the WHOLE source (a serial is judged against the other assets)."""

    refusal: dict[Any, str] = {}
    silent: set[Any] = set()  # refused by the executor's own closed state map: no second reason here
    for asset in assets:
        if not isinstance(asset.code, str) or not asset.code.strip() or len(asset.code) > CODE_MAX:
            refusal[asset.key] = REASON_CODE
        elif not isinstance(asset.name, str) or not asset.name.strip() or len(asset.name) > NAME_MAX:
            refusal[asset.key] = REASON_NAME
        elif _state_word(asset.status) is None:
            silent.add(asset.key)
    landing = [a for a in assets if a.key not in refusal and a.key not in silent]
    serial_shared, tag_shared = _shared(landing, "serial"), _shared(landing, "tag")
    # The holder is the active assignment that WILL land: one a rule or a closed map refuses leaves no holder in v2.
    assignment_verdicts = judge_assignments(assignments)
    active: dict[Any, list[SourceAssignment]] = defaultdict(list)
    for assignment in assignments:
        if assignment.status == ACTIVE_WORD and not assignment_verdicts[assignment.key].blocked:
            active[assignment.asset].append(assignment)
    out: dict[Any, AssetVerdict] = {}
    for asset in assets:
        reason = refusal.get(asset.key)
        base = {"values_waiting": asset.values_waiting, "cost_missing": asset.cost_missing}
        if reason is not None:
            out[asset.key] = AssetVerdict(reason, True, **base)
            continue
        if asset.key in silent:
            out[asset.key] = AssetVerdict(None, True, serial=asset.serial, tag=asset.tag, **base)
            continue
        serial_out = asset.key in serial_shared
        tag_out = asset.key in tag_shared
        holders = active.get(asset.key, [])
        custodian = asset.custodian
        out[asset.key] = AssetVerdict(
            None,
            False,
            serial=None if serial_out else asset.serial,
            tag=None if tag_out else asset.tag,
            serial_withheld=serial_out,
            tag_withheld=tag_out,
            location=asset.location is not None,
            parent_link=asset.parent is not None,
            holder_without_assignment=custodian is not None and not holders,
            holder_differs=custodian is not None and bool(holders) and all(h.employee != custodian for h in holders),
            merged_state=MERGED_STATE_COUNTS.get(asset.status) if isinstance(asset.status, str) else None,
            **base,
        )
    return out


def asset_counts(verdicts: Mapping[Any, AssetVerdict]) -> dict[str, int]:
    """The counted conditions. The value counts are over EVERY source asset (the signed list covers them all); the
    others over the assets that will land (a refused asset is a named refusal, not a count)."""

    landing = [v for v in verdicts.values() if not v.blocked]
    return {
        COUNT_VALUES_WAITING: sum(v.values_waiting for v in verdicts.values()),
        COUNT_COST_MISSING: sum(v.cost_missing for v in verdicts.values()),
        COUNT_SERIAL_WITHHELD: sum(v.serial_withheld for v in landing),
        COUNT_TAG_WITHHELD: sum(v.tag_withheld for v in landing),
        COUNT_LOCATION_NO_SITE: sum(v.location for v in landing),
        COUNT_PARENT_LINK: sum(v.parent_link for v in landing),
        COUNT_HOLDER_NO_ASSIGNMENT: sum(v.holder_without_assignment for v in landing),
        COUNT_HOLDER_DIFFERS: sum(v.holder_differs for v in landing),
        **{code: sum(v.merged_state == code for v in landing) for code in MERGED_STATE_COUNTS.values()},
    }


def asset_basis(source: sa.Connection) -> tuple[dict[Any, dict[str, Any]], dict[str, int]]:
    """The ``asset_register_basis`` enrolment map (key = asset id) and its counted conditions.

    An entry is ``{"serial_number": str | None, "tag": str | None}`` or ``{"_refusal": reason}``."""

    verdicts = judge_assets(read_assets(source), read_assignments(source))
    mapping: dict[Any, dict[str, Any]] = {}
    for key, verdict in verdicts.items():
        if key is None:
            continue
        if verdict.refusal is not None:
            mapping[key] = {"_refusal": verdict.refusal}
        else:
            mapping[key] = {"serial_number": verdict.serial, "tag": verdict.tag}
    return mapping, asset_counts(verdicts)


# --- the assignments (who holds it) ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class AssignmentVerdict:
    refusal: str | None
    blocked: bool  # a lookup refusal, or the executor's own closed maps refuse it
    ended_on: object = None
    closed_without_end: bool = False


def _assignment_words_ok(assignment: SourceAssignment) -> bool:
    """Whether the closed status and condition maps accept the row (they refuse it by name otherwise)."""

    if status_maps.ASSET_ASSIGNMENT_STATUS_MAPPED.get(assignment.status) is None:
        return False
    for word in (assignment.condition_on_issue, assignment.condition_on_return):
        if word is not None and status_maps.ASSET_CONDITION_MAPPED.get(word) is None:
            return False
    return True


def judge_assignments(assignments: Sequence[SourceAssignment]) -> dict[Any, AssignmentVerdict]:
    """Verdict per assignment key, over the WHOLE source (two active assignments are judged together)."""

    active: dict[Any, list[SourceAssignment]] = defaultdict(list)
    for assignment in assignments:
        if assignment.status == ACTIVE_WORD:
            active[assignment.asset].append(assignment)
    out: dict[Any, AssignmentVerdict] = {}
    for assignment in assignments:
        words_ok = _assignment_words_ok(assignment)
        if assignment.status == ACTIVE_WORD and len(active[assignment.asset]) > 1:
            out[assignment.key] = AssignmentVerdict(REASON_TWO_ACTIVE, True)
        elif assignment.status == ACTIVE_WORD and assignment.returned_on is not None:
            out[assignment.key] = AssignmentVerdict(REASON_ACTIVE_WITH_END, True)
        else:
            out[assignment.key] = AssignmentVerdict(
                None,
                not words_ok,
                ended_on=assignment.returned_on,
                closed_without_end=assignment.status in CLOSED_WORDS and assignment.returned_on is None,
            )
    return out


def assignment_counts(verdicts: Mapping[Any, AssignmentVerdict]) -> dict[str, int]:
    landing = [v for v in verdicts.values() if not v.blocked]
    return {COUNT_CLOSED_WITHOUT_END: sum(v.closed_without_end for v in landing)}


def assignment_basis(source: sa.Connection) -> tuple[dict[Any, dict[str, Any]], dict[str, int]]:
    """The ``asset_assignment_basis`` enrolment map (key = assignment id) and its counted conditions.

    An entry is ``{"ended_on": date | None}`` or ``{"_refusal": reason}``."""

    verdicts = judge_assignments(read_assignments(source))
    mapping: dict[Any, dict[str, Any]] = {}
    for key, verdict in verdicts.items():
        if key is None:
            continue
        mapping[key] = {"_refusal": verdict.refusal} if verdict.refusal is not None else {"ended_on": verdict.ended_on}
    return mapping, assignment_counts(verdicts)


# --- reconciliation (design 3.6 test 1: source = landed + named refusals; books = 0; nothing posted) -----------------


@dataclass(frozen=True, order=True)
class Finding:
    kind: str
    scope: str = ""  # a state word or a table name; never a code, a serial, a name or an amount


FINDING_MISSING: Final = "asset_missing_without_a_reason"
FINDING_ASSIGNMENT_MISSING: Final = "assignment_missing_without_a_reason"


@dataclass(frozen=True)
class Reconciliation:
    source_assets: int
    landed: int
    refused: int  # source assets that are not in the destination AND have a named reason (see by_reason)
    by_reason: tuple[tuple[str, int], ...]
    minted_vehicle_entries: int  # legacy-vehicle: register entries (not v1 fixed assets, no value, no book)
    destination_assets: int
    source_assignments: int
    landed_assignments: int
    refused_assignments: int
    assignments_by_reason: tuple[tuple[str, int], ...]
    value_rows: tuple[tuple[str, int], ...]  # rows in the book and event tables (0 expected: nothing carries a value)
    findings: tuple[Finding, ...] = field(default_factory=tuple)

    @property
    def balanced(self) -> bool:
        """Every source asset landed or has a named reason, the destination is those assets plus the minted vehicle
        entries, no value table holds a row, and nothing differs."""

        return (
            not self.findings
            and self.source_assets == self.landed + self.refused
            and self.destination_assets == self.landed + self.minted_vehicle_entries
            and self.source_assignments == self.landed_assignments + self.refused_assignments
            and all(n == 0 for _table, n in self.value_rows)
        )


@dataclass(frozen=True)
class ReceiptTotals:
    """What the run's own receipt says about the two register tables: reconcile must agree, or it is a finding."""

    assets_source: int | None
    assets_landed: int
    assets_refused: int
    assignments_source: int | None
    assignments_landed: int
    assignments_refused: int


def receipt_totals(
    reports: Sequence[Any], asset_table: str | None = None, assignment_table: str | None = None
) -> ReceiptTotals | None:
    """The receipt totals of the two register tables from the run's transform reports (None: either did not run)."""

    asset_table, assignment_table = asset_table or ASSET_TABLE, assignment_table or ASSIGNMENT_TABLE
    by_table = {r.destination_table: r for r in reports}
    assets, assignments = by_table.get(asset_table), by_table.get(assignment_table)
    if assets is None or assignments is None:
        return None
    return ReceiptTotals(
        assets_source=assets.source_total,
        assets_landed=assets.written,
        assets_refused=assets.refused,
        assignments_source=assignments.source_total,
        assignments_landed=assignments.written,
        assignments_refused=assignments.refused,
    )


def reconcile(
    source: sa.Connection,
    destination: sa.Connection,
    *,
    asset_table: str = "mod_assets.assets",
    assignment_table: str = "mod_assets.asset_assignments",
    party_table: str = "parties",
    value_tables: Sequence[str] = VALUE_TABLES,
    vehicle_prefix: str = "legacy-vehicle:",
    tenant_id: Any = None,
    receipt: ReceiptTotals | None = None,
) -> Reconciliation:
    """SELECT-only comparison of the v1 register with what landed. Counts, state words and table names only.

    A source asset is landed or has a named reason: the judgement (``judge_assets``), the closed state map, or a
    category with no code. Any other absent asset is a finding, so ``balanced`` can fail. Landed assets are compared
    with v1 on state, code, name, kind, condition, site, acquired date, serial and tag. An assignment is landed, or its
    asset did not land, or its closed words are refused, or the judgement refused it, or its custodian never became a
    party. A landed assignment must hold v1's person, asset, dates, conditions and transfer link; an asset or an
    assignment that v1 never held is a finding. No value table may hold a row. With ``receipt`` the totals must equal
    the run's own receipt. With ``tenant_id`` every destination read is scoped to that tenant (a shared destination
    holds other tenants too)."""

    where = " WHERE tenant_id = :tenant" if tenant_id is not None else ""
    params = {"tenant": tenant_id} if tenant_id is not None else {}

    assets = read_assets(source)
    assignments = read_assignments(source)
    verdicts = judge_assets(assets, assignments)
    assignment_verdicts = judge_assignments(assignments)
    from erp_v2.importer.enrolment import asset_condition_basis  # local: enrolment imports this module

    conditions = {key_of(k): v["condition"] for k, v in asset_condition_basis(source)[0].items()}
    categories = {
        key_of(r[0]): r[1] for r in source.execute(sa.text("SELECT category_id, category_code FROM asset_category"))
    }
    people = {
        key_of(r[0]): key_of(r[1])
        for r in source.execute(sa.text("SELECT employee_id, person_id FROM employee"))
        if r[0] is not None and r[1] is not None
    }
    landed_rows = {
        key_of(r[0]): r
        for r in destination.execute(
            sa.text(
                "SELECT id, code, state, serial_number, tag, source_ref, name, kind, condition, location_id, "  # noqa: S608
                f"acquired_on FROM {asset_table}{where}"
            ),
            params,
        )
    }
    landed_assignments = {
        key_of(r[0]): r
        for r in destination.execute(
            sa.text(
                "SELECT id, asset_id, status, custodian_id, starts_on, ended_on, expected_return_on, "  # noqa: S608
                f"condition_on_issue, condition_on_return, preceding_assignment_id FROM {assignment_table}{where}"
            ),
            params,
        )
    }
    parties = {
        key_of(r[0])
        for r in destination.execute(sa.text(f"SELECT id FROM {party_table}{where}"), params)  # noqa: S608
    }
    findings: list[Finding] = []
    by_reason: Counter[str] = Counter()
    landed = refused = 0
    source_keys = {a.key for a in assets}
    for asset in assets:
        verdict = verdicts[asset.key]
        row = landed_rows.get(asset.key)
        if row is None:
            if verdict.refusal is not None:
                reason = verdict.refusal
            elif verdict.blocked:  # the closed state map refuses it (the judgement stays silent)
                reason = "asset_state_unmapped"
            elif not categories.get(asset.category):
                reason = REASON_KIND_UNAVAILABLE
            else:
                findings.append(Finding(FINDING_MISSING))
                continue
            refused += 1
            by_reason[reason] += 1
            continue
        landed += 1
        if verdict.refusal is not None or verdict.blocked:
            findings.append(Finding("landed_but_judged_refused"))
        if row[2] != _state_word(asset.status):
            findings.append(Finding("state_changed", str(asset.status)))
        if row[1] != asset.code:
            findings.append(Finding("code_changed"))
        if (row[3], row[4]) != (verdict.serial, verdict.tag):
            findings.append(Finding("serial_or_tag_differs"))
        if not str(row[5] or "").startswith("legacy:"):
            findings.append(Finding("source_ref_not_a_v1_reference"))
        if row[6] != asset.name:
            findings.append(Finding("name_changed"))
        if row[7] != categories.get(asset.category):
            findings.append(Finding("kind_changed"))
        if row[8] != conditions.get(asset.key):
            findings.append(Finding("condition_changed"))
        if key_of(row[9]) != key_of(asset.location):
            findings.append(Finding("site_changed"))
        if _day(row[10]) != _day(asset.acquired):
            findings.append(Finding("acquired_date_changed"))
    minted = sum(1 for row in landed_rows.values() if str(row[5] or "").startswith(vehicle_prefix))
    in_source_not_minted = sum(1 for key in landed_rows if key not in source_keys)
    if in_source_not_minted != minted:
        findings.append(Finding("asset_in_destination_that_v1_never_held"))
    assignment_reasons: Counter[str] = Counter()
    landed_count = refused_count = 0
    active_landed: Counter[Any] = Counter()
    for assignment in assignments:
        verdict = assignment_verdicts[assignment.key]
        row = landed_assignments.get(assignment.key)
        if row is None:
            if verdict.refusal is not None:
                reason = verdict.refusal
            elif verdict.blocked:
                reason = "asset_assignment_status_or_condition_unmapped"
            elif assignment.asset not in landed_rows:
                reason = REASON_ASSET_NOT_LANDED
            elif people.get(assignment.employee) not in parties:
                reason = REASON_CUSTODIAN_NOT_LANDED
            else:
                findings.append(Finding(FINDING_ASSIGNMENT_MISSING))
                continue
            refused_count += 1
            assignment_reasons[reason] += 1
            continue
        landed_count += 1
        if verdict.refusal is not None or verdict.blocked:
            findings.append(Finding("assignment_landed_but_judged_refused"))
        if row[2] != status_maps.ASSET_ASSIGNMENT_STATUS_MAPPED.get(assignment.status):
            findings.append(Finding("assignment_status_changed", str(assignment.status)))
        if row[2] == "active":
            active_landed[key_of(row[1])] += 1
        if key_of(row[3]) not in parties:
            findings.append(Finding("custodian_is_not_a_landed_party"))
        # the RIGHT holder, asset, dates, conditions and transfer link: v1's person, not just some landed person
        if key_of(row[1]) != assignment.asset:
            findings.append(Finding("assignment_asset_differs"))
        if key_of(row[3]) != people.get(assignment.employee):
            findings.append(Finding("assignment_holder_differs"))
        if (_day(row[4]), _day(row[5]), _day(row[6])) != (
            _day(assignment.issued_on),
            _day(verdict.ended_on),
            _day(assignment.expected_return),
        ):
            findings.append(Finding("assignment_dates_differ"))
        mapped = status_maps.ASSET_CONDITION_MAPPED
        if (row[7], row[8]) != (mapped.get(assignment.condition_on_issue), mapped.get(assignment.condition_on_return)):
            findings.append(Finding("assignment_conditions_differ"))
        # a link to an assignment that did not land is lost and named by the foreign key guard; one that did must hold
        link = key_of(row[9])
        if link != (assignment.transfer_from if assignment.transfer_from in landed_assignments else None):
            findings.append(Finding("assignment_transfer_link_differs"))
    source_assignment_keys = {a.key for a in assignments}
    if any(key not in source_assignment_keys for key in landed_assignments):
        findings.append(Finding("assignment_in_destination_that_v1_never_held"))
    if any(n > 1 for n in active_landed.values()):
        findings.append(Finding("asset_with_more_than_one_active_assignment"))
    if receipt is not None:
        for scope, ours, theirs in (
            ("assets_source", len(assets), receipt.assets_source),
            ("assets_landed", landed, receipt.assets_landed),
            ("assets_refused", refused, receipt.assets_refused),
            ("assignments_source", len(assignments), receipt.assignments_source),
            ("assignments_landed", landed_count, receipt.assignments_landed),
            ("assignments_refused", refused_count, receipt.assignments_refused),
        ):
            if ours != theirs:
                findings.append(Finding("receipt_total_differs", scope))
    value_rows: list[tuple[str, int]] = []
    for table in value_tables:
        try:
            with destination.begin_nested():
                counted = destination.execute(sa.text(f"SELECT count(*) FROM {table}{where}"), params)  # noqa: S608
                value_rows.append((table, int(counted.scalar())))
        except sa.exc.SQLAlchemyError:
            value_rows.append((table, -1))  # unreadable is never zero: balanced fails and the table is named
            findings.append(Finding("value_table_unreadable", table))
    return Reconciliation(
        source_assets=len(assets),
        landed=landed,
        refused=refused,
        by_reason=tuple(sorted(by_reason.items())),
        minted_vehicle_entries=minted,
        destination_assets=len(landed_rows),
        source_assignments=len(assignments),
        landed_assignments=landed_count,
        refused_assignments=refused_count,
        assignments_by_reason=tuple(sorted(assignment_reasons.items())),
        value_rows=tuple(value_rows),
        findings=tuple(sorted(findings)),
    )


def receipt_section(
    source: sa.Connection,
    destination: sa.Connection,
    reports: Sequence[Any],
    tenant: str | None,
    *,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """The reconciliation as a receipt section, run at the end of ``execute`` over what this run landed.

    * neither register table ran: ``None`` (nothing to reconcile; the gate still lists the missing tables);
    * a dry run: nothing is written, so there is nothing to compare: ``ran: false, balanced: null, reason: dry_run``
      (never a pass, and never a failure);
    * exactly one of the two tables ran: not balanced (a half-run register is never reconciled by omission);
    * otherwise the comparison. Fail closed: a reconciliation that cannot run is ``balanced: false``, and both reads
      are inside savepoints so a failed read cannot leave a connection unusable for the rest of the run.

    Counts, reasons and table names only."""

    ran = {r.destination_table for r in reports} & {ASSET_TABLE, ASSIGNMENT_TABLE}
    if not ran:
        return None
    if dry_run:
        return {"ran": False, "balanced": None, "reason": "dry_run", "error": None, "findings": []}
    totals = receipt_totals(reports)
    if totals is None:
        return {"ran": False, "balanced": False, "reason": "only_one_register_table_ran", "error": None, "findings": []}
    try:
        tenant_id: Any = tenant
        if tenant:
            try:
                tenant_id = uuid.UUID(tenant)  # a UUID column is compared with a UUID, not with text
            except ValueError:
                tenant_id = tenant
        with source.begin_nested(), destination.begin_nested():
            rec = reconcile(source, destination, tenant_id=tenant_id, receipt=totals)
    except Exception as exc:  # named in the receipt; the run is then incomplete
        return {"ran": False, "balanced": False, "reason": "reconciliation_raised", "error": type(exc).__name__}
    grouped = Counter((f.kind, f.scope) for f in rec.findings)
    return {
        "ran": True,
        "balanced": rec.balanced,
        "reason": None,
        "error": None,
        "assets": {
            "source": rec.source_assets,
            "landed": rec.landed,
            "refused": rec.refused,
            "by_reason": dict(rec.by_reason),
            "minted_vehicle_entries": rec.minted_vehicle_entries,
            "destination": rec.destination_assets,
        },
        "assignments": {
            "source": rec.source_assignments,
            "landed": rec.landed_assignments,
            "refused": rec.refused_assignments,
            "by_reason": dict(rec.assignments_by_reason),
        },
        "value_rows": dict(rec.value_rows),
        # one entry per kind and scope with a count: a bad run does not write one line per row
        "findings": [{"kind": k, "scope": sc, "count": n} for (k, sc), n in sorted(grouped.items())],
    }


__all__ = [
    "ASSET_COUNTS",
    "ASSET_MAP_NAME",
    "ASSET_TABLE",
    "ASSIGNMENT_COUNTS",
    "ASSIGNMENT_MAP_NAME",
    "ASSIGNMENT_TABLE",
    "COUNT_CLOSED_WITHOUT_END",
    "COUNT_COST_MISSING",
    "COUNT_FULLY_DEPRECIATED",
    "COUNT_HOLDER_DIFFERS",
    "COUNT_HOLDER_NO_ASSIGNMENT",
    "COUNT_IN_STORE",
    "COUNT_LOCATION_NO_SITE",
    "COUNT_PARENT_LINK",
    "COUNT_SERIAL_WITHHELD",
    "COUNT_TAG_WITHHELD",
    "COUNT_UNDER_REPAIR",
    "COUNT_VALUES_WAITING",
    "REASON_ACTIVE_WITH_END",
    "REASON_CODE",
    "REASON_NAME",
    "REASON_TWO_ACTIVE",
    "VALUE_COLUMNS",
    "VALUE_TABLES",
    "AssetVerdict",
    "AssignmentVerdict",
    "Finding",
    "ReceiptTotals",
    "Reconciliation",
    "SourceAsset",
    "SourceAssignment",
    "asset_basis",
    "asset_counts",
    "assignment_basis",
    "assignment_counts",
    "judge_assets",
    "judge_assignments",
    "key_of",
    "read_assets",
    "read_assignments",
    "receipt_section",
    "receipt_totals",
    "reconcile",
]
