# //// Neoffice — added file (no upstream equivalent). What a payment link by Stripe opens: our own page (www/stripe/pay.py),
# //// for an invoice, an order, a cart, a course or a paid form. Upstream's link carried the amount and the payer in its address,
# //// and its page charged the card for what the address said: a charge no Payment Intent knew of.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""The payment link of a document paid by Stripe.

A payment link is written in an e-mail and opened days later, several times, sometimes by the mail server alone, while a payment
left open at Stripe is closed after a day (`web_page`). So the link of a Payment Request names the request, and its payment is
opened when somebody comes, one at a time. Any other document (a course, a paid form) sends its payer to the page at once: its
payment is opened when the address is asked for.
"""

from __future__ import annotations

import hmac
from urllib.parse import parse_qsl, urlencode, urlsplit

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import flt

from payments.drivers.stripe.web_driver import CHANNEL
from payments.integrations.stripe.web_page import PAY_PAGE, RETURN_PAGE, address

DOOR = "/stripe_checkout"
REQUEST = "Payment Request"

#: How many links sent before 28.12.2026 one address opens in a minute: what they carry can be guessed.
_OLD_LINKS_PER_MINUTE = 10


class NothingToPay(frappe.ValidationError):
	"""Why a link opens no payment, in words for whoever holds it."""


def address_for(settings: str, asked: dict) -> str:
	"""Where the payer goes for what a document asks: the answer of `StripeSettings.get_payment_url`."""
	asked = frappe._dict(asked)
	if asked.reference_doctype != REQUEST:
		return _open_at_once(settings, asked)
	if frappe.db.get_value(REQUEST, asked.reference_docname, "is_a_subscription"):
		frappe.throw(
			_("Stripe takes one payment at a time here: a subscription cannot be asked by its link.")
		)
	return link_of(asked.reference_docname)


def link_of(request: str) -> str:
	"""The link of a Payment Request: it lasts as long as the request, and names nobody."""
	query = {"payment_request": request, "access_token": _token_of(request)}
	return frappe.utils.get_url(f"{DOOR}?{urlencode(query)}")


def _token_of(request: str) -> str:
	from payments.api.intent_access import web_access_token

	return web_access_token(f"{REQUEST}:{request}")


def open_from(asked: dict) -> str:
	"""The page a link leads to, its payment opened if it is not. Raises `NothingToPay` with what its holder is told."""
	name = asked.get("payment_request")
	if not name and asked.get("reference_doctype") == REQUEST:
		name = asked.get("reference_docname")
	if not isinstance(name, str) or not _opens(name, asked):
		raise NothingToPay(_("This payment link is not valid."))
	request = locked(name)
	if request.docstatus == 0:
		raise NothingToPay(_("This payment link is not valid."))
	return open_payment_of(request, left_to_pay(request))


def locked(name: str):
	"""The request under lock, first thing of a new transaction: MariaDB shows a transaction the database as it was at its first
	read, so the second of two links opened at once waited for the first, saw no payment, and opened another. The lock is a
	statement of its own: `get_doc(for_update=True)` reads the class of the document before it, in a worker that never opened one."""
	frappe.db.commit()
	frappe.db.sql("select name from `tabPayment Request` where name = %s for update", name)
	return frappe.get_doc(REQUEST, name)


def _opens(name: str, asked: dict) -> bool:
	"""Whether the address is one we wrote: its token, or what upstream wrote in it."""
	token = asked.get("access_token")
	if not token:
		return _is_an_old_link(name, asked)
	if not frappe.db.exists(REQUEST, name):
		return False
	return any(
		ours and hmac.compare_digest(str(token).encode(), ours.encode())
		for ours in (_token_of(name), _token_sent_with(name))
	)


def _token_sent_with(request: str) -> str:
	"""The token of the address kept on the request, the one its e-mail carries; "" when it keeps none of ours. A token is made with
	the encryption key of the site, and that key can be changed: the link sent before is still the link of this request."""
	kept = urlsplit(frappe.db.get_value(REQUEST, request, "payment_url") or "")
	said = dict(parse_qsl(kept.query))
	if kept.path != DOOR or said.get("payment_request") != request:
		return ""
	return said.get("access_token", "")


@rate_limit(limit=_OLD_LINKS_PER_MINUTE, seconds=60)
def _is_an_old_link(name: str, asked: dict) -> bool:
	"""A link sent before 28.12.2026: it names the payer, the amount and the currency of its request."""
	row = frappe.db.get_value(REQUEST, name, ["email_to", "owner", "grand_total", "currency"], as_dict=True)
	return bool(
		row
		and asked.get("payer_email") == (row.email_to or row.owner)
		and asked.get("currency") == row.currency
		and abs(flt(asked.get("amount")) - flt(row.grand_total)) < 0.01
	)


def left_to_pay(request) -> float:
	"""What this request still asks. Raises `NothingToPay` when it asks nothing any more, or more than its document owes now: that
	payment could not be booked."""
	if request.docstatus == 2 or request.status == "Cancelled" or request.payment_request_type != "Inward":
		raise NothingToPay(_("This payment request is closed."))
	if request.status == "Paid":
		raise NothingToPay(_("This has already been paid."))
	if request.docstatus == 0 and frappe.db.get_value(
		request.reference_doctype, request.reference_name, "docstatus"
	):
		# A cart's request is a draft as long as its cart is one: the order was made without this payment
		of_the_order = {
			"reference_doctype": request.reference_doctype,
			"reference_name": request.reference_name,
			"status": "Paid",
		}
		if frappe.db.exists(REQUEST, of_the_order):
			raise NothingToPay(_("This has already been paid."))
		raise NothingToPay(_("This payment request is closed."))
	asked = flt(request.grand_total)
	if request.status == "Partially Paid":
		# In the currency of the customer's account; a request written by hand has none, and ERPNext keeps the request's own
		if (request.party_account_currency or request.currency) != request.currency:
			raise NothingToPay(_("A part of this has been paid: ask for a new payment link."))
		asked = flt(request.outstanding_amount)
	# A cart is drafted: its order is made when the money is there, and the shop compares the two
	if request.docstatus == 1 and request.reference_doctype in ("Sales Invoice", "Sales Order"):
		from erpnext.accounts.doctype.payment_request.payment_request import get_amount

		document = frappe.get_doc(request.reference_doctype, request.reference_name)
		if document.docstatus != 1:
			raise NothingToPay(_("This payment request is closed."))
		if flt(document.get("per_billed"), 2) >= 100:
			# ERPNext books no payment on it any more, and its advance does not count what the invoice received
			raise NothingToPay(_("This order has been invoiced: what is left to pay is on its invoice."))
		owed = flt(get_amount(document, request.payment_account))
		if owed <= 0:
			raise NothingToPay(_("This has already been paid."))
		if owed + 0.01 < asked:
			raise NothingToPay(_("A part of this has been paid: ask for a new payment link."))
	return asked


def is_what_is_left(request, amount: int, currency: str) -> bool:
	"""Whether a payment of `amount`, in the smallest unit, is what this request still asks: one the office booked a part of since asks
	less than the page opened before. Raises `NothingToPay` as `left_to_pay`."""
	return (round(left_to_pay(request) * 100), request.currency) == (amount, currency)


def is_closed(request: str, amount: int, currency: str) -> bool:
	"""Whether a payment of `amount` open on this request must take nothing any more (`web_page.is_released`)."""
	if not frappe.db.exists(REQUEST, request):
		return True
	try:
		return not is_what_is_left(frappe.get_doc(REQUEST, request), amount, currency)
	except NothingToPay:
		return True


def nothing_to_pay(intent) -> str | None:
	"""Why the request of a payment left behind asks nothing any more, for whoever comes back to it; None while it asks something."""
	if intent.reference_doctype != REQUEST or not frappe.db.exists(REQUEST, intent.reference_name):
		return None
	try:
		left_to_pay(frappe.get_doc(REQUEST, intent.reference_name))
	except NothingToPay as why:
		return str(why)
	return None


def open_payment_of(request, amount: float, **more) -> str:
	"""The page of the one payment open on this request, which the caller has locked: the one left open, or a new one."""
	provider = provider_for(
		frappe.db.get_value("Payment Gateway", request.payment_gateway, "gateway_controller")
	)
	asked = round(amount * 100)
	rows = frappe.get_all(
		"Payment Intent",
		filters={
			"reference_doctype": REQUEST,
			"reference_name": request.name,
			"channel": CHANNEL,
			"status": ["in", ("requires_action", "processing", "succeeded")],
		},
		fields=["name", "status", "provider", "amount", "currency", "provider_intent_id", "metadata_json"],
		order_by="creation desc",
	)
	for row in rows:
		# Being confirmed, or paid and not booked yet: the page says where it is, and nobody pays twice
		if row.status == "processing" or (
			row.status == "succeeded" and "concluded_at" not in (row.metadata_json or "")
		):
			return address(RETURN_PAGE, row.name)
	for row in (row for row in rows if row.status == "requires_action"):
		same = (row.provider, row.amount, row.currency) == (provider, asked, request.currency)
		if same and row.provider_intent_id:
			return address(PAY_PAGE, row.name)
		from payments.api.intent import cancel_intent

		if cancel_intent(row.name, reason="replaced_by_a_new_payment")["status"] != "canceled":
			return address(RETURN_PAGE, row.name)
	said = {"company": request.company, **(more or {"purpose": request.subject})}
	return _open(provider, asked, request.currency, REQUEST, request.name, said)


def provider_for(settings: str | None) -> str:
	"""The provider that takes the online payments of these Stripe Settings."""
	from payments.api.stripe_setup import provider_of

	provider = settings and provider_of(settings)
	if not provider or not frappe.db.exists(
		"Provider Channel Settings", {"provider": provider, "channel": CHANNEL, "enabled": 1}
	):
		raise NothingToPay(_("Card payment is not available right now."))
	return provider


def online_channel(settings: str | None) -> tuple[str, str] | None:
	"""The provider and the channel to open a payment on, for an app that opens its own (`create_intent`); None when these
	settings take no payment online."""
	try:
		return provider_for(settings), CHANNEL
	except NothingToPay:
		return None


def _open_at_once(settings: str, asked: frappe._dict) -> str:
	return _open(
		provider_for(settings),
		round(flt(asked.amount) * 100),
		asked.currency,
		asked.reference_doctype,
		asked.reference_docname,
		{
			"payer": frappe.session.user,
			"purpose": asked.description or asked.title,
			"redirect_to": asked.redirect_to,
			"payment": asked.payment,
			"payment_gateway": asked.payment_gateway,
		},
	)


def _open(provider, amount, currency, reference_doctype, reference_name, said: dict) -> str:
	from payments.api.intent import create_intent

	intent = create_intent(
		provider=provider,
		channel=CHANNEL,
		amount=amount,
		currency=currency,
		reference_doctype=reference_doctype,
		reference_name=reference_name,
		metadata={key: value for key, value in said.items() if value},
	)
	if intent["status"] in ("failed", "canceled"):
		raise NothingToPay(_("The payment page cannot be opened right now. Nothing has been charged."))
	return intent["next_action_payload"]["url"]
