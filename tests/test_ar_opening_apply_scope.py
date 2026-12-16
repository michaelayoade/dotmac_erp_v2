"""The AR opening apply wraps its WHOLE partition loop in billing's `opening_apply_scope()`.

No database: every billing call is replaced by a recorder, so this runs wherever `dotmac_billing` imports (hosted CI).

Billing a17 must expose the real scope. Removing that API in one test simulates the older wheel
and proves the CLI still refuses before writing. All lifecycle cases run against the pinned wheel.

The seal stays OUTSIDE the scope (billing's gate times the loop under the scope and the seal separately).
"""

from __future__ import annotations

from datetime import UTC, datetime
from importlib.metadata import version as installed_version
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
from dotmac_billing import opening_lane, opening_queries, opening_window_contracts

from erp_v2.importer import ar_opening_cli as cli
from erp_v2.importer import ar_opening_pause as pause
from erp_v2.importer import ar_opening_role as role_guard

TENANT = UUID("00000000-0000-0000-0000-0000000000aa")
FINGERPRINT = "cd" * 32
CENSUS = "ef" * 32
KEYS = ("p1", "p2", "p3")


class KillSwitch(BaseException):
    """Stands in for SIGKILL/SIGINT: not an Exception, so nothing in the CLI's `except Exception` can absorb it."""


class RecordingScope:
    """Stands in for `opening_apply_scope()`: counts entries, records how it exited, and 'cleans up' in `finally`."""

    def __init__(self, events: list, inner=None):
        self.events = events
        self.inner = inner  # the REAL `opening_apply_scope` to delegate to (a17), observed but not replaced
        self.entered = 0
        self.exits: list[type | None] = []
        self.active = False
        self.cleaned = False
        self.real = None

    def __call__(self):
        scope = self

        class _Ctx:
            def __enter__(self_inner):
                scope.real = scope.inner() if scope.inner else None
                if scope.real is not None:
                    scope.real.__enter__()
                scope.entered += 1
                scope.active = True
                scope.events.append("scope_enter")

            def __exit__(self_inner, exc_type, exc, tb):
                scope.exits.append(exc_type)
                scope.active = False
                scope.cleaned = True  # the real scope resets its ContextVars in `finally`
                if scope.real is not None:
                    scope.real.__exit__(exc_type, exc, tb)  # the real one cleans up; a raise still propagates
                scope.events.append("scope_exit")
                return False

        return _Ctx()


class FakeSession:
    """A loop session COMMITS on a clean exit (the partition the importer last touched becomes a committed DB row);
    `seams.commit_error` raises AT that exit, as a deferred constraint or a lost connection would."""

    def __init__(self, seams):
        self.seams = seams

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        seams, key = self.seams, self.seams.current
        seams.current = None
        if key is None:
            return False
        if exc_type is not None:
            return False  # rolled back: nothing committed
        if key == "__hold__":  # a post-seal hold admission's transaction
            if seams.hold_commit_error is not None:
                raise seams.hold_commit_error
            account, receipt = seams.hold_pending
            seams.hold_admitted[account] = receipt
            if seams.hold_insert is not None:  # the evidence row commits WITH the admission, never alone
                seams.hold_evidence[account] = seams.hold_insert
            return False
        if key == "__seal__":  # the seal's own transaction
            if seams.seal_commit_error is not None:
                raise seams.seal_commit_error
            return False
        if seams.commit_error is not None and seams.commit_error[0] == key:
            raise seams.commit_error[1]
        seams.committed[str(seams.accounts[key])] = key
        return False

    def begin(self):
        return self

    def execute(self, statement=None, params=None, *args, **kwargs):
        if statement is not None and "erp_ar_opening_hold_admissions" in str(statement):
            self.seams.hold_insert = dict(params or {})  # the ERP evidence row, in the hold admission's transaction
        return None

    def scalar(self, *args, **kwargs):
        return "operator"

    def connection(self):
        return None


