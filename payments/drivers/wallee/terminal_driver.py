# //// Neoffice — added file (no upstream equivalent). Wallee Terminal driver,
# //// server-driven through the Wallee Python SDK and mirroring the Stripe Terminal
# //// two-step flow; state changes arrive by webhook with a polling fallback.
# //// Upstream has neither Wallee nor any physical-terminal concept. Note the shape
# //// this imposes: Wallee exposes no idempotency-key header, so uniqueness rests on
# //// `merchant_reference` = the Frappe Payment Intent name, and the API layer must
# //// call create_intent at most once per intent.
# //// Commits: 49af519 2026-05-18 "feat(drivers): Wallee Terminal driver (server-driven, webhook + polling fallback)"
# ////          99e929c 2026-05-19 "feat(payments): merge wallee_integration into payments — ADR-005"
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""Wallee Terminal driver — server-driven via the Wallee Python SDK.

Two-step flow, mirroring Stripe Terminal:

1. ``create_intent`` builds a Wallee transaction (``auto_confirmation_enabled=False``
   so it stays PENDING for terminal processing). The Frappe Payment Intent name
   is stored in ``merchant_reference`` so the webhook can map back.
2. ``confirm_intent(reader_id=<wallee_terminal_id>)`` calls
   ``PaymentTerminalsService.post_payment_terminals_id_perform_transaction`` —
   Wallee returns 200 immediately; the actual card-tap happens on the device.
   State changes arrive by webhook (handled in :mod:`payments.api.webhook_wallee`).

Wallee Transaction states (subset we care about):

- ``CREATE``, ``PENDING``, ``CONFIRMED``, ``PROCESSING`` — still in flight (no FSM transition)
- ``AUTHORIZED``, ``COMPLETED``, ``FULFILL``                — ``succeeded``
- ``FAILED``, ``DECLINE``                                   — ``failed``
- ``VOIDED``                                                — ``canceled``

Refund webhooks (``listenerEntityTechnicalName=Refund``) carry their own state:

- ``SUCCESSFUL`` — ``refunded``
- ``FAILED``    — ``failed``

