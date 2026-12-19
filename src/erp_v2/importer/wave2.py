"""Wave-2 pairings: people, payroll, tax (legacy -> module storage).

Pairings are data, ruled from the 2026-11-08 schema census (legacy
model columns vs released module models). `build_wave2_specs` turns
them into executability-checked TransformSpecs given the source
columns observed on the actual legacy snapshot (reflect, don't
assume). Destinations with no legacy row source are declared
GENERATED with their generation rule named — they are produced by
module services or derived at enrolment, never row-copied.

Identity rule (cutover Gate 3): legacy UUIDs are preserved, so FK
columns keep their values; `fk_rewrites` is used only where the
destination key is a different generated row (pay revisions).
Employee bank/compensation and provisioning columns in residue are
payroll/adapter facts, not people-directory data.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from erp_v2.importer.spec import (
    SourceRowRefusal,
    TransformSpec,
    UniqueWinner,
    build_spec,
    destination_columns_from_table,
)
from erp_v2.importer.sub_origin import SubCustomerRef, SubOriginPolicy


@dataclass(frozen=True)
class Pairing:
    destination: str  # schema-qualified module table
    source: str | None  # schema-qualified legacy table, None = GENERATED
    renames: Mapping[str, str] = field(default_factory=dict)
    constants: Mapping[str, object] = field(default_factory=dict)
    fk_rewrites: Mapping[str, str] = field(default_factory=dict)
    lookups: Mapping[str, tuple[str, str, str]] = field(default_factory=dict)
    computed: Mapping[str, str] = field(default_factory=dict)
    # Hash imported row content only when this destination has no source.
    # Source values (including NULL) and explicit computed strategies win.
    row_hash_columns: tuple[str, ...] = ()
    null_fallbacks: Mapping[str, str] = field(default_factory=dict)
    deferred: tuple[str, ...] = ()
    json_columns: tuple[str, ...] = ()
    source_order: tuple[str, ...] = ()
    # Source-side winner of a destination unique key (spec.UniqueWinner): losers are named refusals, in a dry run too.
    unique_winner: UniqueWinner | None = None
    # destination column -> destination table of an opaque reference with no database foreign key (spec.soft_parents)
    soft_parents: Mapping[str, str] = field(default_factory=dict)
    # source columns that must hold a value for a row to be in scope (spec.require_columns); the rest is counted
    require_columns: tuple[str, ...] = ()
    # Required for any source table carrying `dotmac_sub_id` (see sub_origin.py)
    sub_origin: SubOriginPolicy | None = None
    # Child rows pointing at a Sub-tagged customer become row exceptions (M11 pending)
    sub_customer_ref: SubCustomerRef | None = None
    # B-13 history cutoff kind (history_cutoff.KINDS): rows dated on or before the run cutoff are not imported.
    history_cutoff: str | None = None
    note: str = ""
    source_row_refusal: SourceRowRefusal | None = None


# Module rules/lines denormalize component identity; the enrolment
# step builds this map from imported mod_payroll.pay_components rows
# (fields: code, name, kind) plus legacy depends_on_payment_days for
# `prorates`. Keyed by the preserved component UUID.
_COMPONENT_LOOKUP: Final[Mapping[str, tuple[str, str, str]]] = {
    "component_code": ("pay_component", "component_id", "code"),
    "component_name": ("pay_component", "component_id", "name"),
    "component_kind": ("pay_component", "component_id", "kind"),
}

WAVE2_PAIRINGS: Final[tuple[Pairing, ...]] = (
    # --- kernel party (FK parent of employees). Ruling M4: v1 `public.people` is the authority; `public.parties` and
    # `public.party_persons` are a projection of it that five v1 paths bypass (22 staff missing, 46 active flags
    # stale), so both pairings read `public.people` directly. Identity is unchanged (party id = person id). Names
    # repeat v1's own `party_display_name` rule (person_party map). `email` is an explicit NULL: `people.email`
    # would otherwise match `parties.email` by name and fill every address, and only the reviewed identity step may
    # fill an email. ---
    Pairing(
        "parties",
        "public.people",
        constants={"party_type": "person", "email": None},
        lookups={"display_name": ("person_party", "id", "display_name")},
        note="rebuilt from public.people (design M4): is_active and timestamps are v1's own; display name by the v1 "
        "projection rule (blank falls back to first + last name; an unrepresentable name is a named refusal); "
        "email stays NULL until the reviewed identity step; public.parties is listed in the census as superseded",
    ),
    Pairing(
        "party_persons",
        "public.people",
        renames={"party_id": "id"},
        lookups={
            "first_name": ("person_party", "party_id", "first_name"),
            "last_name": ("person_party", "party_id", "last_name"),
        },
        note="rebuilt from public.people (design M4), names trimmed by the v1 projection rule; "
        "public.party_persons is listed in the census as superseded",
    ),
    # --- people (mod_people) ---
    Pairing(
        "mod_people.departments",
        "public.department",
        renames={
            "code": "department_code",
            "name": "department_name",
            "parent_id": "parent_department_id",
        },
        deferred=("parent_id",),
        # Legacy carries duplicate department_codes (62 dup groups);
        # the active/oldest row is the canonical winner employees
        # reference, so it must land first under uq_departments code.
        source_order=("is_active:desc", "created_at:asc", "department_id:asc"),
        unique_winner=UniqueWinner(
            constraint="uq_departments_tenant_code",
            keys=("organization_id", "department_code"),
            order=("is_active:desc", "created_at:asc", "department_id:asc"),
        ),
        note="residue: head_id/cost_center_id are e2/reporting facts",
    ),
    Pairing(
        "mod_people.designations",
        "public.designation",
        renames={"code": "designation_code", "name": "designation_name"},
        # 99 duplicate-code groups: the active/oldest row is the canonical winner, decided in the source. No better
        # order exists (ranking by "is referenced" first gives the same winners); HR clears the rest in v1.
        unique_winner=UniqueWinner(
            constraint="uq_designations_tenant_code",
            keys=("organization_id", "designation_code"),
            order=("is_active:desc", "created_at:asc", "designation_id:asc"),
        ),
        note="residue: ncc_staff_category is ERP-unique (e2)",
    ),
    Pairing(
        "mod_people.employment_types",
        "public.employment_type",
        renames={"code": "type_code", "name": "type_name"},
    ),
    Pairing(
        "mod_people.employees",
        "public.employee",
        note=(
            "party_id from person_id (kernel Party import preserves UUIDs); "
            "status values are legacy uppercase - verify module enum at rehearsal; "
            "residue: bank/ctc/salary (payroll input), mailcow/Sub provisioning "
            "(adapters), grade/reports_to/cost_center (e2 HR suite)"
        ),
    ),
    Pairing(
        "mod_people.positions",
        "public.position",
        renames={
            "code": "position_code",
            "name": "position_name",
            "parent_id": "parent_position_id",
        },
        deferred=("parent_id",),
        note="is_department_head has no legacy source - derived at enrolment if required",
    ),
    Pairing("mod_people.position_assignments", "public.position_assignment"),
    # --- payroll (mod_payroll) ---
    Pairing(
        "mod_payroll.pay_components",
        "public.salary_component",
        renames={
            "name": "component_name",
            "expense_account_ref": "expense_account_id",
            "liability_account_ref": "liability_account_id",
            "status": "is_active",
        },
        # The kind is decided by the COMPONENT (design c0-payslip-lines 3.1): v1 types the employer pension DEDUCTION,
        # v2 holds it as an employer cost. A type nobody ruled is a named refusal.
        lookups={"kind": ("pay_component_kind", "id", "kind")},
        # importer small fixes 7 (review M-3): v1 is_active -> active / retired (closed map; NULL is refused by name)
        fk_rewrites={"status": "active_retired_status_by_active_flag"},
        note="account refs are opaque strings in the module; legacy UUIDs stringify at enrolment; "
        "kind comes from the pay_component_kind map, not from component_type (the employer pension is an "
        "employer cost)",
    ),
    Pairing(
        "mod_payroll.pay_structures",
        "public.salary_structure",
        renames={"code": "structure_code", "name": "structure_name", "status": "is_active"},
        fk_rewrites={"status": "active_retired_status_by_active_flag"},
        note="status from v1 is_active: active / retired, NULL refused by name (importer small fixes 7); "
        "minor_units derives from tenant currency config at enrolment (no legacy column)",
    ),
    Pairing(
        "mod_payroll.pay_structure_revisions",
        None,
        note="GENERATED: one published v1 revision per structure at enrolment",
    ),
    Pairing(
        "mod_payroll.pay_structure_rules",
        "public.salary_structure_earning",
        renames={
            "revision_id": "structure_id",
            "sequence": "display_order",
        },
        fk_rewrites={"revision_id": "structure_revision"},
        lookups={
            **_COMPONENT_LOOKUP,
            "prorates": ("pay_component", "component_id", "prorates"),
            "calculation_method": ("payroll_rule_conversion", "id", "calculation_method"),
            "rate": ("payroll_rule_conversion", "id", "rate"),
            "fixed_amount": ("payroll_rule_conversion", "id", "fixed_amount"),
        },
        note="also fed by salary_structure_deduction (second spec, same destination); "
        "calculation_method/rate/fixed_amount come from the enrolment "
        "formula conversion (payroll_formula.py: exact subset only) - "
        "unconvertible formulas have no map entry and exception per row. "
        "Percentage bases mint as pay_rule_bases after this spec",
    ),
    Pairing(
        "mod_payroll.pay_structure_rules",
        "public.salary_structure_deduction",
        renames={
            "revision_id": "structure_id",
            "sequence": "display_order",
        },
        fk_rewrites={"revision_id": "structure_revision"},
        lookups={
            **_COMPONENT_LOOKUP,
            "prorates": ("pay_component", "component_id", "prorates"),
            "calculation_method": ("payroll_rule_conversion", "id", "calculation_method"),
            "rate": ("payroll_rule_conversion", "id", "rate"),
            "fixed_amount": ("payroll_rule_conversion", "id", "fixed_amount"),
        },
        note="see earning pairing",
    ),
    Pairing(
        "mod_payroll.pay_rule_bases",
        None,
        note="GENERATED: derived from converted percentage-rule bases by the "
        "pay_rule_bases mint step (runs after pay_structure_rules)",
    ),
    Pairing(
        "mod_payroll.employee_pay_assignments",
        "public.salary_structure_assignment",
        renames={
            "employee_ref": "employee_id",
            "revision_id": "structure_id",
            "effective_from": "from_date",
            "effective_to": "to_date",
        },
        constants={"source_ref": "legacy-erp-import", "source_version": 1, "status": "active"},
        fk_rewrites={"revision_id": "structure_revision"},
        soft_parents={"employee_ref": "mod_people.employees"},
        note="employee_ref is an opaque reference (no foreign key): the guard refuses an assignment whose employee "
        "did not land, by name",
    ),
    Pairing(
        "mod_payroll.payroll_runs",
        "public.payroll_entry",
        renames={
            "run_ref": "entry_number",
            "period_start": "start_date",
            "period_end": "end_date",
        },
        fk_rewrites={"status": "payroll_run_status_by_legacy"},
        null_fallbacks={"created_by_id": "run:created_by_id"},
        note="minor_units/created_by from tenant/enrolment context",
    ),
    Pairing(
        "mod_payroll.payroll_calculations",
        "public.salary_slip",
        renames={
            "employee_ref": "employee_id",
            "run_id": "payroll_entry_id",
            "revision_id": "structure_id",
            "gross_amount": "gross_pay",
            "deduction_amount": "total_deduction",
            "net_amount": "net_pay",
            "calculated_at": "created_at",
        },
        constants={"revision_version": 1},
        fk_rewrites={"revision_id": "structure_revision"},
        soft_parents={"employee_ref": "mod_people.employees"},
        lookups={
            "assignment_id": ("payroll_calculation", "id", "assignment_id"),
            "proration_factor": ("payroll_calculation", "id", "proration_factor"),
            "employer_liability_amount": ("payroll_calculation", "id", "employer_liability_amount"),
        },
        note="historical slips import as calculation evidence; parity gate is "
        "run-total equality. assignment_id/proration_factor/"
        "employer_liability_amount come from the payroll_calculation "
        "enrolment computation (the one assignment overlapping the slip period, payment/working "
        "days ratio, employer-kind line sum) - unresolved slips exception; slips not POSTED/PAID, or in a run "
        "that is not POSTED, are named refusals",
    ),
    Pairing(
        "mod_payroll.payroll_calculation_lines",
        "public.salary_slip_earning",
        renames={"id": "line_id", "calculation_id": "slip_id", "sequence": "display_order"},
        lookups={
            "component_code": _COMPONENT_LOOKUP["component_code"],
            "component_kind": _COMPONENT_LOOKUP["component_kind"],
            "calculation_method": ("payslip_line", "id", "calculation_method"),
        },
        note="also fed by salary_slip_deduction (second spec, same destination); "
        "component_name copies from the legacy line snapshot; amounts are copied, never computed; "
        "calculation_method is `input` for every line (an amount supplied from outside, with its legacy evidence "
        "reference) and comes from the payslip_line enrolment map, which refuses ALL lines of a payslip that is not "
        "posted or whose lines do not add up to its recorded totals (the totals still land)",
    ),
    Pairing(
        "mod_payroll.payroll_calculation_lines",
        "public.salary_slip_deduction",
        renames={"id": "line_id", "calculation_id": "slip_id", "sequence": "display_order"},
        lookups={
            "component_code": _COMPONENT_LOOKUP["component_code"],
            "component_kind": _COMPONENT_LOOKUP["component_kind"],
            "calculation_method": ("payslip_line", "id", "calculation_method"),
        },
        note="see earning pairing",
    ),
    Pairing(
        "mod_payroll.payroll_liabilities",
        None,
        note="GENERATED by payroll service from calculations; open legacy "
        "balances enter as enrolment liabilities with evidence refs",
    ),
    Pairing(
        "mod_payroll.payroll_liability_settlements",
        None,
        note="GENERATED post-flip; legacy settlements stay calculation evidence",
    ),
    # --- tax (mod_tax) ---
    Pairing(
        "mod_tax.tax_authorities",
        None,
        note="GENERATED: one authority per legacy jurisdiction level at enrolment",
    ),
    Pairing(
        "mod_tax.tax_jurisdictions",
        "public.tax_jurisdiction",
        renames={
            "code": "jurisdiction_code",
            "name": "jurisdiction_name",
            "subdivision_code": "state_province",
            "authority_id": "jurisdiction_level",
            "status": "is_active",
        },
        fk_rewrites={"authority_id": "tax_authority_by_level", "status": "active_retired_status_by_active_flag"},
        note="status from v1 is_active: active / retired, NULL refused by name (importer small fixes 7: a retired "
        "jurisdiction must not count as the one active jurisdiction tax_seed requires); authority_id: legacy "
        "jurisdiction_level rewritten through the enrolment map built when authorities are GENERATED (one per level); "
        "a level with no generated authority is an exception",
    ),
    Pairing(
        "mod_tax.tax_codes",
        "public.tax_code",
        renames={"code": "tax_code", "name": "tax_name", "tax_kind_code": "tax_type", "status": "is_active"},
        fk_rewrites={"status": "active_retired_status_by_active_flag"},
        note="jurisdiction_id renames in place (UUID preserved); status from v1 is_active: active / retired, NULL "
        "refused by name (importer small fixes 7)",
    ),
    Pairing(
        "mod_tax.tax_rules",
        None,
        note="GENERATED: legacy rate/effective columns re-publish as v1 rules "
        "through the tax service (policy is re-issued, not row-copied)",
    ),
    Pairing(
        "mod_tax.tax_rule_bands",
        None,
        note="GENERATED with tax_rules re-publication: legacy public.tax_band "
        "rows (min_amount/max_amount/rate/sequence per effective window) are "
        "enrolment INPUT to the v1 rules, not a row copy - legacy bands carry "
        "no rule FK, so rule_id cannot be copied or honestly defaulted",
    ),
    Pairing(
        "mod_tax.tax_returns",
        "public.tax_return",
        note="destination requires generated report/obligation links; "
        "rehearsal rules regenerate-vs-archive per return state",
    ),
    # Tax determination/statutory pipeline: evidence is produced by the
    # tax service from re-published policy, never row-copied. Legacy
    # tax_transaction/tax_period/tax_reconciliation rows are rehearsal
    # inputs (re-determination + variance queue), not import sources.
    *(
        Pairing(
            f"mod_tax.{table}",
            None,
            note="GENERATED by tax service from re-published policy (see tax_rules)",
        )
        for table in (
            "statutory_report_boxes",
            "statutory_report_definitions",
            "statutory_report_values",
            "statutory_reports",
            "tax_determination_dependencies",
            "tax_determination_lines",
            "tax_determination_prior_sets",
            "tax_determination_sets",
            "tax_determinations",
            "tax_filing_obligations",
            "tax_return_events",
            "tax_rule_dependency_codes",
            "tax_rule_supersessions",
            "tax_subject_classifications",
        )
    ),
)


def build_wave2_specs(
    source_columns: Mapping[str, Sequence[str]],
    destination_tables: Mapping[str, object],
) -> tuple[tuple[TransformSpec, ...], tuple[Pairing, ...]]:
    """Build specs for row-sourced pairings; return GENERATED pairings apart.

    `source_columns` is keyed by schema-qualified legacy table (reflect
    the snapshot); `destination_tables` by schema-qualified module
    table holding SQLAlchemy Table objects. A pairing whose source or
    destination shape is absent raises KeyError naming it — the census
    must match reality before any spec is trusted.
    """

    specs: list[TransformSpec] = []
    generated: list[Pairing] = []
    for pairing in WAVE2_PAIRINGS:
        if pairing.source is None:
            generated.append(pairing)
            continue
        specs.append(
            build_spec(
                source_table=pairing.source,
                destination_table=pairing.destination,
                source_columns=source_columns[pairing.source],
                destination_columns=destination_columns_from_table(destination_tables[pairing.destination]),
                renames=pairing.renames,
                constants=pairing.constants,
                fk_rewrites=pairing.fk_rewrites,
                lookups=pairing.lookups,
                computed=pairing.computed,
                row_hash_columns=pairing.row_hash_columns,
                null_fallbacks=pairing.null_fallbacks,
                deferred=pairing.deferred,
                json_columns=pairing.json_columns,
                sub_origin=pairing.sub_origin,
                sub_customer_ref=pairing.sub_customer_ref,
                source_row_refusal=pairing.source_row_refusal,
                source_order=pairing.source_order,
                unique_winner=pairing.unique_winner,
                soft_parents=pairing.soft_parents,
                require_columns=pairing.require_columns,
            )
        )
    return tuple(specs), tuple(generated)


__all__ = ["WAVE2_PAIRINGS", "Pairing", "build_wave2_specs"]