class Seams:
    def __init__(self, monkeypatch, fail_on: str | None = None, real_scope=None, keys=KEYS, dual="on", variances=None):
        self.variances = list(variances or [])  # sha-bound: feeds BOTH the plan sha and `plan()`
        self.keys = tuple(keys)
        self.dual = dual  # the window's dual_control: holds can only be sealed out under "off"
        self.current: str | None = None  # the partition whose transaction is open
        self.committed: dict[str, str] = {}  # billing account id -> partition key: the fake database's admissions
        self.commit_error: tuple[str, BaseException] | None = None
        self.seal_commit_error: BaseException | None = None  # raised AT the seal transaction's commit
        self.live_override: list = []  # functions that tamper with the live Billing rows
        self.f7: list[str] = []  # what the DB-only F7 check reports after the seal
        self.persist_override: dict[str, dict] = {}  # partition key -> the (conflicting) row an ON CONFLICT hit left
        self.last: dict[str, dict] = {}  # account id -> the row the importer's INSERT stands for
        # partition key -> (the REAL billing error class, its bare code) its import raises: an operational hold
        self.hold_on: dict[str, tuple[type, str]] = {}
        self.sealed_command = None  # the SealOpeningWindowV1 the CLI presented
        self.hold_admitted: dict[str, str] = {}  # account -> receipt: the fake database's post-seal hold admissions
        self.hold_pending: tuple[str, str] | None = None
        self.hold_commit_error: BaseException | None = None
        self.plan_extra: dict = {}
        self.hold_insert: dict | None = None  # the ERP hold-evidence INSERT of the open hold transaction
        self.hold_evidence: dict[str, dict] = {}  # account -> the evidence row the fake database COMMITTED
        self.hold_evidence_override: dict[str, dict] = {}  # account -> a conflicting row an ON CONFLICT hit left
        self.hold_calls: list = []
        self.kill_on: str | None = None  # raise a BaseException (a kill) while importing this partition
        self.events: list = []
        self.scope = RecordingScope(self.events, real_scope)
        self.fail_on = fail_on
        self.applied: dict[str, int] = {}  # idempotency key -> times billing really applied it (replays do not count)
        self.seals = 0
        self.calls: list[str] = []  # every key the CLI presented to billing, in order
        self.seal_saw_scope_active: bool | None = None
        self.partitions = [
            SimpleNamespace(source_account_key=k, currency="NGN", account_id=uuid5(NAMESPACE_URL, k)) for k in self.keys
        ]
        self.accounts = {p.source_account_key: p.account_id for p in self.partitions}
        self.digests = {str(p.account_id): "dd" * 32 for p in self.partitions}
        self.plan_hash = cli.plan_sha256(FINGERPRINT, self.digests, self.variances, self.dual, "")
        self.window = SimpleNamespace(
            window_id=uuid5(NAMESPACE_URL, f"erp-ar-opening-window:{self.plan_hash}"),
            manifest_fingerprint=FINGERPRINT,
            dual_control=self.dual,
            scope=None,
        )
        self.assembly = SimpleNamespace(
            scope=SimpleNamespace(tenant_id=TENANT),
            census=SimpleNamespace(sha256=CENSUS, snapshot_sha256="11" * 32),
            fingerprint=lambda: FINGERPRINT,
            manifest=lambda: SimpleNamespace(
                controls=[
                    SimpleNamespace(
                        partition=SimpleNamespace(source_account_key=p.source_account_key, currency=p.currency),
                        collectible_receivable_minor=1000 + i,
                        available_cash_credit_minor=10 + i,
                    )
                    for i, p in enumerate(self.partitions)
                ]
            ),
            partitions=lambda: list(self.partitions),
            command=lambda partition, **kw: SimpleNamespace(
                partition=partition, idempotency_key=kw.get("idempotency_key")
            ),
        )
        import dotmac_billing

        mp = monkeypatch
        mp.setattr(cli, "Session", lambda engine: FakeSession(self))
        mp.setattr(pause, "admission_rows", lambda db, tenant, window, plan: dict(self.persisted_rows(committed=True)))
        mp.setattr(pause, "count_admissions", lambda db, tenant, window, plan: len(self.committed))
        mp.setattr(pause, "persisted_admission", lambda db, tenant, account: self.persisted_for(account))
        mp.setattr(pause, "persisted_hold_evidence", lambda db, tenant, account: self.persisted_hold_for(account))
        mp.setattr(pause, "f7_problems", self.f7_check)
        mp.setattr(dotmac_billing, "get_opening_window_seal", lambda db, scope: object() if self.seals else None)
        mp.setattr(role_guard, "preflight", lambda *a, **k: None)
        mp.setattr(cli, "manifest_variances", lambda manifest: [])
        mp.setattr(cli, "t1_credit_by_currency", lambda manifest: {})
        mp.setattr(cli, "_cash_lot_split", lambda manifest: {})
        mp.setattr(dotmac_billing, "get_opening_window", lambda db, scope: self.window)
        mp.setattr(dotmac_billing, "get_opening_cash_target", lambda db, scope, billing_account_id: None)
        mp.setattr(dotmac_billing, "get_opening_window_admissions", lambda db, scope: self.live_rows())
        mp.setattr(dotmac_billing, "opening_account_command_digest_v2", lambda command: "dd" * 32)
        mp.setattr(opening_window_contracts, "SealOpeningWindowV1", lambda **kw: SimpleNamespace(**kw))
        mp.setattr(opening_lane, "import_opening_lane_partition", self._import)
        mp.setattr(opening_lane, "seal_opening_lane", self._seal)
        mp.setattr(opening_lane, "admit_held_opening_lane_partition", self._admit_hold)
        import dotmac_billing.opening_hold_contracts as hold_contracts

        mp.setattr(hold_contracts, "AdmitHeldOpeningAccountV2", lambda **kw: SimpleNamespace(**kw))
        mp.setattr(pause, "hold_state", lambda db, scope: self.hold_state())
        mp.setattr(opening_queries, "opening_apply_scope", self.scope)

    def live_rows(self):
        """The LIVE Billing admissions of what the fake database committed (what `get_opening_window_admissions`
        reads): one row per committed account with its receipt, the ERP idempotency key as request_identity, the
        digest, the scope and the window. `verify_committed` is NOT loosened: it must find exactly these."""
        out = []
        for account in self.committed:
            row = self.last[account]
            out.append(
                SimpleNamespace(
                    scope=self.assembly.scope,
                    window_id=self.window.window_id,
                    receipt_id=UUID(row["receipt_id"]),
                    billing_account_id=UUID(account),
                    request_identity=f"erp-ar-opening:{self.plan_hash[:16]}:{account}",
                    request_digest=row["command_digest"],
                )
            )
        for tamper in self.live_override:
            out = [tamper(x) for x in out]
        return tuple(out)

    def persisted_rows(self, committed: bool):
        return {a: self.last[a] for a in self.committed if a in self.last}

    def persisted_hold_for(self, account):
        """What `persisted_hold_evidence` reads back: a conflicting row if one is staged, else this transaction's own
        INSERT as the database would hold it (UUIDs as text)."""
        if str(account) in self.hold_evidence_override:
            return self.hold_evidence_override[str(account)]
        row = self.hold_insert
        if row is None or str(row.get("billing_account_id")) != str(account):
            return None
        return {k: (str(v) if isinstance(v, UUID) else v) for k, v in row.items() if k in pause.HOLD_EVIDENCE_COLUMNS}

    def persisted_for(self, account):
        key = self.committed.get(str(account)) or self.current
        return self.persist_override.get(key) or self.last.get(str(account))

    def _import(self, db, *, scope, command, authority):
        key = command.partition.source_account_key
        self.current = key
        self.events.append(f"import:{key}")
        if key == self.kill_on:
            raise KillSwitch()
        if key == self.fail_on:
            raise RuntimeError("synthetic partition failure")
        if key in self.hold_on:  # an operational hold: billing refuses this partition's import (real class, real code)
            error_class, code = self.hold_on[key]
            raise error_class(code, "synthetic operational hold")
        self.calls.append(command.idempotency_key)
        account = str(command.partition.account_id)
        self.last[account] = {
            "account": account,
            "receipt_id": str(uuid5(NAMESPACE_URL, f"r:{key}")),
            "command_digest": "dd" * 32,
            "window_id": str(self.window.window_id),
            "plan_sha256": self.plan_hash,
        }
        # Billing's idempotency contract: a repeated key replays the stored receipt, it never applies twice.
        self.applied[command.idempotency_key] = 1
        return SimpleNamespace(
            receipt_id=uuid5(NAMESPACE_URL, f"r:{key}"),
            billing_account_id=command.partition.account_id,
            posting_group_id=uuid5(NAMESPACE_URL, f"g:{key}"),
        )

    def _seal(self, db, *, scope, command, authority):
        self.current = "__seal__"
        self.seal_saw_scope_active = self.scope.active
        self.events.append("seal")
        self.seals += 1
        self.sealed_command = command
        return SimpleNamespace(population_digest="00" * 32, population_count=len(self.committed))

    def f7_check(self, *a, **k):
        """The DB-only F7 check as the fake database sees it: the configured problems plus the held items that are
        still unresolved (billing's hold admissions are a separate population from the originals)."""
        out = list(self.f7)
        if self.sealed_command is not None:
            state = self.hold_state()
            if state["listed"] - state["admitted"]:
                out.append(f"held_unresolved:{len(state['listed'] - state['admitted'])}")
        return out

    def hold_state(self):
        listed = {str(a) for a in self.sealed_command.held_account_ids} if self.sealed_command is not None else set()
        return {"listed": listed, "admitted": set(self.hold_admitted), "admissions": []}

    def _admit_hold(self, db, *, scope, command, authority):
        imported = command.import_command
        key = imported.partition.source_account_key
        self.current = "__hold__"
        self.hold_insert = None
        self.events.append(f"hold:{key}")
        self.hold_calls.append(command)
        account = str(imported.partition.account_id)
        receipt = uuid5(NAMESPACE_URL, f"hold-r:{key}")
        self.hold_pending = (account, str(receipt))
        return SimpleNamespace(
            receipt_id=receipt,
            billing_account_id=imported.partition.account_id,
            posting_group_id=uuid5(NAMESPACE_URL, key),
        )

    def plan(self):
        return {
            "plan_sha256": self.plan_hash,
            "census_sha256": CENSUS,
            "manifest_fingerprint": FINGERPRINT,
            "preview_ok": True,
            "variances": list(self.variances),
            "dual_control": self.dual,
            "command_digests": self.digests,
            "gl_attribution_sha256": "",
            **self.plan_extra,  # a test's own plan fields (a listed variance, `plan_ok`)
        }

    def admit(self, dispositions=None, maker_ref="maker-1", **extra):
        plan = self.plan()
        digest = "sha256:" + "ab" * 32
        if dispositions is None:
            dispositions = {
                a: {"disposition_ref": f"doc-{a[:4]}", "disposition_digest": digest}
                for a in self.sealed_command_holds()
            }
        return cli.admit_holds(
            object(),
            assembly=self.assembly,
            authority=SimpleNamespace(migration_authority_ref="ref", expected_dual_control="off"),
            plan=plan,
            approved_plan_sha256=plan["plan_sha256"],
            occurred_at=datetime(2026, 12, 14, tzinfo=UTC),
            dispositions=dispositions,
            maker_ref=maker_ref,
            env={"ERP_AR_OPENING_APPLY": "1"},
            **extra,
        )

    def sealed_command_holds(self):
        return sorted(str(a) for a in self.sealed_command.held_account_ids) if self.sealed_command else []

    def apply(self, **extra):
        plan = self.plan()
        return cli.apply_opening(
            object(),
            assembly=self.assembly,
            authority=SimpleNamespace(migration_authority_ref="ref", expected_dual_control=self.dual),
            plan=plan,
            approved_plan_sha256=plan["plan_sha256"],
            occurred_at=datetime(2026, 12, 14, tzinfo=UTC),
            applied_by="tester",
            coupled_watermark="fence",
            dual_control=self.dual == "on",
            env={"ERP_AR_OPENING_APPLY": "1"},
            **extra,
        )


