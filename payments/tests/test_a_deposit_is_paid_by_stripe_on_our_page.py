# //// Neoffice — added file (no upstream equivalent). Stripe's online payment (drivers/stripe/web_driver.py, www/stripe/*,
# //// integrations/stripe/web_page.py). Stripe is played by a small double that keeps its payments: nothing leaves the site.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""A customer pays on our page by Stripe: her card stays with Stripe, one payment is taken once, and what was paid can go back."""

from __future__ import annotations

import datetime
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import frappe
import stripe
from frappe.tests.roles import as_role

from payments.api import webhook_stripe
from payments.api.intent import cancel_intent, create_intent
from payments.api.intent_access import web_access_token
from payments.api.refunds import give_back
from payments.drivers.base import IntentRequest
from payments.drivers.registry import resolve_driver
from payments.integrations.stripe import web_page
from payments.setup.payment_channels import provision_payment_channels
from payments.tests.test_audit_guards_p2 import STRIPE_HANDLE, _WithIntents, ensure_provider, stripe_signature

PROVIDER = "stripe_web_unit"
NO_KEY = "stripe_web_unit_no_key"
CHANNEL = "stripe_web"
DRIVER = "payments.drivers.stripe.web_driver.StripeWebDriver"
SECRET = "whsec_web_unit"


class Object(SimpleNamespace):
	"""What the SDK hands back: attributes, `.get`, `.to_dict`."""

	def get(self, key, default=None):
		return getattr(self, key, default)

	def to_dict(self):
		return dict(vars(self))


class StripeDouble:
	"""Stripe's side of the payments a test opens."""

	def __init__(self):
		self.payments, self.asked, self.refunds, self.down = {}, [], [], False
		self.under_key = {}
		# TWINT: whether the account has it, whether Stripe says so, whether a payment that names it is refused all the same
		self.twint, self.silent, self.refuses_twint, self.read = False, False, False, 0

	def configurations(self, _secret):
		self.read += 1
		if self.silent:
			raise stripe.error.APIConnectionError("no answer")
		return [Object(is_default=True, application=None, twint=Object(available=self.twint))]

	def _payment(self, name):
		if self.down:
			raise stripe.error.APIConnectionError("no answer")
		return self.payments[name]

	def create(self, **kwargs):
		if self.down:
			raise stripe.error.APIConnectionError("no answer")
		self.asked.append(kwargs)
		# As Stripe does: the same key is the same payment, whatever became of it since
		if kwargs["idempotency_key"] in self.under_key:
			return self.payments[self.under_key[kwargs["idempotency_key"]]]
		if self.refuses_twint and "twint" in kwargs["payment_method_types"]:
			raise stripe.error.InvalidRequestError("not activated", "payment_method_types")
		name = f"pi_web_{frappe.generate_hash(length=10)}"
		self.under_key[kwargs["idempotency_key"]] = name
		self.payments[name] = Object(
			id=name,
			client_secret=f"{name}_secret",
			status="requires_payment_method",
			amount=kwargs["amount"],
			currency=kwargs["currency"],
			payment_method_types=kwargs["payment_method_types"],
			metadata=kwargs["metadata"],
			last_payment_error=None,
		)
		return self.payments[name]

	def retrieve(self, name, **_kwargs):
		return self._payment(name)

	def cancel(self, name, **_kwargs):
		payment = self._payment(name)
		if payment.status in ("succeeded", "canceled"):
			raise stripe.error.InvalidRequestError(
				"unexpected state", "id", code="payment_intent_unexpected_state"
			)
		payment.status = "canceled"
		return payment

	def refund(self, **kwargs):
		refund = Object(
			id=f"re_{len(self.refunds)}",
			status="succeeded",
			amount=kwargs.get("amount") or self.payments[kwargs["payment_intent"]].amount,
			payment_intent=kwargs["payment_intent"],
		)
		self.refunds.append(refund)
		return refund

	def listed(self, **_kwargs):
		return SimpleNamespace(
			has_more=False, data=self.refunds, auto_paging_iter=lambda: iter(list(self.refunds))
		)

	@contextmanager
	def answering(self):
		with (
			patch("stripe.PaymentIntent.create", self.create),
			patch("stripe.PaymentIntent.retrieve", self.retrieve),
			patch("stripe.PaymentIntent.cancel", self.cancel),
			patch("stripe.Refund.create", self.refund),
			patch("stripe.Refund.list", self.listed),
			patch("payments.drivers.stripe.twint._configurations", self.configurations),
		):
			yield self


