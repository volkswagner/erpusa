import frappe
from erpnext.accounts.report.general_ledger.general_ledger import (
    execute as gl_execute,
)


def execute(filters=None):
    if not filters:
        filters = {}

    if filters.get("customer"):
        filters["party_type"] = "Customer"
        filters["party"] = [filters.get("customer")]

        # Look up the customer name and attach it to filters
        filters["customer_name"] = frappe.db.get_value(
            "Customer", filters.get("customer"), "customer_name"
        )

    columns, data = gl_execute(filters)

    unwanted_columns = {
        "cost_center",
        "project",
        "against_voucher_type",
        "against_voucher",
        "bill_no",
        "party_type",
        "party",
    }
    filtered_columns = [
        col for col in columns if col.get("fieldname") not in unwanted_columns
    ]

    return filtered_columns, data