Idempotency keys: Wallee SDK does not expose an idempotency-key header like
Stripe does. For ``create_intent`` we instead rely on ``merchant_reference``
being unique per Frappe Payment Intent — if Wallee receives the same
merchant_reference twice the API does NOT dedupe, so callers must ensure
``create_intent`` is invoked at most once per intent_name (the API layer does).
"""

from __future__ import annotations

import hmac
import hashlib
import json
import re
from typing import Any

import frappe

from payments.drivers.base import (
	DriverResponse,
	IntentRequest,
	PaymentChannelBase,
	PaymentDriverBase,
	WebhookResult,
)
from payments.drivers.wallee.provider import WalleeProvider


class WalleeCancelUnconfirmed(Exception):
	"""Wallee did not void a reader's transaction, and it is not closed: it may still take a card (maintenance#3017).

	Raised, not returned, for the reason `PayrexxCancelUnconfirmed` gives: the intent API keeps a till's status only on an
	exception.
	"""


# Wallee Transaction state → target Payment Intent FSM status.
_TX_STATE_TO_STATUS: dict[str, str] = {
	"AUTHORIZED": "succeeded",
	"COMPLETED": "succeeded",
	"FULFILL": "succeeded",
	"FAILED": "failed",
	"DECLINE": "failed",
	"VOIDED": "canceled",
}

# Wallee Refund state → target FSM status (when the webhook is a Refund event).
_REFUND_STATE_TO_STATUS: dict[str, str] = {
	"SUCCESSFUL": "refunded",
	"FAILED": "failed",
}

# Transaction states that carry no FSM transition (still in flight).
_TX_PASSTHROUGH: set[str] = {"CREATE", "PENDING", "CONFIRMED", "PROCESSING"}

# //// Neoffice — Wallee's signature header (the SDK's own pattern, spaces tolerated), and the public keys it
# //// names, kept a day: verifying fetches the key from Wallee, and the webhook is open to anyone, so a
# //// stream of forged keyIds must not turn into a stream of calls to Wallee (neoffice-maintenance#2306).
_WALLEE_SIGNATURE = re.compile(
	r"^algorithm=([a-zA-Z0-9]+),\s?keyId=([a-z0-9\-]{1,64}),\s?signature=([a-zA-Z0-9+/=]+)$"
)
#: (connect, read) seconds for « perform transaction » — see confirm_intent (#2358).
_PERFORM_TIMEOUT = (10, 30)


def _still_running(exc: Exception, error_code: str | None) -> bool:
	"""A timeout while the terminal handles the payment: it is still in flight, not failed.

	Only a timeout that proves Wallee had the request: its own long-polling limit (543), or
	no answer within the read timeout. A connection that never opened did not reach the
	terminal; that one is a failure the cashier can retry.
	"""
	if error_code == "long_polling_timeout":
		return True
	text = repr(exc)
	return "ReadTimeoutError" in text or "Read timed out" in text


_KEY_TTL = 86400
_UNKNOWN_KEY_TTL = 300
_KEY_LOOKUPS_PER_MINUTE = 6


def _wallee_public_key(provider: WalleeProvider, key_id: str) -> str | None:
	"""The public key Wallee signs with under ``key_id``; cached, and fetched at most a few times a minute."""
	cache_key = f"payments:wallee_webhook_key:{key_id}"
	cached = frappe.cache.get_value(cache_key)
	if cached is not None:
		return cached or None
	lookups_key = "payments:wallee_webhook_key_lookups"
	lookups = frappe.utils.cint(frappe.cache.get_value(lookups_key))
	if lookups >= _KEY_LOOKUPS_PER_MINUTE:
		return None
	frappe.cache.set_value(lookups_key, lookups + 1, expires_in_sec=60)
	try:
		from wallee.service.webhook_encryption_keys_service import WebhookEncryptionKeysService

		key = WebhookEncryptionKeysService(
			provider.build_configuration()
		).get_webhooks_encryption_keys_id(key_id)
	except Exception:  # noqa: BLE001 - an unknown or unreachable key proves nothing
		key = None
	key = str(key) if key else ""
	frappe.cache.set_value(cache_key, key, expires_in_sec=_KEY_TTL if key else _UNKNOWN_KEY_TTL)
	return key or None


class WalleeTerminalChannel(PaymentChannelBase):
	code = "terminal"
	capabilities = {
		"supports_refund": True,
		"supports_partial_refund": True,
		"supports_tip": False,
		"async": True,
		"requires_device": True,
	}


class WalleeTerminalDriver(PaymentDriverBase):
	"""Server-driven Wallee Terminal driver."""

	code = "wallee.terminal"

	@classmethod
	def from_docs(cls, provider_doc, channel_doc, binding_doc):  # noqa: ANN001
		provider = WalleeProvider(provider_doc)
		channel = WalleeTerminalChannel()
		return cls(provider, channel, settings_doc=binding_doc)

	# ------------------------------------------------------------------------
	# Internals
	# ------------------------------------------------------------------------

	@property
	def _wallee_provider(self) -> WalleeProvider:
		assert isinstance(self.provider, WalleeProvider)
		return self.provider

	def _binding_config(self) -> dict[str, Any]:
		if self.settings_doc is None or not getattr(self.settings_doc, "config_json", None):
			return {}
		try:
			return json.loads(self.settings_doc.config_json)
		except (ValueError, TypeError):
			return {}

	def _services(self):  # noqa: ANN202 — Wallee SDK service instances
		"""Build (TransactionsService, PaymentTerminalsService, RefundsService).

		Lazy import keeps non-Wallee sites cheap to load.
		"""
		from wallee import TransactionsService
		from wallee.service.payment_terminals_service import PaymentTerminalsService
		from wallee.service.refunds_service import RefundsService

		config = self._wallee_provider.build_configuration()
		return (
			TransactionsService(config),
			PaymentTerminalsService(config),
			RefundsService(config),
		)

	# ------------------------------------------------------------------------
	# Driver contract
	# ------------------------------------------------------------------------

	def create_intent(self, request: IntentRequest) -> DriverResponse:
		"""Create a Wallee transaction in card-present mode.

		Does NOT push it to a terminal yet — that's :meth:`confirm_intent`'s job.
		Returns a ``requires_action`` response with the Wallee transaction id.
		"""
		from wallee import LineItemCreate, LineItemType, TransactionCreate

		# Wallee LineItem amount is in MAJOR units (decimal). Our `amount` is in
		# minor units (rappen). One single line item — the POS invoice itself.
		amount_major = round(request.amount / 100, 2)
		line_items = [
			LineItemCreate(
				name=(request.metadata or {}).get("description") or f"POS sale {request.intent_name}",
				unique_id=request.intent_name,
				quantity=1,
				amount_including_tax=amount_major,
				type=LineItemType.PRODUCT,
			)
		]

		# `merchant_reference` is how the webhook maps back to the Frappe Intent.
		# Wallee enforces max 100 chars; Payment Intent names are <30 chars so we're safe.
		merchant_reference = request.intent_name

		tx_create = TransactionCreate(
			line_items=line_items,
			currency=request.currency.upper(),
			# Stay PENDING — terminal processing will transition it.
			auto_confirmation_enabled=False,
			merchant_reference=merchant_reference,
		)

		try:
			tx_service, _terminals, _refunds = self._services()
			response = tx_service.post_payment_transactions(self._wallee_provider.space_id, tx_create)
		except Exception as exc:  # noqa: BLE001 — Wallee SDK raises generic Exception subclasses
			friendly_msg, error_code = _extract_wallee_error(exc)
			return DriverResponse(
				status="failed",
				error_code=error_code or "wallee_create_failed",
				error_message=friendly_msg,
				raw={"exception": repr(exc)},
			)

		state_value = _state_value(response.state)
		next_action_payload: dict[str, Any] = {
			"requires_attach_to_reader": True,
			"wallee_state": state_value,
			"hint": "call confirm_intent(reader_id=<wallee_terminal_id>) to push to the terminal",
		}
		return DriverResponse(
			status="requires_action",
			provider_intent_id=str(response.id),
			next_action_type="display_card_present_modal",
			next_action_payload=next_action_payload,
			raw=response.to_dict() if hasattr(response, "to_dict") else {},
		)

	def confirm_intent(self, provider_intent_id: str, **kwargs: Any) -> DriverResponse:
		"""Push the transaction to a Wallee terminal.

		Required kwarg: ``reader_id`` (Wallee Terminal ID, integer-as-str — taken
		from ``Payment Device.provider_device_id``). Optional alias ``terminal_id``
		is accepted for clarity at call sites that build their own kwargs.
		"""
		reader_id = kwargs.get("reader_id") or kwargs.get("terminal_id")
		if not reader_id:
			return DriverResponse(
				status="failed",
				provider_intent_id=provider_intent_id,
				error_code="missing_reader_id",
				error_message="confirm_intent requires reader_id kwarg",
			)
		try:
			terminal_id_int = int(reader_id)
			transaction_id_int = int(provider_intent_id)
		except (TypeError, ValueError):
			return DriverResponse(
				status="failed",
				provider_intent_id=provider_intent_id,
				error_code="invalid_id",
				error_message=f"reader_id ({reader_id!r}) and provider_intent_id ({provider_intent_id!r}) must be integer-castable",
			)

		try:
			_tx, terminals, _refunds = self._services()
			# //// Neoffice — the call blocks until the card is tapped (Wallee long-polls up to 90 s), and a
			# //// till's web worker was held that long. 30 s of read is enough for Wallee to put the payment
			# //// on the terminal; past that the payment goes on there and is settled by the webhook or the
			# //// minute sweep (neoffice-maintenance#2358).
			terminals.api_client.configuration.request_timeout = _PERFORM_TIMEOUT
			# Note Wallee SDK signature: (terminal_id, transaction_id, space_id)
			response = terminals.post_payment_terminals_id_perform_transaction(
				terminal_id_int,
				transaction_id_int,
				self._wallee_provider.space_id,
			)
		except Exception as exc:  # noqa: BLE001
			# Wallee ApiException carries the full HTTP response (headers + body)
			# in str(exc). The actionable bit is the body's "message=" — extract
			# it so the cashier sees something readable instead of an HTTP dump.
			# Also expose Wallee's error code (e.g. long_polling_timeout, ...).
			friendly_msg, error_code = _extract_wallee_error(exc)
			# //// Neoffice — a timeout is not a failure: the SDK says « retrying will resume the transaction
			# //// from where it left off », and the payment may still be tapped on the terminal. Ranked
			# //// `failed`, the intent could not be resumed and a customer could pay a sale the till had
			# //// dropped (#2358). It stays in flight; the webhook or the sweep says how it ended, and the
			# //// cashier can still cancel it.
			if _still_running(exc, error_code):
				return DriverResponse(
					status="processing",
					provider_intent_id=provider_intent_id,
					next_action_type="display_card_present_modal",
					next_action_payload={
						"terminal_id": terminal_id_int,
						"terminal_action_status": "waiting",
						"message": "The terminal has not answered yet: is it on and connected? "
						"The payment goes on if the card is tapped; cancel it otherwise.",
					},
					raw={"exception": repr(exc)[:500], "error_code": error_code},
				)
			return DriverResponse(
				status="failed",
				provider_intent_id=provider_intent_id,
				error_code=error_code or "wallee_perform_failed",
				error_message=friendly_msg,
				raw={"exception": repr(exc)},
			)

		# Wallee returned 200 — the terminal is now displaying the prompt.
		return DriverResponse(
			status="processing",
			provider_intent_id=provider_intent_id,
			next_action_type="display_card_present_modal",
			next_action_payload={
				"terminal_id": terminal_id_int,
				"terminal_action_status": "in_progress",
			},
			raw=response.to_dict() if hasattr(response, "to_dict") else {},
		)

	def cancel_intent(self, provider_intent_id: str) -> DriverResponse:
		"""Void the Wallee transaction. Idempotent (already-voided is OK)."""
		try:
			tx_service, _terminals, _refunds = self._services()
			response = tx_service.post_payment_transactions_id_void_online(
				int(provider_intent_id), self._wallee_provider.space_id
			)
		except Exception as exc:  # noqa: BLE001
			return self._after_a_refused_void(provider_intent_id, exc)
		return DriverResponse(
			status="canceled",
			provider_intent_id=provider_intent_id,
			raw=response.to_dict() if hasattr(response, "to_dict") else {},
		)

	# //// Neoffice — maintenance#3017: Wallee voids an AUTHORIZED transaction only. Its refusal reads « The transaction can only
	# //// be moved to VOIDED state when the transaction is in state AUTHORIZED. » (recorded on the sandbox, 19.11.2026): the word
	# //// VOIDED in it passed for « already voided », and a reader still waiting for its card was reported free. The intent was
	# //// cancelled, a card tapped afterwards was refused by the state machine, and the money stayed at Wallee (the same reading
	# //// as the hosted page's, maintenance#2981). The transaction's own state answers now. Not proven with a real reader yet.
	def _after_a_refused_void(self, provider_intent_id: str, refusal: Exception) -> DriverResponse:
		"""A transaction Wallee would not void: cancelled when it can take nothing more, else raised.

		Raised and not returned, as the Payrexx reader does (`PayrexxCancelUnconfirmed`): `payments.api.intent.cancel_intent`
		marks a till's intent cancelled on any answer and keeps its status only on an exception, then `release_stuck_terminal`
		keeps trying. A transaction still waiting for its card, being processed, paid meanwhile, or that cannot be read, is
		never called cancelled: the webhook or the poll says how it ended.
		"""
		try:
			tx_service, _terminals, _refunds = self._services()
			transaction = tx_service.get_payment_transactions_id(
				int(provider_intent_id), self._wallee_provider.space_id
			)
			state = _state_value(transaction.state)
		except Exception as exc:  # noqa: BLE001 - what is not known is not called cancelled
			raise WalleeCancelUnconfirmed(
				f"Wallee refused to void transaction {provider_intent_id} ({refusal}) and its state could not be read ({exc!r}):"
				" the reader may still take a card, so the intent must not be marked canceled"
			) from refusal
		if _TX_STATE_TO_STATUS.get(state or "") in ("canceled", "failed"):
			return DriverResponse(status="canceled", provider_intent_id=provider_intent_id)
		raise WalleeCancelUnconfirmed(
			f"Wallee keeps transaction {provider_intent_id} in state {state} and refused to void it ({refusal}): it may still"
			" take a card, or was paid meanwhile, so the intent must not be marked canceled"
		)

	def refund(self, provider_intent_id: str, amount: int | None = None, already: int = 0) -> DriverResponse:
		"""Refund the Wallee transaction. ``amount=None`` → full refund.

		Wallee ``RefundCreate.amount`` is in MAJOR units (decimal). If amount is
		omitted, we re-read the transaction to know the full amount
		(:func:`refundable_amount`).
		"""
		from wallee.models import RefundCreate

		try:
			tx_service, _terminals, refunds = self._services()

			refund_amount: float
			if amount is None:
				tx = tx_service.get_payment_transactions_id(
					int(provider_intent_id), self._wallee_provider.space_id
				)
				# Major units already on Wallee's side.
				refund_amount = refundable_amount(tx)
			else:
				refund_amount = round(int(amount) / 100, 2)

			if refund_amount <= 0:
				return DriverResponse(
					status="failed",
					provider_intent_id=provider_intent_id,
					error_code="invalid_amount",
					error_message=f"refund amount must be > 0 (got {refund_amount})",
				)

			refund_create = RefundCreate(
				transaction=int(provider_intent_id),
				amount=refund_amount,
				external_id=refund_external_id(provider_intent_id, refund_amount, already),
				type="MERCHANT_INITIATED_ONLINE",
			)
			# //// Neoffice — the SDK this app pins (wallee>=6.4.0,<7) names the call `post_payment_refunds`: `refund` is no
			# //// method of its RefundsService, and every refund of a Wallee payment failed on it (maintenance#2520).
			response = refunds.post_payment_refunds(self._wallee_provider.space_id, refund_create)
		except Exception as exc:  # noqa: BLE001
			friendly_msg, error_code = _extract_wallee_error(exc)
			return DriverResponse(
				status="failed",
				provider_intent_id=provider_intent_id,
				error_code=error_code or "wallee_refund_failed",
				error_message=friendly_msg,
				raw={"exception": repr(exc)},
			)

		# Refund returns SUCCESSFUL/PENDING/FAILED. We optimistically mark refunded
		# if SUCCESSFUL; otherwise the FSM stays where it was and the operator
		# can inspect via Wallee dashboard.
		state_value = _state_value(response.state)
		if state_value == "SUCCESSFUL":
			return DriverResponse(
				status="refunded",
				provider_intent_id=provider_intent_id,
				raw=response.to_dict() if hasattr(response, "to_dict") else {},
			)
		# PENDING / MANUAL_CHECK / FAILED — let the webhook resolve.
		return DriverResponse(
			status="processing",
			provider_intent_id=provider_intent_id,
			error_code=None if state_value != "FAILED" else "refund_failed",
			error_message=f"Refund {response.id} state={state_value}",
			raw=response.to_dict() if hasattr(response, "to_dict") else {},
		)

	def read_refund(self, provider_intent_id: str, amount: int, already: int = 0) -> str | None:
		"""See the base class, and refund_shown."""
		transactions, _terminals, refunds = self._services()
		return refund_shown(
			transactions, refunds, self._wallee_provider.space_id, provider_intent_id, amount, already
		)

	# //// Neoffice — see payments/api/provider_fees.py. Wallee sums the fees on the transaction when its processor settles
	# //// it, days later or never: a transaction with no settled amount says nothing yet.
	reads_fee = True

	def read_fee(self, provider_intent_id: str) -> tuple[int, str] | None:
		"""What Wallee says was kept on a settled transaction, in one request."""
		return _fee_of_a_transaction(
			self._services()[0].get_payment_transactions_id(
				int(provider_intent_id), self._wallee_provider.space_id
			)
		)

	def handle_webhook(self, payload: bytes, headers: dict[str, str]) -> WebhookResult:
		"""Verify the Wallee HMAC signature and map the event to an FSM transition.

		Wallee webhook payload shape (JSON):

		        {"entityId": 123, "listenerEntityTechnicalName": "Transaction",
		         "state": "COMPLETED", "spaceId": 4242, ...}

		The signature is HMAC-SHA256 of the raw body, hex-encoded, in the
		``X-Signature`` header. Secret comes from ``Wallee Settings.webhook_secret``.

		If the event is a Transaction state change, ``entityId`` IS our
		``provider_intent_id`` — so we look up the Payment Intent by that field
		(no need to re-read merchant_reference).
		"""
		signature = (
			headers.get("X-Signature") or headers.get("x-signature") or headers.get("HTTP_X_SIGNATURE")
		)
		# //// Neoffice — Wallee signs a listener's deliveries with its own key pair:
		# //// `algorithm=SHA256withECDSA, keyId=…, signature=…`, verified against the public key Wallee
		# //// serves for that keyId. The setup page creates the listener at Wallee since 2026-11-10, so
		# //// those deliveries are proven here; the HMAC path below stays for a secret set by hand.
		if signature and signature.startswith("algorithm="):
			return self._handle_wallee_signed(payload, signature)
		# //// Neoffice — a provider in test mode with no secret skipped this check, so a forged body moved
		# //// any Payment Intent, and `mode` does not even say the provider is a sandbox. No secret, no
		# //// proof: the delivery is refused, and the poller of this file, which asks Wallee every minute,
		# //// settles the payment.
		webhook_secret = self._wallee_provider.webhook_secret
		if not webhook_secret:
			return WebhookResult(
				event_id="unknown",
				event_type="unknown",
				signature_valid=False,
				error_code="no_webhook_secret",
				error_message="Wallee Settings.webhook_secret is not configured",
			)
		if not signature:
			return WebhookResult(
				event_id="unknown",
				event_type="unknown",
				signature_valid=False,
				error_code="no_signature_header",
				error_message="X-Signature header missing",
			)
		expected = hmac.new(webhook_secret.encode(), payload, hashlib.sha256).hexdigest()
		# //// Neoffice — compared as bytes: compare_digest raises TypeError on a text that is not ASCII,
		# //// which any guest could send for a 500.
		if not hmac.compare_digest(expected.encode(), signature.encode()):
			return WebhookResult(
				event_id="unknown",
				event_type="unknown",
				signature_valid=False,
				error_code="invalid_signature",
				error_message="HMAC mismatch",
			)
		return self.parse_verified_event(payload)

	# //// Neoffice — see handle_webhook: a delivery signed by Wallee's key pair (ECDSA), checked by the
	# //// SDK against the public key Wallee publishes for its keyId. Any failure is a refusal.
	def _handle_wallee_signed(self, payload: bytes, signature: str) -> WebhookResult:
		def refuse(reason: str) -> WebhookResult:
			return WebhookResult(
				event_id="unknown",
				event_type="unknown",
				signature_valid=False,
				error_code="invalid_signature",
				error_message=reason,
			)

		match = _WALLEE_SIGNATURE.match(signature.strip())
		if not match:
			return refuse("Wallee signature header malformed")
		algorithm, key_id, content_signature = match.groups()
		public_key = _wallee_public_key(self._wallee_provider, key_id)
		if not public_key:
			return refuse("Wallee signing key unknown")
		try:
			from wallee.utils.encryption_util import EncryptionUtil

			valid = EncryptionUtil.is_content_valid(
				payload.decode("utf-8"), content_signature, public_key, algorithm
			)
		except Exception as exc:  # noqa: BLE001 - an unprovable delivery is refused, never processed
			return refuse(f"Wallee signature not verifiable: {str(exc)[:200]}")
		if not valid:
			return WebhookResult(
				event_id="unknown",
				event_type="unknown",
				signature_valid=False,
				error_code="invalid_signature",
				error_message="Wallee signature mismatch",
			)
		# //// Neoffice — Wallee signs every merchant's deliveries with the same keys: a valid signature
		# //// proves Wallee sent it, not that it concerns this space. Another merchant's listener pointed at
		# //// this address must not move anything here.
		try:
			space = json.loads(payload.decode("utf-8") or "{}").get("spaceId")
		except (ValueError, AttributeError):
			space = None
		expected = frappe.db.get_value(
			"Wallee Settings", {"provider": self._wallee_provider.provider_doc.name}, "space_id"
		)
		if space is not None and str(space) != str(expected):
			return WebhookResult(
				event_id="unknown",
				event_type="unknown",
				signature_valid=False,
				error_code="foreign_space",
				error_message=f"Wallee delivery for space {space}, not this provider's",
			)
		return self.parse_verified_event(payload)

	# //// Neoffice — split from handle_webhook. The worker called handle_webhook with no headers, so on a
	# //// provider with a secret every genuine delivery came back unproven, was marked Processed and moved
	# //// nothing: only the poller ever settled a Wallee payment. The worker reads its row here, and no
	# //// request reaches this method.
	def parse_verified_event(self, payload: bytes) -> WebhookResult:
		"""Map a delivery whose signature is proven to an FSM transition."""
		try:
			body = json.loads(payload.decode("utf-8") or "{}")
		except ValueError as exc:  # UnicodeDecodeError is a ValueError (flake8 B014)
			return WebhookResult(
				event_id="unknown",
				event_type="unknown",
				signature_valid=True,
				error_code="invalid_payload",
				error_message=str(exc),
			)

		entity_id = body.get("entityId")
		entity_type = body.get("listenerEntityTechnicalName") or "Unknown"
		state_value = _state_value(body.get("state"))
		event_type = f"{entity_type.lower()}.{(state_value or 'unknown').lower()}"
		# Deterministic event_id for dedup (Wallee does not emit a global event id):
		event_id = f"wallee-{entity_type.lower()}-{entity_id}-{(state_value or 'na').lower()}"

		# Map entity + state → target FSM status + look up Frappe Intent.
		frappe_intent_name: str | None = None
		target_status: str | None = None
		error_code: str | None = None
		error_message: str | None = None

		if entity_type == "Transaction":
			target_status = _TX_STATE_TO_STATUS.get(state_value or "")
			if state_value in _TX_PASSTHROUGH:
				target_status = None  # informational only
			# Look up the intent by provider_intent_id == entity_id
			frappe_intent_name = frappe.db.get_value(
				"Payment Intent",
				{"provider_intent_id": str(entity_id), "channel": "terminal", "provider": ["like", "wallee%"]},
				"name",
			)
			# Fallback: try without channel filter (defensive)
			# //// Neoffice — this provider's intents only: with the id alone, a delivery named an intent of
			# //// any PSP.
			if not frappe_intent_name:
				frappe_intent_name = frappe.db.get_value(
					"Payment Intent",
					{"provider_intent_id": str(entity_id), "provider": self.provider.provider_doc.name},
					"name",
				)
			if target_status == "failed":
				# Wallee failure_reason is on the full transaction object — we
				# don't re-fetch here to keep webhook handling cheap; the worker
				# can enrich if needed.
				# //// Neoffice — the return page shows `error_message` as the gateway's own words (« The card was declined »).
				# //// The sentence written here was ours, technical and in English (« Wallee transaction … ended in FAILED »), and
				# //// the customer read it (19.11). The state is the code, the transaction the intent's own id: nothing is lost.
				error_code = state_value.lower() if state_value else None

		elif entity_type == "Refund":
			target_status = _REFUND_STATE_TO_STATUS.get(state_value or "")
			# Refunds reference their parent transaction; the API layer can
			# correlate via the transaction id stored in the Payment Intent. For
			# the webhook receiver, just signal the refund event — looking up
			# the parent transaction would require an extra API call, so we
			# defer that to a subsequent enrichment step.
			frappe_intent_name = None

		excerpt = f"wallee {entity_type} id={entity_id} state={state_value}"

		return WebhookResult(
			event_id=event_id,
			event_type=event_type,
			signature_valid=True,
			intent_name=frappe_intent_name,
			target_status=target_status,
			error_code=error_code,
			error_message=error_message,
			payload_excerpt=excerpt[:140],
		)


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------


# //// Neoffice — the sentence was cut out of the exception's text by a pattern that stopped at the first apostrophe: a refund
# //// Wallee refused read « The payment connector », without its reason (26.12.2026). The SDK keeps Wallee's answer whole, as
# //// JSON, in `body`: it is read there, and the text of the exception only serves an answer that is not Wallee's own.
def _extract_wallee_error(exc: Exception) -> tuple[str, str | None]:
	"""Wallee's own sentence, whole, and its code, out of an SDK exception; the first 200 characters of any other error."""
	raw = str(exc)
	try:
		answer = json.loads(getattr(exc, "body", None) or "{}")
	except (TypeError, ValueError):
		answer = None
	answer = answer if isinstance(answer, dict) else {}
	message = answer.get("message") or raw[:200]
	# Tag the HTTP status if present in the prefix "(NNN)\nReason:"
	status_match = re.match(r"\((\d{3})\)", raw)
	if status_match:
		message = f"[HTTP {status_match.group(1)}] {message}"
	return message, answer.get("code") or None


