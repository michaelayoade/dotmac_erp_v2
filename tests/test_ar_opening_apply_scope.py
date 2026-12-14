"""The AR opening apply wraps its WHOLE partition loop in billing's `opening_apply_scope()`.

No database: every billing call is replaced by a recorder, so this runs wherever `dotmac_billing` imports (hosted CI).

`opening_apply_scope` exists from dotmac-billing 0.1.0a17 (Starter PR #1234, main 45ee78cd); a16 lacks it. Version
handling is explicit, never a bare feature flag:
- installed >= a17: the API MUST exist (`test_the_installed_billing_version_and_the_api_agree` fails loudly otherwise),
  the whole file runs, and the lifecycle tests delegate to the REAL scope while observing it publicly;
- installed < a17 (the a16 pin): the seam `dotmac_billing.opening_queries.opening_apply_scope` is replaced
  (`raising=False`) by a recording scope, so the lifecycle tests are valid now; the apply must REFUSE
  (`billing_opening_apply_scope_unavailable`) before any write (`test_on_a16_the_apply_refuses_before_any_write`).
The CLI change lands together with the a17 repin; there is no compatibility shim.

The seal stays OUTSIDE the scope (billing's gate times the loop under the scope and the seal separately).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from importlib.metadata import version as installed_version
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
from dotmac_billing import opening_lane, opening_queries, opening_window_contracts

from erp_v2.importer import ar_opening_cli as cli
from erp_v2.importer import ar_opening_role as role_guard

TENANT = UUID("00000000-0000-0000-0000-0000000000aa")
APPROVED = "ab" * 32
FINGERPRINT = "cd" * 32
CENSUS = "ef" * 32
WINDOW_ID = uuid5(NAMESPACE_URL, f"erp-ar-opening-window:{APPROVED}")
KEYS = ("p1", "p2", "p3")


def _release_key(text: str) -> tuple[int, int, int, float]:
    """`0.1.0a17` -> (0, 1, 0, 17); a final release sorts after every alpha. No `packaging` dependency."""
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:a(\d+))?", text)
    assert m, f"unparseable dotmac-billing version {text!r}"
    return (int(m[1]), int(m[2]), int(m[3]), float(m[4]) if m[4] else float("inf"))


BILLING_VERSION = installed_version("dotmac-billing")
IS_A17_OR_LATER = _release_key(BILLING_VERSION) >= _release_key("0.1.0a17")
ON_A17 = pytest.mark.skipif(not IS_A17_OR_LATER, reason=f"dotmac-billing {BILLING_VERSION} < 0.1.0a17 (a16 pin)")
ON_A16 = pytest.mark.skipif(IS_A17_OR_LATER, reason=f"dotmac-billing {BILLING_VERSION} >= 0.1.0a17")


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
    def __init__(self, engine):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def begin(self):
        return self

    def execute(self, *args, **kwargs):
        return None

    def scalar(self, *args, **kwargs):
        return "operator"

    def connection(self):
        return None


class Seams:
    def __init__(self, monkeypatch, fail_on: str | None = None, real_scope=None):
        self.events: list = []
        self.scope = RecordingScope(self.events, real_scope)
        self.fail_on = fail_on
        self.applied: dict[str, int] = {}  # idempotency key -> times billing really applied it (replays do not count)
        self.seals = 0
        self.calls: list[str] = []  # every key the CLI presented to billing, in order
        self.seal_saw_scope_active: bool | None = None
        window = SimpleNamespace(window_id=WINDOW_ID, manifest_fingerprint=FINGERPRINT, dual_control="on", scope=None)
        self.partitions = [
            SimpleNamespace(source_account_key=k, currency="NGN", account_id=uuid5(NAMESPACE_URL, k)) for k in KEYS
        ]
        self.assembly = SimpleNamespace(
            scope=SimpleNamespace(tenant_id=TENANT),
            census=SimpleNamespace(sha256=CENSUS, snapshot_sha256="11" * 32),
            fingerprint=lambda: FINGERPRINT,
            manifest=lambda: SimpleNamespace(),
            partitions=lambda: list(self.partitions),
            command=lambda partition, **kw: SimpleNamespace(partition=partition, idempotency_key=kw["idempotency_key"]),
        )
        import dotmac_billing

        mp = monkeypatch
        mp.setattr(cli, "Session", FakeSession)
        mp.setattr(role_guard, "preflight", lambda *a, **k: None)
        mp.setattr(cli, "manifest_variances", lambda manifest: [])
        mp.setattr(cli, "t1_credit_by_currency", lambda manifest: {})
        mp.setattr(cli, "_cash_lot_split", lambda manifest: {})
        mp.setattr(dotmac_billing, "get_opening_window", lambda db, scope: window)
        mp.setattr(dotmac_billing, "get_opening_cash_target", lambda db, scope, billing_account_id: None)
        mp.setattr(dotmac_billing, "get_opening_window_admissions", lambda db, scope: [])
        mp.setattr(dotmac_billing, "opening_account_command_digest_v2", lambda command: "dd" * 32)
        mp.setattr(opening_window_contracts, "SealOpeningWindowV1", lambda **kw: SimpleNamespace(**kw))
        mp.setattr(opening_lane, "import_opening_lane_partition", self._import)
        mp.setattr(opening_lane, "seal_opening_lane", self._seal)
        mp.setattr(opening_queries, "opening_apply_scope", self.scope, raising=False)  # the a16/a17 seam

    def _import(self, db, *, scope, command, authority):
        key = command.partition.source_account_key
        self.events.append(f"import:{key}")
        if key == self.fail_on:
            raise RuntimeError("synthetic partition failure")
        self.calls.append(command.idempotency_key)
        # Billing's idempotency contract: a repeated key replays the stored receipt, it never applies twice.
        self.applied[command.idempotency_key] = 1
        return SimpleNamespace(
            receipt_id=uuid5(NAMESPACE_URL, f"r:{key}"),
            billing_account_id=command.partition.account_id,
            posting_group_id=uuid5(NAMESPACE_URL, f"g:{key}"),
        )

    def _seal(self, db, *, scope, command, authority):
        self.seal_saw_scope_active = self.scope.active
        self.events.append("seal")
        self.seals += 1
        return SimpleNamespace(population_digest="00" * 32, population_count=len(KEYS))

    def apply(self):
        digests = {str(p.account_id): "dd" * 32 for p in self.partitions}
        plan = {
            "plan_sha256": cli.plan_sha256(FINGERPRINT, digests, [], "on", ""),  # computed once, here
            "census_sha256": CENSUS,
            "manifest_fingerprint": FINGERPRINT,
            "preview_ok": True,
            "variances": [],
            "dual_control": "on",
            "command_digests": digests,
            "gl_attribution_sha256": "",
        }
        return cli.apply_opening(
            object(),
            assembly=self.assembly,
            authority=SimpleNamespace(migration_authority_ref="ref", expected_dual_control="on"),
            plan=plan,
            approved_plan_sha256=plan["plan_sha256"],
            occurred_at=datetime(2026, 12, 14, tzinfo=UTC),
            applied_by="tester",
            coupled_watermark="fence",
            dual_control=True,
            env={"ERP_AR_OPENING_APPLY": "1"},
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
    """Loud, not silent: at >= a17 the API must exist (a missing one fails here); below it the API must be absent."""
    assert hasattr(opening_queries, "opening_apply_scope") is IS_A17_OR_LATER, BILLING_VERSION


def _real_scope(monkeypatch):
    """The genuine billing scope, captured before `Seams` replaces the module attribute with the recording wrapper."""
    return opening_queries.opening_apply_scope


@ON_A17
def test_real_scope_lifecycle_on_success_is_entered_once_and_exited_cleanly(monkeypatch) -> None:
    s = Seams(monkeypatch, real_scope=_real_scope(monkeypatch))
    receipt = s.apply()
    assert s.scope.entered == 1 and s.scope.exits == [None] and s.scope.cleaned and not s.scope.active
    assert s.scope.real is not None  # the real billing scope really ran
    assert s.events.index("seal") > s.events.index("scope_exit") and receipt["sealed"] is True


@ON_A17
def test_real_scope_lifecycle_on_a_partition_failure_exits_and_the_error_propagates(monkeypatch) -> None:
    s = Seams(monkeypatch, fail_on="p2", real_scope=_real_scope(monkeypatch))
    with pytest.raises(cli.OperatorRefusal) as raised:
        s.apply()
    assert isinstance(raised.value.__cause__, RuntimeError)
    assert s.scope.exits == [RuntimeError] and s.scope.cleaned and "seal" not in s.events


@ON_A17
def test_real_scope_retry_after_failure_is_clean_without_double_apply_and_seals_once(monkeypatch) -> None:
    s = Seams(monkeypatch, fail_on="p2", real_scope=_real_scope(monkeypatch))
    with pytest.raises(cli.OperatorRefusal):
        s.apply()
    s.fail_on = None
    assert s.apply()["sealed"] is True
    assert s.scope.entered == 2 and s.scope.exits == [RuntimeError, None]
    assert s.seals == 1 and len(s.applied) == len(KEYS) and len(set(s.calls)) == len(KEYS)


@ON_A16
def test_on_a16_the_apply_refuses_before_any_write(monkeypatch) -> None:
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
    assert set(first_keys) <= set(s.applied) and len(s.applied) == len(KEYS)  # same idempotency key for p1: a replay
    assert all(count == 1 for count in s.applied.values())
    # p1 was presented twice with the IDENTICAL key (so billing replays it); every other key exactly once.
    assert s.calls.count(next(iter(first_keys))) == 2 and len(s.calls) == len(KEYS) + 2 - 1
    assert len(set(s.calls)) == len(KEYS)
    assert s.seals == 1 and receipt["sealed"] is True and s.events.count("seal") == 1
    assert s.events.index("seal") > len(s.events) - 3  # after the second scope exit