def test_the_whole_partition_loop_runs_inside_exactly_one_scope_entry(monkeypatch) -> None:
    s = Seams(monkeypatch)
    s.apply()
    assert s.scope.entered == 1
    enter, leave = s.events.index("scope_enter"), s.events.index("scope_exit")
    assert s.events[enter + 1 : leave] == [f"import:{k}" for k in KEYS]  # every partition, nothing else, inside


def test_success_exits_the_scope_cleanly_and_cleans_up(monkeypatch) -> None:
    s = Seams(monkeypatch)
    receipt = s.apply()
    assert s.scope.exits == [None] and s.scope.cleaned and not s.scope.active
    assert receipt["sealed"] is True and [a["partition"] for a in receipt["admitted"]] == list(KEYS)


def test_a_failing_partition_still_exits_and_cleans_up_with_no_seal_and_the_error_propagates(monkeypatch) -> None:
    s = Seams(monkeypatch, fail_on="p2")
    with pytest.raises(cli.OperatorRefusal) as raised:
        s.apply()
    assert isinstance(raised.value.__cause__, RuntimeError)  # the partition's own error is what propagated
    assert raised.value.reason == "apply_failed:RuntimeError"
    assert s.scope.entered == 1 and s.scope.exits == [RuntimeError] and s.scope.cleaned and not s.scope.active
    assert "seal" not in s.events and s.events[-1] == "scope_exit"  # no partial seal, no partition after the failure
    assert "import:p3" not in s.events
    assert raised.value.receipt["sealed"] is False and [a["partition"] for a in raised.value.receipt["admitted"]] == [
        "p1"
    ]