# //// Neoffice — a full refund read `tx.authorized_amount`, which the Wallee SDK's `Transaction` does not have (it says
# //// `authorization_amount` and `completed_amount`): the terminal driver died on an AttributeError that its own `except`
# //// turned into « wallee_refund_failed », the web driver read a default of 0 and refused « invalid_amount ». A partial
# //// refund, which names its amount, was the only one that worked. The tests had invented the same field on their mock,
# //// so they were green; they are built on the SDK's own model now (08.11.2026).
def refundable_amount(tx: Any) -> float:
	"""What a Wallee transaction can be refunded for, in MAJOR units: what was captured, else what was authorized (0 when it says neither)."""
	completed = float(getattr(tx, "completed_amount", None) or 0)
	return completed or float(getattr(tx, "authorization_amount", None) or 0)


# //// Neoffice — one name for one refund, in both drivers: Wallee answers a name it already has with that refund, and the
# //// web driver finds by it a refund whose answer was lost (read_refund).
# //// `already` (what went back before, smallest unit) is in the name of the following refunds only: with the amount alone,
# //// the second of two equal parts was answered with the first one, and nothing left.
def refund_external_id(provider_intent_id: str, refund_amount: float, already: int = 0) -> str:
	name = f"pi_{provider_intent_id}_rf_{int(refund_amount * 100)}"
	return f"{name}_{already}" if already else name


