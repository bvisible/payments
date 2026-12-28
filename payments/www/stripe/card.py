# //// Neoffice — added file (no upstream equivalent). The page where a customer gives the card that keeps her time, on our site and in
# //// our design: nothing is paid here (payments/api/kept_cards.py). What it costs not to come was accepted on the page before.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""What the card is asked for, what each case costs, and Stripe's own fields for the card. Once given, on to where the app that asked
for it says (`kept_cards.summary_of`)."""

from __future__ import annotations

import frappe
from frappe import _

from payments.api import kept_cards
from payments.drivers.registry import resolve_driver
from payments.integrations.stripe.web_page import card_address, card_asked_for
from payments.utils.payment_return import refuse

no_cache = 1
#: What Stripe says of an agreement that still waits for a card
_WAITING = ("requires_payment_method", "requires_confirmation", "requires_action")


def get_context(context):
	context.show_page_header = False
	context.no_breadcrumbs = 1
	name = card_asked_for()
	if not name:
		refuse(
			context,
			_("This link only works in the browser where the card was asked for."),
			title=_("We cannot find this page"),
		)
		return context

	card = frappe.db.get_value(
		"Kept Card",
		name,
		["status", "provider", "channel", "provider_reference", "removal_asked_on"],
		as_dict=True,
	)
	context.summary = kept_cards.summary_of(name)
	context.stripe = None
	if card.status == "Asked" and not card.removal_asked_on and not context.summary.get("cancelled"):
		context.stripe = _stripe_fields(name, card)
		if not (context.stripe and context.stripe["status"] not in _WAITING):
			context.title = _("Your card")
			return context
		# Given: she comes back from her bank, or presses « back »
		kept_cards.read(name)
	_go_on(context, name)
	return context


def _go_on(context, name: str) -> None:
	"""Nothing is asked here any more: on to the page that says what came of it, read after the card was."""
	summary = kept_cards.summary_of(name)
	address = summary.get("next_url")
	if summary.get("cancelled") and not summary.get("charged"):
		# The time ran out while she typed, or she cancelled since: back at the first step without a word, she could not know which
		refuse(
			context,
			_("Nothing was charged."),
			title=_("This time is no longer held"),
			primary={"label": _("Choose another time"), "url": address or "/"},
		)
		return
	if address:
		frappe.local.flags.redirect_location = address
		raise frappe.Redirect
	if frappe.db.get_value("Kept Card", name, "status") == "Kept":
		refuse(context, _("Nothing was charged. You can close this page."), title=_("Your card is kept"))
	else:
		refuse(context, _("Nothing was charged."), title=_("No card is needed any more"))


def _stripe_fields(name: str, card) -> dict | None:
	"""What the script needs, None when Stripe does not answer: the page says so and takes nothing."""
	try:
		fields = resolve_driver(card.provider, card.channel).for_the_card_page(card.provider_reference)
	except Exception:
		frappe.log_error("Stripe: the page of a card to keep could not be opened", frappe.get_traceback())
		return None
	return {
		**fields,
		"keeps": True,
		"return_url": card_address(name, given=1),
		"locale": (frappe.local.lang or "auto").split("-")[0],
		# Back here from her bank, and still no card
		"refused": bool(frappe.form_dict.get("given")),
		"messages": {
			"paying": _("One moment..."),
			"failed": _("Your card was not accepted. Nothing has been charged."),
			"unreachable": _("The page of the card cannot be opened right now. Nothing has been charged."),
		},
	}
