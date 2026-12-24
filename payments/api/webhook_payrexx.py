# //// Neoffice — added file (no upstream equivalent). One Payrexx webhook URL for all
# //// three channels: Payrexx tags each delivery with `transaction.type` (E-Commerce /
# //// POS-Terminal / Tap to Pay), so a single endpoint drives web, terminal and Tap to Pay
# //// state — and polling instead would burn the ~600 requests per 5 minutes an account
# //// gets. Payrexx sends no event id, so one is derived from uuid + status, falling back
# //// to a payload fingerprint (the back office's test button posts `uuid: null`).
# //// Upstream has no Payrexx and, at the fork point, no webhook endpoint of any kind.
# //// Commits: 4c05756 2026-08-11 "feat(payrexx): add Payrexx as a third payment provider"
# ////          f6bf806 2026-08-11 "fix(payrexx): derive a usable webhook event id when the uuid is absent"
# ////          65aeb56 2026-08-22 "feat(payrexx): keep the card details of a settled terminal payment"
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""Payrexx webhook endpoint — one URL for all three channels.

Payrexx sends a single webhook stream and tags each delivery with
``transaction.type``: ``E-Commerce``, ``POS-Terminal`` or ``Tap to Pay``. One
endpoint therefore drives web, terminal and Tap to Pay state, which is also why we
do not poll: the rate limit is roughly 600 requests per 5 minutes per account, and
a fleet of tills polling would burn through it.

Same shape as :mod:`payments.api.webhook_stripe`:

1. Capture the **raw** body — re-serialising it breaks the signature.
2. Verify ``X-Webhook-Signature``.
3. Deduplicate on ``Webhook Event Log.event_id``.
4. Insert the log row, commit, enqueue with a deterministic ``job_id``.
5. Reply ``200 OK`` in under a second — Payrexx retries up to 10 times over 24
   hours and expects an answer within 20 seconds, so anything slow here turns one
   delivery into ten.

Two Payrexx specifics:

**No event id.** The payload carries none, while our ``Webhook Event Log``
deduplicates on a unique index. One is derived as
``payrexx_{transaction.uuid}_{status}`` — stable across the retries, distinct per
genuine state change. The residual risk is a legitimate re-emission of an
identical status being swallowed as a duplicate; that is the right trade, since
swallowing a redundant event is harmless and processing a retry twice is not.

The uuid can also be **absent**: the back office's *Send test data* button posts a
transaction with ``uuid: null``. Observed on 2026-08-11 — without a fallback every
test delivery of a given status collapses onto one id, and the second looks like a
duplicate. :func:`_derive_event_id` falls back to a payload fingerprint.

