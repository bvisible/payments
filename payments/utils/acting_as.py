# //// Neoffice — added file (no upstream equivalent). It was `_system_rights` of api/reconciliation.py: what follows a payment by
# //// Stripe needs the same (integrations/stripe/conclusion.py).
"""Run a block as another account, and hand the session back exactly as it was.

erpnext 15.124 (5289982059) removed the `ignore_permissions` argument of get_payment_entry: it now asks the SESSION user for the
right to create a Payment Entry. A card is reconciled in the session of whoever saves the succeeded Payment Intent (a webhook, a
portal customer's browser), in a doc_event that only logs what fails: money captured by the provider would be left unbooked. The
session is put back field by field, as the webshop's `shop_rights` does: `frappe.set_user(user)` rewrites the live session in place
(its sid becomes the user name).
"""

from contextlib import contextmanager

import frappe


@contextmanager
def acting_as(account: str):
	session = frappe.local.session
	user = session.user
	if user == account:
		yield
		return
	saved = {"sid": session.sid, "data": session.data}
	form_dict = frappe.local.form_dict
	frappe.set_user(account)
	try:
		yield
	finally:
		session.user = user
		session.sid = saved["sid"]
		session.data = saved["data"]
		frappe.local.form_dict = form_dict
		# what set_user rightly drops on a switch, dropped again on the way back
		frappe.local.cache = {}
		frappe.local.jenv = None
		frappe.local.role_permissions = {}
		frappe.local.new_doc_templates = {}
