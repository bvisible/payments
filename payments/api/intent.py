# //// Neoffice — added file (no upstream equivalent). The Payment Intent lifecycle API —
# //// create / status / cancel / refund — uniform across PSPs: it resolves a driver from
# //// the (provider, channel) binding of ADR-001/004 and drives the single fact table.
# //// Upstream fuses PSP credentials, channel and business logic into one settings
# //// doctype per PSP, so it has no Payment Intent, no driver registry, and no
# //// cross-PSP entry point to expose.
# //// Commits: e32ecf5 2026-05-13 "feat(payments): Phase 1 — unified payment driver layer (Provider × Channel × Driver)"
# ////          78d9240 2026-08-21 "fix(payments): actually release a frozen card reader instead of just reporting it"
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""Public API for Payment Intent lifecycle.

They sit on top of the driver registry to provide a uniform interface across PSPs.
They are the Python API the checkouts call (as a guest, a shop customer, a
cashier or a technician), so they check no session user: their HTTP doors, with
the Payment Intent permissions, are in :mod:`payments.api.intent_http`.

Endpoints:
- :func:`create_intent` — build a new Payment Intent + call the driver.
- :func:`get_intent_status` — read current FSM state.
- :func:`cancel_intent` — cancel an in-flight intent.
- :func:`refund_intent` — refund a settled intent.
"""

from __future__ import annotations

import json
import time
from typing import Any

import frappe
from frappe import _

from payments.drivers.base import IntentRequest
from payments.drivers.registry import resolve_driver


def _serialize_intent_for_client(intent_doc) -> dict[str, Any]:  # noqa: ANN001
	"""Return a JSON-safe dict suitable for sending to the POS / web frontend."""
	next_action_payload = {}
	if intent_doc.next_action_payload:
		try:
			next_action_payload = json.loads(intent_doc.next_action_payload)
		except (ValueError, TypeError):
			next_action_payload = {}
	return {
		"intent_name": intent_doc.name,
		"status": intent_doc.status,
		"amount": intent_doc.amount,
		"currency": intent_doc.currency,
		"provider": intent_doc.provider,
		"channel": intent_doc.channel,
		"device": intent_doc.device,
		"provider_intent_id": intent_doc.provider_intent_id,
		"client_secret": intent_doc.client_secret,
		"next_action_type": intent_doc.next_action_type,
		"next_action_payload": next_action_payload,
		"error_code": intent_doc.error_code,
		"error_message": intent_doc.error_message,
	}


# //// Neoffice — not an HTTP entry any more (maintenance#1732): its path answers through
# //// payments.api.intent_http.create_intent (hooks.override_whitelisted_methods), which asks for the Payment Intent
# //// permissions this function cannot ask for, since guests and cashiers reach it through the checkouts. That door
# //// takes POST only (maintenance#1721): over GET, Frappe rolls the request's transaction back, so a refund made by
# //// opening an address returned the money at the PSP and left the intent `succeeded` (TWINT, osiris, 19.10).
def create_intent(
	provider: str,
	channel: str,
	amount: int,
	currency: str,
	reference_doctype: str | None = None,
	reference_name: str | None = None,
	device: str | None = None,
	metadata: dict[str, Any] | str | None = None,
) -> dict[str, Any]:
	"""Create a Payment Intent and request its creation at the provider.

	Returns a dict ready to be consumed by the frontend (intent_name + next_action).
	Raises ``frappe.ValidationError`` or ``DriverResolutionError`` on misconfiguration.
	"""
	amount = int(amount)
	currency = (currency or "").strip().upper()
	if amount <= 0:
		frappe.throw(_("amount must be > 0"))

	# Normalize metadata: accept dict or JSON string from HTTP.
	if isinstance(metadata, str):
		try:
			metadata_dict = json.loads(metadata) if metadata else {}
		except (ValueError, TypeError) as exc:
			frappe.throw(_("metadata is not valid JSON: {0}").format(exc))
	else:
		metadata_dict = metadata or {}
	if not isinstance(metadata_dict, dict):
		frappe.throw(_("metadata must be a JSON object"))

	# Find the binding so we can stamp it on the Intent for traceability.
	binding_name = frappe.db.get_value(
		"Provider Channel Settings", {"provider": provider, "channel": channel}, "name"
	)

	# 1. Create the Payment Intent in `requires_action` state.
	intent_doc = frappe.get_doc(
		{
			"doctype": "Payment Intent",
			"status": "requires_action",
			"provider": provider,
			"channel": channel,
			"provider_channel_settings": binding_name,
			"device": device,
			"amount": amount,
			"currency": currency,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"metadata_json": json.dumps(metadata_dict) if metadata_dict else None,
		}
	).insert(ignore_permissions=True)

	# 2. Resolve the driver and build an IntentRequest.
	driver = resolve_driver(provider, channel)
	device_id = None
	if device:
		device_id = frappe.db.get_value("Payment Device", device, "provider_device_id")
	request = IntentRequest(
		intent_name=intent_doc.name,
		amount=amount,
		currency=currency,
		reference_doctype=reference_doctype,
		reference_name=reference_name,
		device_id=device_id,
		metadata=metadata_dict,
	)

	# 3. Ask the driver to create the provider-side intent.
	# Errors are logged and surfaced; the Frappe Intent stays in requires_action so
	# the caller can retry without producing a duplicate. The provider-side ID is
	# stamped only on success.
	try:
		response = driver.create_intent(request)
	except Exception as exc:  # noqa: BLE001 — driver-agnostic catch
		frappe.log_error("create_intent driver error", f"Intent {intent_doc.name}: {exc!r}")
		intent_doc.transition_to(
			"failed",
			event_source="api",
			error_code="driver_exception",
			error_message=str(exc)[:140],
			ignore_invalid=True,
		)
		raise

	# 4. Persist driver response back to the Payment Intent.
	updates: dict[str, Any] = {
		"provider_intent_id": response.provider_intent_id,
		"client_secret": response.client_secret,
		"next_action_type": response.next_action_type,
		"next_action_payload": (
			json.dumps(response.next_action_payload) if response.next_action_payload else None
		),
		"error_code": response.error_code,
		"error_message": response.error_message,
	}
	for k, v in updates.items():
		setattr(intent_doc, k, v)
	# //// Neoffice — the driver notes on the intent the account it opened the payment on (TWINT). This save wrote the
	# //// metadata of before over it, and the refund went to the provider's default account of the day.
	intent_doc.metadata_json = frappe.db.get_value("Payment Intent", intent_doc.name, "metadata_json")
	intent_doc.save(ignore_permissions=True)

	# 5. Drive the FSM based on the driver's reported status.
	intent_doc.transition_to(
		response.status,
		event_source="api",
		error_code=response.error_code,
		error_message=response.error_message,
		ignore_invalid=True,
	)

	# Reload to get the final state (transition_to() saves).
	intent_doc.reload()
	return _serialize_intent_for_client(intent_doc)


# //// Neoffice — not an HTTP entry any more (maintenance#1732): see create_intent.
def get_intent_status(intent_name: str) -> dict[str, Any]:
	"""Return the current state of a Payment Intent."""
	intent_doc = frappe.get_doc("Payment Intent", intent_name)
	return _serialize_intent_for_client(intent_doc)


# //// Neoffice — not an HTTP entry any more (maintenance#1732): see create_intent.
def cancel_intent(intent_name: str, reason: str | None = None) -> dict[str, Any]:
	"""Cancel a Payment Intent. No-op if already in a terminal state.

	``reason`` records WHY it was cancelled. Without it, a cancellation the
	cashier deliberately triggered and one that merely ran out of time are
	indistinguishable afterwards — and they call for opposite follow-ups.
	"""
	intent_doc = frappe.get_doc("Payment Intent", intent_name)
	if intent_doc.status in {"succeeded", "failed", "canceled", "refunded"}:
		return _serialize_intent_for_client(intent_doc)

	driver = resolve_driver(intent_doc.provider, intent_doc.channel)
	if intent_doc.provider_intent_id:
		try:
			answer = driver.cancel_intent(intent_doc.provider_intent_id)
		except Exception as exc:  # noqa: BLE001
			# The PSP refused to cancel. The commonest reason is the one that
			# costs money: the intent settled a moment ago and the webhook has
			# not landed yet — a PSP will not cancel a paid transaction.
			#
			# We used to mark it `canceled` anyway "to avoid orphans". That is
			# backwards: `canceled` is TERMINAL, so it buries a real payment as
			# cancelled — money taken, sale never recorded, and the till tells
			# the cashier to start over, charging the customer twice. An orphan
			# is merely untidy and gets flagged within the hour by
			# `pos_next.tasks.detect_uncollected_payments`; a wrongly-cancelled
			# payment is invisible.
			#
			# So: leave the status alone and let the webhook/poll settle it.
			# The caller must check the returned status rather than assume the
			# cancellation happened.
			frappe.log_error(
				"cancel_intent refused by PSP — status left untouched",
				f"Intent {intent_name} (status={intent_doc.status}, "
				f"provider_intent_id={intent_doc.provider_intent_id}): {exc!r}\n\n"
				"NOT marked canceled on purpose: the intent may have just been paid.",
			)
			# Leaving the status alone protects the books, but on a card terminal it
			# leaves the *hardware* frozen on "present your card" — the reader is not
			# released until someone cancels it, and the cashier has already pressed
			# the only button there is. So keep insisting in the background instead of
			# waiting up to five minutes for the scheduler.
			if intent_doc.channel == "terminal":
				frappe.enqueue(
					"payments.api.intent.release_stuck_terminal",
					queue="short",
					intent_name=intent_name,
					enqueue_after_commit=True,
				)
			intent_doc.reload()
			return _serialize_intent_for_client(intent_doc)

		# //// Neoffice — maintenance#2981: a hosted payment page is closed when its provider says so. Drivers answer a refusal
		# //// instead of raising, and the answer went unread: a Wallee page that cannot be voided was marked `canceled` while it
		# //// still took the card, the payment made on it was refused by this state machine, and nothing gave the money back.
		# //// The intent stays open, so that a payment made on it arrives, is booked or goes back. Tills and readers keep their
		# //// own rule (`release_stuck_terminal`, the sweep of Payrexx terminals).
		# //// Neoffice — maintenance#3017: a till's cancellation was recorded whatever the reader answered. The Payrexx
		# //// reader's « the card was tapped while we cancelled » (`raced_payment`) and Tap to Pay's « this payment already
		# //// exists » (`cancel_not_possible`) ended `canceled`, a final state: the webhook of that payment was refused by the
		# //// state machine and money taken stayed unbooked. An answer that is neither « canceled » nor « failed » is read
		# //// again at the provider: paid, the intent moves to `succeeded`, which books it; anything else leaves it as it is.
		# //// A failed cancellation keeps the till's rule below.
		if not intent_doc.channel.endswith("_web") and answer.status not in ("canceled", "failed"):
			return _what_the_provider_says_now(intent_doc, driver, answer)

		if intent_doc.channel.endswith("_web") and answer.status != "canceled":
			if answer.status == "failed":
				frappe.log_error(
					"cancel_intent refused by PSP — status left untouched",
					f"Intent {intent_name} (status={intent_doc.status}, "
					f"provider_intent_id={intent_doc.provider_intent_id}): "
					f"{answer.error_code!r} {answer.error_message!r}",
				)
			intent_doc.reload()
			return _serialize_intent_for_client(intent_doc)

	# //// Neoffice — the poller (fast_poll_intent, every few seconds) reads the cancellation at the PSP and may move
	# //// the intent to `canceled` while this request waited for the PSP's answer: saving the copy loaded above then
	# //// failed with TimestampMismatchError, and the shop showed "Error cancelling payment" for a payment that was
	# //// cancelled (maintenance#1721). Read it again; a terminal state set meanwhile is the answer.
	# //// The second read is a LOCKING one (20.10.2026): MariaDB runs in REPEATABLE READ, so a plain reload()
	# //// returns this request's snapshot, taken at the first read above, and never sees the poller's commit; the
	# //// save, which checks the row with SELECT … FOR UPDATE, did — the error came back from osiris's till. The
	# //// lock also makes the poller wait for this cancellation instead of racing it (it retries on a mismatch).
	# //// A state read that way is returned as read: a plain reload() after it would bring the snapshot back.
	terminal = {"succeeded", "failed", "canceled", "refunded"}
	intent_doc = frappe.get_doc("Payment Intent", intent_name, for_update=True)
	if intent_doc.status in terminal:
		return _serialize_intent_for_client(intent_doc)
	try:
		intent_doc.transition_to(
			"canceled",
			event_source="api",
			error_code=reason or None,
			ignore_invalid=True,
		)
	except frappe.TimestampMismatchError:
		intent_doc = frappe.get_doc("Payment Intent", intent_name, for_update=True)
		if intent_doc.status not in terminal:
			raise
		return _serialize_intent_for_client(intent_doc)
	intent_doc.reload()  # this request's own write: visible to a plain read
	return _serialize_intent_for_client(intent_doc)


# //// Neoffice — maintenance#3017, see `cancel_intent`.
def _what_the_provider_says_now(intent_doc, driver, answer) -> dict[str, Any]:  # noqa: ANN001
	"""A till's cancellation its reader did not take: the payment as the provider tells it now.

	Paid: moved to `succeeded`, which books it (reconciliation), and the till reads that answer. Still open, or not
	readable: left as it is, never cancelled and never booked on a guess; the webhook or the poll settles it, and a
	card reader still waiting is released in the background as after a refused cancellation.
	"""
	kwargs = {"device_id": intent_doc.device} if intent_doc.channel == "terminal" else {}
	try:
		now = driver.get_status(intent_doc.provider_intent_id, **kwargs).status
	except Exception as exc:  # noqa: BLE001 - what is not known is neither cancelled nor booked
		now = None
		frappe.log_error(
			"cancel_intent: the provider's state could not be read",
			f"Intent {intent_doc.name}: the cancellation answered {answer.status!r}, and reading the payment "
			f"again failed: {exc!r}. Left as it is for the webhook or the poll.",
		)
	if now == "succeeded":
		intent_doc = frappe.get_doc("Payment Intent", intent_doc.name, for_update=True)
		if intent_doc.status not in ("succeeded", "canceled", "refunded"):
			intent_doc.transition_to(
				"succeeded",
				event_source="api",
				payload_excerpt=f"cancel answered {answer.status}; the provider says the payment succeeded",
				ignore_invalid=True,
			)
		intent_doc.reload()
	elif intent_doc.channel == "terminal":
		frappe.enqueue(
			"payments.api.intent.release_stuck_terminal",
			queue="short",
			intent_name=intent_doc.name,
			enqueue_after_commit=True,
		)
	return _serialize_intent_for_client(intent_doc)


#: How hard to insist on releasing a frozen reader, and how long between tries.
#:
#: A NexGo N86 on 4G took 8 s to ~40 s to acknowledge a cancellation (measured
#: 2026-08-21), and sometimes ignored the first one outright. Six rounds of 10 s
#: covers that with room to spare while staying far below any job timeout.
_RELEASE_ROUNDS = 6
_RELEASE_INTERVAL_SECONDS = 10.0


def release_stuck_terminal(intent_name: str) -> None:
	"""Keep cancelling until the reader is actually free.

	A card terminal that was asked for a payment stays frozen on "present your
	card" until something cancels it. Cancelling is a *request*: the reply carries
	the payment's current state rather than the outcome, an early one can be
	dropped, and confirmation is slow. One attempt is therefore not a cancellation
	— it is the start of one.

	Left alone, the till shows a finished sale while the reader in front of the
	customer still takes cards. That is the whole reason this exists.

	Runs in the background, checks before acting (a payment that settled in the
	meantime must never be cancelled), and gives up quietly — the five-minute
	sweep in :func:`payments.api.webhook_payrexx.poll_pending_payrexx_transactions`
	is the backstop.
	"""
	final = {"succeeded", "failed", "canceled", "refunded"}
	for _round in range(_RELEASE_ROUNDS):
		intent_doc = frappe.get_doc("Payment Intent", intent_name)
		if intent_doc.status in final or not intent_doc.provider_intent_id:
			return

		driver = resolve_driver(intent_doc.provider, intent_doc.channel)
		reader_status = None
		try:
			reading = driver.get_status(intent_doc.provider_intent_id, device_id=intent_doc.device)
			status = reading.status
			reader_status = (
				str((reading.next_action_payload or {}).get("terminal_status") or "").strip().upper()
			)
		except Exception:  # noqa: BLE001 - a failed read is not a reason to stop
			status = None

		if reader_status == "TERMINATED":
			# The reader is already free, so there is nothing to release — and this is
			# the one state that cannot be read as an outcome: a paid card and a
			# cancelled request both end in TERMINATED, indistinguishably (see
			# NEEDS_HUMAN in payments/drivers/payrexx/_common.py). Cancelling now would
			# stamp `canceled` on what may well be a sale the customer paid for.
			frappe.log_error(
				"Terminal payment ended ambiguously — left for reconciliation",
				f"Intent {intent_name}: the reader reports TERMINATED, which covers "
				"both a completed payment and a cancelled one. Status left untouched; "
				"the webhook or the merchant transaction decides.",
			)
			return

		if status in final:
			# It resolved on its own — record that and leave the reader alone.
			intent_doc.transition_to(
				status,
				event_source="poll",
				payload_excerpt=f"terminal released ({status})",
				ignore_invalid=True,
			)
			frappe.db.commit()
			return

		try:
			response = driver.cancel_intent(intent_doc.provider_intent_id)
		except Exception:  # noqa: BLE001 - unconfirmed; that is what the loop is for
			time.sleep(_RELEASE_INTERVAL_SECONDS)
			continue

		intent_doc.reload()
		intent_doc.transition_to(
			response.status,
			event_source="api",
			payload_excerpt="terminal released after retry",
			ignore_invalid=True,
		)
		_set_device_status(intent_doc.device, "online")
		frappe.db.commit()
		return

	# Out of tries. A reader that acknowledges nothing over this long is not merely
	# slow — it is very likely asleep, off, or off the network, in which case no
	# amount of cancelling will reach it. Record that on the device so the till can
	# warn the cashier *before* the next sale instead of freezing again.
	_set_device_status(frappe.db.get_value("Payment Intent", intent_name, "device"), "offline")
	frappe.db.commit()
	frappe.log_error(
		"Terminal not released after repeated cancellations",
		f"Intent {intent_name}: the reader may still be waiting for a card, and is "
		f"most likely unreachable (asleep, powered off, or off the network). "
		f"Tried {_RELEASE_ROUNDS} times over "
		f"{int(_RELEASE_ROUNDS * _RELEASE_INTERVAL_SECONDS)}s; device marked offline.",
	)


def _set_device_status(device: str | None, status: str) -> None:
	"""Record what we just learned about a reader's reachability.

	Written from the only place that actually finds out: a cancellation either gets
	acknowledged or it does not. Nothing else in the stack talks to the hardware
	often enough to know.
	"""
	if not device:
		return
	if frappe.db.get_value("Payment Device", device, "status") != status:
		frappe.db.set_value("Payment Device", device, "status", status)


# //// Neoffice — not an HTTP entry any more (maintenance#1732): see create_intent.
def _refund_amount(amount) -> int | None:
	"""The amount to refund, in the smallest unit, or None for a full refund.

	maintenance#1310: ``int(amount) if amount else None`` read a form's "0" as 0 while it was a string, and as a FULL
	refund once the endpoint's annotation casts it to 0. Nothing but an absent or empty amount means « everything »
	now, and an amount that is not positive is refused instead of being guessed.
	"""
	if amount is None or amount == "":
		return None
	value = int(amount)
	if value <= 0:
		frappe.throw(_("A refund amount must be greater than zero"))
	return value


def refund_intent(intent_name: str, amount: int | None = None, already: int = 0) -> dict[str, Any]:
	"""Refund a settled Payment Intent. ``amount=None`` means full refund.

	``already``: what the caller read as gone back of this payment before (``refunded_amount``), to give back a further
	part of it. Without it a payment is refunded once, as it always was: a till that sends its refund again is refused.
	"""
	# //// Neoffice — maintenance#2296: under lock, before the provider is asked. Two refunds of one intent (a second
	# //// tab or till, a resend of the till) each read it « succeeded » and each asked the provider, which keys no
	# //// Payrexx refund: a partial amount went back twice. The second now waits for the first and finds it refunded.
	intent_doc = frappe.get_doc("Payment Intent", intent_name, for_update=True)
	amount = _refund_amount(amount)
	if already:
		_refuse_unless_that_much_is_left(intent_doc, amount, already)
	elif intent_doc.status != "succeeded":
		frappe.throw(
			_("Can only refund a Payment Intent in status 'succeeded' (current: {0})").format(
				intent_doc.status
			)
		)
	if not intent_doc.provider_intent_id:
		frappe.throw(_("Payment Intent has no provider_intent_id; cannot refund"))

	driver = resolve_driver(intent_doc.provider, intent_doc.channel)
	response = driver.refund(intent_doc.provider_intent_id, amount=amount, **_after(already))

	# Only record a refund the provider actually performed. Transitioning on the call
	# merely returning would mark money as returned that never left — and a customer
	# holding a receipt that says "refunded" while their account says otherwise is the
	# one outcome worse than a plain failure. A Payrexx void demonstrated exactly this
	# on 2026-08-20: it answered 200 with the payment untouched.
	if response.status not in ("refunded", "succeeded"):
		frappe.log_error(
			"Refund refused by provider",
			f"intent={intent_doc.name} provider={intent_doc.provider} "
			f"channel={intent_doc.channel} status={response.status!r} "
			f"code={response.error_code!r} message={response.error_message!r}",
		)
		frappe.throw(
			_("The provider did not perform the refund: {0}").format(
				response.error_message or response.error_code or response.status
			)
		)

	intent_doc.gave_back(
		amount or intent_doc.amount,
		event_source="api",
		error_code=response.error_code,
		error_message=response.error_message,
		payload_excerpt=f"{intent_doc.provider} refund -> {response.status}",
	)
	intent_doc.reload()
	return _serialize_intent_for_client(intent_doc)


# //// Neoffice — one payment can settle several things given back one after the other (a sheet of bookings, each cancelled
# //// on its day). The first refund closed the payment, and nothing more could go back by the provider.
def _refuse_unless_that_much_is_left(intent_doc, amount: int | None, already: int) -> None:
	"""A further part of a payment: refused unless it went back as far as the caller believes, and holds what is asked.

	Two requests that read the same `already` cannot both pass: the second waits for the lock and finds another figure."""
	if not amount:
		frappe.throw(_("A refund amount must be greater than zero"))
	went = intent_doc.refunded_amount or 0
	if intent_doc.status != "refunded" or went != already or went + amount > intent_doc.amount:
		frappe.throw(_("This payment does not hold what is asked back any more"))


def _after(already: int) -> dict:
	return {"already": already} if already else {}


# //// Neoffice — refund_intent refuses alike what the provider refused and what it never answered. Asking again would send
# //// the money twice, and nothing asked the provider what became of it: TWINT has no webhook to say it later.
def read_refund(intent_name: str, amount: int, already: int = 0) -> str | None:
	"""What the provider says of a refund of `amount` (smallest unit) whose answer was lost: ``refunded``, ``processing``,
	``none`` (nothing left), or None when it cannot say. It sends nothing. ``already``: as `refund_intent`, for a further
	part of a payment."""
	intent_doc = frappe.get_doc("Payment Intent", intent_name)
	if already:
		if intent_doc.status != "refunded" or (intent_doc.refunded_amount or 0) != already:
			return None
	elif intent_doc.status == "refunded":
		return "refunded"
	elif intent_doc.status != "succeeded":
		return None
	if not intent_doc.provider_intent_id:
		return None
	try:
		driver = resolve_driver(intent_doc.provider, intent_doc.channel)
		said = driver.read_refund(intent_doc.provider_intent_id, int(amount), **_after(already))
	except Exception:
		frappe.log_error(
			"A refund could not be read at the provider", frappe.get_traceback(), defer_insert=True
		)
		return None
	if said == "refunded":
		intent_doc.gave_back(
			int(amount),
			event_source="poll",
			payload_excerpt=f"{intent_doc.provider} refund -> found at the provider",
		)
	return said
