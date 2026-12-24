# //// Neoffice — added file (no upstream equivalent). On the Payrexx hosted page a refused card does not close the page: the
# //// customer pays there with another one. `failed` was read as final in two places: the sweep never asked about such a page
# //// again, and the return page told the customer « declined » without asking. A timeout read as a refusal there too.
# Copyright (c) 2026, Neoffice and Contributors
# License: MIT. See LICENSE
"""A card refused, then a payment confirmed on the same page: the payment is taken once, whichever arrives first."""

from __future__ import annotations

import datetime
from unittest.mock import patch

import frappe
from frappe.tests.roles import as_role

from payments.api import webhook_payrexx
from payments.api.intent_access import web_access_token
from payments.drivers.base import DriverResponse
from payments.drivers.payrexx.web_driver import PayrexxWebDriver
from payments.tests.test_audit_guards_p2 import (
	PAYREXX_DRIVER,
	PAYREXX_HANDLE,
	_WithIntents,
	ensure_provider,
	hex_hmac,
	payrexx_event,
)

# The sweeps read the providers named payrexx*.
PROVIDER = "payrexx_refused"
OTHER_ACCOUNT = "payrexx_refused_other"
SIGNING_KEY = "refused-card-key"
REJECTED = "Payment Intent: rejected FSM transition"


def payrexx_says(status: str | None = None, error_code: str | None = None):
	"""What Payrexx answers when the page is read back, without reaching it."""
	response = DriverResponse(status=status or "failed", error_code=error_code)
	return patch.object(PayrexxWebDriver, "get_status", return_value=response)


class _RefusedCase(_WithIntents):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		for provider in (PROVIDER, OTHER_ACCOUNT):
			ensure_provider(provider, PAYREXX_DRIVER, "payrexx_web", {"webhook_signing_key": SIGNING_KEY})
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		for provider in (PROVIDER, OTHER_ACCOUNT):
			frappe.db.delete("Provider Channel Settings", {"provider": provider})
			frappe.db.delete("Payment Provider", {"name": provider})
		frappe.db.delete("Webhook Event Log", {"provider": PROVIDER})
		frappe.db.commit()
		super().tearDownClass()

	def refused(
		self, minutes_ago: int = 10, channel: str = "payrexx_web", provider: str = PROVIDER, **values
	) -> str:
		"""An intent whose last attempt was refused, some time ago."""
		name = self.intent(provider, channel, status="failed", **values)
		refused_on = frappe.utils.now_datetime() - datetime.timedelta(minutes=minutes_ago)
		frappe.db.set_value("Payment Intent", name, "modified", refused_on, update_modified=False)
		frappe.db.commit()
		return name

	def settled(self, intent: str) -> int:
		"""How many times this intent was moved to « paid »."""
		return frappe.db.count("Payment Event", {"intent": intent, "to_status": "succeeded"})


class TestAPaymentAfterARefusedCardIsTaken(_RefusedCase):
	"""The webhook, in both orders of arrival."""

	def payrexx_delivers(self, intent: str, status: str) -> None:
		body = payrexx_event(intent, status)
		with patch("payments.api.webhook_payrexx._payrexx_provider_name", return_value=PROVIDER):
			delivery = self.deliver(
				PAYREXX_HANDLE, body, {"X-Webhook-Signature": hex_hmac(body, SIGNING_KEY)}
			)
		log = self.queued_log(delivery)
		with as_role("Guest"):  # the provider's delivery has no session
			webhook_payrexx.process_event(log)
		self.assertEqual(frappe.db.get_value("Webhook Event Log", log, "status"), "Processed")

	def test_refused_then_confirmed(self):
		intent = self.intent(PROVIDER, "payrexx_web")
		self.payrexx_delivers(intent, "declined")
		self.assertEqual(self.status_of(intent), "failed")

		self.payrexx_delivers(intent, "confirmed")
		self.payrexx_delivers(intent, "confirmed")

		self.assertEqual((self.status_of(intent), self.settled(intent)), ("succeeded", 1))

	def test_confirmed_then_the_refusal_of_the_card_before(self):
		intent = self.intent(PROVIDER, "payrexx_web")
		self.payrexx_delivers(intent, "confirmed")

		self.payrexx_delivers(intent, "declined")

		self.assertEqual((self.status_of(intent), self.settled(intent)), ("succeeded", 1))


