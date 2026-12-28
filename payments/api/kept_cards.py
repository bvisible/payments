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
- nothing here charges by itself: ``charge`` is called by somebody's gesture.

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


def supports(provider: str, channel: str) -> bool:
	"""Whether a card can be kept by this provider on this channel."""
	return bool(resolve_driver(provider, channel).keeps_cards)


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
	if card.status == "Removed":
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
	if card.status != "Kept":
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


def remove(name: str) -> None:
	"""Have the provider forget the card. What was accepted, and what was charged, stay written."""
	card = _locked(name)
	if card.status == "Removed":
		return
	if card.provider_method_id:
		_driver(card.provider, card.channel).forget_card(_method(card))
	_gone(card)
	frappe.db.commit()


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
