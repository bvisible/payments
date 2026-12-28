# //// Neoffice — added file (no upstream equivalent). What the customer reads when she comes back from a
# //// hosted checkout (Wallee, Payrexx): one view for every state (paid, confirming, taking long, refused, left,
# //// not found, hold run out, refunded, error), composed here from the Payment Intent, so the pages of the two
# //// gateways say the same things in the same words. Until then each page had its own template: a bare « Payment
# //// Successful » with a reference, no currency on the amount, and « Return to Cart » for an appointment.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""The view of a payment's return page.

The page controllers (``www/wallee/success.py``, ``www/wallee/failed.py``, ``www/payrexx/success.py``) keep their own logic
(read the gateway, finalise the order, bound the polling) and set the same context variables as before; :func:`present` turns
them into ``context.view``, which ``templates/includes/payment_return.html`` draws.

What the payment was FOR is not this app's business: an app that knows (a booking, a membership) answers the hook
``payment_return_summary`` with a dict (see :func:`summary_of`) and the page tells it: the appointment, the day, what was paid
and what is left. No answer, and the page says only that the payment arrived.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt, fmt_money

#: A view is one of these. ``tone`` is the colour of its mark: ok (green), warn (amber), bad (red), mut (grey).
TONES = {
	"success": "ok",
	"pending": "warn",
	"unconfirmed": "warn",
	"failed": "bad",
	"canceled": "mut",
	"not_found": "mut",
	"released": "warn",
	"refunded": "ok",
	"error": "bad",
}


def money(amount, currency: str | None) -> str:
	"""An amount with its currency, written even where the site hides currency symbols: the customer is reading what she paid."""
	text = fmt_money(flt(amount), precision=2)
	return f"{currency or 'CHF'} {text}"


def summary_of(intent) -> dict | None:
	"""What the payment was for, as an app that knows says it, or None.

	Each function hooked on ``payment_return_summary`` gets the Payment Intent and answers a dict or None; the first dict wins.
	The keys the page reads, all optional: ``title``, ``when``, ``steps`` (a list of ``{"time", "label", "person"}`` or
	``{"pause"}``), ``paid``, ``rest``, ``email``, ``first_name``, ``cancelled`` (what was booked is gone), ``hold_seconds``
	(how long it is still held), ``retry_url`` (where to pay again), ``events`` (for the calendar file), ``still_to_do``
	(``{"title", "text", "label", "url"}``: what is left to do before the day, a paper each participant signs for instance; the page
	shows it once the payment has arrived, as its main button), ``hire`` (articles hired over some days: the page speaks of a booking
	and of its dates, not of an appointment). A hook that fails never breaks the page.
	"""
	if not intent:
		return None
	for method in frappe.get_hooks("payment_return_summary") or []:
		try:
			found = frappe.get_attr(method)(intent.name)
		except Exception:
			frappe.log_error(
				"Payment return summary failed",
				f"intent={intent.name} hook={method}\n{frappe.get_traceback()}",
			)
			continue
		if found:
			return found
	return None


def kind_of(context) -> str:
	"""The state the controller left in the context (``intent``, ``status``, ``error``), as one of :data:`TONES`."""
	intent = context.get("intent")
	error = context.get("error")
	status = context.get("status")
	if not intent:
		return "not_found"
	if intent.status == "refunded":
		return "refunded"
	# //// Neoffice — the refusal of a first card says nothing of the second, being authorised (payrexx/success.py).
	refused = intent.status in ("failed", "canceled") and not context.get("second_card")
	if status == "failed" or refused:
		return "canceled" if intent.status == "canceled" else "failed"
	if error:
		return "error"
	if status == "unconfirmed":
		return "unconfirmed"
	if status == "pending" or intent.status != "succeeded":
		return "pending"
	return "success"


def calendar_url(intent) -> str:
	"""Where the customer downloads her appointments as a calendar file; the token rides along, as it does for every return page."""
	from urllib.parse import urlencode

	query = {"payment_intent": intent.name}
	token = frappe.form_dict.get("access_token")
	if token:
		query["access_token"] = token
	return "/api/method/payments.api.payment_return.calendar?" + urlencode(query)