# //// Neoffice — read_refund of both drivers: a till's terminal could not say what became of a refund nobody answered for.
def refund_shown(
	transactions: Any, refunds: Any, space: int, provider_intent_id: str, amount: int, already: int = 0
) -> str | None:
	"""What Wallee shows of a refund: it is among the last ones of the space, under the name we gave it. It never left only
	when the list goes back to before the payment, and each refund in it since names another payment, or makes up with the
	others what we know went back of this one."""
	from wallee.models.sorting_order import SortingOrder

	last = refunds.get_payment_refunds(space, limit=100, order=SortingOrder.DESC, expand=["transaction"])
	listed = last.data or []
	asked = round(int(amount) / 100, 2)
	name = refund_external_id(provider_intent_id, asked, already)
	for refund in listed:
		# Two amounts one rappen apart can share a name (refund_external_id truncates).
		if refund.external_id == name and round(float(refund.amount), 2) == asked:
			states = {"SUCCESSFUL": "refunded", "FAILED": "none"}
			return states.get(_state_value(refund.state) or "", "processing")
	payment = transactions.get_payment_transactions_id(int(provider_intent_id), space)
	since = [refund for refund in listed if refund.created_on >= payment.created_on]
	whole = last.has_more is False or len(since) < len(listed)
	if not whole or not all(refund.transaction for refund in since):
		return None
	of_it = [refund for refund in since if refund.transaction.id == payment.id]
	went = [refund for refund in of_it if _state_value(refund.state) == "SUCCESSFUL"]
	known = len(went) == len(of_it) and round(sum(float(refund.amount) for refund in went) * 100) == already
	return "none" if known else None


