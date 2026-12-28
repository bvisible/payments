# //// Neoffice — added file (no upstream equivalent). One door to keep a card, charge it later and remove it, whatever the provider.
# //// A deposit is money taken before; here nothing is taken unless the customer does not come (asked by Jérémy, 24.12.2026).
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""A card kept with its owner's agreement, and charged later.

``ask`` opens the agreement, ``read`` says whether the card was given, ``charge`` takes a sum she accepted, ``remove`` has the
provider forget it. ``supports`` says whether a provider does it at all: only the ones whose driver was proven do.

Four rules hold for every caller:

- the card never comes here: the provider's reference, the brand, four digits, the expiry, and the text she accepted;
- nobody is charged more than the amount of that text;
- one purpose is charged once. Its payment is opened and written down before any money moves, then confirmed: a second click, or
  a click after an answer that was lost, finds that payment and can only confirm it again;
- nothing here charges by itself: ``charge`` is called by somebody's gesture;
- a card that is to go is asked back until the provider has let it go (``finish_removals``), and charged no more meanwhile.

These are the functions the screens' own methods call, after they have checked who asks: none is an HTTP entry. ``ask``, ``read``,
``charge`` and ``remove`` commit what they have asked of the provider, whatever becomes of the request.
"""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe import _

from payments.drivers.base import IntentRequest, KeptMethod
from payments.drivers.registry import resolve_driver

DOCTYPE = "Kept Card"
#: What ``charge`` answers. REFUSED took nothing and says why; UNKNOWN is read again before anything else is asked.
PAID, REFUSED, UNKNOWN = "paid", "refused", "unknown"
NO_ANSWER = "no_answer"
_OPEN = ("requires_action", "processing")
#: An agreement nobody gave a card for is closed after this long, and one pass of the sweeps takes so many cards.
_ASKED_FOR_HOURS = 24
_AT_A_TIME = 100


def supports(provider: str, channel: str) -> bool:
	"""Whether a card can be kept by this provider on this channel."""
	return bool(resolve_driver(provider, channel).keeps_cards)


def summary_of(name: str) -> dict:
	"""What this card was asked for, as the app that asked says it (hook ``kept_card_summary``), `{}` when none does.

	The page where the card is given reads ``payee``, ``title``, ``when``, ``lines`` (``{"label", "value"}``, what each case costs),
	``text`` (the rule in one sentence), ``hold_seconds``, ``back_url``, ``cancelled`` (what it was for is gone) and ``next_url``:
	where she goes once it is given."""
	for method in frappe.get_hooks("kept_card_summary") or []:
		try:
			found = frappe.get_attr(method)(name)
		except Exception:
			frappe.log_error(
				"Summary of a kept card failed", f"{name} hook={method}\n{frappe.get_traceback()}"
			)
			continue
		if found:
			return found
	return {}


def ask(
	provider: str,
	channel: str,
	*,
	amount: int,
	currency: str,
	text: str,
	text_version: str,
	customer: str | None = None,
	reference_doctype: str | None = None,
	reference_name: str | None = None,
) -> str:
	"""Open the agreement of a customer who accepted ``text`` for at most ``amount`` (smallest unit); the Kept Card's name.

	The card itself is given on the provider's fields, on a page of ours."""
	driver = _driver(provider, channel)
	card = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"status": "Asked",
			"provider": provider,
			"channel": channel,
			"amount": int(amount),
			"currency": currency,
			"accepted_text": text,
			"text_version": text_version,
			"accepted_on": frappe.utils.now_datetime(),
			"customer": customer,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
		}
	).insert(ignore_permissions=True)
	asked = driver.ask_for_card(card.name)
	card.db_set({"provider_reference": asked.reference, "provider_customer_id": asked.customer_id})
	frappe.db.commit()
	return card.name


def read(name: str) -> str:
	"""Ask the provider where this card is; its status here, « Asked », « Kept » or « Removed »."""
	card = _locked(name)
	if card.status == "Removed" or card.removal_asked_on:
		return card.status
	try:
		said = _driver(card.provider, card.channel).read_kept_card(card.provider_reference)
	except Exception:
		frappe.log_error("A kept card could not be read", f"{name}\n{frappe.get_traceback()}")
		return card.status
	if said.status == "kept":
		_write(card, said)
	elif said.status == "removed":
		_gone(card)
	frappe.db.commit()
	return card.status


