# //// Neoffice — added file (no upstream equivalent). Shared by the tests that open a provider's clearing account.
"""A bank account for the company of a test.

A provider's clearing account goes beside a bank account of the company (setup/provider_setup.clearing_slot), and a company
without one gets none: the set-up pages say « to do », and an account that went missing cannot be put back. The company the
setup wizard makes on a bare ERPNext 16 site has none.
"""

import frappe


def ensure_a_bank_account(company: str | None) -> str | None:
	"""The account made for ``company``, for the caller to take away; None when it had one, or with no company."""
	if not company or frappe.db.exists("Account", {"company": company, "account_type": "Bank", "is_group": 0}):
		return None
	group = frappe.db.get_value(
		"Account", {"company": company, "account_type": "Bank", "is_group": 1}, "name"
	) or frappe.db.get_value(
		"Account", {"company": company, "root_type": "Asset", "is_group": 1}, "name", order_by="lft desc"
	)
	account = frappe.get_doc(
		{
			"doctype": "Account",
			"account_name": "_T bank",
			"company": company,
			"parent_account": group,
			"account_type": "Bank",
		}
	).insert(ignore_permissions=True)
	return account.name
