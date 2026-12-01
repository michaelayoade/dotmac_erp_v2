# ruff: noqa: E501  (long legacy-schema SQL fixtures)
"""B-13 on real PostgreSQL: the importer's history cutoff against the real journal pairings and the real B-9 opening.

v2 must hold NO legacy-owner ledger line on or before the cutoff, and the opening journal plus the post-cutoff
journals must reproduce the legacy trial balance at cutoff + 1 day (P&L rolled into 3100 in the opening).

Hosted CI only (ERP_TEST_POSTGRES_URL), like test_migration_ledger_pg.
"""

import dataclasses
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from dotmac_accounting.models import Account, JournalEntry, PostedLedgerLine
from migration_ledger_support import ledger_receipt_fields
from sqlalchemy.orm import Session
from test_journals_pg import _registries  # noqa: F401  (hosted-Postgres fixture)
from test_migration_ledger_pg import SHA, apply_inputs, world
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import cli, history_cutoff
from erp_v2.importer import ledger_complete as lc
from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.pipeline import order_specs, run_import
from erp_v2.importer.transitions import run_transitions
from erp_v2.importer.waves36 import WAVE3_PAIRINGS, build_specs
from erp_v2.migration_ledger import legacy_ledger, opening

CUTOFF = date(2025, 12, 31)
NEXT_DAY = CUTOFF + timedelta(days=1)
OWNER = "legacy-erp"
NOW = datetime(2026, 1, 15, tzinfo=UTC)
TENANT_JOURNAL_PAIRINGS = (
    "mod_accounting.journal_entries",
    "mod_accounting.journal_lines",
    "mod_accounting.posted_ledger_lines",
)


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


LEGACY_DDL = (
    "CREATE SCHEMA gl",
    "CREATE TABLE gl.journal_entry (journal_entry_id uuid PRIMARY KEY, organization_id uuid, fiscal_period_id uuid, "
    "journal_number text, journal_type text, status text, entry_date date, posting_date date, description text, "
    "currency_code text, exchange_rate numeric, total_debit numeric, total_credit numeric, total_debit_functional numeric, "
    "total_credit_functional numeric, source_document_type text, source_document_id text, posted_by_user_id text, "
    "posted_at timestamptz, reversed_journal_id uuid, reversal_journal_id uuid, created_by_user_id uuid, reference text, source_module text)",
    "CREATE TABLE gl.journal_entry_line (line_id uuid PRIMARY KEY, journal_entry_id uuid, organization_id uuid, "
    "line_number int, account_id uuid, description text, debit_amount numeric, credit_amount numeric, "
    "debit_amount_functional numeric, credit_amount_functional numeric)",
    "CREATE TABLE gl.posted_ledger_line (ledger_line_id uuid PRIMARY KEY, organization_id uuid, journal_entry_id uuid, "
    "journal_line_id uuid, fiscal_period_id uuid, account_id uuid, account_code text, entry_date date, posting_date date, "
    "description text, original_currency_code text, debit_amount numeric, credit_amount numeric, "
    "original_debit_amount numeric, original_credit_amount numeric, exchange_rate numeric, source_document_type text, "
    "source_document_id text, posted_by_user_id text, posted_at timestamptz)",
)


@pytest.fixture
def legacy(engine):
    with engine.begin() as c:
        for statement in LEGACY_DDL:
            c.exec_driver_sql(statement)
    yield
    with engine.begin() as c:
        c.exec_driver_sql("DROP SCHEMA gl CASCADE")


def post_legacy(engine, env, jid, day, lines, *, number, status="POSTED", ledger=True, reverses=None):
    """One legacy journal: lines (account code, debit, credit); posted journals also carry posted ledger lines."""
    total = sum(Decimal(d) for _, d, _ in lines)
    period = env.periods[1]
    with engine.begin() as c:
        c.execute(
            sa.text(
                "INSERT INTO gl.journal_entry VALUES (:j, :o, :p, :n, 'STANDARD', :s, :d, :d, :n, 'NGN', 1, :t, :t, :t, :t, "
                "'JOURNAL', :j, 'legacy-user', :at, :rv, NULL, NULL, NULL, 'GL')"
            ),
            {
                "j": jid,
                "o": env.tenant_id,
                "p": period,
                "n": number,
                "s": status,
                "d": day,
                "t": total,
                "at": NOW,
                "rv": reverses,
            },
        )
        for n, (code, debit, credit) in enumerate(lines, 1):
            line_id = uuid4()
            amounts = {"d": Decimal(debit), "c": Decimal(credit)}
            c.execute(
                sa.text("INSERT INTO gl.journal_entry_line VALUES (:l, :j, :o, :n, :a, :ds, :d, :c, :d, :c)"),
                {
                    "l": line_id,
                    "j": jid,
                    "o": env.tenant_id,
                    "n": n,
                    "a": env.accounts[code],
                    "ds": f"{number} line {n}",
                    **amounts,
                },
            )
            if ledger:
                c.execute(
                    sa.text(
                        "INSERT INTO gl.posted_ledger_line VALUES (:id, :o, :j, :l, :p, :a, :code, :day, :day, :ds, 'NGN', "
                        ":d, :c, :d, :c, 1, 'JOURNAL', :j, 'legacy-user', :at)"
                    ),
                    {
                        "id": uuid4(),
                        "o": env.tenant_id,
                        "j": jid,
                        "l": line_id,
                        "p": period,
                        "a": env.accounts[code],
                        "code": code,
                        "day": day,
                        "ds": f"{number} line {n}",
                        "at": NOW,
                        **amounts,
                    },
                )


