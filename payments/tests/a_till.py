# //// Neoffice — added file (no upstream equivalent). Shared by the tests that put a payment mode on the tills.
"""A till for the company of a test.

« Connect » puts the terminal's mode on every till of the company, and the set-up page says « to do » while no till has it.
A bare site has none: the M-Pesa suite is the only one that makes one, and the others cannot count on its having run.
"""

import frappe


def ensure_a_till(company: str) -> str:
	"""An enabled till of ``company``: its own, or one made here, which goes with the test's rollback."""
	if till := frappe.db.get_value("POS Profile", {"company": company, "disabled": 0}, "name"):
		return till
	cash = frappe.get_doc("Mode of Payment", "Cash")
	if not any(row.company == company for row in cash.accounts):
		account = _leaf("Account", company, account_type=["in", ["Cash", "Bank"]])
		cash.append("accounts", {"company": company, "default_account": account})
		cash.save(ignore_permissions=True)
	cost_center = _leaf("Cost Center", company)
	till = frappe.get_doc(
		{
			"doctype": "POS Profile",
			"__newname": "_T Till",
			"company": company,
			"currency": frappe.db.get_value("Company", company, "default_currency"),
			"warehouse": _leaf("Warehouse", company),
			"cost_center": cost_center,
			"write_off_account": _leaf("Account", company, root_type="Expense", report_type="Profit and Loss"),
			"write_off_cost_center": cost_center,
			"payments": [{"mode_of_payment": "Cash", "default": 1}],
		}
	)
	return till.insert(ignore_permissions=True).name


def _leaf(doctype: str, company: str, **filters) -> str:
	return frappe.db.get_value(doctype, {"company": company, "is_group": 0, **filters}, "name")
