"""ERP v2 receiver contract for Starter Sales `sales.accepted-quote.v1` (SOURCE ONLY).

State at ERP v2 499e5a43: `dotmac-sales==0.1.0a1` is composed (pyproject, uv.lock,
`assembly_modules`, migrations) but NO code consumes the accepted-quote event. There
is no delivery transport, no inbox handler and no commercial-order owner, so the
first durable ERP effect does not exist yet.

Repo convention for absent interfaces is `pytest.skip(reason)` (see the ERP_TEST_*
skips); the one static discoverability check below is a strict xfail so that the
day a receiver lands it turns into a hard failure and forces this file to be
completed. Nothing here imports an unreleased symbol, fakes a receiver, or
invents an ERP-local sales writer.

Shared scenario (identical to the Sub Thin design, CRM1-DESIGN.md sha256 c7e4f947):
tenant 00000000-0000-4000-8000-00000000d0d1, other tenant ...d0d2, quote
00000000-0000-4000-8000-0000000a0001, NGN, subject party/party-9 v3.
  line 1 "Dedicated internet" qty 2 @ 100.005 gross 200.01 disc 20.00 tax 13.50
         amount 193.51, catalogue_ref offer:dia:v4, pricing ref price:dia:2026-08-18
  line 2 "Installation" qty 1 @ 50 gross 50.00 disc 5.00 tax 3.38 amount 48.38,
         NO catalogue or pricing reference
  subtotal 250.01, discount 25.00, tax 16.88, total 241.89
event_id and accepted_snapshot_sha256 are captured from the released producer
(`accept_quote`); they are never typed in as constants.

First durable effect ERP should produce: one tenant-scoped COMMERCIAL ORDER INTAKE
(order header plus ordered lines carrying the Sales line_id, quantities, exact
decimals and refs) with a resolved customer, receipted atomically with the
kernel idempotency ledger. An accepted quote and a commercial order are separate
facts: the intake is NOT an invoice, journal or receivable. The order owner
(`dotmac-orders`, ADR-0030 5b) is not built; ERP must not create it locally.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

EVENT = "sales.accepted-quote.v1"
SRC = Path(__file__).resolve().parents[1] / "src" / "erp_v2"

# Files that legitimately mention Sales without receiving the event.
_COMPOSITION_ONLY = {"assembly_modules.py", "migrate.py", "migrations/env.py"}

_MISSING = (
    "pending interface: ERP v2 has no receiver for sales.accepted-quote.v1 "
    "(no DeliveryTransport/inbox handler, no commercial-order owner, no "
    "catalogue_ref->product mapping, no customer lookup by party reference) and "
    "no verified dotmac-sales release (not in module-release-verifications.json)"
)


def _receiver_sources() -> list[str]:
    hits = []
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC).as_posix()
        if rel in _COMPOSITION_ONLY:
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"accepted[-_.]quote|ACCEPTED_QUOTE_EVENT_V1", text):
            hits.append(rel)
    return hits


@pytest.mark.xfail(strict=True, reason=_MISSING)
def test_a_source_receiver_for_the_accepted_quote_event_exists():
    """Falsifies: 'ERP v2 consumes sales.accepted-quote.v1'. Static, no database."""
    assert _receiver_sources(), f"no module under src/erp_v2 handles {EVENT}"


# Behavioural contract. Each test names what it would falsify. Bodies stay empty
# until the receiver interface exists; fixtures must use the real producer.


@pytest.mark.skip(reason=_MISSING)
def test_first_delivery_creates_exactly_one_commercial_order_intake():
    """Deliver the producer-staged event once.

    Expect: exactly one order intake for (tenant, quote_id), two lines in
    position order with the exact decimals above, total NGN 241.89, one customer
    resolution for party-9, one kernel ledger receipt keyed by event_id whose
    fingerprint equals accepted_snapshot_sha256. Zero invoices, zero journal
    entries, zero receivables.
    Falsifies: a receiver that bills at acceptance, rounds amounts, or reorders lines.
    """


@pytest.mark.skip(reason=_MISSING)
def test_redelivery_of_same_identity_and_digest_is_a_noop():
    """Deliver the same event twice (also: commit then crash before ack, reclaim).

    Expect: second outcome is a replay; row counts identical to first delivery;
    still one order intake, one receipt; a rolled-back first attempt leaves no
    receipt and the retry produces the first-delivery counts.
    Falsifies: a second order/invoice/journal, or a success receipt without its effect.
    """


@pytest.mark.skip(reason=_MISSING)
def test_same_identity_with_changed_content_is_refused_visibly():
    """Same event_id with (a) stale digest and (b) consistently recomputed digest,
    and a new event_id for the same quote_id with a different digest.

    Expect: each is refused terminally and visibly (dead-lettered delivery / typed
    refusal), the original order and ledger fingerprint are unchanged, no new rows.
    Falsifies: process_once-style silent replay of altered content.
    """


@pytest.mark.skip(reason=_MISSING)
def test_another_tenant_sees_nothing_and_cannot_apply():
    """Deliver under TENANT, then read and replay as OTHER_TENANT (...d0d2).

    Expect: OTHER_TENANT reads no order, no customer, no receipt; a delivery whose
    payload tenant differs from the event tenant is refused with no rows in either.
    Falsifies: missing RLS/tenant predicate on the intake or its receipts.
    """


@pytest.mark.skip(reason=_MISSING)
def test_missing_mapping_holds_or_refuses_visibly_with_no_partial_effect():
    """Line 2 'Installation' has no catalogue_ref; party-9 has no customer link.

    Expect: the unmapped line is recorded as refused/held (never inferred from the
    text 'Installation'); an unresolved customer holds the whole intake; in either
    case no partial order, customer, invoice or journal row and no success receipt.
    A separate fully mapped fixture succeeds.
    Falsifies: invoice lines generated from guessed description text.
    """