def seed_legacy(engine, env):
    """Closed years (on or before the cutoff, one ON it) and post-cutoff activity; P&L never closed in legacy."""
    ids = {}
    for key, day, lines, kwargs in (
        ("j0", date(2025, 1, 1), [("1000", "50", "0"), ("3100", "0", "50")], {}),
        ("j1", date(2025, 3, 1), [("1000", "600", "0"), ("4000", "0", "600")], {}),
        ("j2", date(2025, 6, 1), [("5000", "150", "0"), ("1000", "0", "150")], {}),
        ("j3", date(2025, 12, 30), [("1410", "50", "0"), ("2040", "0", "50")], {}),
        ("j4", CUTOFF, [("1400", "300", "0"), ("2000", "0", "300")], {}),  # ON the cutoff
        ("jd_old", date(2025, 9, 9), [("1000", "7", "0"), ("2000", "0", "7")], {"status": "DRAFT", "ledger": False}),
        ("j5", NEXT_DAY, [("1000", "80", "0"), ("4000", "0", "80")], {}),
        ("j6", NEXT_DAY, [("2000", "100", "0"), ("1000", "0", "100")], {}),
        ("j7", date(2026, 1, 15), [("1000", "9", "0"), ("4000", "0", "9")], {}),
        ("jd_new", date(2026, 1, 20), [("1000", "3", "0"), ("2000", "0", "3")], {"status": "DRAFT", "ledger": False}),
        # a post-cutoff reversal of a pre-cutoff journal (a routine 1-Jan accrual reversal)
        ("j8", date(2026, 1, 12), [("4000", "600", "0"), ("1000", "0", "600")], {"reverses": "j1"}),
    ):
        if kwargs.get("reverses"):
            kwargs = {**kwargs, "reverses": ids[kwargs["reverses"]]}
        ids[key] = uuid4()
        post_legacy(engine, env, ids[key], day, lines, number=f"JE-{key}", **kwargs)
    return ids


def journal_specs(engine):
    """The REAL waves36 journal pairings, resolved to the legacy ``gl`` schema exactly as the CLI does."""
    inspector = sa.inspect(engine)
    pairings = tuple(
        dataclasses.replace(p, source=f"gl.{p.source.rpartition('.')[2]}")
        for p in WAVE3_PAIRINGS
        if p.destination in TENANT_JOURNAL_PAIRINGS
    )
    columns = {
        p.source: tuple(c["name"] for c in inspector.get_columns(p.source.partition(".")[2], schema="gl"))
        for p in pairings
    }
    specs, generated = build_specs(pairings, columns, cli._destination_tables())
    assert not generated and all(s.executable for s in specs), [
        (s.destination_table, s.missing_required) for s in specs
    ]
    return order_specs(specs, cli._destination_tables())


def run_importer(engine, env, specs, cutoff):
    constants = {"tenant_id": env.tenant_id, "source_owner": OWNER, "source_version": "b13-test"}
    with engine.connect() as source, engine.connect() as dest:
        source.exec_driver_sql("SET search_path TO gl, public")
        enrolment = EnrolmentMaps(source, dest)
        receipt = run_import(
            source,
            dest,
            specs,
            enrolment=enrolment,
            run_constants=constants,
            commit_per_spec=True,
            history_cutoff=cutoff,
        )
        dest.commit()
        transitions = run_transitions(source, dest, specs, commit=True, history_cutoff=cutoff)
    return receipt, transitions


def real_ledger_checks(engine, receipt, transitions, specs):
    """``ledger_checks`` built from the REAL executor reports and transitions of a run. The four family tables this
    journal-only run does not import are padded with complete reports; the allow-list proof reads the legacy snapshot
    exactly as the CLI does."""
    proven = cli._journals_without_legacy_posted_lines(engine, ["gl"], specs, lc.allowlisted_journal_keys(transitions))
    have = {r.destination_table for r in receipt.reports}
    pad = [SimpleNamespace(destination_table=t, complete=True) for t in sorted(lc.LEDGER_FAMILY - have)]
    return lc.ledger_checks(
        dry_run=False,
        history_cutoff=CUTOFF,
        reports=[*receipt.reports, *pad],
        non_executable=[],
        unsupplied=[],
        parent_blocked=[],
        transition_outcomes=transitions,
        proven_no_posted_lines=proven,
        cutoff_side_error=None,
        cutoff_sections={"straddlers": {"side_file": "s"}, "subkobo": {"side_file": "k"}},
        cutoff_side_sha="a" * 64,
        itemised_file_written=True,
        refusal_sources_incomplete=False,
        destination_not_empty=False,
    )


def assert_census_balanced(receipt):
    """DR11 A: the cutoff census equation holds on the real executor's counters for the three ledger pairings."""
    by_table = {r.destination_table: r for r in receipt.reports}
    for table in lc.CUTOFF_TABLES:
        r = by_table[table]
        assert lc.census_balanced(r), (
            table,
            r.history_cutoff_source,
            r.history_cutoff_excluded,
            r.history_cutoff_straddle_excluded,
            r.history_cutoff_unit_refused,
            r.history_cutoff_undated,
            r.read,
        )


