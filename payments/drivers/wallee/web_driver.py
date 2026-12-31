# //// Neoffice — added file (no upstream equivalent). Wallee hosted payment page
# //// (Redirect / Lightbox / iFrame), ported by the ADR-005 fusion of the retired
# //// `wallee_integration` app: it replaces that app's `create_webshop_payment` code
# //// path and its own `Wallee Transaction` DocType, so web checkout becomes just
# //// another Payment Intent on the unified FSM. Refund, cancel and webhook are
# //// shared with the terminal driver — one Wallee transactions API for both channels.
# //// Commits: 99e929c 2026-05-19 "feat(payments): merge wallee_integration into payments — ADR-005"
# ////          d30e585 2026-05-19 "feat(wallee-web): webshop endpoints for the 3 modes (Redirect/Lightbox/iFrame)"
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""Wallee Web driver — hosted payment page (Redirect / Lightbox / iFrame).

Replaces the legacy ``wallee_integration.api.create_webshop_payment`` flow:
instead of a separate code path with its own ``Wallee Transaction`` DocType, web
checkout is now just another Payment Intent on the unified FSM. The driver:

1. ``create_intent`` builds a Wallee transaction with ``auto_confirmation_enabled=
   True`` and reads back the payment page URL via
   :meth:`get_payment_transactions_id_payment_page_url`. Returns a
   ``requires_action`` response with ``next_action_type="redirect_to_url"`` and
   the page URL in ``next_action_payload``.
2. The customer is redirected to Wallee. After paying they land on
   ``/wallee/success?payment_intent=PI-2026-XXXXX`` (built by
   :mod:`payments.www.wallee_success`), which syncs the Payment Intent status,
   finalises the Sales Order via ``webshop.controllers.payment_handler``, and
   redirects to ``/thank-you``.
3. State changes also arrive via Wallee webhook (same handler as
   :class:`WalleeTerminalDriver`) for non-redirect-based flows or as a fallback.

Refund, cancel and webhook are shared with the terminal driver — both channels
talk to the same Wallee transactions API.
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
from payments.drivers.wallee.provider import WalleeProvider
from payments.drivers.wallee.terminal_driver import (
	_REFUND_STATE_TO_STATUS,
	_TX_PASSTHROUGH,
	_TX_STATE_TO_STATUS,
	_extract_wallee_error,
	_fee_of_a_transaction,
	_state_value,
	refund_external_id,
	refund_shown,
	refundable_amount,
)


# //// Neoffice — maintenance#1732: /wallee/success and /wallee/failed are open to guests and showed, refreshed from
# //// Wallee and finalised whatever intent the URL named (a terminal intent made the page fail). Like the Payrexx return
# //// page (maintenance#1731), they now serve only the browser sent back with the intent's access token, so the token
# //// rides on every return URL that points at them, the webshop's `?payment_request=` ones included; the intent's
# //// own name is added so the page checks the token against the intent it was minted for. A caller's own return
# //// page (POSNext's guest ordering) is left as it is.
def _with_access_token(url: str, intent_name: str) -> str:
	"""``url`` with ``payment_intent`` and ``access_token`` added, for a Wallee return page."""
	from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

	from payments.api.intent_access import web_access_token

	parts = urlsplit(url)
	if parts.path.rstrip("/") not in ("/wallee/success", "/wallee/failed"):
		return url
	query = dict(parse_qsl(parts.query, keep_blank_values=True))
	query.setdefault("payment_intent", intent_name)
	query["access_token"] = web_access_token(intent_name)
	return urlunsplit(parts._replace(query=urlencode(query)))


# //// Neoffice — what Wallee takes of an address and the longest it takes: a longer name made its SDK refuse the whole
# //// payment. The postcode, the phone, the company and the delivery address never left (31.12): Wallee asked the buyer
# //// again for what the checkout had just been told.
ADDRESS_LENGTHS = {
	"email_address": 254,
	"given_name": 100,
	"family_name": 100,
	"organization_name": 100,
	"street": 300,
	"postcode": 40,
	"city": 100,
	"country": 2,
	"phone_number": 100,
}


class WalleeWebChannel(PaymentChannelBase):
	code = "wallee_web"
	capabilities = {
		"supports_refund": True,
		"supports_partial_refund": True,
		"supports_tip": False,
		"async": True,
		"requires_device": False,
		"requires_redirect": True,
	}