# //// Neoffice — see read_fee; the web driver reads it too.
def _fee_of_a_transaction(tx: Any) -> tuple[int, str] | None:
	"""(fee in the smallest unit, currency) of a Wallee transaction, whose amounts are in major units; None until settled."""
	fees = getattr(tx, "total_applied_fees", None)
	if not getattr(tx, "total_settled_amount", None) or fees is None:
		return None
	return round(float(fees) * 100), str(tx.currency).upper()


def _state_value(state: Any) -> str | None:
	"""Wallee SDK returns either an Enum (with `.value`) or a raw string.

	Tolerate both forms so unit tests + live calls converge on the same string.
	"""
	if state is None:
		return None
	if hasattr(state, "value"):
		return str(state.value)
	return str(state)


# ----------------------------------------------------------------------------
# Scheduler fallback (hooks.py registers this)
# ----------------------------------------------------------------------------


def _finalize_wallee_web_sales_order(intent_doc) -> None:  # noqa: ANN001
	"""Create the webshop Sales Order for a succeeded wallee_web Payment Intent.

	Mirror of the TWINT poller's finalize step. The /wallee/success www page
	is the primary path; this is the fallback for when the buyer closed that
	tab before the transaction settled. Idempotent — ``handle_payment_success``
	short-circuits if the Payment Request is already Paid.
	"""
	if intent_doc.reference_doctype != "Payment Request" or not intent_doc.reference_name:
		return
	try:
		from webshop.controllers.payment_handler import handle_payment_success

		result = handle_payment_success(payment_request_id=intent_doc.reference_name)
		extra = {}
		if result and result.get("status") == "success" and result.get("redirect_to"):
			extra["redirect_to"] = result["redirect_to"]
		# Push the new state so any open POS/checkout tab can react.
		# //// Neoffice — to the account that started it, see publish_intent_update.
		from payments.api.webhook_common import publish_intent_update

		publish_intent_update(
			intent_doc,
			{"intent_name": intent_doc.name, "status": "succeeded", "channel": "wallee_web", **extra},
		)
	except ImportError:
		pass  # webshop app not installed on this site
	except Exception as exc:  # noqa: BLE001
		frappe.log_error(
			"Wallee web poll finalize failed",
			f"intent={intent_doc.name} pr={intent_doc.reference_name}: {exc!r}",
		)