def v2_net_by_code(engine, env, *, through: date, owner: str | None = None, after: date | None = None):
    with Session(engine) as db:
        query = (
            sa.select(Account.code, sa.func.coalesce(sa.func.sum(PostedLedgerLine.debit - PostedLedgerLine.credit), 0))
            .join(
                Account, (Account.tenant_id == PostedLedgerLine.tenant_id) & (Account.id == PostedLedgerLine.account_id)
            )
            .join(
                JournalEntry,
                (JournalEntry.tenant_id == PostedLedgerLine.tenant_id)
                & (JournalEntry.id == PostedLedgerLine.journal_id),
            )
            .where(PostedLedgerLine.tenant_id == env.tenant_id, PostedLedgerLine.posting_date <= through)
            .group_by(Account.code)
        )
        if owner is not None:
            query = query.where(JournalEntry.source_owner == owner)
        if after is not None:
            query = query.where(PostedLedgerLine.posting_date > after)
        return {code: Decimal(net) for code, net in db.execute(query) if Decimal(net) != 0}


def post_opening_from_legacy(engine, env):
    """The B-9 opening for the cutoff: the legacy cumulative TB (P&L rolled into 3100), control accounts tied to
    their subledgers (equal here, so no IAS 8)."""
    with engine.connect() as legacy_conn, Session(engine) as db:
        net, _universe = legacy_ledger.recompute(legacy_conn, db, env.tenant_id, opening_as_of=CUTOFF)
    tb_net = {code: value for (code, period), value in net.items() if period == "OPENING"}
    rows = [
        {"account_code": code, "debit": str(v) if v > 0 else "0", "credit": str(-v) if v < 0 else "0"}
        for code, v in sorted(tb_net.items())
    ]
    as_of, parsed = opening.parse_tb({"version": 1, "as_of": CUTOFF.isoformat(), "rows": rows}, SHA)
    sub = {code: tb_net.get(code, Decimal(0)) for code in ("2000", "2040", "1410", "1400")}
    inputs = opening.OpeningInputs(as_of, parsed, "c" * 64, sub, "d" * 64, (), "e" * 64, "a" * 64, "b" * 64, "f" * 64)
    with Session(engine) as db:
        out = opening.apply_opening(db, env.tenant_id, inputs, apply_inputs(env))
        db.commit()
    return out, tb_net


def legacy_tb_at(engine, day: date):
    """Legacy TB at ``day`` as v2 must show it: balance-sheet cumulative, P&L = activity after the cutoff only,
    and the P&L up to the cutoff rolled into 3100."""
    with engine.connect() as c:
        rows = c.execute(
            sa.text(
                "SELECT account_code, posting_date, debit_amount - credit_amount FROM gl.posted_ledger_line WHERE posting_date <= :d"
            ),
            {"d": day},
        ).all()
    out: dict[str, Decimal] = {}
    pnl = {"4000", "5000", "6900"}
    for code, posted, net in rows:
        target = code
        if code in pnl and posted <= CUTOFF:
            target = "3100"
        out[target] = out.get(target, Decimal(0)) + Decimal(net)
    return {k: v for k, v in out.items() if v != 0}


def test_v2_has_no_legacy_owner_lines_on_or_before_the_cutoff_and_the_opening_plus_post_cutoff_reproduce_the_legacy_tb(
    engine, legacy
):
    env = world(engine)
    ids = seed_legacy(engine, env)
    specs = journal_specs(engine)

    receipt, transitions = run_importer(engine, env, specs, CUTOFF)
    assert receipt.complete, [e for e in receipt.exceptions][:5]
    assert all(not outcome.exceptions for outcome in transitions)
    assert_census_balanced(receipt)  # DR11 A on the real executor run
    checks = real_ledger_checks(engine, receipt, transitions, specs)
    assert lc.ledger_complete(checks), checks

    # 1. no legacy-owner journal or ledger line dated on or before the cutoff reached v2
    assert v2_net_by_code(engine, env, through=CUTOFF, owner=OWNER) == {}
    with Session(engine) as db:
        landed = {
            str(j)
            for j in db.scalars(
                sa.select(JournalEntry.id).where(
                    JournalEntry.tenant_id == env.tenant_id, JournalEntry.source_owner == OWNER
                )
            )
        }
        pre_ledger = db.scalar(
            sa.select(sa.func.count())
            .select_from(PostedLedgerLine)
            .where(PostedLedgerLine.tenant_id == env.tenant_id, PostedLedgerLine.posting_date <= CUTOFF)
        )
        pre_lines = db.scalar(
            sa.text(
                "SELECT count(*) FROM mod_accounting.journal_lines l JOIN mod_accounting.journal_entries j "
                "ON j.tenant_id = l.tenant_id AND j.id = l.journal_id WHERE l.tenant_id = :t AND j.source_owner = :o AND j.posting_date <= :c"
            ),
            {"t": env.tenant_id, "o": OWNER, "c": CUTOFF},
        )
    assert pre_ledger == 0 and pre_lines == 0
    # exactly the post-cutoff legacy journals landed, including the held post-cutoff draft; no pre-cutoff draft did
    assert landed == {str(ids[k]) for k in ("j5", "j6", "j7", "j8", "jd_new")}

    # 2. the receipt census: the excluded pre-cutoff journals are counted with their legacy ids as evidence
    census = {r.destination_table: r for r in receipt.reports}
    journals = census["mod_accounting.journal_entries"]
    assert (
        journals.history_cutoff == "2025-12-31"
        and journals.history_cutoff_source == 11
        and journals.history_cutoff_excluded == 6
    )
    assert journals.history_cutoff_excluded_sha256 == history_cutoff.keys_sha256(
        sorted(str(ids[k]) for k in ("j0", "j1", "j2", "j3", "j4", "jd_old"))
    )
    ledger = census["mod_accounting.posted_ledger_lines"]
    assert (ledger.history_cutoff_source, ledger.history_cutoff_excluded, ledger.written) == (
        18,
        10,
        8,
    )  # 5 closed journals x 2 lines
    lines = census["mod_accounting.journal_lines"]
    assert lines.history_cutoff_excluded == 12 and lines.written == 10  # the closed draft's two lines are excluded too
    assert journals.read == journals.written == 5
    assert journals.history_cutoff_excluded_by_status == {"POSTED": 5, "DRAFT": 1}
    assert journals.history_cutoff_nonposted_keys == {"DRAFT": [str(ids["jd_old"])]}  # E16b itemised, not just counted
    # a post-cutoff reversal of a pre-cutoff journal lands as is, link empty, target kept as evidence, NOT an exception
    assert journals.history_cutoff_reversal_targets == [(str(ids["j8"]), str(ids["j1"]))]
    with Session(engine) as db:
        assert db.scalar(sa.select(JournalEntry.reverses_journal_id).where(JournalEntry.id == ids["j8"])) is None

    # 3. the B-9 opening carries the closed years, and opening + post-cutoff journals = the legacy TB at cutoff + 1
    out, _tb = post_opening_from_legacy(engine, env)
    assert out["opening"] == 1
    assert v2_net_by_code(engine, env, through=NEXT_DAY) == legacy_tb_at(engine, NEXT_DAY)
    assert sum(v2_net_by_code(engine, env, through=NEXT_DAY).values()) == 0
    # and the same for the whole ledger up to the last post-cutoff day: no line counted twice
    assert v2_net_by_code(engine, env, through=date(2026, 1, 31)) == legacy_tb_at(engine, date(2026, 1, 31))


