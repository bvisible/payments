# //// Neoffice — added file (no upstream equivalent). Payrexx hosted payment page
# //// (`POST /Gateway/`), structurally the twin of the Wallee web driver: create a
# //// gateway, redirect the shopper, land on a return page that finalises the Sales
# //// Order, webhook authoritative with a scheduler poll as the safety net. Upstream
# //// has no Payrexx anything. **No idempotency**: two identical POSTs with the same
# //// referenceId mint two gateways (verified live), hence the id persisted at once.
# //// Commits: 4c05756 2026-08-11 "feat(payrexx): add Payrexx as a third payment provider"
# ////          c842654 2026-08-31 "fix(payrexx): prefill the contact details the hosted page refuses to do without"
# ////          2026-11-12 a refund reads the paid transaction on the gateway itself, the account's list newest first
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""Payrexx Web driver — hosted payment page (``POST /Gateway/``).

Structurally identical to :mod:`payments.drivers.wallee.web_driver`: create a
gateway, redirect the shopper, land on a return page that finalises the Sales
Order, with the webhook as the authoritative source and a scheduler poll as the
safety net.

1. ``create_intent`` posts a gateway with ``referenceId`` set to the Payment
   Intent name and the return URLs pointing at ``/payrexx/success``. Returns
   ``requires_action`` with ``next_action_type="redirect_to_url"`` and the hosted
   page URL — which Payrexx builds on the instance subdomain
   (``https://<instance>.payrexx.com/?payment=<hash>``), not on ``api.payrexx.com``.
2. The shopper pays and returns to ``/payrexx/success?payment_intent=PI-…``
   (:mod:`payments.www.payrexx.success`), which syncs the status, finalises the
   order and redirects to ``/thank-you``.
3. The transaction webhook drives the same FSM, and covers the case where the
   shopper closes the tab before returning.

.. warning::
   **There is no idempotency.** Two identical ``POST /Gateway/`` calls with the
   same ``referenceId`` create two independent gateways — verified against a live
   account. ``create_intent`` must therefore be called once per Payment Intent;
   the provider gateway id is persisted as ``provider_intent_id`` immediately so a
   retry reads the existing gateway instead of minting a second one.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe import _
from frappe.utils import get_url

from payments.drivers.base import (
	DriverResponse,
	IntentRequest,
	PaymentChannelBase,
	PaymentDriverBase,
	WebhookResult,
)
from payments.drivers.payrexx._common import build_client, error_response, map_status
from payments.drivers.payrexx.provider import PayrexxProvider


class PayrexxWebChannel(PaymentChannelBase):
	code = "payrexx_web"
	capabilities = {
		"supports_refund": True,
		"supports_partial_refund": True,
		"supports_tip": False,
		"async": True,
		"requires_device": False,
		"requires_redirect": True,
	}


class PayrexxWebDriver(PaymentDriverBase):
	"""Payrexx hosted payment page driver."""

	code = "payrexx_web"

	@classmethod
	def from_docs(cls, provider_doc, channel_doc, binding_doc):  # noqa: ANN001
		return cls(PayrexxProvider(provider_doc), PayrexxWebChannel(), settings_doc=binding_doc)

	# ------------------------------------------------------------------------
	# Internals
	# ------------------------------------------------------------------------

	@property
	def _payrexx_provider(self) -> PayrexxProvider:
		assert isinstance(self.provider, PayrexxProvider)
		return self.provider

	def _client(self):  # noqa: ANN202
		return build_client(self._payrexx_provider.provider_doc)

	def _config(self) -> dict[str, Any]:
		"""Per-channel knobs from ``Provider Channel Settings.config_json``."""
		if not self.settings_doc:
			return {}
		try:
			return frappe.parse_json(self.settings_doc.get("config_json") or "{}") or {}
		except (ValueError, TypeError):
			return {}

	def _return_urls(self, intent_name: str) -> dict[str, str]:
		from urllib.parse import urlencode

		from payments.api.intent_access import web_access_token

		base = get_url()
		# //// Neoffice — the token rides along (maintenance#1731): the return page is open to guests and
		# //// shows, refreshes and finalises the intent it is given, so it serves only the browser sent back here.
		query = urlencode({"payment_intent": intent_name, "access_token": web_access_token(intent_name)})
		success = f"{base}/payrexx/success?{query}"
		return {
			"success_redirect_url": success,
			# Failure and cancellation land on the same page: it reads the real
			# status off the Payment Intent, so it can explain what happened
			# instead of guessing from which URL the shopper arrived on.
			"failed_redirect_url": success,
			"cancel_redirect_url": success,
		}

	# ------------------------------------------------------------------------
	# Driver contract
	# ------------------------------------------------------------------------

	def create_intent(self, request: IntentRequest) -> DriverResponse:
		"""Create a hosted payment page for this Payment Intent."""
		config = self._config()
		methods = request.metadata.get("payment_methods") or config.get("payment_methods")

		try:
			with self._client() as client:
				gateway = client.gateway.create(
					amount=request.amount,
					currency=request.currency,
					reference_id=request.intent_name,
					purpose=request.metadata.get("purpose") or _("Payment {0}").format(request.intent_name),
					payment_methods=list(methods) if methods else None,
					psp=config.get("psp") or None,
					# Prefilled contact details. The hosted page asks for an email and
					# refuses to submit without one — "Veuillez remplir le champ
					# E-mail" — so a shopper who has already given it to us is asked
					# for it again, and one who does not notice the message simply
					# cannot pay. We know it; sending it is the difference between a
					# form that submits and one that quietly does not.
					fields=request.metadata.get("fields") or None,
					language=request.metadata.get("language") or frappe.local.lang or None,
					look_and_feel_profile=config.get("look_and_feel_profile") or None,
					skip_result_page=config.get("skip_result_page"),
					validity=config.get("validity"),
					**self._return_urls(request.intent_name),
				)
		except Exception as exc:  # noqa: BLE001 - contract: never raise upward
			return error_response(exc)

		# A silently-dropped payment-method filter would let the shopper pay by a
		# method we never recorded, breaking reconciliation. The library encodes it
		# correctly, so this only fires if Payrexx changes behaviour — worth knowing
		# about, not worth failing the payment over.
		if methods and not gateway.filter_was_applied:
			frappe.log_error(
				"Payrexx dropped the payment method filter",
				f"intent={request.intent_name} requested={list(methods)} "
				f"returned={list(gateway.payment_methods)}",
			)

		return DriverResponse(
			status="requires_action",
			provider_intent_id=str(gateway.id) if gateway.id else None,
			next_action_type="redirect_to_url",
			next_action_payload={
				"url": gateway.link,
				# Payrexx also returns an app deep link, which a mobile caller can
				# prefer over the browser URL.
				"app_link": gateway.app_link,
				"hash": gateway.hash,
			},
			raw=gateway.raw,
		)

	def confirm_intent(self, provider_intent_id: str, **kwargs: Any) -> DriverResponse:
		"""Not applicable — the shopper confirms on the hosted page.

		Implemented as a status read so callers that confirm generically get a
		useful answer rather than an error.
		"""
		return self.get_status(provider_intent_id)

	def get_status(self, provider_intent_id: str) -> DriverResponse:
		"""Read the gateway back and map its status onto the FSM."""
		try:
			with self._client() as client:
				gateway = client.gateway.retrieve(provider_intent_id)
		except Exception as exc:  # noqa: BLE001
			return error_response(exc, provider_intent_id=provider_intent_id)

		target = map_status(str(gateway.status) if gateway.status else None)
		return DriverResponse(
			status=target or "processing",
			provider_intent_id=provider_intent_id,
			next_action_type="none" if target else "redirect_to_url",
			next_action_payload={} if target else {"url": gateway.link},
			raw=gateway.raw,
		)

	def cancel_intent(self, provider_intent_id: str) -> DriverResponse:
		"""Delete the gateway so the link stops accepting payments.

		Only meaningful while unpaid — it does not reverse a payment. A paid
		gateway must be refunded instead.
		"""
		try:
			with self._client() as client:
				client.gateway.delete(provider_intent_id)
		except Exception as exc:  # noqa: BLE001
			return error_response(exc, provider_intent_id=provider_intent_id)

		return DriverResponse(status="canceled", provider_intent_id=provider_intent_id)

	def refund(self, provider_intent_id: str, amount: int | None = None, already: int = 0) -> DriverResponse:
		"""Refund the transaction behind this gateway.

		The gateway id is not the transaction id: a refund targets the transaction
		Payrexx created when the shopper paid. The gateway lists its own transactions,
		so it is read first; the account's list, searched by ``referenceId`` (our
		Payment Intent name), is only the fallback (see ``_paid_transaction_id``).
		"""
		try:
			with self._client() as client:
				reference = _reference_of(provider_intent_id)
				target_id = _paid_transaction_id(client, provider_intent_id, reference)
				if not target_id:
					return DriverResponse(
						status="failed",
						provider_intent_id=provider_intent_id,
						error_code="transaction_not_found",
						error_message=_("No Payrexx transaction found for reference {0}").format(
							reference or provider_intent_id
						),
					)
				refunded = client.transaction.refund(target_id, amount=amount)
		except Exception as exc:  # noqa: BLE001
			return error_response(exc, provider_intent_id=provider_intent_id)

		status = map_status(str(refunded.status) if refunded.status else None)
		return DriverResponse(
			status=status or "processing",
			provider_intent_id=provider_intent_id,
			raw=refunded.raw,
		)

	def read_refund(self, provider_intent_id: str, amount: int, already: int = 0) -> str | None:
		"""See the base class: what the gateway shows as given back."""
		with self._client() as client:
			gateway = client.gateway.retrieve(provider_intent_id)
		return _what_went_back((gateway.raw or {}).get("invoices") or [], int(amount), already)

	def handle_webhook(self, payload: bytes, headers: dict[str, str]) -> WebhookResult:
		"""Verify and parse a transaction webhook.

		Shared with the terminal driver — Payrexx sends one webhook stream for all
		channels, distinguished by ``transaction.type``. See
		:mod:`payments.api.webhook_payrexx` for the dispatch.
		"""
		from payments.api.webhook_payrexx import parse_delivery

		return parse_delivery(payload, headers, signing_key=self._payrexx_provider.webhook_signing_key)


#: A transaction Payrexx still holds money for: what a refund can target.
REFUNDABLE_STATUSES = ("confirmed", "partially-refunded")

#: How deep the fallback looks into the account's transactions, newest first.
NEWEST_PAGE = 100


def _reference_of(provider_intent_id: str) -> str | None:
	"""Our Payment Intent name for a gateway: the ``referenceId`` Payrexx carries back."""
	return frappe.db.get_value("Payment Intent", {"provider_intent_id": provider_intent_id}, "name")


def _paid_transaction_id(client, gateway_id: str, reference: str | None) -> int | None:
	"""The newest transaction of this payment that still holds money, or None.

	The gateway answers with its own transactions (``invoices[].transactions[]``): a
	declined or expired attempt and the payment that followed it on the same page
	both appear there, so only a paid one is kept. A gateway Payrexx no longer has
	(deleted once paid, or by hand) falls back to the account's transactions — asked
	**newest first**: unsorted, Payrexx answers its OLDEST page, and the library's
	``find_by_reference`` searched only that page, so a payment made after the
	account's tenth transaction was never found and its refund failed with
	``transaction_not_found`` (seen on a live account, 2026-11-12).
	"""
	try:
		gateway = client.gateway.retrieve(gateway_id)
		rows = [
			tx
			for invoice in (gateway.raw or {}).get("invoices") or []
			for tx in invoice.get("transactions") or []
		]
	except Exception:  # noqa: BLE001 - a gateway that is gone leaves the account's list to ask
		rows = []
	# A refund is a transaction of its own, negative, newer than the payment: a partial one stands « partially-refunded »,
	# and the next part would be asked of the refund instead of the payment
	paid = [
		tx
		for tx in rows
		if tx.get("id") and str(tx.get("status")) in REFUNDABLE_STATUSES and int(tx.get("amount") or 0) >= 0
	]
	if paid:
		return max(paid, key=lambda tx: int(tx["id"]))["id"]
	if not reference:
		return None
	# A reference can legitimately carry several transactions, since Payrexx does
	# not enforce uniqueness on it: the newest paid one is the payment.
	found = [
		tx
		for tx in client.transaction.list(order_by_time="DESC", limit=NEWEST_PAGE)
		if tx.reference_id == reference
		and str(tx.status) in REFUNDABLE_STATUSES
		and int(getattr(tx, "amount", None) or 0) >= 0
	]
	return max(found, key=lambda tx: tx.id or 0).id if found else None


def _what_went_back(invoices: list, amount: int, already: int = 0) -> str | None:
	"""Payrexx leaves the paid transaction `confirmed` once it is given back: the refund is a transaction of its own,
	negative, and the invoice counts it in `refundedAmount` (read on a real refund, 2026-11-12). Payrexx keeps no name of
	ours on a refund: of a payment given back in parts, the next one is read on the whole that went back."""
	rows = [tx for invoice in invoices for tx in invoice.get("transactions") or []]
	statuses = {str(tx.get("status")) for tx in rows}
	if "refund_pending" in statuses:
		return "processing"
	refunds = [tx for tx in rows if int(tx.get("amount") or 0) < 0]
	sent = [
		-int(tx["amount"]) for tx in refunds if str(tx.get("status")) in ("refunded", "partially-refunded")
	]
	counted = sum(int(invoice.get("refundedAmount") or 0) for invoice in invoices)
	if already:
		if max(sum(sent), counted) == already + amount:
			return "refunded"
		return "none" if sum(sent) == counted == already and len(sent) == len(refunds) else None
	if amount in (*sent, counted):
		return "refunded"
	# Another amount went back, or a refund stands in a state we do not know: a person looks there.
	if refunds or counted:
		return None
	paid = [tx for tx in rows if str(tx.get("status")) == "confirmed"]
	return "none" if paid and all(tx.get("refundable") is not False for tx in paid) else None