def charge(
	name: str,
	amount: int,
	purpose: str,
	*,
	reference_doctype: str | None = None,
	reference_name: str | None = None,
	metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
	"""Take ``amount`` (smallest unit) from this card for ``purpose``, once.

	``purpose`` names what is charged (« absence:<appointment> »). Answers ``status`` (paid, refused, unknown), ``intent`` (the
	Payment Intent, which books and refunds like any other), ``reason`` (the provider's code) and, when refused, ``pay_url``: the page
	where she can pay that same payment herself."""
	card = _locked(name)
	intent = _payment_for(card, purpose)
	if intent and intent.status in ("succeeded", "refunded"):
		return _answer(intent)
	if card.status != "Kept" or card.removal_asked_on:
		frappe.throw(_("This card is no longer kept: it cannot be charged."))
	driver = _driver(card.provider, card.channel)
	if intent and int(intent.amount) != int(amount):
		# Another sum is another payment: the first is closed at the provider, which may answer that it was paid
		from payments.api.intent import cancel_intent

		cancel_intent(intent.name, reason="another_amount")
		intent = frappe.get_doc("Payment Intent", intent.name, for_update=True)
		if intent.status != "canceled":
			answer = _answer(intent)
			return answer if answer["status"] == PAID else {**answer, "status": UNKNOWN, "reason": NO_ANSWER}
		intent = None
	if not intent:
		intent = _opened(card, driver, int(amount), purpose, reference_doctype, reference_name, metadata)
		frappe.db.commit()
		if intent.status == "canceled":
			return _answer(intent)
		# The commit let go of the card: whoever was waiting for it may have charged this payment meanwhile
		_locked(name)
		intent = frappe.get_doc("Payment Intent", intent.name, for_update=True)
		if intent.status not in _OPEN:
			return _answer(intent)
	_settle(intent, driver.confirm_charge(intent.provider_intent_id, _method(card)))
	frappe.db.commit()
	return _answer(intent)


def read_charge(intent_name: str) -> dict[str, Any]:
	"""Where a charge is; one nobody answered for is asked about again. Nothing is ever charged here."""
	intent = frappe.get_doc("Payment Intent", intent_name, for_update=True)
	if intent.status in _OPEN:
		said = resolve_driver(intent.provider, intent.channel).get_status(intent.provider_intent_id)
		if not said.error_code:
			if said.status == "requires_action":
				known = intent.error_code if intent.error_code != NO_ANSWER else None
				said.error_code = known or "not_charged"
				said.error_message = said.error_message or intent.error_message
			_settle(intent, said)
			frappe.db.commit()
	return _answer(intent)


def remove(name: str) -> bool:
	"""Have the provider forget the card, or close an agreement no card was given for; whether it is done.

	It is written down before the provider is asked: one that does not answer is asked again by the scheduler until it does
	(``finish_removals``). What was accepted, and what was charged, stay written."""
	card = _locked(name)
	if card.status == "Removed":
		return True
	if not card.removal_asked_on:
		card.db_set("removal_asked_on", frappe.utils.now_datetime())
		frappe.db.commit()
		card = _locked(name)
	try:
		_forget(card)
	except Exception:
		frappe.log_error("A kept card could not be removed", f"{name}\n{frappe.get_traceback()}")
		frappe.db.commit()
		return False
	_gone(card)
	frappe.db.commit()
	return True


def finish_removals() -> None:
	"""Scheduler, every five minutes: the cards asked back and not let go yet, the one asked about longest ago first."""
	for name in _waiting({"removal_asked_on": ["is", "set"]}):
		remove(name)
		_seen(name)


def read_asked() -> None:
	"""Scheduler, every five minutes: the cards asked for and not given yet. The customer may have closed the page as she gave it;
	an agreement left without a card for a day is closed."""
	too_old = frappe.utils.add_to_date(None, hours=-_ASKED_FOR_HOURS)
	for name in _waiting({"status": "Asked", "removal_asked_on": ["is", "not set"]}):
		try:
			if read(name) == "Asked" and frappe.db.get_value(DOCTYPE, name, "creation") < too_old:
				remove(name)
		except Exception:
			# What an app does of a card that was given failed: said, and the next pass tries again
			frappe.db.rollback()
			frappe.log_error("A card asked for could not be followed", f"{name}\n{frappe.get_traceback()}")
		_seen(name)


def _waiting(filters: dict) -> list[str]:
	before = frappe.utils.add_to_date(None, minutes=-5)
	return frappe.get_all(
		DOCTYPE,
		filters={"status": ["!=", "Removed"], **filters, "modified": ["<", before]},
		order_by="modified asc",
		limit_page_length=_AT_A_TIME,
		pluck="name",
	)


def _seen(name: str) -> None:
	"""Asked about just now, whatever was answered: the next pass begins with the others."""
	frappe.db.set_value(DOCTYPE, name, "modified", frappe.utils.now_datetime(), update_modified=False)
	frappe.db.commit()


def _forget(card) -> None:
	"""The provider lets go of what it holds. An agreement that looks open here may have got its card a moment ago: it is read first."""
	if not card.provider_reference:
		return
	driver = _driver(card.provider, card.channel)
	method = _method(card)
	if not method.method_id:
		method = driver.read_kept_card(card.provider_reference)
		if method.status == "asked":
			return driver.close_card_request(card.provider_reference)
	if method.method_id and method.status == "kept":
		driver.forget_card(method)


def _driver(provider: str, channel: str):
	driver = resolve_driver(provider, channel)
	if not driver.keeps_cards:
		frappe.throw(_("{0} cannot keep a card here.").format(provider))
	return driver


def _locked(name: str):
	return frappe.get_doc(DOCTYPE, name, for_update=True)


def _method(card) -> KeptMethod:
	return KeptMethod(
		status="kept",
		reference=card.provider_reference,
		customer_id=card.provider_customer_id,
		method_id=card.provider_method_id,
	)


def _write(card, said: KeptMethod) -> None:
	card.db_set(
		{
			"status": "Kept",
			"provider_customer_id": said.customer_id,
			"provider_method_id": said.method_id,
			"brand": said.brand,
			"last4": said.last4,
			"expiry_month": said.expiry_month,
			"expiry_year": said.expiry_year,
		}
	)


def _gone(card) -> None:
	card.db_set({"status": "Removed", "removed_on": frappe.utils.now_datetime(), "provider_method_id": None})


def _payments_of(card) -> list[Any]:
	"""The payments that charged this card, or still can, newest first: read past this request's snapshot.

	A second click waits for the card behind the first, with a view of the database from before it: a plain read would not see
	the payment the first click has just opened, and would open another."""
	intent = frappe.qb.DocType("Payment Intent")
	return (
		frappe.qb.from_(intent)
		.select(intent.name, intent.amount, intent.metadata_json)
		.where(intent.kept_card == card.name)
		.where(intent.status.notin(("canceled", "failed")))
		.orderby(intent.creation, order=frappe.qb.desc)
		.for_update()
		.run(as_dict=True)
	)


def _payment_for(card, purpose: str):
	for row in _payments_of(card):
		if (frappe.parse_json(row.metadata_json or "{}")).get("purpose") == purpose:
			return frappe.get_doc("Payment Intent", row.name, for_update=True)
	return None


def _opened(card, driver, amount, purpose, reference_doctype, reference_name, metadata):
	"""A payment opened at the provider, no money taken, its reference written here; « canceled » when it could not be opened."""
	taken = sum(row.amount for row in _payments_of(card))
	if amount <= 0 or taken + amount > card.amount:
		frappe.throw(
			_("{0} is more than what was accepted with this card.").format(
				frappe.utils.fmt_money((taken + amount) / 100, currency=card.currency)
			)
		)
	intent = frappe.get_doc(
		{
			"doctype": "Payment Intent",
			"status": "requires_action",
			"provider": card.provider,
			"channel": card.channel,
			"provider_channel_settings": frappe.db.get_value(
				"Provider Channel Settings", {"provider": card.provider, "channel": card.channel}
			),
			"amount": amount,
			"currency": card.currency,
			"kept_card": card.name,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"metadata_json": json.dumps({**(metadata or {}), "purpose": purpose}),
		}
	).insert(ignore_permissions=True)
	try:
		answer = driver.open_charge(
			IntentRequest(intent_name=intent.name, amount=amount, currency=card.currency), _method(card)
		)
	except Exception as exc:
		frappe.log_error("The charge of a kept card was not opened", f"{card.name}\n{frappe.get_traceback()}")
		intent.transition_to(
			"canceled", event_source="api", error_code="not_opened", error_message=str(exc)[:140]
		)
		return intent
	intent.db_set("provider_intent_id", answer.provider_intent_id)
	return intent


def _settle(intent, said) -> None:
	"""Write what the provider answered on the payment: moved, or left open with the reason it was not taken."""
	if said.status == "requires_action" or said.error_code == NO_ANSWER:
		if (intent.error_code, intent.error_message) != (said.error_code, said.error_message):
			intent.db_set({"error_code": said.error_code, "error_message": said.error_message})
			intent._log_event(intent.status, intent.status, "api", f"kept card: {said.error_code}")
		return
	intent.transition_to(
		said.status, event_source="api", payload_excerpt="kept card charged", ignore_invalid=True
	)


def _answer(intent) -> dict[str, Any]:
	if intent.status in ("succeeded", "refunded"):
		return {"status": PAID, "intent": intent.name, "reason": None}
	if intent.status == "processing" or intent.error_code == NO_ANSWER:
		return {"status": UNKNOWN, "intent": intent.name, "reason": NO_ANSWER}
	answer = {"status": REFUSED, "intent": intent.name, "reason": intent.error_code or intent.status}
	if intent.status == "requires_action":
		answer["pay_url"] = resolve_driver(intent.provider, intent.channel).page_to_pay(intent.name)
	return answer