def test_without_the_cutoff_the_same_import_double_counts_the_closed_years_so_the_flag_is_not_optional(engine, legacy):
    env = world(engine)
    seed_legacy(engine, env)
    specs = journal_specs(engine)
    with engine.connect() as source, engine.connect() as dest, pytest.raises(history_cutoff.HistoryCutoffRefused):
        source.exec_driver_sql("SET search_path TO gl, public")
        run_import(
            source,
            dest,
            specs,
            enrolment=EnrolmentMaps(source, dest),
            run_constants={"tenant_id": env.tenant_id, "source_owner": OWNER, "source_version": "x"},
        )
    assert v2_net_by_code(engine, env, through=date(2030, 1, 1)) == {}  # refused before any write


def seed_straddlers(engine, env):
    """S1: a journal dated in the closed year with one ledger line on each side. S2: dated in the closed year, ALL its
    ledger lines after the cutoff (the 39 real ones)."""
    s1, s2 = uuid4(), uuid4()
    post_legacy(engine, env, s1, CUTOFF, [("1000", "10", "0"), ("2000", "0", "10")], number="JE-S1")
    post_legacy(engine, env, s2, date(2025, 12, 20), [("1400", "5", "0"), ("2000", "0", "5")], number="JE-S2")
    with engine.begin() as c:
        c.execute(
            sa.text(
                "UPDATE gl.posted_ledger_line SET posting_date = :d WHERE journal_entry_id = :j AND debit_amount = 0"
            ),
            {"d": date(2026, 3, 13), "j": s1},
        )
        c.execute(
            sa.text("UPDATE gl.posted_ledger_line SET posting_date = :d WHERE journal_entry_id = :j"),
            {"d": date(2026, 3, 13), "j": s2},
        )
    return s1, s2


def test_straddling_journals_are_classified_and_excluded_as_units_with_a_private_side_file(engine, legacy, tmp_path):
    env = world(engine)
    ids = seed_legacy(engine, env)
    s1, s2 = seed_straddlers(engine, env)
    specs = journal_specs(engine)
    receipt_path = tmp_path / "receipt.json"
    args = type("A", (), {"history_cutoff": "2025-12-31", "receipt": str(receipt_path)})()
    cutoff, section = cli._history_cutoff(args, specs, engine, ["gl"])
    straddlers = section["straddlers"]
    assert (straddlers["class"], straddlers["count"], straddlers["s1"], straddlers["s2"]) == ("E39", 2, 1, 1)
    assert straddlers["sum_s_j"] == "10"  # S1's pre-cutoff debit of 10 is in the opening; S2 has no pre-cutoff line
    side = tmp_path / "receipt.json.straddlers.json"
    assert (side.stat().st_mode & 0o777) == 0o600
    import hashlib
    import json

    assert hashlib.sha256(side.read_bytes()).hexdigest() == straddlers["side_file_sha256"]
    body = {j["journal"]: j for j in json.loads(side.read_text())["journals"]}
    assert body[str(s1)]["type"] == "S1" and body[str(s2)]["type"] == "S2"
    assert body[str(s1)]["legacy_status"] == "POSTED" and body[str(s1)]["source_module"] == "GL"
    assert len(body[str(s1)]["lines"]) == 2 and body[str(s1)]["post_net"].keys() == {"2026-03-13"}
    assert body[str(s2)]["s_j"] == "0" and body[str(s2)]["evidence_sha256"]

    # the run completes: neither straddler lands (journal, lines, ledger lines), and nothing is an exception
    receipt, transitions = run_importer(engine, env, specs, cutoff)
    assert receipt.complete and all(not t.exceptions for t in transitions)
    assert_census_balanced(receipt)  # straddlers are unit exclusions, not exceptions: still ledger-complete
    assert lc.ledger_complete(real_ledger_checks(engine, receipt, transitions, specs))
    with Session(engine) as db:
        landed = {str(j) for j in db.scalars(sa.select(JournalEntry.id).where(JournalEntry.tenant_id == env.tenant_id))}
    assert str(s1) not in landed and str(s2) not in landed and str(ids["j5"]) in landed
    census = {r.destination_table: r for r in receipt.reports}
    assert census["mod_accounting.journal_entries"].history_cutoff_straddle_excluded == 2
    assert census["mod_accounting.journal_lines"].history_cutoff_straddle_excluded == 4
    assert census["mod_accounting.posted_ledger_lines"].history_cutoff_straddle_excluded == 4
    # a straddler is not also counted as a plain pre-cutoff exclusion
    assert census["mod_accounting.journal_entries"].history_cutoff_excluded == 6