class _StripeOnlineCase(_WithIntents):
	double = StripeDouble

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.had_channel = frappe.db.exists("Payment Channel", CHANNEL)
		provision_payment_channels(codes=(CHANNEL,))
		keys = {"secret_key": "sk_test_unit", "webhook_secret": SECRET}
		ensure_provider(PROVIDER, DRIVER, CHANNEL, {**keys, "publishable_key": "pk_test_unit"})
		ensure_provider(NO_KEY, DRIVER, CHANNEL, keys)
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		for provider in (PROVIDER, NO_KEY):
			frappe.db.delete("Provider Channel Settings", {"provider": provider})
			frappe.db.delete("Payment Provider", {"name": provider})
			frappe.db.delete("Webhook Event Log", {"provider": provider})
		if not cls.had_channel:
			frappe.db.delete("Payment Channel", {"name": CHANNEL})
		frappe.db.commit()
		super().tearDownClass()

	def setUp(self):
		super().setUp()
		self.stripe = self.double()
		self.enterContext(self.stripe.answering())

	def opened(self, provider: str = PROVIDER, amount: int = 3000, minutes_ago: int = 0) -> str:
		"""A visitor's payment, opened as the booking opens hers."""
		with as_role("Guest"):
			answer = create_intent(provider, CHANNEL, amount, "CHF", metadata={"company": "A house"})
		self.answer, name = answer, answer["intent_name"]
		self.intents.append(name)
		if minutes_ago:
			then = frappe.utils.now_datetime() - datetime.timedelta(minutes=minutes_ago)
			frappe.db.set_value(
				"Payment Intent", name, {"modified": then, "creation": then}, update_modified=False
			)
		frappe.db.commit()
		return name

	def at_stripe(self, intent: str) -> Object:
		return self.stripe.payments[frappe.db.get_value("Payment Intent", intent, "provider_intent_id")]

	def visit(self, page: str, intent: str, token: str | None = None, **more):
		"""Open a page as the customer: its context, or where it sends her."""
		module = frappe.get_module(f"payments.www.stripe.{page}")
		frappe.cache.delete_value(f"stripe_return_read:{intent}")
		context = frappe._dict()
		with as_role("Guest"):
			# Changing user empties the request's values: they are laid after it
			frappe.local.form_dict = frappe._dict(
				intent=intent, access_token=web_access_token(intent) if token is None else token, **more
			)
			try:
				module.get_context(context)
			except frappe.Redirect:
				return urlsplit(frappe.local.flags.redirect_location).path
		return context

	def stripe_says(self, intent: str, event_type: str):
		"""An event of this payment, signed as Stripe signs it, delivered and worked."""
		payment = self.at_stripe(intent)
		body = json.dumps(
			{
				"id": f"evt_auditp2_{frappe.generate_hash(length=12)}",
				"type": event_type,
				"data": {
					"object": {"id": payment.id, "status": payment.status, "metadata": payment.metadata}
				},
			}
		).encode()
		delivery = self.deliver(STRIPE_HANDLE, body, {"Stripe-Signature": stripe_signature(body, SECRET)})
		with as_role("Guest"):
			webhook_stripe.process_event(self.queued_log(delivery))


