# //// Neoffice — added file (no upstream equivalent). Stripe online, through a Payment Intent like every other means of
# //// payment. Until 2026-12-28 this file was a placeholder: Stripe collected online by upstream's `Stripe Settings` page alone
# //// (a token, then a charge), which asks for a document to pay. A deposit has none, so a salon with Stripe could not ask for
# //// one, and nothing paid that way could go back by itself.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""Stripe online: the customer pays on a page of the site, her card typed in Stripe's own fields, or by TWINT (`twint.py`).

- :meth:`StripeWebDriver.create_intent` opens a PaymentIntent and answers the address of OUR page
  (``payments/www/stripe/pay.py``), as Payrexx and Wallee answer the address of theirs: the screens that already follow a
  ``redirect_to_url`` need nothing more.
- The page mounts Stripe's Payment Element: the card goes from the browser to Stripe, never through this server.
- ``payment_intent.succeeded`` moves the Payment Intent (``payments/api/webhook_stripe.py``); the return page and a sweep every
  five minutes read the payment again, for the event that never came (``payments/integrations/stripe/web_page.py``).

A card can also be kept, with its owner's agreement, and charged later (``payments/api/kept_cards.py``): a SetupIntent keeps it,
nothing charged, and a PaymentIntent of its own charges it once.

What a refund, a fee and a webhook are at Stripe does not depend on where the card was presented: those come from the
terminal's driver.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import frappe

from payments.drivers.base import DriverResponse, IntentRequest, KeptMethod, PaymentChannelBase
from payments.drivers.stripe import twint
from payments.drivers.stripe.provider import StripeProvider
from payments.drivers.stripe.terminal_driver import StripeTerminalDriver
from payments.drivers.twint.merchant import find_company

CHANNEL = "stripe_web"

#: What the page takes when the binding names nothing (`config_json`, key `payment_methods`): the card, with the wallets that
#: carry one (Apple Pay, Google Pay), and TWINT where the house has no other (`twint.is_taken`). Never « whatever the account
#: has »: a transfer or an instalment plan answers days later, and what is paid here is a place held for a few minutes.
DEFAULT_METHODS = ("card",)

#: The currencies Stripe does not count in hundredths. Every amount here is in hundredths: 1000 yen would be charged 100 000.
#: https://docs.stripe.com/currencies#zero-decimal and #three-decimal
NOT_IN_HUNDREDTHS = frozenset(
	"BIF CLP DJF GNF JPY KMF KRW MGA PYG RWF UGX VND VUV XAF XOF XPF BHD JOD KWD OMR TND".split()
)


def _key(intent_name: str, body: dict[str, Any]) -> str:
	"""The key under which Stripe answers the same request twice with one payment. It holds this site too: two sites on one
	Stripe account number their payments alike, and the second would be handed the payment of the first. And the moment of this
	payment: a server put back to its state of the morning gives the numbers of the day a second time."""
	here = [frappe.utils.get_url(), frappe.local.site, frappe.conf.db_name]
	born = str(frappe.db.get_value("Payment Intent", intent_name, "creation"))
	digest = hashlib.sha256(json.dumps([here, born, body], sort_keys=True).encode()).hexdigest()[:16]
	return f"pi_web_{intent_name}_{digest}"


class StripeWebChannel(PaymentChannelBase):
	code = CHANNEL
	capabilities = {
		"supports_refund": True,
		"supports_partial_refund": True,
		"supports_tip": False,
		"async": True,
		"requires_device": False,
		"requires_redirect": True,
	}


