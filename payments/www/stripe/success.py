# //// Neoffice — added file (no upstream equivalent). Where the customer comes back once she has paid by Stripe
# //// (www/stripe/pay.py), from our own page or from her bank's. The view is the one every online payment shares.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""The return page of a payment by Stripe: paid, being confirmed, closed, or still to pay (she is sent back to the card). A cart
or a course goes on to its own page once it is recorded (`conclusion.conclude`)."""

from __future__ import annotations

import frappe
from frappe import _

from payments.integrations.stripe.conclusion import LeftToTheOffice, NotConcluded, conclude, next_steps
from payments.integrations.stripe.payment_link import nothing_to_pay
from payments.integrations.stripe.web_page import (
	PAY_PAGE,
	RETURN_PAGE,
	address,
	asked_for,
	is_released,
	read_for_the_page,
)
from payments.utils.payment_return import present, refuse

no_cache = 1

#: How many times the page reloads itself, every three seconds, before it says that the answer takes long.
_MAX_PENDING_LOADS = 15


def get_context(context):
	intent = context.intent = asked_for()
	context.error = None
	context.status = "pending"
	if not intent:
		context.error = _("Payment reference not found")
		present(context)
		return context

	said = None
	if intent.status in ("requires_action", "processing", "failed") and intent.provider_intent_id:
		said = read_for_the_page(intent)
	attempt = max(0, frappe.utils.cint(frappe.form_dict.get("try")))
	reload_url = check_url = None
	if intent.status == "succeeded":
		context.status = "success"
		try:
			next_page = conclude(intent.name)
		except LeftToTheOffice as why:
			# Whoever paid is told to write, never « received »: nobody has given it back nor booked it yet
			context.error = str(why)
		except NotConcluded:
			# The money is there, and the next pass of the sweep tries again: never « confirmed » before it is
			context.status = "unconfirmed"
			check_url = address(RETURN_PAGE, intent.name)
		else:
			if next_page:
				frappe.local.flags.redirect_location = next_page
				raise frappe.Redirect
	elif intent.status in ("canceled", "failed"):
		why = nothing_to_pay(intent)
		if why:
			# Paid in another tab: « You left the payment » would offer to pay again
			refuse(context, why)
			return context
		context.status = "failed"
	elif said == "requires_action" and not is_released(intent):
		# Stripe answered, and nothing is paid: back to the card. Whoever comes from the page of TWINT (Stripe then adds how it ended)
		# is told that it did not go through
		more = {"refused": 1} if frappe.form_dict.get("redirect_status") else {}
		frappe.local.flags.redirect_location = address(PAY_PAGE, intent.name, **more)
		raise frappe.Redirect
	elif attempt >= _MAX_PENDING_LOADS:
		context.status = "unconfirmed"
		check_url = address(RETURN_PAGE, intent.name)
	else:
		reload_url = address(RETURN_PAGE, intent.name, **{"try": attempt + 1})
	present(context, reload_url=reload_url, check_url=check_url, **next_steps(intent))
	return context