class TestThePaymentIsOpenedOnOurPage(_StripeOnlineCase):
	def test_she_is_sent_to_our_page_and_nothing_of_her_goes_to_stripe(self):
		intent = self.opened()
		self.assertEqual(self.answer["next_action_type"], "redirect_to_url")
		address = urlsplit(self.answer["next_action_payload"]["url"])
		self.assertEqual(address.path, "/stripe/pay")
		self.assertEqual(parse_qs(address.query)["intent"], [intent])
		(asked,) = self.stripe.asked
		self.assertEqual((asked["amount"], asked["currency"]), (3000, "chf"))
		self.assertEqual(asked["payment_method_types"], ["card"])
		self.assertEqual(asked["metadata"], {"frappe_intent_name": intent, "channel": CHANNEL})
		self.assertNotIn("A house", json.dumps(asked))

	def test_a_deleted_payment_leaves_neither_its_number_nor_its_payment_to_the_next(self):
		"""A cart emptied while its page was open: its payment is closed at Stripe, then its record goes. The next buyer of the
		same amount got its number, and by it the payment that was closed."""
		first = self.opened()
		cancel_intent(first, reason="cart_released")
		self.assertEqual(self.at_stripe(first).status, "canceled")
		frappe.delete_doc("Payment Intent", first, ignore_permissions=True, force=True)
		second = self.opened()
		self.assertNotEqual(second, first)
		self.assertEqual(self.at_stripe(second).status, "requires_payment_method")

	def test_a_number_given_twice_is_still_two_payments(self):
		"""A server put back to its state of the morning counts again from there, and Stripe remembers the payments of the day."""
		first = self.opened()
		self.at_stripe(first).status = "succeeded"
		series = first.rstrip("0123456789")
		frappe.db.delete("Payment Intent", {"name": first})
		frappe.db.sql(
			"update `tabSeries` set `current` = %s where name = %s", (int(first[len(series) :]) - 1, series)
		)
		second = self.opened()
		self.assertEqual(second, first)
		self.assertEqual(
			self.at_stripe(second).status, "requires_payment_method", "somebody else paid that one"
		)

	def test_the_secret_of_the_payment_is_kept_nowhere(self):
		intent = self.opened()
		kept = frappe.as_json(frappe.get_doc("Payment Intent", intent).as_dict())
		self.assertNotIn(self.at_stripe(intent).client_secret, kept)
		self.visit("pay", intent)
		kept = frappe.as_json(frappe.get_doc("Payment Intent", intent).as_dict())
		self.assertNotIn(self.at_stripe(intent).client_secret, kept)

	def test_an_account_without_its_publishable_key_opens_nothing(self):
		intent = self.opened(NO_KEY)
		self.assertEqual(self.status_of(intent), "failed")
		self.assertEqual(frappe.db.get_value("Payment Intent", intent, "error_code"), "no_publishable_key")
		self.assertEqual(self.stripe.asked, [])

	def test_a_currency_stripe_does_not_count_in_hundredths_is_not_asked_for(self):
		"""1000 yen are 100 000 here: Stripe would charge a hundred times the price."""
		driver = resolve_driver(PROVIDER, CHANNEL)
		answer = driver.create_intent(IntentRequest(intent_name="_T yen", amount=100000, currency="JPY"))
		self.assertEqual((answer.status, answer.error_code), ("failed", "currency_not_supported"))
		self.assertEqual(self.stripe.asked, [])

	def test_the_binding_says_what_else_the_page_takes(self):
		binding = frappe.db.get_value("Provider Channel Settings", {"provider": PROVIDER}, "name")
		frappe.db.set_value(
			"Provider Channel Settings", binding, "config_json", '{"payment_methods": ["card", "twint"]}'
		)
		self.addCleanup(frappe.db.set_value, "Provider Channel Settings", binding, "config_json", None)
		self.opened()
		self.assertEqual(self.stripe.asked[0]["payment_method_types"], ["card", "twint"])


class TestThePageOfTheCard(_StripeOnlineCase):
	def test_it_says_what_is_paid_and_hands_stripes_fields_their_secret(self):
		intent = self.opened()
		page = self.visit("pay", intent)
		self.assertEqual((page.payee, page.amount), ("A house", "CHF 30.00"))
		self.assertEqual(page.stripe["publishable_key"], "pk_test_unit")
		self.assertEqual(page.stripe["client_secret"], self.at_stripe(intent).client_secret)
		self.assertFalse(page.stripe["several_ways"], "the card alone")
		self.assertEqual(urlsplit(page.stripe["return_url"]).path, "/stripe/success")

	def test_another_browser_gets_neither_the_amount_nor_the_secret(self):
		page = self.visit("pay", self.opened(), token="0" * 40)
		self.assertEqual(page.view["kind"], "not_found")
		self.assertIsNone(page.get("stripe"))
		self.assertIsNone(page.get("amount"))

	def test_the_payment_of_another_means_is_not_opened_here(self):
		other = self.intent(PROVIDER, "terminal")
		self.assertEqual(self.visit("pay", other).view["kind"], "not_found")

	def test_stripe_out_of_reach_is_said_and_nothing_is_asked(self):
		intent = self.opened()
		self.stripe.down = True
		page = self.visit("pay", intent)
		self.assertIsNone(page.stripe)
		self.assertIsNone(page.get("view"))

	def test_a_payment_already_made_is_not_asked_for_again(self):
		intent = self.opened()
		self.at_stripe(intent).status = "succeeded"
		self.assertEqual(self.visit("pay", intent), "/stripe/success")
		frappe.db.set_value("Payment Intent", intent, "status", "succeeded")
		self.assertEqual(self.visit("pay", intent), "/stripe/success")

	def test_a_place_given_back_is_not_paid_for(self):
		intent = self.opened()
		with patch("payments.www.stripe.pay.summary_of", return_value={"cancelled": True}):
			self.assertEqual(self.visit("pay", intent), "/stripe/success")