def poll_pending_transactions() -> dict[str, Any]:
	"""Scheduler fallback: refresh Wallee transactions still in flight.

	Runs every 5 minutes. For each Payment Intent in ``requires_action`` or
	``processing`` on the Wallee channel, re-fetches the Wallee transaction and
	applies any state change the webhook may have missed (LAN drop, firewall,
	delivery delay).

	Idempotent — ``transition_to`` is a no-op when the intent is already in the
	target state.
	"""
	from payments.drivers.registry import resolve_driver

	stats = {"checked": 0, "transitioned": 0, "errors": 0}
	# Find all wallee providers (typically `wallee_test` and `wallee_live`).
	wallee_providers = [
		r.name
		for r in frappe.get_all(
			"Payment Provider",
			filters={"driver_class": ["like", "payments.drivers.wallee.%"], "enabled": 1},
			fields=["name"],
		)
	]
	if not wallee_providers:
		return stats

	# Poll both wallee.terminal and wallee_web — both back the same Wallee
	# transaction state machine, the only difference is which dialog/redirect
	# spawned the intent.
	intents = frappe.get_all(
		"Payment Intent",
		filters={
			"status": ["in", ("requires_action", "processing")],
			"provider": ["in", wallee_providers],
			"channel": ["in", ("terminal", "wallee_web")],
		},
		# //// Neoffice — an intent whose request was deleted can never be saved again: it asked the PSP and
		# //// wrote one Error Log row at every pass, for as long as it stayed open. It is left alone now.
		fields=[
			"name",
			"provider",
			"channel",
			"provider_intent_id",
			"reference_doctype",
			"reference_name",
		],
		limit=200,
	)
	for row in intents:
		stats["checked"] += 1
		if not row.provider_intent_id:
			continue
		if row.reference_name and not frappe.db.exists(row.reference_doctype, row.reference_name):
			continue
		try:
			driver = resolve_driver(row.provider, row.channel)
			# WalleeTerminalDriver._services() returns 3 (tx, terminals,
			# refunds); WalleeWebDriver._services() returns 2 (tx, refunds).
			# Take the first element either way — only tx_service is needed.
			tx_service = driver._services()[0]  # type: ignore[attr-defined]
			tx = tx_service.get_payment_transactions_id(
				int(row.provider_intent_id), driver._wallee_provider.space_id  # type: ignore[attr-defined]
			)
			state_value = _state_value(tx.state)
			target_status = _TX_STATE_TO_STATUS.get(state_value or "")
			if not target_status:
				continue
			intent_doc = frappe.get_doc("Payment Intent", row.name)
			if intent_doc.status == target_status:
				continue
			moved = intent_doc.transition_to(
				target_status,
				event_source="poll",
				payload_excerpt=f"poll: wallee tx {row.provider_intent_id} state={state_value}",
				ignore_invalid=True,
			)
			if moved:
				stats["transitioned"] += 1
			# For webshop (wallee_web) intents, the FSM transition alone does
			# not create the Sales Order — the /wallee/success page normally
			# does. When the buyer closed that tab, this scheduler is the only
			# path left, so finalize the order here too. Idempotent: a second
			# call when the SO already exists is a no-op.
			if moved and target_status == "succeeded" and row.channel == "wallee_web":
				_finalize_wallee_web_sales_order(intent_doc)
		# //// Neoffice — maintenance#3019: the webhook moved the intent between this read and its save (two seconds apart on
		# //// osiris, 19.11): the webhook's word stands, and the next pass finds it settled. One Error Log row per such cross.
		except frappe.TimestampMismatchError:
			continue
		except Exception as exc:  # noqa: BLE001 — keep the loop alive
			stats["errors"] += 1
			frappe.log_error(
				"Wallee poll_pending_transactions",
				f"intent={row.name} tx={row.provider_intent_id}: {exc!r}",
			)

	# Self-heal: a wallee_web intent can be `succeeded` (transitioned by the
	# /wallee/success page or a webhook) yet still have a Draft Payment
	# Request — finalize failed or the buyer's tab closed mid-finalize.
	# Recover those so the Sales Order always gets created.
	#
	# Bounded to the last 24 hours, like the Payrexx and TWINT equivalents. Without
	# an upper bound, a first run on a site with history settles old requests in
	# silence — TWINT did exactly that on osiris, marking two Payment Requests from
	# May as Paid. Past a day, an unfinalised payment is a human's call: it may have
	# been refunded, keyed in by hand, or its order cancelled.
	horizon = frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-24)
	orphans = frappe.get_all(
		"Payment Intent",
		filters={
			"status": "succeeded",
			"provider": ["in", wallee_providers],
			"channel": "wallee_web",
			"reference_doctype": "Payment Request",
			"modified": [">", horizon],
		},
		fields=["name", "reference_name"],
		limit=100,
	)
	for o in orphans:
		if not o.reference_name:
			continue
		pr_state = frappe.db.get_value(
			"Payment Request", o.reference_name, ["status", "docstatus"], as_dict=True
		)
		if pr_state and pr_state.docstatus == 0 and pr_state.status != "Paid":
			try:
				_finalize_wallee_web_sales_order(frappe.get_doc("Payment Intent", o.name))
				stats["transitioned"] += 1
			except Exception as exc:  # noqa: BLE001
				stats["errors"] += 1
				frappe.log_error("Wallee web orphan finalize", f"intent={o.name}: {exc!r}")

	return stats
