# //// Neoffice — added file (no upstream equivalent). TWINT in-store driver, calling
# //// the central `twint-ag/sdk` PHP bridge on neoservice rather than Stripe's TWINT
# //// QR (ADR-002): 1.3% direct against 1.9% + CHF 0.30, and TWINT is not available
# //// on Stripe's physical readers at all. TWINT exposes no Stripe-style webhook, so
# //// handle_webhook is unused and a scheduler poll drives the FSM instead.
# //// Commits: 258f8cf 2026-05-13 "feat(payments): Phase 4 — TWINT PHP bridge driver + scheduler poll"
# ////          fc43f8f 2026-06-30 "fix(twint): POS capture flow — poll confirm_payment on ORDER_CONFIRMATION_PENDING + map ORDER_OK/abort/timeout statuses"
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""TWINT driver — speaks TWINT with the instance's own engine.

Flow (compass §2 + ADR-002; the engine since maintenance#1721):

	Frappe (any client) → payments.twint_engine (Python, the merchant's .p12 kept on the instance)
	→ TWINT Merchant API

The class keeps its name (``TwintPHPBridgeDriver``): Payment Providers name it in ``driver_class``. The hub's PHP
bridge it used to call is retired (10.11.2026).

Driver mapping:

- ``create_intent`` calls ``register_payment`` on the bridge and stores the
  returned ``order_id`` as the provider intent id. The Payment Intent stays in
  ``requires_action`` until the customer scans the QR.
- ``confirm_intent`` is a no-op for TWINT (the customer drives confirmation via
  the TWINT app). The scheduler ``poll_pending_twint_transactions`` watches the
  bridge for status updates and drives the FSM.
- ``cancel_intent`` calls ``cancel_payment``.
- ``refund`` calls ``refund_payment``.
- ``handle_webhook`` is unused (TWINT does not expose Stripe-style webhooks).

The driver does NOT block: ``create_intent`` returns synchronously with the
``next_action_payload`` containing the QR (raw token; the frontend renders it).
"""

from __future__ import annotations

import json
import re
from typing import Any

import frappe
from frappe import _

from payments.drivers.base import (
	DriverResponse,
	IntentRequest,
	PaymentChannelBase,
	PaymentDriverBase,
	WebhookResult,
)
from payments.drivers.twint.provider import TwintProvider

# //// Neoffice — what a payment answers when neither this instance nor the hub's certificate store holds the merchant's
# //// .p12 (or the password does not open it): there is no bridge left to fall back on (10.11.2026).
NO_CERTIFICATE = (
	"No TWINT certificate for this merchant on this instance: upload the merchant's .p12 (with its password) "
	"in Twint Bridge Settings."
)

# Mapping TWINT bridge transaction_status → unified FSM target.
# The TWINT SDK exposes a state machine that broadly groups into these buckets.
# Values are lower-cased and compared loosely (case-insensitive substring match).
_STATUS_BUCKETS: list[tuple[str, str]] = [
	# (substring to match (lowercased), target unified status). First match wins.
	# --- final success ---
	("order_ok", "succeeded"),  # POS: captured & settled (transaction_status after confirm)
	("success", "succeeded"),
	("merchant_completed", "succeeded"),
	# --- terminal failures (no money captured) ---
	("merchant_abort", "canceled"),  # MERCHANT_ABORT / MERCHANT_ABORTED
	("client_abort", "canceled"),  # CLIENT_ABORT / CLIENT_ABORTED
	("timeout", "canceled"),  # CLIENT_TIMEOUT
	("client_failed", "failed"),
	# //// Neoffice — the customer's bank refused (ISSUER_ABORT, seen 22.11.2026): a failure, no money captured (maintenance#3259)
	("issuer_abort", "failed"),
	("failure", "failed"),
	# --- in flight (client not done yet, or awaiting merchant capture) ---
	("confirmation_pending", "processing"),  # ORDER_CONFIRMATION_PENDING → poll captures
	("order_received", "processing"),
	("ordering", "processing"),
	("in_progress", "processing"),
	("pending", "processing"),
	("paired", "processing"),
]


def _after(already: int) -> dict:
	"""What went back of the payment before this refund, told only when something did: it is then in the reference of the refund."""
	return {"already": int(already)} if already else {}


class TwintQRBridgeChannel(PaymentChannelBase):
	code = "qr_bridge"
	capabilities = {
		"supports_refund": True,
		"supports_partial_refund": True,
		"supports_tip": False,
		"async": True,
		"requires_qr_scan": True,
	}


class TwintPHPBridgeDriver(PaymentDriverBase):
	"""TWINT driver going through the centralized PHP bridge on neoservice."""

	code = "twint.qr_bridge"

	@classmethod
	def from_docs(cls, provider_doc, channel_doc, binding_doc):  # noqa: ANN001
		# //// Neoffice — the web bound by hand without a driver of its own came here, to the till's: the account was the
		# //// provider's default whatever the company paid, and a page got no QR code to show.
		if getattr(channel_doc, "name", None) == "twint_web":
			from payments.drivers.twint.web_driver import TwintWebDriver

			return TwintWebDriver.from_docs(provider_doc, channel_doc, binding_doc)
		provider = TwintProvider(provider_doc)
		channel = TwintQRBridgeChannel()
		return cls(provider, channel, settings_doc=binding_doc)

	@property
	def _twint_provider(self) -> TwintProvider:
		assert isinstance(self.provider, TwintProvider)
		return self.provider

	def _binding_config(self) -> dict[str, Any]:
		if self.settings_doc is None or not getattr(self.settings_doc, "config_json", None):
			return {}
		try:
			return json.loads(self.settings_doc.config_json)
		except (ValueError, TypeError):
			return {}

	def _resolve_merchant_uuid(self, request_metadata: dict[str, Any] | None) -> str:
		"""Per-call lookup order: metadata → binding config → provider default."""
		md = request_metadata or {}
		return (
			(md.get("twint_merchant_uuid") or "").strip()
			or (self._binding_config().get("default_merchant_uuid") or "").strip()
			or (self._twint_provider.default_merchant_uuid or "").strip()
		)

	def _resolve_merchant_context(self, merchant_uuid: str) -> dict[str, Any]:
		"""Read store_uuid + cash_register_id + environment + P12 password from Twint Bridge Settings.

		The P12 password is stored encrypted on THIS (client) instance and is
		forwarded to neoservice in the request body — neoservice never persists
		it. The P12 file itself lives only on neoservice.
		"""
		if not frappe.db.exists("Twint Bridge Settings", merchant_uuid):
			frappe.throw(
				_("Twint Bridge Settings record not found for merchant_uuid {0}").format(merchant_uuid)
			)
		doc = frappe.get_doc("Twint Bridge Settings", merchant_uuid)
		return {
			"store_uuid": doc.store_uuid,
			"cash_register_id": doc.cash_register_id or None,
			"environment": doc.environment or "production",
			"certificate_password": doc.get_password("p12_password", raise_exception=False) or "",
		}

	# ------------------------------------------------------------------------
	# HTTP plumbing
	# ------------------------------------------------------------------------

	def _call_bridge(
		self, command: str, merchant_uuid: str, params: dict[str, Any]
	) -> dict[str, Any]:
		"""Run a TWINT command on this instance's own engine (payments.twint_engine) and return its answer."""
		ctx = self._resolve_merchant_context(merchant_uuid)
		# //// Neoffice — the instance's own TWINT engine (payments.twint_engine, maintenance#1721), with the merchant's
		# //// .p12 kept on this instance (taken once from the hub's certificate store when it is not here yet). The hub's
		# //// PHP bridge this used to call (`neoffice_devops.api.twint.execute`) is retired (10.11.2026): there is no
		# //// other path, and a merchant without a certificate here or on the hub is told so.
		from payments.drivers.twint import local_engine

		answer = local_engine.execute(self._twint_provider, command, merchant_uuid, params, ctx)
		if answer is None:
			return {"success": False, "error": NO_CERTIFICATE}
		return answer

	# ------------------------------------------------------------------------
	# Driver contract
	# ------------------------------------------------------------------------

	def create_intent(self, request: IntentRequest) -> DriverResponse:
		merchant_uuid = self._resolve_merchant_uuid(request.metadata)
		if not merchant_uuid:
			return DriverResponse(
				status="failed",
				error_code="no_merchant_uuid",
				error_message="No TWINT merchant_uuid resolved (metadata, binding, or provider default missing)",
			)
		result = self._call_bridge(
			"register_payment",
			merchant_uuid,
			{
				"amount": int(request.amount),
				"currency": request.currency.upper(),
				"merchant_reference": request.intent_name,
			},
		)
		if not (result or {}).get("success"):
			return DriverResponse(
				status="failed",
				error_code=(result or {}).get("exception") or "twint_register_failed",
				error_message=(result or {}).get("error") or "TWINT register_payment failed",
				raw=result or {},
			)
		order_id = result.get("order_id")
		# TWINT pairing token is the data that the frontend renders as QR code.
		pairing_token = result.get("pairing_token")
		next_action_payload: dict[str, Any] = {
			"twint_order_id": order_id,
			"merchant_reference": request.intent_name,
			"pairing_token": pairing_token,
		}

		# POS: enqueue a fast-poll loop so the till validates within a few seconds
		# of the customer confirming in their app — TWINT has no webhook for the
		# qr_bridge flow, and the per-minute cron is only the safety net. Same
		# mechanism the webshop (twint_web) already uses.
		try:
			frappe.enqueue(
				"payments.api.twint.fast_poll_intent",
				intent_name=request.intent_name,
				queue="short",
				job_id=f"twint-fast-poll-{request.intent_name}",
				deduplicate=True,
				enqueue_after_commit=True,
			)
		except Exception as exc:  # noqa: BLE001 — non-fatal, the cron will catch it
			frappe.log_error(
				"twint POS fast_poll_intent enqueue failed",
				f"intent={request.intent_name}: {exc!r}",
			)

		return DriverResponse(
			status="requires_action",
			provider_intent_id=order_id,
			next_action_type="display_qr_payload",
			next_action_payload=next_action_payload,
			raw=result,
		)

	def confirm_intent(self, provider_intent_id: str, **kwargs: Any) -> DriverResponse:
		# TWINT confirmation comes from the customer's app, not from our side.
		# We expose the bridge confirm_payment call as a passthrough in case the
		# integration needs to force a confirm step server-side (rare).
		merchant_uuid = kwargs.get("merchant_uuid")
		amount = kwargs.get("amount")
		if not merchant_uuid or not amount:
			return DriverResponse(
				status="processing",
				provider_intent_id=provider_intent_id,
				next_action_type="display_qr_payload",
				next_action_payload={"hint": "confirmation is driven by the TWINT app"},
			)
		result = self._call_bridge(
			"confirm_payment",
			merchant_uuid,
			{"order_id": provider_intent_id, "amount": int(amount)},
		)
		status = self._map_status(result.get("transaction_status")) or "processing"
		return DriverResponse(
			status=status,
			provider_intent_id=provider_intent_id,
			raw=result,
		)

	def cancel_intent(self, provider_intent_id: str) -> DriverResponse:
		# We cannot derive merchant_uuid from provider_intent_id alone; the API
		# layer is responsible for re-routing this call with the right context.
		# For convenience, accept merchant_uuid as a positional hint via the
		# caller, defaulting to a metadata lookup that may fail.
		merchant_uuid = self._guess_merchant_uuid_from_intent(provider_intent_id)
		if not merchant_uuid:
			return DriverResponse(
				status="failed",
				provider_intent_id=provider_intent_id,
				error_code="no_merchant_uuid",
				error_message="cancel_intent requires merchant_uuid context",
			)
		result = self._call_bridge("cancel_payment", merchant_uuid, {"order_id": provider_intent_id})
		if not (result or {}).get("success"):
			return DriverResponse(
				status="failed",
				provider_intent_id=provider_intent_id,
				error_code=(result or {}).get("exception") or "twint_cancel_failed",
				error_message=(result or {}).get("error"),
				raw=result or {},
			)
		return DriverResponse(status="canceled", provider_intent_id=provider_intent_id, raw=result)

	def refund(self, provider_intent_id: str, amount: int | None = None, already: int = 0) -> DriverResponse:
		# //// Neoffice — no amount is the whole payment (base class), and TWINT has to be told how much that is. It was
		# //// refused here: what a booking gives back by itself, paid twice or too late, never went back.
		if amount is None:
			paid = {"provider_intent_id": provider_intent_id}
			amount = frappe.db.get_value("Payment Intent", paid, "amount")
		if not amount:
			return DriverResponse(
				status="failed",
				provider_intent_id=provider_intent_id,
				error_code="amount_required",
				error_message="TWINT reverseOrder requires an explicit amount (partial or full)",
			)
		merchant_uuid = self._guess_merchant_uuid_from_intent(provider_intent_id)
		if not merchant_uuid:
			return DriverResponse(
				status="failed",
				provider_intent_id=provider_intent_id,
				error_code="no_merchant_uuid",
				error_message="refund requires merchant_uuid context",
			)
		result = self._call_bridge(
			"refund_payment",
			merchant_uuid,
			{"order_id": provider_intent_id, "amount": int(amount), **_after(already)},
		)
		if not (result or {}).get("success"):
			return DriverResponse(
				status="failed",
				provider_intent_id=provider_intent_id,
				error_code=(result or {}).get("exception") or "twint_refund_failed",
				error_message=(result or {}).get("error"),
				raw=result or {},
			)
		# //// Neoffice — an answer is not a refund: TWINT names the state of the reversal in it, and this one gave
		# //// nothing back. It was booked as paid out. The engine may have sent it twice (transport.post), so a failure
		# //// here is not worded as a sure no: read_refund says what each one became.
		if result.get("reversal_status") == "FAILURE":
			return DriverResponse(
				status="failed",
				provider_intent_id=provider_intent_id,
				error_code="twint_refund_failed",
				error_message="TWINT answered FAILURE",
				raw=result,
			)
		return DriverResponse(status="refunded", provider_intent_id=provider_intent_id, raw=result)

	def read_refund(self, provider_intent_id: str, amount: int, already: int = 0) -> str | None:
		"""See the base class: TWINT finds a refund by the reference it was sent with, asked again or not. One that went
		through is enough; it never left only when TWINT shows it, and shows it failed each time."""
		merchant_uuid = self._guess_merchant_uuid_from_intent(provider_intent_id)
		if not merchant_uuid:
			return None
		order = {"order_id": provider_intent_id, "amount": int(amount), **_after(already)}
		result = self._call_bridge("find_refund", merchant_uuid, order) or {}
		found = result.get("statuses") or []
		for status, said in (("SUCCESS", "refunded"), ("IN_PROGRESS", "processing"), ("FAILURE", "none")):
			if status in found:
				return said
		return None

	def handle_webhook(self, payload: bytes, headers: dict[str, str]) -> WebhookResult:
		# TWINT has no webhooks of this kind. We expose this method so the base
		# class is satisfied; in practice scheduler polling drives the FSM.
		return WebhookResult(
			event_id="not_supported",
			event_type="not_supported",
			signature_valid=False,
			error_code="twint_no_webhooks",
			error_message="TWINT bridge does not push webhooks — use poll_pending_twint_transactions",
		)

	# ------------------------------------------------------------------------
	# Helpers / status mapping
	# ------------------------------------------------------------------------

	def _map_status(self, raw_status: str | None) -> str | None:
		if not raw_status:
			return None
		needle = raw_status.lower()
		for sub, target in _STATUS_BUCKETS:
			if sub in needle:
				return target
		return None

	def _guess_merchant_uuid_from_intent(self, provider_intent_id: str) -> str | None:
		"""Find the Payment Intent record by ``provider_intent_id`` and read merchant_uuid from metadata."""
		# Look up via unique index.
		intent_name = frappe.db.get_value(
			"Payment Intent", {"provider_intent_id": provider_intent_id}, "name"
		)
		if not intent_name:
			return None
		md_json = frappe.db.get_value("Payment Intent", intent_name, "metadata_json") or "{}"
		try:
			md = json.loads(md_json)
		except (ValueError, TypeError):
			md = {}
		# metadata first (webshop carries twint_merchant_uuid), then binding /
		# provider default — POS (qr_bridge) intents don't store it in metadata,
		# so reading metadata alone made refunds fail with "no_merchant_uuid".
		return (self._resolve_merchant_uuid(md) or "").strip() or None
