# //// Neoffice — added file (no upstream equivalent). What the two pages of Stripe's online payment share (www/stripe/pay.py
# //// and success.py), and the sweep under the webhook. The driver (drivers/stripe/web_driver.py) speaks to Stripe; here is
# //// who may open which payment, and what its answer does to the Payment Intent.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""The pages of a payment by Stripe, and of a card to keep: their address, who may open them, and reading the payment again."""

from __future__ import annotations

from urllib.parse import urlencode

import frappe

from payments.drivers.stripe.web_driver import CHANNEL

PAY_PAGE, RETURN_PAGE = "/stripe/pay", "/stripe/success"
#: Where a card to keep is given (www/stripe/card.py)
CARD_PAGE = "/stripe/card"

#: The least time between two reads of one payment by its return page, just under the page's own reload.
_READ_GAP_SECONDS = 2
#: A payment nobody finished is closed after this long: its page would take the money of a place given back long ago.
_OPEN_FOR_HOURS = 24
#: How many payments one pass of the sweep reads; the next pass begins with the others.
_AT_A_TIME = 100
_OPEN = ("requires_action", "processing")


def address(page: str, intent_name: str, **more) -> str:
	"""The address of a page of this payment, with the token that opens it.

	The payment is named ``intent``: Stripe adds its own ``payment_intent`` to the address it sends the customer back to."""
	from payments.api.intent_access import web_access_token

	query = {"intent": intent_name, "access_token": web_access_token(intent_name), **more}
	return frappe.utils.get_url(f"{page}?{urlencode(query)}")


def asked_for():
	"""The Payment Intent the address names, or None: not one of these, or not this browser's (`intent_access`)."""
	from payments.api.intent_access import require_web_access

	try:
		return require_web_access(
			frappe.form_dict.get("intent"), frappe.form_dict.get("access_token"), CHANNEL, "read"
		)
	except frappe.PermissionError:
		frappe.clear_messages()
		return None


def card_address(card: str, **more) -> str:
	"""The address of the page where this card is given, with the token that opens it."""
	query = {"card": card, "access_token": _card_token(card), **more}
	return frappe.utils.get_url(f"{CARD_PAGE}?{urlencode(query)}")


def card_asked_for() -> str | None:
	"""The Kept Card the address names, or None: not one of these, or not this browser's."""
	import hmac

	card, token = frappe.form_dict.get("card"), frappe.form_dict.get("access_token")
	if not (isinstance(card, str) and isinstance(token, str)):
		return None
	if not hmac.compare_digest(token.encode(), _card_token(card).encode()):
		return None
	return frappe.db.get_value("Kept Card", {"name": card, "channel": CHANNEL}, "name")


def _card_token(card: str) -> str:
	from payments.api.intent_access import web_access_token

	# A payment and a card never open each other's page
	return web_access_token(f"Kept Card {card}")


def is_released(intent, summary: dict | None = None) -> bool:
	"""What this payment was for is gone, or paid another way (at the till, by another attempt): its page takes no more money."""
	from payments.utils.payment_return import summary_of

	if summary is None:
		summary = summary_of(intent) or {}
	if summary.get("cancelled") or summary.get("settled"):
		return True
	if intent.reference_doctype == "Payment Request":
		from payments.integrations.stripe.payment_link import is_closed

		return is_closed(intent.reference_name, intent.amount, intent.currency)
	if intent.reference_doctype != "Sales Invoice":
		return False
	invoice = frappe.db.get_value(
		"Sales Invoice", intent.reference_name, ["docstatus", "outstanding_amount"], as_dict=True
	)
	return bool(
		invoice and (invoice.docstatus == 2 or (invoice.docstatus == 1 and invoice.outstanding_amount <= 0))
	)


def read_again(intent, event_source: str) -> str | None:
	"""Ask Stripe where this payment is and move the Payment Intent there; what Stripe says, None when it could not be read."""
	from payments.drivers.registry import resolve_driver

	answer = resolve_driver(intent.provider, intent.channel).get_status(intent.provider_intent_id)
	if answer.error_code:
		return None
	if answer.status == "requires_action":
		# Not paid. One that was being confirmed and came back refused is closed: while it is `processing`, the booking opens no
		# other payment for the same place. So is one that has nothing left to pay: a tab left open would still take a card.
		reason = "refused_while_processing" if intent.status == "processing" else None
		if not reason and not intent.kept_card and is_released(intent):
			reason = "released"
		if reason:
			from payments.api.intent import cancel_intent

			return cancel_intent(intent.name, reason=reason)["status"]
		return answer.status
	if answer.status != intent.status:
		# Under lock: the webhook may be taking the same payment right now
		locked = frappe.get_doc("Payment Intent", intent.name, for_update=True)
		locked.transition_to(
			answer.status,
			event_source=event_source,
			error_message=answer.error_message,
			payload_excerpt=f"stripe {intent.provider_intent_id}",
			ignore_invalid=True,
		)
	return answer.status


def read_for_the_page(intent) -> str | None:
	"""`read_again` for a page that reloads itself: Stripe is asked once every two seconds at most, and nothing breaks the page."""
	key = f"stripe_return_read:{intent.name}"
	if frappe.cache.get_value(key):
		return None
	frappe.cache.set_value(key, 1, expires_in_sec=_READ_GAP_SECONDS)
	try:
		said = read_again(intent, "redirect")
		# A page is a GET, which Frappe rolls back: what was closed at Stripe is closed here too
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		frappe.log_error("Stripe: a payment could not be read by its return page", frappe.get_traceback())
		said = None
	intent.reload()
	return said


def read_open_payments() -> None:
	"""Scheduler, every five minutes: the payments left open are read again. Those with nothing left to pay are closed, and those
	nobody finished in a day. What a payment that arrived was for is then recorded, when nothing recorded it yet.

	The charge of a kept card is read too, and stays open: no place is held behind it, and its owner may still pay it herself."""
	from payments.api.intent import cancel_intent
	from payments.api.kept_cards import read_charge
	from payments.integrations.stripe.conclusion import conclude_the_paid_ones

	now = frappe.utils.now_datetime()
	for row in _left_open(now):
		try:
			if row.kept_card:
				read_charge(row.name)
			else:
				said = read_again(frappe.get_doc("Payment Intent", row.name), "poll")
				too_old = row.creation < frappe.utils.add_to_date(now, hours=-_OPEN_FOR_HOURS)
				if said == "requires_action" and too_old:
					cancel_intent(row.name, reason="left_unpaid")
		except Exception:
			frappe.db.rollback()
			frappe.log_error(
				"Stripe: an open payment could not be read", f"{row.name}\n{frappe.get_traceback()}"
			)
		# Read just now, whatever was answered: the next pass begins with the others
		frappe.db.set_value("Payment Intent", row.name, "modified", now, update_modified=False)
		frappe.db.commit()
	conclude_the_paid_ones()


def _left_open(now) -> list:
	"""The payments to read, the one read longest ago first: those of the week, and any charge nobody answered for."""
	from payments.api.kept_cards import NO_ANSWER

	return frappe.get_all(
		"Payment Intent",
		filters={
			"channel": CHANNEL,
			"status": ["in", _OPEN],
			"provider_intent_id": ["is", "set"],
			"modified": ["<", frappe.utils.add_to_date(now, minutes=-5)],
		},
		or_filters={"creation": [">", frappe.utils.add_to_date(now, days=-7)], "error_code": NO_ANSWER},
		fields=["name", "creation", "kept_card"],
		order_by="modified asc",
		limit_page_length=_AT_A_TIME,
	)
