# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE
# //// Neoffice — page rewritten (2026-12-28). Upstream's took the card itself and charged what its address said: a charge no Payment
# //// Intent knew of, that nothing could give back, on a page of its own beside ours. The address stays, since the links already
# //// sent name it, and it is only a door now: it opens the payment of its request and sends the payer to www/stripe/pay.py.
import frappe

from payments.integrations.stripe.payment_link import NothingToPay, open_from
from payments.utils.payment_return import refuse  # //// Neoffice — see the head of this file

no_cache = 1


def get_context(context):
	context.no_cache = 1
	# //// Neoffice — see the head of this file: nothing is charged here, the request's payment is opened
	try:
		page = open_from(frappe.form_dict)
	except NothingToPay as why:
		refuse(context, str(why))
		page = None
	# A page is a GET, which Frappe rolls back: the payment opened or closed at Stripe is kept here too
	frappe.db.commit()
	# //// Neoffice — see the head of this file
	if page:
		frappe.local.flags.redirect_location = page
		raise frappe.Redirect
	return context  # //// Neoffice — see the head of this file