def test_the_straddle_side_file_failing_to_write_refuses_before_any_write(engine, legacy, tmp_path):
    env = world(engine)
    seed_straddlers(engine, env)
    args = type("A", (), {"history_cutoff": "2025-12-31", "receipt": str(tmp_path / "no-such-dir" / "r.json")})()
    with pytest.raises(cli.CliRefusal, match="nothing written"):
        cli._history_cutoff(args, journal_specs(engine), engine, ["gl"])


def test_the_classifier_agrees_with_the_exclusion_predicate_and_handles_a_lines_only_batch(engine, legacy, tmp_path):
    env = world(engine)
    seed_straddlers(engine, env)
    with engine.connect() as source:
        source.exec_driver_sql("SET search_path TO gl, public")
        assert len(history_cutoff.classify_straddlers(source, CUTOFF)) == 2
    lines_only = tuple(s for s in journal_specs(engine) if s.destination_table == "mod_accounting.journal_lines")
    args = type("A", (), {"history_cutoff": "2025-12-31", "receipt": str(tmp_path / "r.json")})()
    _cutoff, section = cli._history_cutoff(args, lines_only, engine, ["gl"])
    assert section["straddlers"]["count"] == 2


def test_p5_a_sub_kobo_unbalanced_journal_is_refused_as_a_unit_e15_and_the_run_stays_complete(engine, legacy, tmp_path):
    """P-5: an unbalanced journal (here 0.000001) is refused as a UNIT (journal, lines, ledger lines): nothing of it
    lands, it is itemised with its amounts for the E15 register item, and it is NOT a row exception, so F2 is not
    incomplete because of it. (Before this ruling the ledger lines copied and the journal stayed a DRAFT dead end.)"""
    env = world(engine)
    jid = uuid4()
    post_legacy(engine, env, jid, NEXT_DAY, [("1000", "10.000001", "0"), ("2000", "0", "10")], number="JE-subkobo")
    specs = journal_specs(engine)
    receipt, transitions = run_importer(engine, env, specs, CUTOFF)
    census = {r.destination_table: r for r in receipt.reports}
    assert receipt.complete and all(not t.exceptions for t in transitions)
    assert_census_balanced(receipt)  # a sub-kobo unit is a unit exclusion, not an exception: ledger-complete
    assert lc.ledger_complete(real_ledger_checks(engine, receipt, transitions, specs))
    assert all(r.written == 0 for r in receipt.reports)
    assert v2_net_by_code(engine, env, through=NEXT_DAY, owner=OWNER) == {}
    journals = census["mod_accounting.journal_entries"]
    assert journals.history_cutoff_unit_refused_journals == [(str(jid), "10.000001", "10")]
    assert census["mod_accounting.journal_lines"].history_cutoff_unit_refused == 2
    assert census["mod_accounting.posted_ledger_lines"].history_cutoff_unit_refused == 2
    receipt_path = tmp_path / "receipt.json"
    side = cli._history_cutoff_side_file(receipt.reports, receipt_path)
    side_path = tmp_path / "receipt.json.history_cutoff.json"
    assert str(jid) in side_path.read_text() and "E15_unbalanced_journal_unit" in side_path.read_text()
    assert len(side) == 64 and (side_path.stat().st_mode & 0o777) == 0o600