**Statuses with no FSM equivalent.** ``chargeback``, ``disputed``, ``insecure``
and ``uncaptured`` do not map onto any of our six states — a chargeback is not a
refund, and pretending otherwise misstates the books. They are recorded and
surfaced to an operator instead of driving a transition.
"""

from __future__ import annotations

import hashlib
import json

import frappe
from frappe import _

from payments.drivers.base import WebhookResult
from payments.drivers.payrexx._common import NEEDS_HUMAN, map_status

# //// Neoffice — the job and its id, for the first delivery and for a retry (webhook_common.received_before).
_PROCESS_EVENT = "payments.api.webhook_payrexx.process_event"
_JOB_PREFIX = "payrexx-webhook"


@frappe.whitelist(allow_guest=True, methods=["POST"])
def handle() -> str:  # permission-check: ok the caller is the provider, its signature is the proof
	"""Payrexx webhook receiver.

	NOTE: ``allow_guest=True`` is required because Payrexx does not authenticate
	with a Frappe session; the trust boundary is the signature verification.
	"""
	payload: bytes = frappe.request.get_data() or b""
	headers = dict(frappe.request.headers or {})

	# //// Neoffice — one refusal for all reasons: 503 and two messages told a guest what the site has, and
	# //// each call left an Error Log row.
	from payments.api.webhook_common import refuse_delivery

	provider_name = _payrexx_provider_name()
	if not provider_name:
		return refuse_delivery("Payrexx", "no enabled provider")

	signing_key = _signing_key(provider_name)
	if not signing_key:
		# Refusing is deliberate: an unverified webhook is attacker-controlled
		# input, and accepting it would let anyone mark an invoice paid.
		return refuse_delivery("Payrexx", f"no webhook_signing_key on {provider_name}")

	result = parse_delivery(payload, headers, signing_key=signing_key)

	if not result.signature_valid:
		return refuse_delivery("Payrexx", result.error_code)

	# //// Neoffice — maintenance#2296: a row its job never finished is queued again (see received_before).
	from payments.api.webhook_common import queue_event, received_before, record_delivery

	if received_before(result.event_id, _PROCESS_EVENT, _JOB_PREFIX):
		return "ok"

	# //// Neoffice — a twin delivery of the same event, sent at the same moment, is answered « ok »
	# //// instead of 409 (see record_delivery).
	log = record_delivery(
		{
			"event_id": result.event_id,
			"provider": provider_name,
			"event_type": result.event_type,
			"signature_valid": 1,
			"status": "Queued",
			"raw_payload": _safe_truncate(payload),
		}
	)
	if log is None:
		return "ok"
	frappe.db.commit()  # explicit: the dedup record must survive a later failure

	# //// Neoffice — the same job, through the helper a retry uses too.
	queue_event(_PROCESS_EVENT, _JOB_PREFIX, log.name)
	return "ok"


def parse_delivery(
	payload: bytes,
	headers: dict[str, str],
	*,
	signing_key: str | None,
	already_verified: bool = False,
) -> WebhookResult:
	"""Verify and parse a delivery into a :class:`WebhookResult`.

	Shared by both Payrexx drivers, since one webhook stream serves every channel.
	Never raises: a malformed or unsigned delivery comes back with
	``signature_valid=False`` so the caller answers ``400`` rather than ``500``.

	``already_verified`` is for the worker alone, which reads a row a proven delivery
	wrote. Any other caller with no key gets a refusal.
	"""
	# //// Neoffice — parse_webhook checks nothing without a key, so the drivers' handle_webhook of a provider
	# //// with no signing key read any body as signature_valid=True. No route calls them today; the rule
	# //// holds anyway.
	if not signing_key and not already_verified:
		return WebhookResult(
			event_id="payrexx_invalid",
			event_type="unknown",
			signature_valid=False,
			error_code="no_signing_key",
			error_message="no webhook_signing_key to verify this delivery with",
		)

	try:
		from payrexx import parse_webhook
	except ImportError:  # pragma: no cover - environment issue
		return WebhookResult(
			event_id="payrexx_unavailable",
			event_type="unknown",
			signature_valid=False,
			error_code="library_missing",
			error_message="the 'payrexx' Python library is not installed on this bench",
		)

	try:
		event = parse_webhook(payload, headers=headers, signing_key=signing_key, require_signature=True)
	except Exception as exc:  # noqa: BLE001 - signature mismatch or unparseable body
		return WebhookResult(
			event_id="payrexx_invalid",
			event_type="unknown",
			signature_valid=False,
			error_code=type(exc).__name__,
			error_message=str(exc),
		)

	tx = event.transaction
	if tx is None:
		# A subscription or payout delivery: valid, signed, but not something the
		# Payment Intent FSM models. Recorded, not acted upon.
		return WebhookResult(
			event_id=f"payrexx_nontransaction_{_payload_fingerprint(payload)}",
			event_type="non_transaction",
			signature_valid=True,
			payload_excerpt=_safe_truncate(payload, 2_000),
		)

	raw_status = str(tx.status) if tx.status else ""
	target = map_status(raw_status)

	return WebhookResult(
		event_id=_derive_event_id(tx, raw_status, payload),
		event_type=f"transaction.{raw_status}",
		signature_valid=True,
		intent_name=_resolve_intent_name(tx),
		target_status=target,
		error_code=None if target else (raw_status or None),
		payload_excerpt=_safe_truncate(payload, 2_000),
	)


def _resolve_intent_name(tx) -> str | None:  # noqa: ANN001
	"""Find which Payment Intent a delivery belongs to.

	The reference does not arrive in the same field on every channel, which Payrexx
	confirmed on 2026-08-18:

	- **Hosted checkout** round-trips ``referenceId`` — verified against the live
	  account, and it is the intent name exactly.
	- **Terminal (ECR) and Tap to Pay** return the reference as ``invoice.purpose``
	  instead. ``referenceId`` is still present on those deliveries but is **not
	  reserved for the merchant** — TWINT puts its own identifier there — so matching
	  on it would silently attach a payment to the wrong intent, or to none.

	Rather than branch on ``transaction.type`` (whose exact strings we have not
	observed for Tap to Pay), each candidate is checked against the database and the
	first one that names a real Payment Intent wins. That is both channel-agnostic and
	safe: a value that matches nothing cannot be mistaken for a match.

	``purpose`` also carries a human label on the web channel ("Payment PI-…"), so it
	is tried both whole and with a trailing intent name extracted — but only ever
	accepted when it resolves to an existing record.
	"""
	candidates: list[str] = []
	for value in (tx.reference_id, getattr(tx, "purpose", None)):
		if not value:
			continue
		text = str(value).strip()
		if text and text not in candidates:
			candidates.append(text)
		# "Payment PI-2026-00000052" → "PI-2026-00000052". Only a suffix is taken; a
		# label that merely mentions an intent still has to exist to be accepted.
		tail = text.rsplit(" ", 1)[-1] if " " in text else ""
		if tail and tail not in candidates:
			candidates.append(tail)

	for candidate in candidates:
		if frappe.db.exists("Payment Intent", candidate):
			return candidate

	# No usable reference. That is the normal case for a terminal payment: Payrexx
	# echoes neither referenceId nor invoice.purpose on POS-Terminal deliveries —
	# verified on a NexGo N86 — so without a fallback every till payment and every
	# till refund lands as "Skipped" and the Payment Intent never learns what
	# happened. Match on what the payload does carry.
	matched = _match_terminal_intent(tx)
	if matched:
		return matched

	# Still nothing. Return the first candidate so the log says what came in —
	# process_event turns that into a "Skipped" quoting the reference, which is more
	# useful than a bare "no intent".
	return candidates[0] if candidates else None


def _match_terminal_intent(tx) -> str | None:  # noqa: ANN001
	"""Attach a POS-Terminal delivery to an intent by serial, amount and recency.

	A heuristic, and deliberately a narrow one — attaching a payment to the wrong
	invoice is worse than attaching it to none. All of these must line up:

	- the delivery is a POS-Terminal one and names a serial;
	- a ``Payment Device`` carries that serial;
	- an intent on the ``terminal`` channel used that device;
	- the amounts match, compared in absolute value so a refund (which arrives
	  negative) finds the payment it reverses;
	- the intent moved within the last six hours.

	The most recent match wins. This exists because Payrexx does not echo our
	reference on this channel; if that ever changes, the reference path above takes
	precedence again and this is never reached.
	"""
	serial = getattr(tx, "pos_serial_number", None)
	amount = getattr(tx, "amount", None)
	if not serial or amount in (None, 0):
		return None
	if "pos" not in str(getattr(tx, "type", "") or "").lower():
		return None

	device = frappe.db.get_value("Payment Device", {"serial_number": serial}, "name")
	if not device:
		return None

	# The status the intent must be in for this delivery to plausibly belong to it.
	# Without this, a refund attaches to whichever same-amount intent was touched
	# last — which on 2026-08-20 meant a refund landing on a *cancelled* payment
	# instead of the one it reversed. A cancelled intent has nothing to refund, and a
	# settled one is not awaiting confirmation.
	if int(amount) < 0:
		plausible = ["succeeded"]
	else:
		plausible = ["requires_action", "processing"]

	horizon = frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-6)
	rows = frappe.get_all(
		"Payment Intent",
		filters={
			"channel": "terminal",
			"device": device,
			"amount": abs(int(amount)),
			"status": ["in", plausible],
			"modified": [">", horizon],
		},
		fields=["name"],
		order_by="modified desc",
		limit_page_length=2,
	)
	# Two equally plausible candidates means the guess is not safe to make: same
	# device, same amount, same window, same state. Refusing beats a coin toss on
	# someone's invoice.
	if len(rows) != 1:
		if rows:
			frappe.log_error(
				"Payrexx terminal webhook is ambiguous",
				f"serial={serial} amount={amount} candidates={[r.name for r in rows]} — "
				f"left unattached rather than guessed",
			)
		return None
	return rows[0].name


def _payload_fingerprint(payload: bytes, length: int = 16) -> str:
	"""A stable fingerprint of a raw payload.

	``hashlib`` rather than the builtin ``hash()``: Python randomises string hashing
	per process unless ``PYTHONHASHSEED`` is fixed, so ``hash()`` would give a
	different id in every worker — and the whole point of the id is that a redelivery
	of the same bytes deduplicates against the first one.
	"""
	return hashlib.sha256(payload).hexdigest()[:length]


def _derive_event_id(tx, raw_status: str, payload: bytes) -> str:  # noqa: ANN001
	"""Build a de-duplication id for a transaction delivery.

	Payrexx sends no event id, so one is derived from the transaction uuid and its
	status: stable across the up-to-10 redeliveries, distinct per genuine state
	change.

	When the uuid is absent the payload fingerprint is used instead. That is not
	hypothetical — the back office's *Send test data* button posts a transaction
	with ``uuid: null``, which would otherwise collapse every test of a given status
	onto one id and make the second delivery look like a duplicate of the first.
	"""
	if tx.uuid:
		return f"payrexx_{tx.uuid}_{raw_status}"
	return f"payrexx_nouuid_{raw_status}_{_payload_fingerprint(payload)}"


def process_event(log_name: str) -> None:
	"""RQ job — apply a verified delivery to the Payment Intent FSM.

	Field names here follow the ``Webhook Event Log`` doctype exactly: the error
	field is ``error`` (not ``error_message``), and ``status`` is a Select limited to
	``Queued`` / ``Processed`` / ``Failed`` / ``Skipped`` — there is no ``Ignored``.
	Writing outside that set leaves the row stuck at ``Queued``, which is precisely
	what happened before this was tested against a real delivery.
	"""
	from frappe.utils import now_datetime

	from payments.api.webhook_common import publish_intent_update, skip_foreign_intent

	log = frappe.get_doc("Webhook Event Log", log_name)

	# //// Neoffice — this worker trusts its row, so a row that does not say it was proven is not read at all.
	if not log.signature_valid:
		log.status = "Failed"
		log.error = "row stored without a valid signature"
		log.save(ignore_permissions=True)
		frappe.db.commit()
		return

	try:
		result = parse_delivery(
			(log.raw_payload or "").encode("utf-8"),
			headers={},
			signing_key=None,
			already_verified=True,  # at ingress; re-checking is pointless
		)

		if not result.intent_name or not frappe.db.exists("Payment Intent", result.intent_name):
			# Not an error: Payrexx also delivers for payments that never went
			# through this app — a link paid from the back office, or a test
			# delivery whose referenceId is empty.
			# //// Neoffice — one that is about a payment of ours all the same: on a terminal, the till has read the
			# //// outcome before this delivery, which carries no reference but tells the fee (provider_fees.py).
			from payments.api.provider_fees import record_payrexx_delivery

			known = record_payrexx_delivery(log.raw_payload)
			if known:
				log.intent = known
				log.status = "Processed"
				log.processed_at = now_datetime()
				log.save(ignore_permissions=True)
				frappe.db.commit()
				return
			log.status = "Skipped"
			log.error = _("No matching Payment Intent for reference {0}").format(result.intent_name or "-")
			log.processed_at = now_datetime()
			log.save(ignore_permissions=True)
			frappe.db.commit()
			return

		# //// Neoffice — maintenance#2296: under lock, see webhook_stripe.process_event.
		intent = frappe.get_doc("Payment Intent", result.intent_name, for_update=True)

		# //// Neoffice — an intent is moved by the account that holds it: the reference named any intent, of
		# //// any PSP. Compared on the signing key: two provider records may stand for one account, and a
		# //// terminal intent of one of them must not lose its delivery to the other.
		if not _same_account(intent.provider, log.provider):
			skip_foreign_intent(log, intent)
			frappe.db.commit()
			return

		log.intent = intent.name

		# //// Neoffice — on the hosted page, a transaction is one attempt and the gateway (the link) is the intent: an
		# //// attempt that expired or was cancelled ended the intent (`canceled` is final) while the link still took
		# //// payments, so a payment made afterwards was taken by Payrexx and refused here (maintenance#2579). The
		# //// gateway is read first; the attempt is recorded and the intent left as it is while the link is open.
		if result.target_status == "canceled" and intent.channel == "payrexx_web":
			gateway_status = _gateway_status(intent)
			if gateway_status not in ("canceled", "succeeded", "failed", "refunded"):
				_record_attempt_ended(intent, result, gateway_status)
				log.status = "Processed"
				log.error = _("Attempt {0} recorded: the payment link is still open").format(
					result.event_type or "-"
				)
				log.processed_at = now_datetime()
				log.save(ignore_permissions=True)
				frappe.db.commit()
				return
			result.target_status = gateway_status

		if result.target_status:
			intent.transition_to(
				result.target_status,
				event_source="webhook",
				payload_excerpt=result.payload_excerpt,
				ignore_invalid=True,
			)
			log.status = "Processed"
		else:
			# A status our FSM has no state for. Do not guess.
			_record_needs_human(intent, result, log.name)
			log.status = "Processed"
			log.error = _("Status {0} recorded without an FSM transition").format(
				result.error_code or "unknown"
			)

		# //// Neoffice — what Payrexx keeps on this payment, said here and nowhere else (provider_fees.py).
		from payments.api.provider_fees import record_payrexx_delivery

		record_payrexx_delivery(log.raw_payload, intent.name)

		log.processed_at = now_datetime()
		log.save(ignore_permissions=True)
		frappe.db.commit()

		extra = {}
		if intent.status == "succeeded" and intent.channel == "payrexx_web":
			redirect_to = _finalize_webshop_sales_order(intent)
			if redirect_to:
				extra["redirect_to"] = redirect_to

		# //// Neoffice — to the account that started it, see publish_intent_update.
		publish_intent_update(intent, {"intent_name": intent.name, "status": intent.status, **extra})
	except Exception as exc:  # noqa: BLE001 - a job failure must not retry forever
		# //// Neoffice — maintenance#2296: what the job wrote before it failed is undone first; the row was saved
		# //// as « Failed » and committed with it (a status saved with no Payment Event, a booking half made).
		frappe.db.rollback()
		log.reload()
		log.status = "Failed"
		log.error = str(exc)[:2000]
		log.processed_at = now_datetime()
		log.save(ignore_permissions=True)
		frappe.db.commit()
		frappe.log_error("Payrexx webhook processing failed", f"{log_name}: {frappe.get_traceback()}")


# //// Neoffice — maintenance#2579, see process_event.
def _gateway_status(intent) -> str | None:  # noqa: ANN001
	"""What the gateway of a hosted-page intent says now, as an FSM status; None when it cannot be read.

	A gateway Payrexx no longer has (deleted, by ``cancel_intent`` or by hand) takes no payment: ``canceled``.
	"""
	from payments.drivers.registry import resolve_driver

	if not intent.provider_intent_id:
		return None
	try:
		response = resolve_driver(intent.provider, intent.channel).get_status(intent.provider_intent_id)
	except Exception:  # noqa: BLE001 - unknown, so the intent is not moved
		return None
	if response.error_code:
		return "canceled" if response.error_code == "NotFoundError" else None
	return response.status


def _record_attempt_ended(intent, result: WebhookResult, gateway_status: str | None) -> None:  # noqa: ANN001
	"""A Payment Event for an attempt that ended on a link that is still open; the intent keeps its status."""
	frappe.get_doc(
		{
			"doctype": "Payment Event",
			"intent": intent.name,
			"from_status": intent.status,
			"to_status": intent.status,
			"event_source": "webhook",
			"payload_excerpt": f"{result.event_type}; gateway {gateway_status or 'unread'}"[:140],
		}
	).insert(ignore_permissions=True)


def _finalize_webshop_sales_order(intent) -> str | None:  # noqa: ANN001
	"""Create the webshop Sales Order for a succeeded ``payrexx_web`` intent.

	``/payrexx/success`` is the primary path, but it only runs if the shopper comes
	back: closing the tab on the Payrexx page leaves a paid transaction with the
	Payment Request still ``Draft`` and no Sales Order — money in, no order. The
	webhook is the one signal that always arrives, so it finalises too. Same shape as
	the TWINT poller's finalize step and Wallee's
	``_finalize_wallee_web_sales_order`` — with the difference that those two only
	run from the scheduler, so a webhook-driven success is never finalised there.

	Idempotent, which is what makes running both paths safe: on a Payment Request
	already ``Paid``, ``handle_payment_success`` short-circuits, so whichever gets
	there first wins and the other is a no-op.

	Returns the redirect target when the webshop produced one, for the realtime
	message an open checkout tab may be listening to.
	"""
	if intent.reference_doctype != "Payment Request" or not intent.reference_name:
		return None

	try:
		from webshop.controllers.payment_handler import handle_payment_success

		result = handle_payment_success(payment_request_id=intent.reference_name)
	except ImportError:
		return None  # webshop app not installed on this site
	except Exception as exc:  # noqa: BLE001 - the payment stands even if the order fails
		frappe.log_error(
			"Payrexx webhook finalize failed",
			f"intent={intent.name} pr={intent.reference_name}: {exc!r}\n\n{frappe.get_traceback()}",
		)
		return None

	if result and result.get("status") == "success":
		return result.get("redirect_to")

	# Not an exception, so nothing reaches Error Log on its own — but a paid
	# transaction with no order is exactly what someone has to look at.
	frappe.log_error(
		"Payrexx webhook finalize refused",
		f"intent={intent.name} pr={intent.reference_name} result={result!r}",
	)
	return None


def _record_needs_human(intent, result: WebhookResult, webhook_event_log: str | None = None) -> None:  # noqa: ANN001
	"""Log a status that must not drive a transition, and alert if it is serious.

	``chargeback`` and ``disputed`` mean money is being taken back and someone has
	to answer for it; ``insecure`` means the money may have moved without the 3-D
	Secure liability shift. None of them is a refund, so the Payment Intent keeps
	its current state and a Payment Event carries the fact.
	"""
	status = result.error_code or "unknown"

	# //// Neoffice — maintenance#2722: the Payment Event's link is `intent` (mandatory), and it has no `event_type`. The
	# //// row was written with `payment_intent` and refused, so the delivery that needed a human (a chargeback, a
	# //// dispute) ended « Failed » with no trace on its intent. The Payrexx status opens the excerpt instead.
	frappe.get_doc(
		{
			"doctype": "Payment Event",
			"intent": intent.name,
			"from_status": intent.status,
			"to_status": intent.status,
			"event_source": "webhook",
			"webhook_event_log": webhook_event_log,
			"payload_excerpt": f"payrexx.{status}\n{result.payload_excerpt or ''}",
		}
	).insert(ignore_permissions=True)

	if status in NEEDS_HUMAN:
		frappe.log_error(
			f"Payrexx {status} on {intent.name}",
			f"Payment Intent {intent.name} received Payrexx status '{status}', which has no "
			f"equivalent in the Payment Intent FSM and was NOT applied. This needs a human: "
			f"a chargeback or dispute is not a refund, and 'insecure' means 3-D Secure was "
			f"unavailable or bypassed.\n\n{result.payload_excerpt}",
		)


def _payrexx_provider_name() -> str | None:
	"""Which Payrexx provider this delivery belongs to.

	No channel is passed: Payrexx sends one webhook stream for every channel, so the
	provider cannot be narrowed by the one being served. See
	:func:`payments.drivers.payrexx._common.resolve_provider_name` for why the choice
	is not simply "the most recently modified record".
	"""
	from payments.drivers.payrexx._common import resolve_provider_name

	return resolve_provider_name()


def _signing_key(provider_name: str) -> str | None:
	provider_doc = frappe.get_doc("Payment Provider", provider_name)
	creds = provider_doc.get_credentials() or {}
	value = creds.get("webhook_signing_key")
	return str(value).strip() if value else None


# //// Neoffice — see where process_event calls it.
def _same_account(provider: str, other: str) -> bool:
	if provider == other:
		return True
	key = _signing_key(provider)
	return bool(key) and key == _signing_key(other)


def _safe_truncate(payload: bytes, max_bytes: int = 200_000) -> str:
	"""Decode + truncate so a log row stays a reasonable size."""
	try:
		text = payload.decode("utf-8")
	except UnicodeDecodeError:
		text = payload.decode("utf-8", errors="replace")
	if len(text) > max_bytes:
		text = text[:max_bytes] + "...[truncated]"
	return text


def _persist_terminal_receipt(intent, response) -> None:  # noqa: ANN001
	"""Keep the card details of a settled terminal payment on the intent.

	The intent's ``next_action_payload`` is written when the payment is *created*,
	so it holds an empty slip and a status of ``IN_PROGRESS`` — nothing a receipt
	can be printed from. The masked PAN, authorisation, terminal id and merchant
	only exist once the payment completes, and only in the reading that settles it.

	This matters more than it looks: the terminal no longer prints anything of its
	own (its paper carries the acceptance platform's branding), so the customer's
	card receipt is the one the till prints — and it can only carry these mentions
	if they were kept at this moment. Nothing else re-reads the payment afterwards.
	"""
	payload = response.next_action_payload or {}
	if not payload.get("receipt") and not payload.get("slip"):
		return
	existing = {}
	if intent.next_action_payload:
		try:
			existing = json.loads(intent.next_action_payload)
		except (ValueError, TypeError):
			existing = {}
	existing.update(
		{
			"terminal_status": payload.get("terminal_status"),
			"slip": payload.get("slip"),
			"receipt": payload.get("receipt"),
		}
	)
	intent.db_set("next_action_payload", json.dumps(existing, default=str), update_modified=False)


def poll_pending_payrexx_transactions() -> None:
	"""Scheduler fallback for deliveries that never arrived.

	The webhook is the primary channel; this only catches Payment Intents left
	non-final for a while — a webhook lost, or a shopper who closed the tab before
	the return page ran.

	Kept deliberately narrow because of the rate limit (~600 requests / 5 minutes
	per account): only those older than five minutes, newest first, capped per run.

	**Terminal intents are included, and have to be.** They were excluded on the
	assumption that a till is watched live and that the webhook would carry the
	reference. The hardware disproved both halves on 2026-08-20: a real POS-Terminal
	delivery arrives with ``referenceId`` **and** ``invoice.purpose`` both empty, so
	the webhook cannot tell which intent a terminal payment belongs to — our
	``paymentReference`` is simply not echoed back, whatever Payrexx support told us
	in writing. Polling is therefore the only mechanism that can resolve a terminal
	payment, and without it a customer pays while the intent sits in
	``requires_action`` for ever.
	"""
	from payments.drivers.registry import resolve_driver

	cutoff = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-5)
	pending = frappe.get_all(
		"Payment Intent",
		filters={
			"provider": ["like", "payrexx%"],
			"channel": ["in", ["payrexx_web", "terminal"]],
			"status": ["in", ["requires_action", "processing"]],
			"modified": ["<", cutoff],
		},
		fields=["name", "provider", "channel", "provider_intent_id", "device"],
		order_by="modified desc",
		limit_page_length=40,
	)

	for row in pending:
		if not row.provider_intent_id:
			continue
		try:
			driver = resolve_driver(row.provider, row.channel)
			# The terminal driver needs to know which device to ask; the web one
			# takes no such argument.
			if row.channel == "terminal":
				response = driver.get_status(row.provider_intent_id, device_id=row.device)
			else:
				response = driver.get_status(row.provider_intent_id)
			# //// Neoffice — maintenance#2721: a read that failed is no answer. The drivers report any error as
			# //// `failed` with an error_code, and the sweep took it as Payrexx's word: a timeout, a refused connection or
			# //// a 5xx closed an intent the buyer may have paid. Only Payrexx's own status closes one; an unanswered
			# //// read leaves it for the next pass. One error is an answer: the hosted page's gateway that Payrexx no
			# //// longer has (404) takes no payment, so its intent is canceled (as the webhook reads it, #2579).
			if response.error_code:
				if row.channel == "payrexx_web" and response.error_code == "NotFoundError":
					response.status = "canceled"
				else:
					continue
			if response.status in ("succeeded", "failed", "canceled", "refunded"):
				intent = frappe.get_doc("Payment Intent", row.name)
				intent.transition_to(
					response.status,
					event_source="poll",
					payload_excerpt=f"payrexx {row.channel} {row.provider_intent_id}",
					ignore_invalid=True,
				)
				if row.channel == "terminal" and row.device:
					# A reader that settled a payment was plainly listening. This is the
					# only positive evidence available: the ECR API has no liveness
					# endpoint at all — `GET ecr/{sn}/pair` answers AUTHORIZED even with
					# the device powered off (verified 2026-08-21), so pairing says
					# nothing about reachability.
					from payments.api.intent import _set_device_status

					_set_device_status(row.device, "online")
					_persist_terminal_receipt(intent, response)
				frappe.db.commit()
			elif row.channel == "terminal":
				# Still live after five minutes with nobody watching. On a web intent
				# that is merely untidy; on a reader it means the hardware is frozen on
				# "present your card" — a till nobody can use, and a customer who can
				# still tap and be charged for a sale that was abandoned.
				#
				# Five minutes is far longer than any real card interaction, and the
				# status was just read as non-final immediately above, so this cannot
				# cancel a payment in progress or one already settled.
				frappe.enqueue(
					"payments.api.intent.release_stuck_terminal",
					queue="short",
					intent_name=row.name,
				)
		except Exception as exc:  # noqa: BLE001 - one bad row must not stop the sweep
			frappe.log_error("Payrexx poll failed", f"{row.name}: {exc!r}")

	_retry_unfinalized_orders(cutoff)


#: How long, and how many of them at a time, a hosted page whose card was refused is read again.
_REFUSED_PAGE_DAYS = 7
_REFUSED_PAGES_PER_RUN = 200
#: An account of Payrexx does not answer: each read waits 30 seconds, and the other long jobs wait behind.
_UNREAD_IN_A_ROW = 3


# //// Neoffice — the hosted page stays open after a refused card, and the customer pays there with another one. The webhook
# //// says it; when that delivery was lost nobody asked again, because the sweep above reads the open intents only: the
# //// customer had paid and the shop never knew.
def poll_refused_payrexx_pages() -> None:
	"""Read again, every hour, the hosted pages whose last attempt was refused: a payment made there since is taken.

	Only ``succeeded`` moves an intent. Any other answer leaves it ``failed``, where a late webhook is still accepted
	(``canceled`` would refuse it). One read per page and per run, well under Payrexx's 600 requests per five minutes.
	"""
	now = frappe.utils.now_datetime()
	since, until = (
		frappe.utils.add_to_date(now, days=-_REFUSED_PAGE_DAYS),
		frappe.utils.add_to_date(now, minutes=-5),
	)
	refused = frappe.get_all(
		"Payment Intent",
		filters={
			"provider": ["like", "payrexx%"],
			"channel": "payrexx_web",
			"status": "failed",
			"provider_intent_id": ["is", "set"],
			"modified": ["between", [since, until]],
		},
		fields=["name", "provider", "channel", "provider_intent_id"],
		order_by="modified desc",
		limit_page_length=_REFUSED_PAGES_PER_RUN,
	)
	unread = {}
	for row in refused:
		if unread.get(row.provider, 0) == _UNREAD_IN_A_ROW:
			continue
		status = _gateway_status(row)
		unread[row.provider] = 0 if status else unread.get(row.provider, 0) + 1
		if status != "succeeded":
			continue
		try:
			# Under lock: the webhook may be taking the same payment right now, and it is taken once.
			intent = frappe.get_doc("Payment Intent", row.name, for_update=True)
			intent.transition_to(
				"succeeded",
				event_source="poll",
				payload_excerpt=f"payrexx {row.channel} {row.provider_intent_id}",
				ignore_invalid=True,
			)
			frappe.db.commit()
		except Exception:  # noqa: BLE001 - one bad row must not stop the sweep
			frappe.db.rollback()
			frappe.log_error("Payrexx refused page re-read failed", f"{row.name}: {frappe.get_traceback()}")


def _retry_unfinalized_orders(cutoff) -> None:  # noqa: ANN001
	"""Retry order creation for paid intents whose Sales Order never materialised.

	Both finalisation paths — the return page and the webhook — can fail after the
	money has moved: webshop raising, a validation refusing the order, the site
	restarting mid-job. The intent is then ``succeeded``, which the sweep above no
	longer looks at since it only scans non-final states. Without this pass such a
	payment stays invisible until a customer complains.

	Costs no Payrexx request: the payment is already known-good, only the local
	document is missing.

	Bounded on both sides. The lower bound (``cutoff``, five minutes) keeps this from
	racing the webhook that is probably finalising right now. The upper bound of 24
	hours keeps it from reaching back through a site's whole history and settling old
	requests in silence — the same guard TWINT needed after it marked two Payment
	Requests from May as Paid on its first run. Past a day, an unfinalised payment is
	a human's call, not a background job's.
	"""
	horizon = frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-24)
	paid = frappe.get_all(
		"Payment Intent",
		filters={
			"provider": ["like", "payrexx%"],
			"channel": "payrexx_web",
			"status": "succeeded",
			"reference_doctype": "Payment Request",
			"modified": ["between", [horizon, cutoff]],
		},
		fields=["name", "reference_name"],
		order_by="modified desc",
		limit_page_length=40,
	)

	for row in paid:
		if not row.reference_name:
			continue
		pr_state = frappe.db.get_value(
			"Payment Request", row.reference_name, ["status", "docstatus"], as_dict=True
		)
		# docstatus 0 + not Paid is the signature of a finalisation that never ran:
		# handle_payment_success submits the request as part of creating the order.
		# Testing docstatus rather than the status alone matters — a submitted but
		# unpaid request is a different situation, and retrying it every five minutes
		# would just log the same failure forever. Same criterion as Wallee and TWINT.
		if not pr_state or pr_state.docstatus != 0 or pr_state.status == "Paid":
			continue
		try:
			_finalize_webshop_sales_order(frappe.get_doc("Payment Intent", row.name))
			frappe.db.commit()
		except Exception as exc:  # noqa: BLE001
			frappe.log_error("Payrexx finalize retry failed", f"{row.name}: {exc!r}")