class TestTheReturnPageAsksStripe(_StripeOnlineCase):
	def test_paid(self):
		intent = self.opened()
		self.at_stripe(intent).status = "succeeded"
		self.assertEqual(self.visit("success", intent).view["kind"], "success")
		self.assertEqual(self.status_of(intent), "succeeded")

	def test_not_paid_she_goes_back_to_the_card(self):
		"""What the address says (`redirect_status`) proves nothing: Stripe is asked."""
		intent = self.opened()
		self.assertEqual(self.visit("success", intent, redirect_status="succeeded"), "/stripe/pay")
		self.assertEqual(self.status_of(intent), "requires_action")

	def test_not_paid_and_the_place_given_back_she_is_not_sent_to_pay(self):
		intent = self.opened()
		with patch("payments.utils.payment_return.summary_of", return_value={"cancelled": True}):
			self.assertEqual(self.visit("success", intent).view["kind"], "released")

	def test_stripe_out_of_reach_she_waits_then_is_told(self):
		intent = self.opened()
		self.stripe.down = True
		page = self.visit("success", intent)
		self.assertEqual(page.view["kind"], "pending")
		self.assertIn("try=1", page.view["reload_url"])
		self.assertEqual(self.visit("success", intent, **{"try": "15"}).view["kind"], "unconfirmed")
		self.assertEqual(self.status_of(intent), "requires_action")

	def test_another_browser_learns_nothing(self):
		intent = self.opened()
		self.at_stripe(intent).status = "succeeded"
		self.assertEqual(self.visit("success", intent, token="").view["kind"], "not_found")
		self.assertEqual(self.status_of(intent), "requires_action")


class TestWhatStripeSays(_StripeOnlineCase):
	def test_paid_is_taken_once_whoever_says_it_first(self):
		intent = self.opened()
		self.at_stripe(intent).status = "succeeded"
		self.stripe_says(intent, "payment_intent.succeeded")
		self.assertEqual(self.status_of(intent), "succeeded")
		self.visit("success", intent)
		self.stripe_says(intent, "payment_intent.succeeded")
		web_page.read_open_payments()
		self.assertEqual(frappe.db.count("Payment Event", {"intent": intent, "to_status": "succeeded"}), 1)

	def test_a_refused_card_leaves_the_page_open_for_another(self):
		intent = self.opened()
		self.stripe_says(intent, "payment_intent.payment_failed")
		self.assertEqual(self.status_of(intent), "requires_action")
		self.assertTrue(self.visit("pay", intent).stripe)

	def test_a_refused_card_on_a_reader_still_ends_its_payment(self):
		self.opened()
		event = {"id": "evt_1", "type": "payment_intent.payment_failed", "data": {"object": {"metadata": {}}}}
		driver = resolve_driver(PROVIDER, CHANNEL)
		self.assertEqual(driver.parse_verified_event(json.dumps(event).encode()).target_status, "failed")