def present(
	context,
	*,
	reload_url: str | None = None,
	check_url: str | None = None,
	detail: str | None = None,
	retry_url: str | None = None,
	continue_url: str | None = None,
) -> None:
	"""Turn what a return page's controller decided into ``context.view`` and the page title.

	`reload_url`: where a page that is waiting reloads itself (None: the same address). `check_url`: where « check now » goes.
	`detail`: what the gateway said, when it said something. `retry_url` and `continue_url`: where to pay again and where to go once
	paid, for a payment that is neither the shop's nor an appointment.
	"""
	intent = context.get("intent")
	kind = kind_of(context)
	came_back_paid = kind == "success"
	summary = summary_of(intent) if intent else None
	if (
		summary
		and summary.get("cancelled")
		and kind in ("success", "pending", "unconfirmed", "failed", "canceled", "refunded")
	):
		kind = "released"
	elif summary and summary.get("settled"):
		# Paid by another attempt: the page of one left behind neither says it is still to pay nor offers to pay (maintenance#2981)
		if kind in ("pending", "unconfirmed", "failed", "canceled"):
			kind = "success"
	elif summary and kind == "success" and summary.get("confirmed") is False:
		# The gateway took the money and the appointment does not say so yet: never « confirmed » before it is
		kind = "unconfirmed"
	currency = intent.currency if intent else None
	amount = money(flt(intent.amount) / 100, currency) if intent else None
	view = {
		"kind": kind,
		"tone": TONES[kind],
		"amount": amount,
		"reference": intent.name if intent else None,
		"summary": summary,
		"reload_url": reload_url,
		"celebrate": kind == "success" and came_back_paid,
		"hold_seconds": (summary or {}).get("hold_seconds")
		if kind in ("failed", "canceled", "pending", "unconfirmed")
		else None,
		"detail": detail or (context.get("error") if kind in ("failed", "error") else None),
	}
	view.update(_words(kind, intent, summary, amount, check_url, retry_url, continue_url))
	context.view = view
	context.title = view["title"]
	# The page opens on its own composition: the site's title band above it would print the title twice, and the breadcrumb would show
	# a customer « Wallee » (the band honours `show_page_header`, as the 404 does; frappe's breadcrumb, `no_breadcrumbs`).
	context.show_page_header = False
	context.no_breadcrumbs = 1


def refuse(context, why: str, title: str | None = None, primary: dict | None = None) -> None:
	"""The view of a payment link that opens no payment: why, and nothing to press but the way back (`primary`: `{label, url}`)."""
	context.view = {
		"kind": "not_found",
		"tone": TONES["not_found"],
		"title": title or _("There is nothing to pay here"),
		"text": why,
		"primary": primary or {"label": _("Back to the site"), "url": "/"},
	}
	context.title = context.view["title"]
	context.show_page_header = False
	context.no_breadcrumbs = 1


def _appointment_now(summary: dict | None) -> str:
	"""What the appointment behind a payment that did not go through is now, as the app that knows it says (``confirmed``).

	A payment left at the gateway said « not confirmed yet » of an appointment the site had confirmed at its invoice, its
	confirmation already sent (maintenance#2981). An appointment paid online is now held until its money comes; one that stands
	and has only its payment left (an invoice of the office paid by its link) is said booked.
	"""
	if not summary or summary.get("owed"):
		# What is owed for an appointment that is over (a fee) says nothing of the appointment
		return ""
	if summary.get("hire"):
		return " " + (
			_("Your booking is made: only its payment is left.")
			if summary.get("confirmed")
			else _("Your booking is not confirmed yet.")
		)
	if summary.get("confirmed"):
		return " " + _("Your appointment is booked: only its payment is left.")
	return " " + _("Your appointment is not confirmed yet.")