@pytest.mark.parametrize("overlap", ["unit", "straddle"])
def test_dr11a_an_undated_journal_that_is_also_a_unit_is_counted_once_and_the_census_balances(engine, legacy, overlap):
    """F4: an undated row is a named refusal of its own; it is not ALSO counted as a straddler or an unbalanced unit,
    or the census would read unbalanced. The run is not ledger-complete (the undated refusal is a row exception)."""
    env = world(engine)
    jid = uuid4()
    if overlap == "unit":  # unbalanced ledger lines (sub-kobo), dated after the cutoff
        post_legacy(engine, env, jid, NEXT_DAY, [("1000", "10.000001", "0"), ("2000", "0", "10")], number="JE-undated")
    else:  # all ledger lines on or before the cutoff, journal dates NULL: a straddler (S2) with no journal date
        post_legacy(
            engine, env, jid, date(2025, 12, 20), [("1000", "10", "0"), ("2000", "0", "10")], number="JE-undated"
        )
    with engine.begin() as c:
        c.execute(
            sa.text("UPDATE gl.journal_entry SET posting_date = NULL, entry_date = NULL WHERE journal_entry_id = :j"),
            {"j": jid},
        )
    specs = journal_specs(engine)
    receipt, transitions = run_importer(engine, env, specs, CUTOFF)
    by_table = {r.destination_table: r for r in receipt.reports}
    journals = by_table["mod_accounting.journal_entries"]
    assert journals.history_cutoff_undated == 1 and journals.read == 0
    assert journals.history_cutoff_unit_refused == 0 and journals.history_cutoff_straddle_excluded == 0
    assert_census_balanced(receipt)
    assert not receipt.complete  # the undated refusal is a named row exception
    checks = real_ledger_checks(engine, receipt, transitions, specs)
    assert checks["cutoff_census_balanced"] is True and checks["ledger_reports_complete"] is False
    assert lc.ledger_complete(checks) is False


@pytest.mark.parametrize("status", ["APPROVED", "SUBMITTED"])
def test_dr11a_a_legacy_approved_journal_with_no_posted_lines_is_allow_listed_but_one_with_lines_refuses(
    engine, legacy, status
):
    """F1: the transition allow-list on a real run. APPROVED/SUBMITTED has no module status, so the journal stays
    DRAFT as a transition exception; it is tolerated only when the legacy snapshot shows no posted ledger line."""
    env = world(engine)
    seed_legacy(engine, env)
    jid = uuid4()
    post_legacy(
        engine, env, jid, date(2026, 2, 2), [("1000", "4", "0"), ("2000", "0", "4")],
        number="JE-approved", status=status, ledger=False,
    )  # fmt: skip
    specs = journal_specs(engine)
    receipt, transitions = run_importer(engine, env, specs, CUTOFF)
    assert_census_balanced(receipt)
    exceptions = [e for t in transitions for e in t.exceptions]
    assert [(e.source_key, e.column, e.reason) for e in exceptions] == [
        (str(jid), "status", lc.NO_MODULE_STATUS_REASON.format(status=status))
    ]
    assert lc.allowlisted_journal_keys(transitions) == {str(jid)}
    checks = real_ledger_checks(engine, receipt, transitions, specs)
    assert checks["ledger_transition_exceptions_zero"] is True and lc.ledger_complete(checks), checks
    # the same journal WITH a posted legacy ledger line: not allowed (a data fault with no remedy path in code)
    with engine.begin() as c:
        line = c.execute(
            sa.text(
                "SELECT journal_line_id FROM (SELECT line_id AS journal_line_id FROM gl.journal_entry_line WHERE journal_entry_id = :j LIMIT 1) s"
            ),
            {"j": jid},
        ).scalar_one()
        c.execute(
            sa.text(
                "INSERT INTO gl.posted_ledger_line VALUES (:id, :o, :j, :l, :p, :a, '1000', :d, :d, 'x', 'NGN', 4, 0, 4, 0, 1, "
                "'JOURNAL', :j, 'legacy-user', :at)"
            ),
            {"id": uuid4(), "o": env.tenant_id, "j": jid, "l": line, "p": env.periods[1], "a": env.accounts["1000"],
             "d": date(2026, 2, 2), "at": NOW},
        )  # fmt: skip
    proven = cli._journals_without_legacy_posted_lines(engine, ["gl"], specs, {str(jid)})
    assert proven == set()  # the proof sees the line
    refusing, allowed = lc.ledger_transition_exceptions_remaining(transitions, proven)
    assert (refusing, allowed) == (1, 0)
    assert real_ledger_checks(engine, receipt, transitions, specs)["ledger_transition_exceptions_zero"] is False


def test_recompute_refuses_a_null_dated_legacy_ledger_line_instead_of_omitting_it(engine, legacy):
    env = world(engine)
    post_legacy(engine, env, uuid4(), NEXT_DAY, [("1000", "10", "0"), ("2000", "0", "10")], number="JE-x")
    with engine.begin() as c:
        c.execute(
            sa.text(
                "UPDATE gl.posted_ledger_line SET posting_date = NULL WHERE ctid = (SELECT min(ctid) FROM gl.posted_ledger_line)"
            )
        )
    with engine.connect() as legacy_conn, Session(engine) as db:
        with pytest.raises(Exception, match="legacy_ledger_line_undated"):
            legacy_ledger.recompute(legacy_conn, db, env.tenant_id, opening_as_of=CUTOFF)