class TestARefusedPageIsReadAgain(_RefusedCase):
	"""The webhook of the second card was lost: the hourly sweep asks."""

	def sweep(self, status: str | None = None, error_code: str | None = None, meanwhile=None) -> int:
		"""One pass over this test's intents only; how many times Payrexx was asked. `meanwhile` runs as it answers."""
		real_get_all = frappe.get_all
		mine = list(self.intents)

		def only_mine(doctype, *args, **kwargs):
			if doctype == "Payment Intent" and "filters" in kwargs:
				kwargs = {**kwargs, "filters": {**kwargs["filters"], "name": ["in", mine]}}
			return real_get_all(doctype, *args, **kwargs)

		with payrexx_says(status, error_code) as read, patch.object(frappe, "get_all", side_effect=only_mine):
			read.side_effect = meanwhile
			webhook_payrexx.poll_refused_payrexx_pages()
		return read.call_count

	def test_a_payment_made_since_is_taken_once(self):
		intent = self.refused()
		self.assertEqual(self.sweep("succeeded"), 1)
		self.assertEqual((self.status_of(intent), self.settled(intent)), ("succeeded", 1))

		self.assertEqual(self.sweep("succeeded"), 0)
		self.assertEqual(self.settled(intent), 1)

	def test_any_other_answer_leaves_it_refused_and_writes_no_error(self):
		"""`canceled` too: from there a late webhook would be refused, from `failed` it is taken."""
		intent = self.refused()
		before = frappe.db.count("Error Log", {"method": REJECTED})
		for status in ("requires_action", "processing", "failed", "canceled", "refunded"):
			with self.subTest(status=status):
				self.assertEqual(self.sweep(status), 1)
				self.assertEqual(self.status_of(intent), "failed")
		for error_code in ("transport_error", "NotFoundError"):
			with self.subTest(error_code=error_code):
				self.sweep(error_code=error_code)
				self.assertEqual(self.status_of(intent), "failed")
		self.assertEqual(frappe.db.count("Error Log", {"method": REJECTED}), before)

	def test_a_payrexx_that_does_not_answer_is_left_alone_until_the_next_hour(self):
		"""Each read waits 30 seconds. A page Payrexx no longer has is an answer, and holds nobody back."""
		for _page in range(5):
			self.refused()
		self.assertEqual(self.sweep(error_code="transport_error"), 3)
		self.assertEqual(self.sweep(error_code="NotFoundError"), 5)

	def test_an_account_that_does_not_answer_holds_no_other_back(self):
		for _page in range(4):
			self.refused()
		paid = self.refused(minutes_ago=60, provider=OTHER_ACCOUNT, provider_intent_id="zz-paid-since")

		def answer(page, *_args, **_kwargs):
			if page == "zz-paid-since":
				return DriverResponse(status="succeeded")
			return DriverResponse(status="failed", error_code="transport_error")

		self.assertEqual(self.sweep(meanwhile=answer), 4)
		self.assertEqual(self.status_of(paid), "succeeded")

	def test_only_recent_hosted_pages_are_asked_about(self):
		self.refused(minutes_ago=2)  # the webhook may still be on its way
		self.refused(minutes_ago=8 * 24 * 60)
		self.refused(channel="terminal")
		self.refused(provider_intent_id=None)
		self.assertEqual(self.sweep("succeeded"), 0)

	def test_a_payment_the_webhook_took_meanwhile_is_not_taken_again(self):
		intent = self.refused()

		def the_webhook_comes(*_args, **_kwargs):
			frappe.get_doc("Payment Intent", intent).transition_to("succeeded", event_source="webhook")
			return DriverResponse(status="succeeded")

		self.assertEqual(self.sweep(meanwhile=the_webhook_comes), 1)
		self.assertEqual((self.status_of(intent), self.settled(intent)), ("succeeded", 1))

	def test_the_sweep_runs_every_hour(self):
		self.assertIn(
			"payments.api.webhook_payrexx.poll_refused_payrexx_pages",
			frappe.get_hooks("scheduler_events", app_name="payments")["hourly_long"],
		)


class TestTheReturnPageAsksAgain(_RefusedCase):
	"""The customer comes back from the page before the webhook does."""

	def page(self, intent: str, reload: int = 0, at_once: bool = False):
		from payments.utils import payment_return
		from payments.www.payrexx.success import get_context

		form = frappe._dict(payment_intent=intent, access_token=web_access_token(intent))
		form["try"] = reload
		if not at_once:
			frappe.cache.delete_value(f"payrexx_return_read:{intent}")
		context = frappe._dict()
		with (
			as_role("Guest"),
			patch.object(frappe, "form_dict", form),
			patch.object(payment_return, "summary_of", return_value=None),
		):
			get_context(context)
		return context.view["kind"]

	def test_a_second_card_that_passed_is_not_told_declined(self):
		intent = self.refused()
		with payrexx_says("succeeded"):
			self.assertEqual(self.page(intent), "success")
		self.assertEqual((self.status_of(intent), self.settled(intent)), ("succeeded", 1))

	def test_a_refused_card_still_reads_as_declined(self):
		intent = self.refused()
		before = frappe.db.count("Error Log", {"method": REJECTED})
		for status in ("requires_action", "canceled"):
			with self.subTest(status=status), payrexx_says(status):
				self.assertEqual(self.page(intent), "failed")
				self.assertEqual(self.status_of(intent), "failed")
		self.assertEqual(frappe.db.count("Error Log", {"method": REJECTED}), before)

	def test_a_second_card_being_authorised_is_waited_for(self):
		"""« Declined » would send the customer to pay a second time."""
		intent = self.refused()
		with payrexx_says("processing"):
			self.assertEqual(self.page(intent), "pending")
			self.assertEqual(self.page(intent, at_once=True), "pending")
		with payrexx_says(error_code="transport_error"):
			for reload in (0, 1):
				self.assertEqual(self.page(intent, reload=reload), "pending")
			self.assertEqual(self.page(intent, reload=99), "unconfirmed")
		with payrexx_says("requires_action"):
			self.assertEqual(self.page(intent, reload=2), "failed")
		self.assertEqual(self.status_of(intent), "failed")
		with payrexx_says(error_code="transport_error"):
			nothing_to_ask = self.refused(provider_intent_id=None)
			self.assertEqual(self.page(nothing_to_ask), "failed")

	def test_a_read_that_fails_is_not_a_refusal(self):
		intent = self.intent(PROVIDER, "payrexx_web")
		with payrexx_says(error_code="transport_error"):
			self.assertEqual(self.page(intent), "pending")
		self.assertEqual(self.status_of(intent), "requires_action")

	def test_payrexx_saying_refused_is_a_refusal(self):
		intent = self.intent(PROVIDER, "payrexx_web")
		with payrexx_says("failed"):
			self.assertEqual(self.page(intent), "failed")
		self.assertEqual(self.status_of(intent), "failed")
