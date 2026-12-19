"""Asset disposals: approved or not, decided from v1's own approval columns (design c0-status-words 6).

v1 keeps a disposal row from the moment it is requested; only approval retires the asset. Writing ``completed`` on
every row (the old constant) would show an unapproved disposal as done while the asset is still in use. So:

* approved (``approved_by_user_id`` and ``approved_at`` both present) -> ``completed``, with v1's disposal date as the
  date of disposal;
* not approved (both empty) -> ``requested``, with NO date of disposal;
* exactly one of the two present -> refused, ``disposal_approval_incomplete`` (v1 never writes half an approval);
* an empty reason -> refused, ``disposal_reason_missing`` (v2 requires one);
* two or more requests that would both be open for one asset -> all refused, ``disposal_open_request_duplicate``
  (v2 allows one open disposal per asset, and choosing one would be a guess).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from typing import Any, Final

import sqlalchemy as sa

MAP_NAME: Final = "asset_disposal_basis"
REASON_APPROVAL: Final = "disposal_approval_incomplete"
REASON_REASON: Final = "disposal_reason_missing"
REASON_DUPLICATE: Final = "disposal_open_request_duplicate"
REASON_REQUEST_DATE: Final = "disposal_request_date_missing"


def _day(value: Any) -> date | None:
    """The calendar date of a v1 timestamp or date (text read as ISO 8601); None when there is none."""

    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).date() if len(value) > 10 else date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _key(value: Any) -> Any:
    return value.hex if hasattr(value, "hex") and not isinstance(value, bytes | str) else value


def basis(source: sa.Connection) -> dict[Any, dict[str, Any]]:
    """Per v1 disposal: its v2 ``status`` and ``disposed_on``, or a named refusal."""

    rows = source.execute(
        sa.text(
            "SELECT disposal_id, asset_id, disposal_date, approved_by_user_id, approved_at, disposal_reason, "
            "created_at FROM asset_disposal"
        )
    ).mappings()
    out: dict[Any, dict[str, Any]] = {}
    open_by_asset: dict[Any, list[Any]] = defaultdict(list)
    for row in rows:
        key = _key(row["disposal_id"])
        reason = row["disposal_reason"]
        approver, moment = row["approved_by_user_id"], row["approved_at"]
        if reason is None or not str(reason).strip():
            out[key] = {"_refusal": REASON_REASON}
        elif (approver is None) != (moment is None):
            out[key] = {"_refusal": REASON_APPROVAL}
        elif _day(row["created_at"]) is None:
            out[key] = {"_refusal": REASON_REQUEST_DATE}  # requested_on is NOT NULL and v1 recorded no request date
        elif approver is not None:
            out[key] = {
                "status": "completed",
                "disposed_on": row["disposal_date"],
                "requested_on": _day(row["created_at"]),
            }
        else:
            out[key] = {"status": "requested", "disposed_on": None, "requested_on": _day(row["created_at"])}
            open_by_asset[_key(row["asset_id"])].append(key)
    for keys in open_by_asset.values():
        if len(keys) > 1:
            for key in keys:
                out[key] = {"_refusal": REASON_DUPLICATE}
    return out


__all__ = ["MAP_NAME", "basis"]
