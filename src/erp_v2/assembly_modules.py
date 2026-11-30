"""The packaged Starter modules this assembly composes, in canonical order.

Kept apart from `erp_v2.assembly` so the migration environment can read the
manifests without importing the assembly (which builds the runtime database
binding at import and refuses a process holding `MIGRATION_DATABASE_URL`).

Order canonical: product modules alphabetically by module code (legacy
product_assembly convention); ERP-local features are prepended by the assembly.
"""

from __future__ import annotations

from typing import Final

from dotmac_accounting.manifest import module as accounting_module
from dotmac_ai_operations.manifest import module as ai_operations_module
from dotmac_analytics.manifest import module as analytics_module
from dotmac_approvals.manifest import module as approvals_module
from dotmac_assets.manifest import module as assets_module
from dotmac_banking.manifest import module as banking_module
from dotmac_billing.manifest import module as billing_module
from dotmac_collections.manifest import module as collections_module
from dotmac_commercial_agreements.manifest import module as commercial_agreements_module
from dotmac_customers.manifest import module as customers_module
from dotmac_documents.manifest import module as documents_module
from dotmac_durable_timers.manifest import module as durable_timers_module
from dotmac_expenses.manifest import module as expenses_module
from dotmac_files.manifest import module as files_module
from dotmac_finance.manifest import module as finance_module
from dotmac_forms.manifest import module as forms_module
from dotmac_imports.manifest import module as imports_module
from dotmac_inbox.manifest import module as inbox_module
from dotmac_inventory.manifest import module as inventory_module
from dotmac_numbering.manifest import module as numbering_module
from dotmac_party.manifest import module as party_module
from dotmac_payables.manifest import module as payables_module
from dotmac_payments.manifest import module as payments_module
from dotmac_payroll.manifest import module as payroll_module
from dotmac_people.manifest import module as people_module
from dotmac_procurement.manifest import module as procurement_module
from dotmac_projects.manifest import module as projects_module
from dotmac_sales.manifest import module as sales_module
from dotmac_tax.manifest import module as tax_module
from dotmac_ticketing.manifest import module as ticketing_module
from dotmac_workflow_runtime.manifest import module as workflow_runtime_module

PACKAGED_MODULES: Final = (
    accounting_module,
    commercial_agreements_module,
    ai_operations_module,
    analytics_module,
    approvals_module,
    assets_module,
    banking_module,
    billing_module,
    collections_module,
    customers_module,
    documents_module,
    durable_timers_module,
    expenses_module,
    files_module,
    finance_module,
    forms_module,
    imports_module,
    inbox_module,
    inventory_module,
    numbering_module,
    party_module,
    payables_module,
    payments_module,
    payroll_module,
    people_module,
    procurement_module,
    projects_module,
    sales_module,
    tax_module,
    ticketing_module,
    workflow_runtime_module,
)

__all__ = ["PACKAGED_MODULES"]
