"""Journal types, bank words and plain lower-case maps (design c0-status-words 7.1, 7.2, importer PR 4)."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from dotmac_accounting.contracts import JournalKind

from erp_v2.importer import cli, journal_kinds, status_maps
from erp_v2.importer.census import MAP_ASSUMPTION_TABLES
from erp_v2.importer.enrolment import COUNTED_MAP_BUILDERS, MAP_BUILDERS

REFUSAL = status_maps.REFUSAL_KEY


def _check_words(table_name: str, column: str) -> set[str]:
    import re

    table = cli._destination_tables()[table_name]
    for constraint in table.constraints:
        text = str(getattr(constraint, "sqltext", ""))
        if text.startswith(f"{column} IN"):
            return set(re.findall(r"'([^']+)'", text))
    raise AssertionError(f"no {column} IN check on {table_name}")


def test_journal_types_recurring_and_revaluation_are_retyped_and_the_rest_refused() -> None:
    built = status_maps.status_map("journal_kind_by_legacy")
    assert {k: v for k, v in built.items() if isinstance(v, str)} == {
        "STANDARD": "STANDARD",
        "ADJUSTMENT": "ADJUSTMENT",
        "CLOSING": "CLOSING",
        "OPENING": "OPENING",
        "REVERSAL": "REVERSAL",
        "RECURRING": "STANDARD",
        "REVALUATION": "ADJUSTMENT",
    }
    reason = "journal_entry_kind_unmapped"
    for word in ("INTERCOMPANY", "CONSOLIDATION", "standard", " STANDARD", "", None, "BIZARRE"):
        entry = built.get(word, built[status_maps.UNMAPPED_KEY]) if word is not None else built[None]
        assert entry == {REFUSAL: reason}, word
    assert set(status_maps.JOURNAL_KIND_MAPPED.values()) <= {k.value for k in JournalKind}


def test_journals_retyped_are_counted_by_name_not_by_value() -> None:
    src = sa.create_engine("sqlite://")
    with src.begin() as c:
        c.execute(sa.text("CREATE TABLE journal_entry (journal_type TEXT)"))
        for word, n in (("STANDARD", 3), ("RECURRING", 2), ("REVALUATION", 4), ("INTERCOMPANY", 1)):
            for _ in range(n):
                c.execute(sa.text("INSERT INTO journal_entry VALUES (:w)"), {"w": word})
    with src.connect() as conn:
        mapping, counts = journal_kinds.basis(conn)
    assert counts == {"journal_recurring_as_standard": 2, "journal_revaluation_as_adjustment": 4}
    assert mapping["RECURRING"] == "STANDARD" and mapping["REVALUATION"] == "ADJUSTMENT"
    assert journal_kinds.MAP_NAME in COUNTED_MAP_BUILDERS and journal_kinds.MAP_NAME in MAP_BUILDERS
    assert MAP_ASSUMPTION_TABLES[journal_kinds.MAP_NAME] == ("public.journal_entry", "mod_accounting.journal_entries")


def test_bank_words_are_refused_by_name_where_v2_has_no_word() -> None:
    accounts = status_maps.status_map("bank_account_status_by_legacy")
    statements = status_maps.status_map("bank_statement_status_by_legacy")
    for word in ("active", "suspended", "closed"):
        assert accounts[word] == word
    for word in ("imported", "reconciled", "closed"):
        assert statements[word] == word
    assert accounts["inactive"] == {REFUSAL: "bank_account_status_unmapped"}
    assert statements["processing"] == {REFUSAL: "bank_statement_status_unmapped"}
    for built in (accounts, statements):
        for word in ("ACTIVE", "", None, "other"):
            entry = built.get(word, built[status_maps.UNMAPPED_KEY]) if word is not None else built[None]
            assert isinstance(entry, dict) and REFUSAL in entry
    # what lands is what the destination's own check accepts
    assert set(status_maps.BANK_ACCOUNT_STATUS_MAPPED.values()) == _check_words("mod_banking.bank_accounts", "status")
    assert set(status_maps.BANK_STATEMENT_STATUS_MAPPED.values()) <= _check_words(
        "mod_banking.bank_statements", "status"
    )


@pytest.mark.parametrize(
    ("name", "words"),
    [
        ("outcome_action_status_by_legacy", ("PENDING", "COMPLETED", "CANCELLED")),
        ("training_program_status_by_legacy", ("DRAFT", "ACTIVE", "ARCHIVED")),
        ("fund_status_by_legacy", ("ACTIVE", "FROZEN", "CLOSED")),
        ("grievance_severity_by_legacy", ("LOW", "MEDIUM", "HIGH", "CRITICAL")),
    ],
)
def test_the_plain_lower_case_maps(name, words) -> None:
    built = status_maps.status_map(name)
    assert {w: built[w] for w in words} == {w: w.lower() for w in words}
    reason = status_maps.STATUS_MAP_SPECS[name][0]
    for word in ("low", "Active", " ACTIVE", "", None, "BIZARRE"):
        entry = built.get(word, built[status_maps.UNMAPPED_KEY]) if word is not None else built[None]
        assert entry == {REFUSAL: reason} or entry == word.lower(), (name, word)
    assert built["_unmapped"] == {REFUSAL: reason}


def test_the_pairings_use_the_maps() -> None:
    by = {p.destination: p for p in cli._ALL_PAIRINGS}
    assert by["mod_accounting.journal_entries"].fk_rewrites["kind"] == "journal_kind_by_legacy"
    assert by["mod_banking.bank_accounts"].fk_rewrites["status"] == "bank_account_status_by_legacy"
    assert by["mod_banking.bank_statements"].fk_rewrites["status"] == "bank_statement_status_by_legacy"
    assert by["hr_appraisal_outcome_actions"].fk_rewrites == {"status": "outcome_action_status_by_legacy"}
    assert by["hr_training_programs"].fk_rewrites == {"status": "training_program_status_by_legacy"}
    assert by["ps_funds"].fk_rewrites == {"status": "fund_status_by_legacy", "fund_type": "fund_type_by_legacy"}
    assert by["hr_grievances"].fk_rewrites == {"severity": "grievance_severity_by_legacy"}


TYPE_MAPS = {
    "case_action_type_by_legacy": ("hr_case_actions", "action_type", ("VERBAL_WARNING", "NO_ACTION", "EXONERATED")),
    "separation_type_by_legacy": ("hr_employee_separations", "separation_type", ("RESIGNATION", "CONTRACT_END")),
    "qualification_type_by_legacy": ("hr_qualifications", "qualification_type", ("HIGH_SCHOOL", "BACHELORS")),
    "incident_type_by_legacy": ("fleet_incidents", "incident_type", ("ACCIDENT", "TRAFFIC_VIOLATION")),
    "maintenance_type_by_legacy": ("fleet_maintenance_records", "maintenance_type", ("PREVENTIVE", "ACCIDENT_REPAIR")),
    "fund_type_by_legacy": ("ps_funds", "fund_type", ("GENERAL", "CONSOLIDATED")),
    "appropriation_type_by_legacy": ("ps_appropriations", "appropriation_type", ("ORIGINAL", "VIREMENT_OUT")),
    "commitment_type_by_legacy": ("ps_commitments", "commitment_type", ("PURCHASE_ORDER", "OTHER")),
    "checklist_template_type_by_legacy": ("hr_checklist_templates", "template_type", ("ONBOARDING", "SEPARATION")),
    "lease_classification_by_legacy": ("lease_contracts", "classification", ("FINANCE", "LOW_VALUE")),
}


@pytest.mark.parametrize("name", sorted(TYPE_MAPS))
def test_the_type_maps_are_closed_lower_case_and_wired_to_their_pairing(name) -> None:
    destination, column, sample = TYPE_MAPS[name]
    built = status_maps.status_map(name)
    for word in sample:
        assert built[word] == word.lower()
    reason = status_maps.STATUS_MAP_SPECS[name][0]
    for word in ("BIZARRE", "", " " + sample[0], sample[0].lower(), None):
        entry = built.get(word, built[status_maps.UNMAPPED_KEY]) if word is not None else built[None]
        assert entry == {REFUSAL: reason}, (name, word)  # nothing passes through: not even the lower-case word
    by = {p.destination: p for p in cli._ALL_PAIRINGS}
    assert by[destination].fk_rewrites[column] == name
    assert name in MAP_BUILDERS and MAP_BUILDERS[name](None, None) == built


def test_the_template_type_map_only_lands_words_v2_allows() -> None:
    allowed = _check_words("hr_checklist_templates", "template_type")
    assert set(status_maps.CHECKLIST_TEMPLATE_TYPE_MAPPED.values()) == allowed == {"onboarding", "separation"}
