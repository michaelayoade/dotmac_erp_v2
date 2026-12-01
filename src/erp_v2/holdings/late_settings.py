"""Tenant settings for how ``late-commands plan`` targets a late credit (F7 packet D4; "config isn't a question").

Policy values with defaults, read once per plan and bound into the manifest body (so into its sha): a changed setting
is a different manifest. The release never reads them; the sealed file already names its target.

* ``target_rule``: ``oldest_open_covering`` (default) takes the first open invoice of the note's billing account, in
  ``order``, that the credit can be applied to; ``hold`` keeps every late credit in holding (nothing is released).
* ``order``: ``issued_at,id`` (default, oldest first) or ``issued_at_desc,id`` (newest first).
* ``split_across_targets``: default false. When true, a credit larger than any single open invoice is split into several
  commands, one per target in ``order``, each sealed and approved on its own.

Not a setting, a technical guard: one planned credit per target per plan run (shares and exposure are read from the
pre-run state, so a second credit on the same target could not be proven to fit).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final
from uuid import UUID

from dotmac_kernel.settings_models import SettingDomain, SettingValueType
from dotmac_kernel.settings_resolver import SettingSpec, register_specs, resolve_value
from sqlalchemy.orm import Session

from erp_v2.holdings.errors import refuse

DOMAIN: Final = SettingDomain("holdings_late_credit")
TARGET_OLDEST: Final = "oldest_open_covering"
TARGET_HOLD: Final = "hold"
ORDER_OLDEST: Final = "issued_at,id"
ORDER_NEWEST: Final = "issued_at_desc,id"

SPECS: Final = [
    SettingSpec(
        domain=DOMAIN,
        key="target_rule",
        value_type=SettingValueType.string,
        default=TARGET_OLDEST,
        label="Late credit target rule",
        description=(
            "oldest_open_covering applies a late credit to the first open invoice of the account that can take it; "
            "hold keeps every late credit in holding."
        ),
        inherits=False,
        allowed={TARGET_OLDEST, TARGET_HOLD},
    ),
    SettingSpec(
        domain=DOMAIN,
        key="order",
        value_type=SettingValueType.string,
        default=ORDER_OLDEST,
        label="Late credit target order",
        description="The order open invoices are tried in: oldest first (issued_at,id) or newest first.",
        inherits=False,
        allowed={ORDER_OLDEST, ORDER_NEWEST},
    ),
    SettingSpec(
        domain=DOMAIN,
        key="split_across_targets",
        value_type=SettingValueType.boolean,
        default=False,
        label="Split a late credit across invoices",
        description="Split a credit larger than any single open invoice over several invoices, one command each.",
        inherits=False,
    ),
]
register_specs(list(SPECS))


@dataclass(frozen=True, slots=True)
class LateCreditSettings:
    target_rule: str = TARGET_OLDEST
    order: str = ORDER_OLDEST
    split_across_targets: bool = False

    def validated(self) -> LateCreditSettings:
        if self.target_rule not in (TARGET_OLDEST, TARGET_HOLD) or self.order not in (ORDER_OLDEST, ORDER_NEWEST):
            refuse("late_credit_setting_invalid", "an unknown target rule or order")
        if not isinstance(self.split_across_targets, bool):
            refuse("late_credit_setting_invalid", "split_across_targets is true or false")
        return self

    def body(self) -> dict[str, object]:
        """What the manifest binds."""
        return {
            "holdings.late_credit.target_rule": self.target_rule,
            "holdings.late_credit.order": self.order,
            "holdings.late_credit.split_across_targets": self.split_across_targets,
        }


def load(db: Session, tenant_id: UUID) -> LateCreditSettings:
    def read(key: str, default: object) -> object:
        return resolve_value(db, DOMAIN, key, tenant_id=tenant_id, default=default)

    return LateCreditSettings(
        str(read("target_rule", TARGET_OLDEST)),
        str(read("order", ORDER_OLDEST)),
        read("split_across_targets", False),  # type: ignore[arg-type]
    ).validated()
