# //// Neoffice — added file (no upstream equivalent). The salon's bookings asked a payment back in the right way (read
# //// first, ask once, read again) and the till did not: it asked once per payment, and the second article a customer
# //// brought back was never refunded (26.12.2026). One copy, for whoever gives money back.
"""Giving money back by the provider that took it, whole or part after part.

``give_back_from`` gives back a part of what a document was paid, ``give_back`` a part of one payment, ``payments_of``
says what each payment still holds. Amounts are in the smallest unit. Nothing is raised but a lock error: the caller has
already cancelled or taken back what was sold, and has to say what became of the money.
"""

from __future__ import annotations

import json
from typing import Any

import frappe

from payments.api import intent as intent_api

REFUNDED, NONE, UNKNOWN = "refunded", "none", "unknown"
#: Where a payment keeps the refund nobody answered for: a key of its metadata.
UNANSWERED = "refund_unanswered"
_FIELDS = ["name", "status", "amount", "refunded_amount", "provider", "provider_intent_id", "metadata_json"]


def payments_of(reference_doctype: str, reference_name: str) -> list[Any]:
	"""The settled payments of a document, oldest first, each with ``already`` (what went back of it) and ``left`` (what it
	still holds). A payment closed without its amount being known (given back from the provider's own page) has ``already``
	None, and holds nothing that can be asked."""
	rows = frappe.get_all(
		"Payment Intent",
		filters={
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"status": ["in", ["succeeded", "refunded"]],
		},
		fields=_FIELDS,
		order_by="creation asc",
	)
	for row in rows:
		row.already = _went_back(row)
		row.left = 0 if row.already is None else max(row.amount - row.already, 0)
	return rows


def give_back_from(
	reference_doctype: str,
	reference_name: str,
	amount: int,
	provider: str | None = None,
	purpose: str | None = None,
) -> list[Any]:
	"""Give back ``amount`` of what a document was paid (by ``provider``, when one is named): its payments one after the
	other, each for no more than it still holds. The answer is one ``{payment, amount, said}`` per payment asked, ``said``
	and ``purpose`` as in ``give_back``. What they come to may be less than ``amount``: the payments hold no more.

	What a provider refuses is asked of the next payment; what it may have sent is asked of nobody else. What is left when a
	payment was closed without its amount is ``unknown`` too, and asked of nobody: it is to be looked for at the provider.
	"""

	def paid():
		return [p for p in payments_of(reference_doctype, reference_name) if provider in (None, p.provider)]

	for payment in paid():
		# An earlier refund nobody answered for is counted first: it changes what the payment still holds
		if (waiting := _unanswered(payment)) and waiting["purpose"] != purpose:
			_settle(payment.name, waiting)
	parts, left = [], amount
	for payment in paid():
		if part := min(left, payment.left):
			said = give_back(payment.name, part, purpose)
			parts.append(frappe._dict(payment=payment, amount=part, said=said))
			left -= 0 if said == NONE else part
	# A payment closed from the provider's own page may be this money, gone back already: said as holding nothing, it was
	# given back a second time by hand (26.12.2026)
	closed = [payment for payment in paid() if payment.already is None]
	if left > 0 and closed:
		parts.append(frappe._dict(payment=closed[0], amount=left, said=UNKNOWN))
	return parts


