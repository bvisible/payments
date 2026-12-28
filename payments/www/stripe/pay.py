# //// Neoffice — added file (no upstream equivalent). The page where the customer pays by Stripe, on our site and in our
# //// design: a deposit, an invoice, an order, a shop's cart. Upstream's /stripe_checkout made a charge no Payment Intent knew of;
# //// this page pays a Payment Intent, so what it took can be given back. /stripe_checkout is only a door to it now.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""What the customer pays, for whom, how long her time is held, and Stripe's own fields for the card."""

from __future__ import annotations

import frappe
from frappe import _

from payments.integrations.stripe.web_page import RETURN_PAGE, address, asked_for, is_released
from payments.utils.payment_return import money, present, summary_of

no_cache = 1


def get_context(context):
	context.show_page_header = False
	context.no_breadcrumbs = 1
	intent = context.intent = asked_for()
	if not intent:
		context.error = _("Payment reference not found")
		present(context)
		return context

	summary = summary_of(intent) or {}
	closed = intent.status in ("succeeded", "canceled", "refunded") or not intent.provider_intent_id
	if closed or is_released(intent, summary):
		_go_to_the_return_page(intent)

	context.title = _("Payment")
	said = intent.get_metadata()
	context.payee, context.purpose = said.get("company") or _company_of(intent), said.get("purpose")
	context.summary = summary
	context.amount = money(intent.amount / 100, intent.currency)
	context.stripe = _stripe_fields(intent)
	if context.stripe and context.stripe["status"] != "requires_action":
		# Paid or closed at Stripe, and this site does not know it yet: the return page reads it
		_go_to_the_return_page(intent)
	return context


def _company_of(intent) -> str | None:
	"""The company of the document this pays: an invoice says whose it is, where a down payment writes it on the payment."""
	doctype, name = intent.reference_doctype, intent.reference_name
	if not (doctype and name and frappe.get_meta(doctype).has_field("company")):
		return None
	return frappe.db.get_value(doctype, name, "company")


def _go_to_the_return_page(intent) -> None:
	frappe.local.flags.redirect_location = address(RETURN_PAGE, intent.name)
	raise frappe.Redirect


def _stripe_fields(intent) -> dict | None:
	"""What the script needs, None when Stripe does not answer: the page says so and takes nothing."""
	from payments.drivers.registry import resolve_driver

	# The charge of a kept card that was refused: she pays it herself, with another card or by TWINT
	refused_card = (intent.get_metadata().get("company") or "") if intent.kept_card else None
	try:
		fields = resolve_driver(intent.provider, intent.channel).for_the_page(
			intent.provider_intent_id, card_refused_for=refused_card
		)
	except Exception:
		frappe.log_error("Stripe: the payment page could not be opened", frappe.get_traceback())
		return None
	return {
		**fields,
		"return_url": address(RETURN_PAGE, intent.name),
		"locale": (frappe.local.lang or "auto").split("-")[0],
		"refused": bool(frappe.form_dict.get("refused")),
		"messages": {
			"paying": _("Paying..."),
			"failed": _("The payment did not go through. Nothing has been charged."),
			"unreachable": _("The payment page cannot be opened right now. Nothing has been charged."),
		},
	}
