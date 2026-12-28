# //// Neoffice — added file (no upstream equivalent). What a payment by Stripe was for is concluded here, on what Stripe told the
# //// server. Upstream concludes inside the request of the payer's browser: a tab closed at that moment left the money unbooked.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""After the money: the order of a cart, the payment of a request, the place in a course, the paid form.

A Payment Intent on an invoice is booked by `payments.api.reconciliation`, inside the save that marks it paid. What is here makes
other documents or runs another app's code, so it runs once the payment is saved, and again at the next pass when it failed: from
the return page, from Stripe's event and from the five-minute sweep, whichever comes first.
"""

from __future__ import annotations

import json

import frappe
from frappe import _

from payments.drivers.stripe.web_driver import CHANNEL
from payments.integrations.stripe.payment_link import REQUEST, NothingToPay, is_what_is_left
from payments.utils.acting_as import acting_as
from payments.utils.all_or_nothing import all_or_nothing

#: These are booked by the payment itself, or by the app that opened it.
_BOOKED_ELSEWHERE = ("Sales Invoice", "POS Invoice", "Gateway Payment Request")
#: Past a day, a payment nothing could conclude is somebody's decision, not a job's (the rule of the other gateways).
_TRIED_FOR_HOURS = 24
#: What a request reads when the shop took no money for it.
_UNPAID = ("Draft", "Requested", "Initiated", "Failed")
#: Where a payment keeps why it is somebody's decision already: a key of its metadata.
_LEFT = "left_to_the_office"


class NotConcluded(Exception):
	"""The money is there and what it was for could not be recorded."""


class LeftToTheOffice(NotConcluded):
	"""The money is there and is not what its request asks any more (paid another way while the card was being confirmed, a cart that
	changed): it is to be given back or booked by hand. Told once, tried no more. Its message is for whoever paid."""


def conclude(intent_name: str) -> str | None:
	"""Record once what a paid payment was for; where its payer goes next, None when the return page says it all.

	Raises `NotConcluded` when it could not: nothing half made is left, the Error Log says why, and the sweep tries again, unless it
	is `LeftToTheOffice`."""
	intent = frappe.get_doc("Payment Intent", intent_name, for_update=True)
	said = intent.get_metadata()
	if (
		intent.status != "succeeded"
		or intent.channel != CHANNEL
		or not intent.reference_name
		or intent.reference_doctype in _BOOKED_ELSEWHERE
	):
		return None
	if said.get("concluded_at"):
		return said.get("concluded_to")
	if said.get(_LEFT):
		raise LeftToTheOffice(said[_LEFT])
	try:
		if intent.reference_doctype != REQUEST:
			next_page = _tell_its_document(intent, said)
		elif said.get("cart"):
			next_page = _place_the_order(intent)
		else:
			next_page = _book_the_request(intent)
		if not said.get("cart"):
			next_page = _page_of_the_settings(intent) or next_page
	except LeftToTheOffice as why:
		_tell_the_office(intent, f"{why} {why.__cause__ or ''}")
		_remember(intent, said, **{_LEFT: str(why)})
		raise
	except Exception as exc:
		frappe.db.rollback()
		_say_once(intent.name, frappe.get_traceback())
		raise NotConcluded(intent.name) from exc
	_remember(intent, said, concluded_at=str(frappe.utils.now_datetime()), concluded_to=next_page)
	return next_page


def _remember(intent, said: dict, **stamp) -> None:
	frappe.db.set_value(
		"Payment Intent", intent.name, "metadata_json", json.dumps({**said, **stamp}), update_modified=False
	)
	# A return page is a GET, which Frappe rolls back
	frappe.db.commit()


def _place_the_order(intent) -> str | None:
	from webshop.controllers.payment_handler import handle_payment_success

	with acting_as("Administrator"):
		answer = handle_payment_success(payment_request_id=intent.reference_name) or {}
	if answer.get("status") != "success":
		if frappe.db.get_value(REQUEST, intent.reference_name, "status") == "Partially Paid":
			# The cart changed since: the shop has said so on the request, and keeps it (`pending_order.keep_unmatched`)
			raise LeftToTheOffice(answer.get("message"))
		raise frappe.ValidationError(answer.get("message"))
	if frappe.db.get_value(REQUEST, intent.reference_name, "status") in _UNPAID:
		# Two payments of one cart, in two tabs: the order is the other's, and the shop books nothing for this one
		raise LeftToTheOffice(_("This has already been paid."))
	return answer.get("redirect_to")


def _book_the_request(intent) -> None:
	"""The payment of an invoice or an order asked by a link.

	The page the request's own hook names is for an account signed in, which whoever opens a link need not have: ours stays. And
	the shop's hook books nothing on a site whose shop is off: ERPNext's own does it then."""
	with acting_as("Administrator"), all_or_nothing("Stripe on_payment_authorized"):
		request = frappe.get_doc(REQUEST, intent.reference_name, for_update=True)
		try:
			if not is_what_is_left(request, intent.amount, intent.currency):
				raise NothingToPay(f"{request.name} asks another amount")
		except NothingToPay as why:
			raise LeftToTheOffice(_("The amount asked for changed while you were paying.")) from why
		for book in (lambda: request.run_method("on_payment_authorized", "Completed"), request.set_as_paid):
			if request.docstatus == 1 and request.status != "Paid":
				book()
				request.reload()
		status = request.status
		if status != "Paid":
			raise frappe.ValidationError(f"{request.name} is still « {status} » after its payment")


def _tell_its_document(intent, said: dict) -> str | None:
	"""A course, a form: the document's `on_payment_authorized`, as whoever pays, with what a gateway of upstream's leaves for it."""
	before = frappe.flags.data
	with acting_as(said.get("payer") or "Guest"), all_or_nothing("Stripe on_payment_authorized"):
		frappe.flags.data = frappe._dict(
			payment=said.get("payment"),
			payment_gateway=said.get("payment_gateway"),
			reference_doctype=intent.reference_doctype,
			reference_docname=intent.reference_name,
			stripe_token_id=intent.provider_intent_id,
		)
		try:
			document = frappe.get_doc(intent.reference_doctype, intent.reference_name)
			answer = document.run_method("on_payment_authorized", "Completed")
		finally:
			frappe.flags.data = before
	return answer or said.get("redirect_to")


def _page_of_the_settings(intent) -> str | None:
	"""The page the merchant asks for after any payment (« Redirect URL » of Stripe Settings)."""
	settings = frappe.get_doc("Payment Provider", intent.provider).get_credentials().get("stripe_settings")
	return settings and frappe.db.get_value("Stripe Settings", settings, "redirect_url")


def _tell_the_office(intent, why: str) -> None:
	"""Kept money is never kept in silence: the accountants of the company are told, on the request it was paid for."""
	from payments.utils.payment_return import money

	frappe.log_error("Stripe: a payment to give back or to book by hand", f"{intent.name}: {why}")
	subject = _(
		"{0} arrived by Stripe for {1}, which does not ask for it any more: give it back or book it by hand.",
		lang=site_lang(),
	).format(money(intent.amount / 100, intent.currency), intent.reference_name)
	company = frappe.db.get_value(REQUEST, intent.reference_name, "company")
	notify_accountants(company, subject, REQUEST, intent.reference_name)


def site_lang() -> str:
	return frappe.db.get_single_value("System Settings", "language") or "en"


def notify_accountants(company: str | None, subject: str, doctype: str, name: str) -> None:
	from frappe.desk.doctype.notification_log.notification_log import make_notification_logs

	from payments.api.reconciliation import _accountants_of

	make_notification_logs(
		{
			"subject": subject,
			"type": "Alert",
			"document_type": doctype,
			"document_name": name,
			"from_user": "Administrator",
		},
		_accountants_of(company),
	)


def _say_once(intent_name: str, why: str) -> None:
	"""One row an hour for one payment, however often its page is loaded."""
	key = f"stripe_not_concluded:{intent_name}"
	if not frappe.cache.get_value(key):
		frappe.cache.set_value(key, 1, expires_in_sec=3600)
		frappe.log_error("Stripe: a payment arrived and could not be concluded", f"{intent_name}\n{why}")
		frappe.db.commit()


def conclude_the_paid_ones() -> None:
	"""The sweep: the payments of the day whose money arrived and which nothing concluded yet."""
	since = frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-_TRIED_FOR_HOURS)
	for name in frappe.get_all(
		"Payment Intent",
		filters=[
			["channel", "=", CHANNEL],
			["status", "=", "succeeded"],
			["reference_name", "is", "set"],
			["reference_doctype", "not in", _BOOKED_ELSEWHERE],
			["completed_at", ">", since],
			["metadata_json", "not like", "%concluded_at%"],
			["metadata_json", "not like", f"%{_LEFT}%"],
		],
		pluck="name",
		order_by="completed_at asc",
	):
		try:
			conclude(name)
		except NotConcluded:
			continue


def next_steps(intent) -> dict:
	"""Where the return page sends whoever paid, or did not (`payment_return.present`): the document, never the cart of a shop
	for an invoice."""
	if intent.reference_doctype == REQUEST:
		said = intent.get_metadata()
		if said.get("cart"):
			return {}
		from payments.integrations.stripe.payment_link import link_of

		steps = {"retry_url": link_of(intent.reference_name)}
		of = frappe.db.get_value(
			REQUEST, intent.reference_name, ["reference_doctype", "reference_name"], as_dict=True
		)
		page = {"Sales Invoice": "invoices", "Sales Order": "orders"}.get(of and of.reference_doctype)
		if page and frappe.session.user != "Guest":
			steps["continue_url"] = f"/{page}/{of.reference_name}"
		return steps
	back = intent.get_metadata().get("redirect_to")
	return {"retry_url": back, "continue_url": back} if back else {}