class StripeWebDriver(StripeTerminalDriver):
	"""PaymentIntents confirmed by the customer, in her browser."""

	code = "stripe.web"
	keeps_cards = True

	@classmethod
	def from_docs(cls, provider_doc, channel_doc, binding_doc):
		return cls(StripeProvider(provider_doc), StripeWebChannel(), settings_doc=binding_doc)

	def _methods_for(self, request: IntentRequest) -> list[str]:
		"""What the page takes for this payment, the card first."""
		fits = twint.fits(request.amount, request.currency)
		named = self._binding_config().get("payment_methods")
		if named:
			return [m for m in named if m != twint.METHOD or fits] or list(DEFAULT_METHODS)
		if fits:
			try:
				company = find_company(
					request.reference_doctype, request.reference_name, request.metadata or {}
				)
				if twint.is_taken(self.provider.provider_doc.name, company):
					return [*DEFAULT_METHODS, twint.METHOD]
			except Exception:
				# What goes wrong with TWINT never closes the page to a card
				frappe.log_error("Stripe: whether to take TWINT", frappe.get_traceback())
		return list(DEFAULT_METHODS)

	def create_intent(self, request: IntentRequest) -> DriverResponse:
		"""Open the payment at Stripe and send the customer to our page.

		Stripe learns the amount and our own reference, nothing of what is bought nor of who buys it.
		"""
		from payments.integrations.stripe.web_page import PAY_PAGE, address

		assert isinstance(self.provider, StripeProvider)
		if not self.provider.publishable_key:
			return DriverResponse(
				status="failed",
				error_code="no_publishable_key",
				error_message=f"Payment Provider {self.provider.provider_doc.name} has no publishable key: Stripe's fields cannot be drawn",
			)
		if request.currency.upper() in NOT_IN_HUNDREDTHS:
			return DriverResponse(
				status="failed",
				error_code="currency_not_supported",
				error_message=f"{request.currency} is not counted in hundredths: nothing is asked of Stripe",
			)
		try:
			pi = self._opened(request, self._methods_for(request))
		except self._stripe.error.StripeError as exc:
			return DriverResponse(
				status="failed",
				error_code=getattr(exc, "code", None) or "stripe_error",
				error_message=str(exc),
				raw={"exception": repr(exc)},
			)
		return DriverResponse(
			status="requires_action",
			provider_intent_id=pi.id,
			next_action_type="redirect_to_url",
			next_action_payload={"url": address(PAY_PAGE, request.intent_name)},
		)

	def _opened(self, request: IntentRequest, methods: list[str]):
		"""The PaymentIntent, at Stripe. A payment refused with TWINT in it is asked for again without: an account can lose TWINT
		between two readings."""
		body = {
			"amount": int(request.amount),
			"currency": request.currency.lower(),
			"payment_method_types": methods,
			"description": request.intent_name,
			"metadata": {"frappe_intent_name": request.intent_name, "channel": CHANNEL},
		}
		try:
			return self._stripe.PaymentIntent.create(
				api_key=self._api_key, idempotency_key=_key(request.intent_name, body), **body
			)
		except self._stripe.error.InvalidRequestError as exc:
			others = [method for method in methods if method != twint.METHOD]
			if others in (methods, []):
				raise
			opened, why = self._opened(request, others), str(exc)
		# TWINT was what it refused, since the same payment is taken without
		twint.refused(self.provider.provider_doc.name, why)
		return opened

	def confirm_intent(self, provider_intent_id: str, **kwargs: Any) -> DriverResponse:
		"""Not applicable: the customer confirms, in her browser. Answered as a read."""
		return self.get_status(provider_intent_id)

	def get_status(self, provider_intent_id: str, **_kwargs: Any) -> DriverResponse:
		"""The payment as Stripe has it. ``error_code`` says that Stripe could not be read, and nothing else: a card it refused
		leaves the page open, with that refusal in ``error_message``."""
		answer = super().get_status(provider_intent_id)
		if answer.raw:
			answer.error_code = None
		return answer

	def for_the_page(self, provider_intent_id: str, card_refused_for: str | None = None) -> dict[str, Any]:
		"""What our page needs to draw Stripe's fields: ``status``, ``client_secret``, ``publishable_key``, and whether it takes
		several ways of paying. Raises what Stripe raises. The secret is read when the page is, and kept nowhere.

		``card_refused_for`` names the company whose charge of a kept card was refused: she pays that same payment here, and may do it
		with TWINT where the house takes it, though the charge itself could only be by card."""
		assert isinstance(self.provider, StripeProvider)
		pi = self._stripe.PaymentIntent.retrieve(provider_intent_id, api_key=self._api_key)
		if card_refused_for is not None:
			pi = self._with_twint(pi, card_refused_for or None)
		return {
			"status": self._fsm_status(pi),
			"client_secret": pi.client_secret,
			"publishable_key": self.provider.publishable_key,
			"several_ways": len(pi.payment_method_types) > 1,
		}

	def _with_twint(self, pi, company: str | None):
		"""The same payment, TWINT added to it where the house takes it; as it was when Stripe says no."""
		provider = self.provider.provider_doc.name
		if (
			twint.METHOD in pi.payment_method_types
			or pi.status != "requires_payment_method"
			or not twint.fits(pi.amount, pi.currency)
			or not twint.is_taken(provider, company)
		):
			return pi
		try:
			return self._stripe.PaymentIntent.modify(
				pi.id, api_key=self._api_key, payment_method_types=[*pi.payment_method_types, twint.METHOD]
			)
		except self._stripe.error.InvalidRequestError as exc:
			twint.refused(provider, str(exc))
			return pi

	# ------------------------------------------------------------------------
	# A card kept, and charged later
	# ------------------------------------------------------------------------

	def ask_for_card(self, name: str) -> KeptMethod:
		"""See the base class. The card is attached to a Stripe customer of its own, which carries no name and no address."""
		customer = self._stripe.Customer.create(
			api_key=self._api_key, idempotency_key=f"cus_{name}", metadata={"frappe_kept_card": name}
		)
		agreement = self._stripe.SetupIntent.create(
			api_key=self._api_key,
			idempotency_key=f"seti_{name}",
			customer=customer.id,
			payment_method_types=["card"],
			usage="off_session",
			metadata={"frappe_kept_card": name},
		)
		return KeptMethod(status="asked", reference=agreement.id, customer_id=customer.id)

	def read_kept_card(self, reference: str) -> KeptMethod:
		agreement = self._stripe.SetupIntent.retrieve(
			reference, api_key=self._api_key, expand=["payment_method"]
		)
		method = agreement.payment_method
		if agreement.status != "succeeded" or not method:
			return KeptMethod(status="asked", reference=reference, customer_id=agreement.customer)
		card = method.card
		return KeptMethod(
			# Stripe takes the customer off a card that was removed, from here or from its own pages
			status="kept" if method.customer else "removed",
			reference=reference,
			customer_id=agreement.customer,
			method_id=method.id,
			brand=card.brand,
			last4=card.last4,
			expiry_month=card.exp_month,
			expiry_year=card.exp_year,
		)

	def close_card_request(self, reference: str) -> None:
		try:
			self._stripe.SetupIntent.cancel(reference, api_key=self._api_key)
		except self._stripe.error.InvalidRequestError:
			if self._stripe.SetupIntent.retrieve(reference, api_key=self._api_key).status != "canceled":
				raise

	def for_the_card_page(self, reference: str) -> dict[str, Any]:
		"""What a page needs to draw Stripe's fields for a card to keep, as :meth:`for_the_page` for a payment."""
		assert isinstance(self.provider, StripeProvider)
		agreement = self._stripe.SetupIntent.retrieve(reference, api_key=self._api_key)
		return {
			"status": agreement.status,
			"client_secret": agreement.client_secret,
			"publishable_key": self.provider.publishable_key,
		}

	def open_charge(self, request: IntentRequest, card: KeptMethod) -> DriverResponse:
		"""See the base class: a PaymentIntent that names the card and is not confirmed."""
		if request.currency.upper() in NOT_IN_HUNDREDTHS:
			raise ValueError(f"{request.currency} is not counted in hundredths: nothing is asked of Stripe")
		body = {
			"amount": int(request.amount),
			"currency": request.currency.lower(),
			"customer": card.customer_id,
			"payment_method": card.method_id,
			"payment_method_types": ["card"],
			"description": request.intent_name,
			"metadata": {"frappe_intent_name": request.intent_name, "channel": CHANNEL},
		}
		pi = self._stripe.PaymentIntent.create(
			api_key=self._api_key, idempotency_key=_key(request.intent_name, body), **body
		)
		return DriverResponse(status="requires_action", provider_intent_id=pi.id)

	def confirm_charge(self, provider_intent_id: str, card: KeptMethod) -> DriverResponse:
		"""See the base class. Whatever Stripe answers, the payment is read: it alone says whether the money was taken."""
		reason, sure = None, True
		try:
			self._stripe.PaymentIntent.confirm(
				provider_intent_id, api_key=self._api_key, payment_method=card.method_id, off_session=True
			)
		except self._stripe.error.StripeError as exc:
			reason = str(getattr(exc.error, "decline_code", None) or exc.code or "")
			# An answer of Stripe settles it; a line that broke does not: the request may be on its way
			sure = isinstance(exc, (self._stripe.error.CardError, self._stripe.error.InvalidRequestError))
		answer = self.get_status(provider_intent_id)
		if answer.error_code or (not sure and answer.status == "requires_action"):
			answer.status, answer.error_code = "processing", "no_answer"
		elif answer.status == "requires_action":
			answer.error_code = reason or "refused"
		return answer

	def page_to_pay(self, intent_name: str) -> str | None:
		from payments.integrations.stripe.web_page import PAY_PAGE, address

		return address(PAY_PAGE, intent_name)

	def forget_card(self, card: KeptMethod) -> None:
		try:
			self._stripe.PaymentMethod.detach(card.method_id, api_key=self._api_key)
		except self._stripe.error.InvalidRequestError:
			if self._stripe.PaymentMethod.retrieve(card.method_id, api_key=self._api_key).customer:
				raise