def _words(
	kind: str,
	intent,
	summary: dict | None,
	amount: str | None,
	check_url: str | None,
	retry_url: str | None = None,
	continue_url: str | None = None,
) -> dict:
	"""The title, the sentences and the actions of one state."""
	back = {"label": _("Back to the site"), "url": "/"}
	write = {"label": _("Write to us"), "url": "/contact"}
	retry = (summary or {}).get("retry_url") or retry_url or "/checkout"
	hire = bool((summary or {}).get("hire"))

	if kind == "success":
		if summary and not summary.get("owed"):
			first = summary.get("first_name")
			words = {
				"title": _("Your booking is confirmed") if hire else _("Your appointment is confirmed"),
				"text": _("Thank you {0}, your payment has arrived.").format(first)
				if first
				else _("Thank you, your payment has arrived."),
				"primary": {"label": _("Add to my calendar"), "url": calendar_url(intent)}
				if summary.get("events")
				else back,
				"secondary": back if summary.get("events") else None,
				"foot": _("Something in the way? Reply to the confirmation email.")
				if hire
				else _(
					"Something in the way? Reply to the confirmation email: we will move or cancel your appointment."
				),
			}
		else:
			words = {
				"title": _("Payment received"),
				"text": _("Thank you, your payment of {0} has arrived.").format(amount)
				if amount
				else _("Thank you, your payment has arrived."),
				"primary": {"label": _("Continue"), "url": continue_url or "/"},
			}
		return words

	if kind == "pending":
		return {
			"title": _("We are confirming your payment"),
			"text": _("Your bank has answered. All that is left is to record it: it takes a few seconds."),
			"note": _("Do not close this page: it updates by itself."),
			"slow_title": _("This is taking longer than expected"),
			"slow_text": _(
				"You can close this page. As soon as the payment is confirmed you receive an email."
			),
			"slow_note": _("If you have already paid, do not pay a second time: wait for that email."),
		}

	if kind == "unconfirmed":
		return {
			"title": _("This is taking longer than expected"),
			"text": _("You can close this page. As soon as the payment is confirmed you receive an email."),
			"note": _("If you have already paid, do not pay a second time: wait for that email."),
			"primary": {"label": _("Check now"), "url": check_url} if check_url else None,
			# Never to whoever has just paid: a second payment is what this page warns against
			"secondary": None
			if intent is not None and intent.status == "succeeded"
			else {"label": _("Try paying again"), "url": retry},
		}

	if kind == "failed":
		return {
			"title": _("The payment did not go through"),
			"text": _("The payment was not completed. Nothing has been charged.") + _appointment_now(summary),
			"primary": {"label": _("Try paying again"), "url": retry},
			"secondary": back,
		}

	if kind == "canceled":
		return {
			"title": _("You left the payment"),
			"text": _("No amount has been taken.") + _appointment_now(summary),
			"primary": {"label": _("Resume the payment"), "url": retry},
			"secondary": back,
		}

	if kind == "released":
		given = intent is not None and intent.status == "refunded"
		return {
			"title": _("These dates are no longer held") if hire else _("This time is no longer held"),
			"text": _("The time to pay ran out and what you had chosen was given back.")
			if hire
			else _("The time to pay ran out and the time slot was given back."),
			"note": _("Your payment has been given back to you.")
			if given
			else _(
				"If your payment arrived after that, it is given back to you automatically: you receive an email."
			),
			"primary": {
				"label": _("Choose other dates") if hire else _("Choose another time"),
				"url": (summary or {}).get("retry_url") or "/",
			},
		}

	if kind == "refunded":
		return {
			"title": _("Payment refunded"),
			"text": _("Your payment of {0} has been given back to you.").format(amount)
			if amount
			else _("Your payment has been given back to you."),
			"note": _(
				"It goes back to the card or the account that paid, and can take a few days to show at your bank."
			),
			"primary": back,
		}

	if kind == "error":
		return {
			"title": _("We could not finish your order"),
			"text": _(
				"Something went wrong after the payment. Please write to us with the reference below: we will find your payment."
			),
			"primary": write,
			"secondary": back,
		}

	# not_found
	return {
		"title": _("We cannot find this payment here"),
		"text": _(
			"This link only works in the browser where the payment was made. That does not mean nothing was paid."
		),
		"todo": [
			{
				"lead": _("Did you pay?"),
				"text": _("Look in your inbox: a confirmation email arrives. Check your junk mail too."),
			},
			{
				"lead": _("Nothing after ten minutes?"),
				"text": _("Write to us with the time of the payment: we will find it."),
			},
			{
				"lead": _("Did you not pay?"),
				"text": _("Nothing has been charged. Start your order or your booking again."),
			},
		],
		"primary": write,
		"secondary": back,
	}


def calendar_file(summary: dict) -> str:
	"""The summary's ``events`` as an iCalendar file: one event each, in the salon's own time (no zone: the calendar reads it where she is)."""
	from frappe.utils import get_datetime, now_datetime

	def text(value) -> str:
		return (
			str(value or "")
			.replace("\\", "\\\\")
			.replace(";", "\\;")
			.replace(",", "\\,")
			.replace("\n", "\\n")
		)

	def stamp(value) -> str:
		return get_datetime(value).strftime("%Y%m%dT%H%M%S")

	lines = [
		"BEGIN:VCALENDAR",
		"VERSION:2.0",
		"PRODID:-//Neoffice//Payment return//FR",
		"CALSCALE:GREGORIAN",
		"METHOD:PUBLISH",
	]
	now = now_datetime().strftime("%Y%m%dT%H%M%S")
	for index, event in enumerate(summary.get("events") or []):
		lines += [
			"BEGIN:VEVENT",
			f"UID:{event.get('uid') or index}-{stamp(event['start'])}@payment-return",
			f"DTSTAMP:{now}",
			f"DTSTART:{stamp(event['start'])}",
			f"DTEND:{stamp(event['end'])}",
			f"SUMMARY:{text(event.get('title'))}",
		]
		if event.get("description"):
			lines.append(f"DESCRIPTION:{text(event['description'])}")
		if event.get("place"):
			lines.append(f"LOCATION:{text(event['place'])}")
		lines.append("END:VEVENT")
	lines.append("END:VCALENDAR")
	return "\r\n".join(lines) + "\r\n"