def test_a_reversal_of_an_e15_or_e39_journal_lands_with_the_link_empty_and_is_not_an_exception(engine, legacy):
    env = world(engine)
    s1, _s2 = seed_straddlers(engine, env)
    unbalanced = uuid4()
    post_legacy(engine, env, unbalanced, NEXT_DAY, [("1000", "7.000001", "0"), ("2000", "0", "7")], number="JE-UNB")
    reversals = {}
    for name, target in (("r_e39", s1), ("r_e15", unbalanced)):
        reversals[name] = uuid4()
        post_legacy(
            engine,
            env,
            reversals[name],
            date(2026, 4, 1),
            [("2000", "4", "0"), ("1000", "0", "4")],
            number=f"JE-{name}",
            reverses=target,
        )
    specs = journal_specs(engine)
    receipt, transitions = run_importer(engine, env, specs, CUTOFF)
    assert receipt.complete and all(not t.exceptions for t in transitions)
    assert_census_balanced(receipt)
    assert lc.ledger_complete(real_ledger_checks(engine, receipt, transitions, specs))
    journals = {r.destination_table: r for r in receipt.reports}["mod_accounting.journal_entries"]
    assert sorted(journals.history_cutoff_reversal_targets) == sorted(
        [(str(reversals["r_e39"]), str(s1)), (str(reversals["r_e15"]), str(unbalanced))]
    )
    with Session(engine) as db:
        links = list(
            db.scalars(sa.select(JournalEntry.reverses_journal_id).where(JournalEntry.tenant_id == env.tenant_id))
        )
    assert links == [None, None]


def test_the_unbalanced_journals_get_their_own_private_side_file_in_the_straddlers_shape(engine, legacy, tmp_path):
    """E15: `<receipt>.subkobo.json` carries the full ledger lines (enough for B-14 to re-post them exactly); the
    evidence sha is the SHARED `unit_evidence_sha`; the straddlers file keeps its shape."""
    import hashlib
    import json

    env = world(engine)
    s1, _s2 = seed_straddlers(engine, env)
    jid = uuid4()
    post_legacy(engine, env, jid, NEXT_DAY, [("1000", "10.000001", "0"), ("2000", "0", "10")], number="JE-subkobo")
    args = type("A", (), {"history_cutoff": "2025-12-31", "receipt": str(tmp_path / "receipt.json")})()
    _cutoff, section = cli._history_cutoff(args, journal_specs(engine), engine, ["gl"])
    side = tmp_path / "receipt.json.subkobo.json"
    assert (side.stat().st_mode & 0o777) == 0o600
    assert hashlib.sha256(side.read_bytes()).hexdigest() == section["subkobo"]["side_file_sha256"]
    body = json.loads(side.read_text())
    assert set(body) == {"history_cutoff", "class", "reason", "journals"}
    assert (body["history_cutoff"], body["class"], body["reason"]) == ("2025-12-31", "E15", "unbalanced_journal_unit")
    (unit,) = body["journals"]
    assert unit["journal"] == str(jid) and unit["type"] == "UNBALANCED" and unit["net"] == "0.000001"
    assert set(unit) == {
        "class", "reason", "journal", "type", "legacy_status", "journal_date", "source_module", "source_document_type",
        "source_document_id", "currency", "post_net", "net", "evidence_sha256", "lines",
    }  # fmt: skip
    assert len(unit["lines"]) == 2 and {row["debit"] for row in unit["lines"]} == {"10.000001", "0"}
    assert set(unit["lines"][0]) == {
        "ledger_line_id", "journal_line_id", "account_id", "account_code", "posting_date", "debit", "credit",
        "original_currency",
    }  # fmt: skip
    assert unit["evidence_sha256"] == history_cutoff.unit_evidence_sha(unit["lines"])
    assert section["subkobo"]["journals"] == [str(jid)]
    assert section["straddlers"]["journals"] == sorted(
        j["journal"] for j in json.loads((tmp_path / "receipt.json.straddlers.json").read_text())["journals"]
    )
    assert section["subkobo"]["count"] == 1 and section["subkobo"]["sum_net"] == "0.000001"
    # the straddlers file is untouched by the E15 work: only the straddlers, same keys, same shared sha
    strad = json.loads((tmp_path / "receipt.json.straddlers.json").read_text())
    assert len(strad["journals"]) == 2 and str(s1) in {j["journal"] for j in strad["journals"]}
    assert all(j["evidence_sha256"] == history_cutoff.unit_evidence_sha(j["lines"]) for j in strad["journals"])
    assert all("net" not in j for j in strad["journals"])


def _real_receipt_and_side_files(engine, env, tmp_path):
    """#74's REAL side files and receipt census from a seeded legacy schema (no hand-written JSON)."""
    import json

    args = type("A", (), {"history_cutoff": "2025-12-31", "receipt": str(tmp_path / "receipt.json")})()
    _cutoff, section = cli._history_cutoff(args, journal_specs(engine), engine, ["gl"])
    receipt = {
        "kind": "execute",
        "dry_run": False,
        "complete": False,
        **ledger_receipt_fields(),
        "history_cutoff": section["history_cutoff"],
        "history_cutoff_census": section,
    }
    receipt_path = tmp_path / "import-receipt.json"
    receipt_path.write_text(json.dumps(receipt, sort_keys=True))
    return (
        receipt,
        receipt_path,
        tmp_path / "receipt.json.subkobo.json",
        tmp_path / "receipt.json.straddlers.json",
        section,
    )


def _seed_units(engine, env):
    """One S2 straddler (journal in the closed year, all lines after the cutoff: S_j = 0, the real shape) and one E15."""
    s2, unbalanced = uuid4(), uuid4()
    post_legacy(engine, env, s2, date(2025, 12, 20), [("1400", "5", "0"), ("2000", "0", "5")], number="JE-S2")
    with engine.begin() as c:
        c.execute(
            sa.text("UPDATE gl.posted_ledger_line SET posting_date = :d WHERE journal_entry_id = :j"),
            {"d": date(2026, 3, 13), "j": s2},
        )
    post_legacy(
        engine, env, unbalanced, date(2026, 4, 18), [("1000", "7.000001", "0"), ("2000", "0", "7")], number="JE-UNB"
    )
    return s2, unbalanced