def give_back(intent_name: str, amount: int | None = None, purpose: str | None = None) -> str:
	"""Ask the provider to give back ``amount`` (the whole payment when None): ``refunded``, ``none`` (nothing went back) or
	``unknown`` (the provider did not answer, or cannot say).

	``refund_intent`` refuses alike what a provider refused and what it never answered. Said as still here, that money would
	go back a second time, by hand. So the provider is asked what became of this refund before it is asked for it (an earlier
	try may have gone through) and after it failed.

	``purpose`` names what the money is given back for. A refund that stayed unknown is kept with it on the payment: a refund
	is named at its provider by its amount and by what went back before, so the next one of the same amount would find the
	first and take it for its own. The first is settled first; until it is, nothing more is asked of this payment.
	"""
	payment = _locked(intent_name)
	waiting = _unanswered(payment)
	if waiting:
		said = _settle(intent_name, waiting)
		if said == UNKNOWN:
			return UNKNOWN
		if said == REFUNDED and waiting["purpose"] == purpose and amount in (None, waiting["amount"]):
			return REFUNDED
		payment = _locked(intent_name)
	already = _went_back(payment) if payment else None
	if already is None:
		return UNKNOWN
	asked = amount or payment.amount
	if already + asked > payment.amount:
		return UNKNOWN if already else NONE
	said = _ask(intent_name, amount, asked, already)
	if said == UNKNOWN:
		_keep(intent_name, {"amount": asked, "already": already, "purpose": purpose})
	return said


def name_of(provider: str) -> str:
	"""A provider as anybody at a counter knows it: its label without the note kept there for whoever set it up
	(« Wallee (migrated from wallee_integration) »)."""
	label = (
		(provider and frappe.db.get_value("Payment Provider", provider, "display_label")) or provider or ""
	)
	return label.split(" (")[0].strip() or label


def _ask(intent_name: str, amount: int | None, asked: int, already: int) -> str:
	muted, frappe.flags.mute_messages = frappe.flags.mute_messages, True
	try:
		said = intent_api.read_refund(intent_name, asked, **_after(already))
		if said not in (REFUNDED, "processing"):
			try:
				intent_api.refund_intent(intent_name, asked if already else amount, **_after(already))
				return REFUNDED
			except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
				# The database has undone this request: nothing can be written in it any more
				raise
			except Exception as error:
				frappe.log_error("A refund was not made", f"intent={intent_name} amount={asked}: {error}")
			said = intent_api.read_refund(intent_name, asked, **_after(already))
	finally:
		frappe.flags.mute_messages = muted
	return said if said in (REFUNDED, NONE) else UNKNOWN


def _settle(intent_name: str, refund: dict[str, Any]) -> str:
	"""The refund nobody answered for, asked about again: once the provider can say, the payment counts it and forgets it."""
	said = intent_api.read_refund(intent_name, refund["amount"], **_after(refund["already"]))
	if said not in (REFUNDED, NONE):
		return UNKNOWN
	if said == REFUNDED:
		_count(intent_name, refund)
	_keep(intent_name, None)
	return said


def _count(intent_name: str, refund: dict[str, Any]) -> None:
	"""Write how much went back on a payment its provider's event has closed meanwhile: the event does not say it, and what is left
	of the payment could not go back any more."""
	payment = _locked(intent_name)
	if payment.status == "refunded" and not payment.refunded_amount and not refund["already"]:
		frappe.get_doc("Payment Intent", intent_name).gave_back(
			refund["amount"], event_source="poll", payload_excerpt="refund -> closed by the provider's event"
		)


def _locked(intent_name: str):
	return frappe.db.get_value("Payment Intent", intent_name, _FIELDS, as_dict=True, for_update=True)


def _went_back(payment) -> int | None:
	"""What went back of a payment; None when it is closed and nobody wrote how much, or was never settled."""
	if payment.status == "succeeded":
		return 0
	return (payment.refunded_amount or None) if payment.status == "refunded" else None


def _after(already: int) -> dict[str, int]:
	return {"already": already} if already else {}


def _unanswered(payment) -> dict[str, Any] | None:
	return frappe.parse_json(payment.metadata_json or "{}").get(UNANSWERED) if payment else None


def _keep(intent_name: str, refund: dict[str, Any] | None) -> None:
	metadata = frappe.parse_json(_locked(intent_name).metadata_json or "{}")
	metadata.pop(UNANSWERED, None)
	if refund:
		metadata[UNANSWERED] = refund
	frappe.db.set_value(
		"Payment Intent", intent_name, "metadata_json", json.dumps(metadata), update_modified=False
	)