def test_the_seal_runs_after_the_scope_has_exited_not_inside_it(monkeypatch) -> None:
    s = Seams(monkeypatch)
    s.apply()
    assert s.events.index("seal") > s.events.index("scope_exit")
    assert s.seal_saw_scope_active is False
    assert s.events.count("seal") == 1


def test_the_installed_billing_version_and_the_api_agree() -> None:
    assert installed_version("dotmac-billing") == "0.1.0a18"
    assert callable(opening_queries.opening_apply_scope)


def test_existing_window_for_a_different_plan_still_refuses_before_import(monkeypatch) -> None:
    s = Seams(monkeypatch)
    s.window.window_id = uuid5(NAMESPACE_URL, "erp-ar-opening-window:" + "ab" * 32)
    with pytest.raises(cli.OperatorRefusal, match="existing_window_differs"):
        s.apply()
    assert s.events == [] and s.calls == [] and s.seals == 0


def _real_scope(monkeypatch):
    """The genuine billing scope, captured before `Seams` replaces the module attribute with the recording wrapper."""
    return opening_queries.opening_apply_scope


def test_real_scope_lifecycle_on_success_is_entered_once_and_exited_cleanly(monkeypatch) -> None:
    s = Seams(monkeypatch, real_scope=_real_scope(monkeypatch))
    receipt = s.apply()
    assert s.scope.entered == 1 and s.scope.exits == [None] and s.scope.cleaned and not s.scope.active
    assert s.scope.real is not None  # the real billing scope really ran
    assert s.events.index("seal") > s.events.index("scope_exit") and receipt["sealed"] is True


