# //// Neoffice — added file (no upstream equivalent). Shared by the tests that pay an invoice for real.
"""A submitted Sales Invoice of the site's own company, in the company's currency, and what takes it away again."""

import frappe
from frappe.utils import nowdate


def a_submitted_invoice(rate: float = 100):
	"""`(invoice, mode of payment row with its account)`, or None where the site has no such account, customer or service item."""
	# the site's own company: a test company of another suite may have no fiscal year
	company = frappe.defaults.get_global_default("company")
	currency = company and frappe.get_cached_value("Company", company, "default_currency")
	# in the company's currency throughout: a Payment Entry through an account or for a customer in another currency
	# needs an exchange rate, and the test records of a CI site hold such accounts and customers with no rate.
	accounts = company and frappe.get_all(
		"Mode of Payment Account",
		filters={"default_account": ["is", "set"], "parenttype": "Mode of Payment", "company": company},
		fields=["parent", "company", "default_account"],
		order_by="parent",
	)
	mop = next(
		(
			row
			for row in accounts or []
			if frappe.db.get_value("Account", row.default_account, "account_currency") == currency
		),
		None,
	)
	customers = frappe.get_all(
		"Customer",
		filters={"disabled": 0},
		or_filters=[["default_currency", "is", "not set"], ["default_currency", "=", currency]]
		if currency
		else None,
		pluck="name",
		order_by="name",
		limit=1,
	)
	item = frappe.db.get_value(
		"Item", {"disabled": 0, "is_stock_item": 0, "is_sales_item": 1, "has_variants": 0}, "name"
	)
	if not (mop and customers and item):
		return None
	invoice = frappe.get_doc(
		{
			"doctype": "Sales Invoice",
			"company": mop.company,
			"customer": customers[0],
			"posting_date": nowdate(),
			"due_date": nowdate(),
			"items": [{"item_code": item, "qty": 1, "rate": rate}],
		}
	)
	invoice.insert(ignore_permissions=True)
	invoice.submit()
	return invoice, mop


def take_away(invoice) -> None:
	"""The payments of the invoice, then the invoice: what books a payment commits, so nothing rolls back."""
	for entry in set(
		frappe.get_all("Payment Entry Reference", filters={"reference_name": invoice.name}, pluck="parent")
	):
		doc = frappe.get_doc("Payment Entry", entry)
		if doc.docstatus == 1:
			doc.cancel()
		frappe.delete_doc("Payment Entry", entry, force=True, ignore_permissions=True)
		forget_the_ledger("Payment Entry", entry)
	invoice.reload()
	if invoice.docstatus == 1:
		invoice.cancel()
	frappe.delete_doc("Sales Invoice", invoice.name, force=True, ignore_permissions=True)
	forget_the_ledger("Sales Invoice", invoice.name)


def forget_the_ledger(doctype: str, name: str) -> None:
	"""The ledger rows of a document the test cancelled and deleted. ERPNext deletes them with the document only where
	Accounts Settings says so (delete_linked_ledger_entries: set on osiris, off by default and on the CI site), and
	it refuses to delete an account a GL Entry still names."""
	frappe.db.delete("GL Entry", {"voucher_type": doctype, "voucher_no": name})
	frappe.db.delete("Payment Ledger Entry", {"voucher_type": doctype, "voucher_no": name})