class WalleeWebDriver(PaymentDriverBase):
	"""Wallee hosted payment page driver (redirect/iframe/lightbox)."""

	code = "wallee_web"

	@classmethod
	def from_docs(cls, provider_doc, channel_doc, binding_doc):  # noqa: ANN001
		provider = WalleeProvider(provider_doc)
		channel = WalleeWebChannel()
		return cls(provider, channel, settings_doc=binding_doc)

	# ------------------------------------------------------------------------
	# Internals (shared shape with terminal driver)
	# ------------------------------------------------------------------------

	@property
	def _wallee_provider(self) -> WalleeProvider:
		assert isinstance(self.provider, WalleeProvider)
		return self.provider

	def _services(self):  # noqa: ANN202
		from wallee import TransactionsService
		from wallee.service.refunds_service import RefundsService

		config = self._wallee_provider.build_configuration()
		return (
			TransactionsService(config),
			RefundsService(config),
		)

	def _build_line_items(self, request: IntentRequest):
		"""Build Wallee LineItemCreate list.

		Callers can pass a structured ``metadata["line_items"]`` (list of dicts
		with ``name``, ``quantity``, ``amount_including_tax``, ``unique_id``,
		``type``, ``sku``, ``taxes``) for granular line items. If absent, we
		emit a single PRODUCT line item with the full amount — sufficient for
		simple checkouts and matches the legacy
		``wallee_integration.api.transaction.create_transaction`` default.
		"""
		from wallee import LineItemCreate, LineItemType, TaxCreate

		metadata = request.metadata or {}
		# //// Neoffice — Wallee refuses a line without an id, and `open_form` has no intent yet.
		line_id = request.intent_name or "payment"
		line_items_input = metadata.get("line_items") if isinstance(metadata, dict) else None

		if line_items_input:
			out = []
			for item in line_items_input:
				type_str = (item.get("type") or "PRODUCT").upper()
				item_type = {
					"PRODUCT": LineItemType.PRODUCT,
					"SHIPPING": LineItemType.SHIPPING,
					"DISCOUNT": LineItemType.DISCOUNT,
					"FEE": LineItemType.FEE,
				}.get(type_str, LineItemType.PRODUCT)

				wallee_taxes = None
				if item.get("taxes"):
					wallee_taxes = [TaxCreate(rate=float(t["rate"]), title=t["title"]) for t in item["taxes"]]

				amount = item.get("amount_including_tax") or item.get("amount") or 0
				out.append(
					LineItemCreate(
						name=item.get("name") or "Item",
						quantity=float(item.get("quantity") or 1),
						amount_including_tax=float(amount),
						unique_id=item.get("unique_id") or item.get("sku") or line_id,
						type=item_type,
						sku=item.get("sku"),
						taxes=wallee_taxes,
					)
				)
			return out

		# Fallback: single line item with the full amount (in major units).
		amount_major = round(request.amount / 100, 2)
		label = (
			metadata.get("description") or f"Web sale {request.intent_name}"
			if isinstance(metadata, dict)
			else f"Web sale {request.intent_name}"
		)
		return [
			LineItemCreate(
				name=label,
				quantity=1,
				amount_including_tax=amount_major,
				unique_id=line_id,
				type=LineItemType.PRODUCT,
			)
		]

	# ------------------------------------------------------------------------
	# Driver contract
	# ------------------------------------------------------------------------

	@staticmethod
	def _build_address(given):  # noqa: ANN001, ANN205 — a wallee AddressCreate
		"""A Wallee AddressCreate from an address of the metadata, None when nothing is said of it.

		Keys: ``ADDRESS_LENGTHS``. Wallee takes a partial address and asks the buyer for what its payment
		method needs and does not find.
		"""
		if not isinstance(given, dict):
			return None

		from wallee.models import AddressCreate

		said = {key: str(given.get(key) or "").strip()[:longest] for key, longest in ADDRESS_LENGTHS.items()}
		# A name cut to two letters is another country: Germany would be GE, Georgia.
		said["country"] = said["country"].upper() if len(str(given.get("country") or "").strip()) == 2 else ""
		said = {key: value for key, value in said.items() if value}
		return AddressCreate(**said) if said else None

	def _describe(self, request: IntentRequest) -> dict[str, Any]:
		"""What Wallee is told of a payment, whether its transaction is opened by it or taken up."""
		metadata = request.metadata if isinstance(request.metadata, dict) else {}
		base_url = get_url()
		success_url = metadata.get("success_url") or (
			f"{base_url}/wallee/success?payment_intent={request.intent_name}"
		)
		failed_url = metadata.get("failed_url") or (
			f"{base_url}/wallee/failed?payment_intent={request.intent_name}"
		)
		billing_address = self._build_address(metadata.get("billing_address"))
		described: dict[str, Any] = dict(
			line_items=self._build_line_items(request),
			currency=request.currency.upper(),
			merchant_reference=request.intent_name or None,
			# //// Neoffice — maintenance#1732: see _with_access_token.
			success_url=_with_access_token(success_url, request.intent_name),
			failed_url=_with_access_token(failed_url, request.intent_name),
			billing_address=billing_address,
			shipping_address=self._build_address(metadata.get("shipping_address")),
			customer_email_address=billing_address and billing_address.email_address,
			language=metadata.get("language"),
		)
		return {key: value for key, value in described.items() if value is not None}

	def _take_up(self, request: IntentRequest, kept: str | None, change: str):
		"""The transaction ``kept`` with what is said now, by the call ``change`` of Wallee's; None to open another.

		One the buyer paid or gave up cannot be changed any more, and one that already has its Payment Intent is that
		payment's: two intents on it would both read « paid », for one sum of money.
		"""
		held = {"provider": self.provider.provider_doc.name, "provider_intent_id": str(kept)}
		if not kept or frappe.db.exists("Payment Intent", held):
			return None

		from wallee.models import TransactionPending

		transactions, space = self._services()[0], self._wallee_provider.space_id
		try:
			transaction = transactions.get_payment_transactions_id(int(kept), space)
			if _state_value(transaction.state) != "PENDING":
				return None
			said = TransactionPending(version=transaction.version, **self._describe(request))
			return getattr(transactions, change)(int(kept), space, said)
		except Exception:
			frappe.logger("payments").info(f"Wallee transaction {kept} could not be taken up", exc_info=True)
			return None

	def _open_transaction(self, request: IntentRequest, *, is_paid_at_once: bool):
		from wallee import TransactionCreate

		return self._services()[0].post_payment_transactions(
			self._wallee_provider.space_id,
			TransactionCreate(auto_confirmation_enabled=is_paid_at_once, **self._describe(request)),
		)

	def open_form(self, request: IntentRequest, kept: str | None = None) -> str:
		"""The id of a transaction the shop's page draws Wallee's fields on, before there is a payment.

		Those fields take no money until :meth:`create_intent` takes the transaction up
		(``metadata["transaction_id"]``) and confirms it. ``kept``: the one they were drawn on already.
		"""
		taken_up = self._take_up(request, kept, "patch_payment_transactions_id")
		return str((taken_up or self._open_transaction(request, is_paid_at_once=False)).id)

	def create_intent(self, request: IntentRequest) -> DriverResponse:
		"""Create a Wallee web transaction and return its payment page URL.

		The customer must be redirected to ``next_action_payload["url"]``. After
		paying they return to ``/wallee/success?payment_intent=<intent_name>``
		(or ``/wallee/failed?...``), see :mod:`payments.www.wallee_success`.

		Metadata keys honoured by the driver:
		- ``line_items`` — see :meth:`_build_line_items`
		- ``billing_address``, ``shipping_address`` — see :meth:`_build_address`
		- ``language`` — of the buyer, for Wallee's page
		- ``transaction_id`` — the one Wallee's fields were drawn on, see :meth:`open_form`
		- ``success_url`` / ``failed_url`` — override the default redirect
		  targets (webshop passes its own with ``?payment_request=<PR>`` so the
		  www page can finalise the Sales Order).
		"""
		metadata = request.metadata if isinstance(request.metadata, dict) else {}
		try:
			tx_service, _refunds = self._services()
			# Web checkout: auto-confirm so we can pay right away after the customer enters their card.
			response = self._take_up(
				request, metadata.get("transaction_id"), "post_payment_transactions_id_confirm"
			) or self._open_transaction(request, is_paid_at_once=True)
		except Exception as exc:  # noqa: BLE001
			friendly_msg, error_code = _extract_wallee_error(exc)
			return DriverResponse(
				status="failed",
				error_code=error_code or "wallee_create_failed",
				error_message=friendly_msg,
				raw={"exception": repr(exc)},
			)

		# Read the hosted payment page URL for the customer redirect.
		try:
			payment_url = tx_service.get_payment_transactions_id_payment_page_url(
				response.id, self._wallee_provider.space_id
			)
		except Exception as exc:  # noqa: BLE001
			friendly_msg, error_code = _extract_wallee_error(exc)
			return DriverResponse(
				status="failed",
				provider_intent_id=str(response.id),
				error_code=error_code or "wallee_page_url_failed",
				error_message=friendly_msg,
				raw={"exception": repr(exc)},
			)

		state_value = _state_value(response.state)
		return DriverResponse(
			status="requires_action",
			provider_intent_id=str(response.id),
			next_action_type="redirect_to_url",
			next_action_payload={
				"url": str(payment_url),
				"wallee_state": state_value,
			},
			raw=response.to_dict() if hasattr(response, "to_dict") else {},
		)

	def confirm_intent(self, provider_intent_id: str, **kwargs: Any) -> DriverResponse:
		"""Web channel has no separate confirm step — the redirect IS the confirm.

		The Sales Order finalisation happens in ``www/wallee_success.py`` once
		Wallee redirects the customer back. Returning ``processing`` here lets
		the caller chain confirm_intent uniformly without special-casing the
		channel.
		"""
		return DriverResponse(status="processing", provider_intent_id=provider_intent_id)

	def cancel_intent(self, provider_intent_id: str) -> DriverResponse:
		"""Void a Wallee transaction, and say what became of it when Wallee refuses."""
		try:
			tx_service, _refunds = self._services()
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

	# //// Neoffice — maintenance#2981: Wallee voids an AUTHORIZED transaction only, and has no call that closes a PENDING one.
	# //// Its refusal reads « can only be moved to VOIDED state when… »: the word VOIDED in that sentence passed for « already
	# //// voided », so a page that still took the card was reported closed. The transaction's own state now answers.
	def _after_a_refused_void(self, provider_intent_id: str, refusal: Exception) -> DriverResponse:
		"""What a transaction Wallee would not void is now: closed, paid, or still open to a payment."""
		try:
			tx_service, _refunds = self._services()
			transaction = tx_service.get_payment_transactions_id(
				int(provider_intent_id), self._wallee_provider.space_id
			)
			state = _state_value(transaction.state)
		except Exception:  # noqa: BLE001 - what is not known is not called closed
			friendly_msg, error_code = _extract_wallee_error(refusal)
			return DriverResponse(
				status="failed",
				provider_intent_id=provider_intent_id,
				error_code=error_code or "wallee_void_failed",
				error_message=friendly_msg,
			)
		target = _TX_STATE_TO_STATUS.get(state or "")
		if target in ("canceled", "failed"):
			return DriverResponse(status="canceled", provider_intent_id=provider_intent_id)
		return DriverResponse(
			status=target or ("processing" if state == "PROCESSING" else "requires_action"),
			provider_intent_id=provider_intent_id,
			error_code="wallee_not_voidable",
			error_message=f"Wallee keeps this transaction in state {state}",
		)

	def refund(self, provider_intent_id: str, amount: int | None = None, already: int = 0) -> DriverResponse:
		"""Refund (full or partial) a settled Wallee transaction.

		Identical semantics to :meth:`WalleeTerminalDriver.refund` — both
		channels back the same Wallee transaction id.
		"""
		from wallee.models import RefundCreate

		try:
			tx_service, refunds = self._services()

			refund_amount: float
			if amount is None:
				tx = tx_service.get_payment_transactions_id(
					int(provider_intent_id), self._wallee_provider.space_id
				)
				# //// Neoffice — the SDK's field names, see refundable_amount (a full refund read a field that does not exist and refused « invalid_amount »)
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

		state_value = _state_value(response.state)
		if state_value == "SUCCESSFUL":
			return DriverResponse(
				status="refunded",
				provider_intent_id=provider_intent_id,
				raw=response.to_dict() if hasattr(response, "to_dict") else {},
			)
		return DriverResponse(
			status="processing",
			provider_intent_id=provider_intent_id,
			error_code=None if state_value != "FAILED" else "refund_failed",
			error_message=f"Refund {response.id} state={state_value}",
			raw=response.to_dict() if hasattr(response, "to_dict") else {},
		)

	def read_refund(self, provider_intent_id: str, amount: int, already: int = 0) -> str | None:
		"""See the base class, and refund_shown."""
		transactions, refunds = self._services()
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
		"""Webhook handling is identical to the terminal driver.

		Wallee sends the same event shape regardless of how the transaction was
		created (web checkout vs terminal). We delegate to the terminal driver's
		implementation rather than duplicating the parsing + signature logic.
		"""
		# Reuse the terminal driver's implementation by instantiating it
		# transiently with the same provider/channel/binding. Cheap (no SDK
		# call, no DB hit beyond what we'd do anyway).
		from payments.drivers.wallee.terminal_driver import WalleeTerminalDriver

		terminal_view = WalleeTerminalDriver(self.provider, self.channel, self.settings_doc)
		return terminal_view.handle_webhook(payload, headers)

	# //// Neoffice — the worker's half of handle_webhook, see WalleeTerminalDriver.parse_verified_event.
	def parse_verified_event(self, payload: bytes) -> WebhookResult:
		from payments.drivers.wallee.terminal_driver import WalleeTerminalDriver

		terminal_view = WalleeTerminalDriver(self.provider, self.channel, self.settings_doc)
		return terminal_view.parse_verified_event(payload)