def test_cross_pr_b9rs_parsers_accept_this_prs_real_subkobo_and_straddlers_output(engine, legacy, tmp_path):
    """#74's real E15 and E39 files through #73's `units.bind_and_parse`; a tampered line refuses."""
    from erp_v2.migration_ledger import units
    from erp_v2.migration_ledger.common import LedgerRefused

    env = world(engine)
    s2, unbalanced = _seed_units(engine, env)
    receipt, _rp, subkobo_path, straddlers_path, section = _real_receipt_and_side_files(engine, env, tmp_path)
    import json

    with Session(engine) as db:
        codes = legacy_ledger.account_codes(db, env.tenant_id)
    codes = {str(account_id): code for account_id, code in codes.items()}
    e15_raw = json.loads(subkobo_path.read_text())
    e39_raw = json.loads(straddlers_path.read_text())
    (e15,) = units.bind_and_parse("E15", e15_raw, section["subkobo"]["side_file_sha256"], receipt, CUTOFF, codes)
    (e39,) = units.bind_and_parse("E39", e39_raw, section["straddlers"]["side_file_sha256"], receipt, CUTOFF, codes)
    assert e15.journal_id == str(unbalanced) and e39.journal_id == str(s2)
    assert e15.evidence_sha256 == history_cutoff.unit_evidence_sha(e15_raw["journals"][0]["lines"])
    e39_raw["journals"][0]["lines"][0]["debit"] = "99"
    with pytest.raises(LedgerRefused) as exc:
        units.bind_and_parse("E39", e39_raw, section["straddlers"]["side_file_sha256"], receipt, CUTOFF, codes)
    assert exc.value.code == "evidence_sha_mismatch"


def test_bridge_report_build_wires_the_real_receipt_and_side_files(engine, legacy, tmp_path, monkeypatch):
    """`bridge_report build --import-receipt-sha256 --subkobo-side-file --straddlers-side-file` against #74's real
    receipt and side files, a posted B-9 opening and the real importer's v2 ledger (architect gate before the first
    rehearsal bridge build)."""
    import hashlib
    import json

    from erp_v2.migration_ledger import bridge_report

    env = world(engine)
    seed_legacy(engine, env)
    _seed_units(engine, env)
    _receipt, receipt_path, subkobo_path, straddlers_path, _section = _real_receipt_and_side_files(
        engine, env, tmp_path
    )
    run_importer(engine, env, journal_specs(engine), CUTOFF)  # v2 now holds the post-cutoff, non-refused journals
    post_opening_from_legacy(engine, env)

    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "version": 1,
                "tenant_id": str(env.tenant_id),
                "evidence_ref": "FIN-B13-1",
                "requester_party_id": str(env.parties["requester"]),
                "approver_party_id": str(env.parties["approver"]),
            }
        )
    )
    inputs = tmp_path / "inputs.json"
    inputs.write_text(
        json.dumps({"version": 1, "snapshot_sha256": "a" * 64, "rounding_account_code": "6900", "items": []})
    )
    url = engine.url.render_as_string(hide_password=False)

    def build(*extra, receipt_out):
        monkeypatch.setenv("MIGRATION_DATABASE_URL", url)
        monkeypatch.setenv("LEGACY_DATABASE_URL", url)
        monkeypatch.delenv("DATABASE_URL", raising=False)
        argv = [
            "build", "--spec", str(spec), "--inputs", str(inputs), "--operator-ref", "operator-a",
            "--receipt", str(receipt_out), *extra,
        ]  # fmt: skip
        rc = bridge_report.main(argv)
        return rc, json.loads(receipt_out.read_text())

    receipt_sha = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
    wired = [
        "--import-receipt", str(receipt_path), "--import-receipt-sha256", receipt_sha,
        "--subkobo-side-file", str(subkobo_path), "--straddlers-side-file", str(straddlers_path),
    ]  # fmt: skip
    rc, out = build(*wired, receipt_out=tmp_path / "bridge-ok.json")
    assert out.get("refusal") is None, out
    assert out["mode"] == "build" and out["applied"] is False
    # the unit items came from the side files: a refused-unit set bound to the receipt, nothing from the operator
    # E39: 2 line cells (1400, 2000); E15: 2 line cells + 1 residue item. Two refs bridged, all from the side files.
    assert out["partition"]["items_by_bucket"]["transform"] == 5 and out["partition"]["bridged_refs"] == 2
    # a wrong receipt sha, a side file not bound to the receipt, and operator-supplied unit items all refuse
    rc, out = build(*wired[:3], "0" * 64, *wired[4:], receipt_out=tmp_path / "bridge-bad-sha.json")
    assert rc == 2 and out["refusal"] == "input_sha_mismatch"
    rc, out = build(
        "--import-receipt", str(receipt_path), "--import-receipt-sha256", receipt_sha,
        "--subkobo-side-file", str(straddlers_path),  # the E39 file offered as the E15 one
        receipt_out=tmp_path / "bridge-swapped.json",
    )  # fmt: skip
    assert rc == 2 and out["refusal"]
    rc, out = build("--subkobo-side-file", str(subkobo_path), receipt_out=tmp_path / "bridge-unbound.json")
    assert rc == 2 and out["refusal"] == "unit_binding_required"
