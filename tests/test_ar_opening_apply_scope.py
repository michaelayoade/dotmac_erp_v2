"""PM14 ERP-1: the AR opening apply wraps its WHOLE partition loop in billing's `opening_apply_scope()`.

No database: every billing call is replaced by a recorder, so this runs wherever `dotmac_billing` imports (hosted CI).

Validity against the pin. `opening_apply_scope` exists from dotmac-billing 0.1.0a17 (Starter PR #1234, main
45ee78cd); the pinned a16 lacks it. The seam is the module attribute
`dotmac_billing.opening_queries.opening_apply_scope`, which the CLI looks up at call time. The first four tests replace
it (`raising=False`) with a recording scope, so they are valid on a16 AND after the repin. The last two exercise the
REAL scope and are skipped on a16; they become real with the a17 repin commit, which is also the commit that lands the
CLI change (no compatibility shim: on a16 the apply path itself raises AttributeError, by design, until the repin).

The seal stays OUTSIDE the scope (billing's gate times the loop under the scope and the seal separately).
"""

from __future__ import annotations

from datetime import UTC, datetime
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
HAS_SCOPE = hasattr(opening_queries, "opening_apply_scope")
NEEDS_A17 = "needs dotmac-billing >= 0.1.0a17 (opening_apply_scope); real after the repin"


class RecordingScope:
    """Stands in for `opening_apply_scope()`: counts entries, records how it exited, and 'cleans up' in `finally`."""

    def __init__(self, events: list):
        self.events = events
        self.entered = 0
        self.exits: list[type | None] = []
        self.active = False
        self.cleaned = False

    def __call__(self):
        scope = self

        class _Ctx:
            def __enter__(self_inner):
                scope.entered += 1
                scope.active = True
                scope.events.append("scope_enter")

            def __exit__(self_inner, exc_type, exc, tb):
                scope.exits.append(exc_type)
                scope.active = False
                scope.cleaned = True  # the real scope resets its ContextVars in `finally`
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
    def __init__(self, monkeypatch, fail_on: str | None = None):
        self.events: list = []
        self.scope = RecordingScope(self.events)
        self.fail_on = fail_on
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
            command=lambda partition, **kw: SimpleNamespace(partition=partition),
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
        return SimpleNamespace(
            receipt_id=uuid5(NAMESPACE_URL, f"r:{key}"),
            billing_account_id=command.partition.account_id,
            posting_group_id=uuid5(NAMESPACE_URL, f"g:{key}"),
        )

    def _seal(self, db, *, scope, command, authority):
        self.seal_saw_scope_active = self.scope.active
        self.events.append("seal")
        return SimpleNamespace(population_digest="00" * 32, population_count=len(KEYS))

    def apply(self):
        digests = {str(p.account_id): "dd" * 32 for p in self.partitions}
        plan = {
            "plan_sha256": cli.plan_sha256(FINGERPRINT, digests, [], "on", ""),
            "census_sha256": CENSUS,
            "manifest_fingerprint": FINGERPRINT,
            "preview_ok": True,
            "variances": [],
            "dual_control": "on",
            "command_digests": digests,
            "gl_attribution_sha256": "",
        }
        plan["plan_sha256"] = cli.plan_sha256(FINGERPRINT, digests, [], "on", "")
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


@pytest.mark.skipif(not HAS_SCOPE, reason=NEEDS_A17)
def test_real_scope_holds_billing_state_during_the_loop_and_drops_it_on_success(monkeypatch) -> None:
    real = opening_queries.opening_apply_scope
    s = Seams(monkeypatch)
    monkeypatch.setattr(opening_queries, "opening_apply_scope", real)
    seen: list = []
    original = s._import

    def watching_import(db, *, scope, command, authority):
        seen.append(opening_queries._DECODED.get() is not None)  # billing's per-run decode cache is live
        return original(db, scope=scope, command=command, authority=authority)

    monkeypatch.setattr(opening_lane, "import_opening_lane_partition", watching_import)
    s.apply()
    assert seen == [True, True, True]
    assert opening_queries._DECODED.get() is None  # dropped on exit


@pytest.mark.skipif(not HAS_SCOPE, reason=NEEDS_A17)
def test_real_scope_drops_billing_state_when_a_partition_raises(monkeypatch) -> None:
    real = opening_queries.opening_apply_scope
    s = Seams(monkeypatch, fail_on="p2")
    monkeypatch.setattr(opening_queries, "opening_apply_scope", real)
    with pytest.raises(cli.OperatorRefusal):
        s.apply()
    assert opening_queries._DECODED.get() is None
    assert "seal" not in s.events