class TestThePaymentsLeftOpen(_StripeOnlineCase):
	def test_paid_and_the_page_closed_with_no_event_it_is_found(self):
		intent = self.opened(minutes_ago=6)
		self.at_stripe(intent).status = "succeeded"
		web_page.read_open_payments()
		self.assertEqual(self.status_of(intent), "succeeded")

	def test_left_for_a_day_it_is_closed_at_stripe_too(self):
		intent = self.opened(minutes_ago=25 * 60)
		web_page.read_open_payments()
		self.assertEqual(self.status_of(intent), "canceled")
		self.assertEqual(self.at_stripe(intent).status, "canceled")

	def test_left_for_an_hour_it_stays_open(self):
		intent = self.opened(minutes_ago=60)
		web_page.read_open_payments()
		self.assertEqual(self.status_of(intent), "requires_action")

	def test_the_place_given_back_it_is_closed_at_stripe(self):
		"""A tab left open would still take her card."""
		intent = self.opened(minutes_ago=6)
		with patch("payments.utils.payment_return.summary_of", return_value={"cancelled": True}):
			web_page.read_open_payments()
		self.assertEqual((self.status_of(intent), self.at_stripe(intent).status), ("canceled", "canceled"))

	def test_an_invoice_paid_at_the_counter_is_not_paid_again(self):
		invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"name": "_T paid at the counter",
				"docstatus": 1,
				"outstanding_amount": 0,
			}
		)
		invoice.db_insert()
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.db.delete, "Sales Invoice", {"name": invoice.name})
		intent = self.opened(minutes_ago=6)
		paid = {"reference_doctype": "Sales Invoice", "reference_name": invoice.name}
		frappe.db.set_value("Payment Intent", intent, paid, update_modified=False)
		self.assertEqual(self.visit("pay", intent), "/stripe/success")
		web_page.read_open_payments()
		self.assertEqual((self.status_of(intent), self.at_stripe(intent).status), ("canceled", "canceled"))

	def test_each_has_its_turn_however_many_are_left_open(self):
		old, _open, new = (self.opened(minutes_ago=minutes) for minutes in (90, 60, 30))
		for intent in (old, new):
			self.at_stripe(intent).status = "succeeded"
		with patch.object(web_page, "_AT_A_TIME", 1):
			for _pass in range(3):
				web_page.read_open_payments()
		self.assertEqual([self.status_of(intent) for intent in (old, new)], ["succeeded", "succeeded"])

	def test_stripe_out_of_reach_changes_nothing(self):
		intent = self.opened(minutes_ago=25 * 60)
		self.stripe.down = True
		web_page.read_open_payments()
		self.assertEqual(self.status_of(intent), "requires_action")

	def test_refused_while_it_was_being_confirmed_it_makes_room_for_another(self):
		intent = self.opened(minutes_ago=6)
		then = frappe.utils.now_datetime() - datetime.timedelta(minutes=6)
		frappe.db.set_value(
			"Payment Intent", intent, {"status": "processing", "modified": then}, update_modified=False
		)
		frappe.db.commit()
		web_page.read_open_payments()
		self.assertEqual(self.status_of(intent), "canceled")


class TestAPaymentIsClosedAndGivenBack(_StripeOnlineCase):
	def test_closed_its_page_takes_no_card(self):
		intent = self.opened()
		cancel_intent(intent, reason="hold_expired")
		self.assertEqual(self.status_of(intent), "canceled")
		self.assertEqual(self.at_stripe(intent).status, "canceled")
		self.assertEqual(self.visit("pay", intent), "/stripe/success")

	def test_paid_a_moment_before_it_is_never_buried(self):
		intent = self.opened()
		self.at_stripe(intent).status = "succeeded"
		cancel_intent(intent, reason="hold_expired")
		self.assertEqual(self.status_of(intent), "requires_action")
		self.stripe_says(intent, "payment_intent.succeeded")
		self.assertEqual(self.status_of(intent), "succeeded")

	def test_what_was_paid_goes_back_by_itself(self):
		intent = self.opened()
		self.at_stripe(intent).status = "succeeded"
		self.visit("success", intent)
		give_back(intent, 3000)
		self.assertEqual([refund.amount for refund in self.stripe.refunds], [3000])
		self.assertEqual(self.status_of(intent), "refunded")


class TestTheChannelReachesTheSitesInstalledBefore(_StripeOnlineCase):
	def test_the_patch_makes_it_and_leaves_it_as_it_is(self):
		from payments.patches.v15_19.provision_stripe_web_channel import execute

		frappe.db.delete("Payment Channel", {"name": CHANNEL})
		execute()
		channel = frappe.get_doc("Payment Channel", CHANNEL)
		self.assertEqual(channel.ui_kind, "redirect")
		channel.db_set("display_label", "Ours")
		execute()
		self.assertEqual(frappe.db.get_value("Payment Channel", CHANNEL, "display_label"), "Ours")

	def test_the_pages_stay_open_while_the_site_is_in_maintenance(self):
		self.assertIn("stripe", frappe.get_hooks("website_maintenance_open_routes"))