def test_real_scope_lifecycle_on_a_partition_failure_exits_and_the_error_propagates(monkeypatch) -> None:
    s = Seams(monkeypatch, fail_on="p2", real_scope=_real_scope(monkeypatch))
    with pytest.raises(cli.OperatorRefusal) as raised:
        s.apply()
    assert isinstance(raised.value.__cause__, RuntimeError)
    assert s.scope.exits == [RuntimeError] and s.scope.cleaned and "seal" not in s.events


def test_real_scope_retry_after_failure_is_clean_without_double_apply_and_seals_once(monkeypatch) -> None:
    s = Seams(monkeypatch, fail_on="p2", real_scope=_real_scope(monkeypatch))
    with pytest.raises(cli.OperatorRefusal):
        s.apply()
    s.fail_on = None
    assert s.apply()["sealed"] is True
    assert s.scope.entered == 2 and s.scope.exits == [RuntimeError, None]
    assert s.seals == 1 and len(s.applied) == len(KEYS) and len(set(s.calls)) == len(KEYS)


def test_missing_scope_refuses_before_any_write(monkeypatch) -> None:
    s = Seams(monkeypatch)
    monkeypatch.delattr(opening_queries, "opening_apply_scope", raising=False)  # a16: the API is absent
    with pytest.raises(cli.OperatorRefusal) as raised:
        s.apply()
    assert raised.value.reason == "billing_opening_apply_scope_unavailable"
    assert s.events == [] and s.calls == [] and s.seals == 0  # nothing imported, sealed or scoped
    assert raised.value.receipt["admitted"] == [] and raised.value.receipt["sealed"] is False


def test_retry_after_a_mid_loop_failure_starts_a_clean_scope_does_not_double_apply_and_seals_once(monkeypatch) -> None:
    s = Seams(monkeypatch, fail_on="p2")
    with pytest.raises(cli.OperatorRefusal):
        s.apply()
    assert s.scope.cleaned and not s.scope.active and s.seals == 0
    first_keys = dict(s.applied)
    assert len(first_keys) == 1  # only p1 was applied before the failure

    s.fail_on = None  # the operator re-runs the same approved plan
    receipt = s.apply()
    assert s.scope.entered == 2 and s.scope.exits == [RuntimeError, None]  # a second, fresh entry; first one was closed
    assert s.events.index("scope_enter", s.events.index("scope_exit") + 1) > s.events.index("scope_exit")
    assert set(first_keys) <= set(s.applied) and len(s.applied) == len(KEYS)  # p1's key was used once
    assert all(count == 1 for count in s.applied.values())
    # p1 was committed and verified against the live Billing admission: SKIPPED, never presented again (a rebuilt
    # command is refused by real a17 as a different request on the same key). Every key is presented exactly once.
    assert s.calls.count(next(iter(first_keys))) == 1 and len(s.calls) == len(KEYS)
    assert receipt["skipped_admitted"] == 1 and [a["partition"] for a in receipt["admitted"]] == ["p2", "p3"]
    assert len(set(s.calls)) == len(KEYS)
    assert s.seals == 1 and receipt["sealed"] is True and s.events.count("seal") == 1
    assert s.events.index("seal") > len(s.events) - 3  # after the second scope exit
