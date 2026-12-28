# //// Neoffice — added file (no upstream equivalent). The one door to keep a card, charge it later and remove it
# //// (api/kept_cards.py). Stripe is played by a small double that keeps its cards and its payments.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""A kept card is charged once, for no more than its owner accepted; an answer that was lost never charges her twice."""

from __future__ import annotations

import inspect
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import frappe
import stripe
from frappe.tests.roles import as_role

from payments.api import kept_cards
from payments.api.refunds import give_back
from payments.drivers.payrexx.web_driver import PayrexxWebDriver
from payments.drivers.registry import resolve_driver
from payments.drivers.wallee.web_driver import WalleeWebDriver
from payments.integrations.stripe import web_page
from payments.tests.test_a_deposit_is_paid_by_stripe_on_our_page import (
	CHANNEL,
	PROVIDER,
	Object,
	StripeDouble,
	_StripeOnlineCase,
)

TEXT = "If I do not come without telling the house, it may charge CHF 100.00 to this card."


class CardsAtStripe(StripeDouble):
	"""Stripe's side of the cards kept: the agreements, the cards, and what it answers to a charge."""

	def __init__(self):
		super().__init__()
		self.agreements, self.cards, self.confirmed, self.says = {}, {}, [], "paid"

	def customer(self, **kwargs):
		self.asked.append(kwargs)
		return Object(id=f"cus_{len(self.asked)}")

	def agreement(self, **kwargs):
		self.asked.append(kwargs)
		name = f"seti_{frappe.generate_hash(length=10)}"
		self.agreements[name] = Object(
			id=name,
			status="requires_payment_method",
			customer=kwargs["customer"],
			payment_method=None,
			client_secret=f"{name}_secret",
		)
		return self.agreements[name]

	def give(self, reference):
		"""The customer types her card on the provider's fields."""
		agreement = self.agreements[reference]
		card = Object(
			id=f"pm_{reference[5:]}",
			customer=agreement.customer,
			card=Object(brand="visa", last4="4242", exp_month=12, exp_year=2030),
		)
		self.cards[card.id] = agreement.payment_method = card
		agreement.status = "succeeded"

	def read_agreement(self, name, **_kwargs):
		if self.down:
			raise stripe.error.APIConnectionError("no answer")
		return self.agreements[name]

	def close_agreement(self, name, **_kwargs):
		if self.down:
			raise stripe.error.APIConnectionError("no answer")
		if self.agreements[name].status in ("succeeded", "canceled"):
			raise stripe.error.InvalidRequestError("unexpected state", None)
		self.agreements[name].status = "canceled"

	def confirm(self, name, payment_method=None, off_session=None, **_kwargs):
		payment = self.payments[name]
		if payment.status == "succeeded":
			raise stripe.error.InvalidRequestError("paid", "id", code="payment_intent_unexpected_state")
		self.confirmed.append((name, payment_method, off_session))
		if self.says in ("paid", "paid, answer lost"):
			payment.status = "succeeded"
		if self.says.endswith("lost"):
			raise stripe.error.APIConnectionError("no answer")
		if self.says != "paid":
			payment.last_payment_error = {"code": "card_declined", "message": "Your card was declined."}
			raise stripe.error.CardError(
				"Your card was declined.",
				None,
				"card_declined",
				json_body={"error": {"code": "card_declined", "decline_code": self.says}},
			)
		return payment

	def detach(self, name, **_kwargs):
		if self.down:
			raise stripe.error.APIConnectionError("no answer")
		if not self.cards[name].customer:
			raise stripe.error.InvalidRequestError("not attached", None)
		self.cards[name].customer = None

	@contextmanager
	def answering(self):
		with (
			super().answering(),
			patch("stripe.Customer.create", self.customer),
			patch("stripe.SetupIntent.create", self.agreement),
			patch("stripe.SetupIntent.retrieve", self.read_agreement),
			patch("stripe.SetupIntent.cancel", self.close_agreement),
			patch("stripe.PaymentIntent.confirm", self.confirm),
			patch("stripe.PaymentMethod.detach", self.detach),
			patch("stripe.PaymentMethod.retrieve", lambda name, **_: self.cards[name]),
		):
			yield self


class _KeptCardCase(_StripeOnlineCase):
	double = CardsAtStripe

	def setUp(self):
		super().setUp()
		self.kept = []
		self.addCleanup(self._take_away)

	def _take_away(self):
		frappe.set_user("Administrator")
		for card in self.kept:
			for intent in frappe.get_all("Payment Intent", {"kept_card": card}, pluck="name"):
				frappe.db.delete("Payment Event", {"intent": intent})
				frappe.db.delete("Payment Intent", {"name": intent})
			frappe.db.delete("Kept Card", {"name": card})
		frappe.db.commit()

	def ask(self, amount=10000):
		with as_role("Guest"):
			card = kept_cards.ask(
				PROVIDER, CHANNEL, amount=amount, currency="CHF", text=TEXT, text_version="1"
			)
		self.kept.append(card)
		return card

	def card(self, amount=10000):
		card = self.ask(amount)
		self.stripe.give(self.value(card, "provider_reference"))
		with as_role("Guest"):
			self.assertEqual(kept_cards.read(card), "Kept")
		return card

	def value(self, card, field):
		return frappe.db.get_value("Kept Card", card, field)

	def later(self, card, hours=0):
		then = frappe.utils.add_to_date(None, hours=-hours, minutes=-6)
		frappe.db.set_value("Kept Card", card, {"modified": then, "creation": then}, update_modified=False)
		frappe.db.commit()

	def charge(self, card, amount=10000, purpose="absence:B-1", says="paid"):
		self.stripe.says = says
		with as_role("sales_user"):
			return kept_cards.charge(card, amount, purpose)

	def states(self, card):
		return frappe.get_all("Payment Intent", {"kept_card": card}, pluck="status")


class TestACardIsKept(_KeptCardCase):
	def test_nothing_is_charged_and_only_what_names_the_card_is_kept(self):
		card = self.card()
		self.assertFalse(self.stripe.payments)
		doc = frappe.get_doc("Kept Card", card)
		self.assertEqual(
			(doc.brand, doc.last4, doc.expiry_month, doc.expiry_year), ("visa", "4242", 12, 2030)
		)
		self.assertEqual((doc.accepted_text, doc.text_version, doc.amount), (TEXT, "1", 10000))
		self.assertTrue(doc.accepted_on)
		self.assertNotIn(self.stripe.agreements[doc.provider_reference].client_secret, frappe.as_json(doc))

	def test_the_provider_learns_nothing_of_who_she_is(self):
		self.ask()
		for asked in self.stripe.asked:
			self.assertFalse({"name", "email", "phone", "address", "description"} & set(asked))

	def test_a_card_not_given_yet_is_not_kept(self):
		card = self.ask()
		self.assertEqual(kept_cards.read(card), "Asked")
		with self.assertRaises(frappe.ValidationError):
			self.charge(card)
		self.assertFalse(self.stripe.payments)

	def test_a_provider_out_of_reach_changes_nothing(self):
		card = self.ask()
		self.stripe.down = True
		self.assertEqual(kept_cards.read(card), "Asked")

	def test_what_was_accepted_cannot_be_rewritten(self):
		doc = frappe.get_doc("Kept Card", self.card())
		doc.amount = 20000
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)


class TestACardIsCharged(_KeptCardCase):
	def test_paid_her_absence_is_a_payment_like_any_other(self):
		card = self.card()
		answer = self.charge(card)
		self.assertEqual(answer["status"], kept_cards.PAID)
		((_, method, absent),) = self.stripe.confirmed
		self.assertEqual((method, absent), (self.value(card, "provider_method_id"), True))
		with as_role("accountant"):
			self.assertEqual(give_back(answer["intent"], 10000, "absence excused"), "refunded")

	def test_two_clicks_are_one_charge(self):
		card = self.card()
		first, second = self.charge(card), self.charge(card)
		self.assertEqual(first, second)
		self.assertEqual((len(self.stripe.confirmed), len(self.stripe.payments)), (1, 1))

	def test_the_payment_is_written_down_before_any_money_moves(self):
		card = self.card()
		seen = []

		def confirm(name, **_kwargs):
			seen.append(
				(name, frappe.db.get_value("Payment Intent", {"kept_card": card}, "provider_intent_id"))
			)
			return self.stripe.payments[name]

		with (
			patch("stripe.PaymentIntent.confirm", confirm),
			patch.object(frappe.db, "commit", side_effect=lambda: seen.append("written")),
		):
			self.charge(card)
		self.assertEqual(seen[0], "written")
		self.assertEqual(*seen[1])

	def test_a_second_click_reads_past_its_own_view_of_the_database(self):
		"""It waited for the card with a view from before the first click: a plain read would open a second payment."""
		card = self.card()
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as asked:
			self.charge(card)
		queries = [str(call.args[0]).lower() for call in asked.call_args_list]
		looked_for = [query for query in queries if query.startswith("select") and "`kept_card`=" in query]
		self.assertTrue(looked_for)
		for query in looked_for:
			self.assertIn("for update", query)

	def test_never_more_than_she_accepted(self):
		card = self.card(amount=10000)
		self.charge(card, 6000, "absence:B-1")
		for amount in (6000, 0, -100):
			with self.subTest(amount=amount), self.assertRaises(frappe.ValidationError):
				self.charge(card, amount, "absence:B-2")
		self.assertEqual(self.charge(card, 4000, "absence:B-2")["status"], kept_cards.PAID)

	def test_refused_nothing_is_taken_and_she_can_pay_it_herself(self):
		card = self.card()
		answer = self.charge(card, says="insufficient_funds")
		self.assertEqual((answer["status"], answer["reason"]), (kept_cards.REFUSED, "insufficient_funds"))
		self.assertIn("/stripe/pay?intent=" + answer["intent"], answer["pay_url"])
		self.assertEqual(self.states(card), ["requires_action"])
		# Later the card has the money: the same payment is asked again, never another
		self.assertEqual(self.charge(card)["status"], kept_cards.PAID)
		self.assertEqual(len(self.stripe.payments), 1)
		self.assertFalse(frappe.db.get_value("Payment Intent", answer["intent"], "error_code"))

	def test_another_amount_closes_the_payment_that_was_refused(self):
		card = self.card()
		refused = self.charge(card, says="insufficient_funds")["intent"]
		self.assertEqual(self.charge(card, 5000)["status"], kept_cards.PAID)
		self.assertEqual(frappe.db.get_value("Payment Intent", refused, "status"), "canceled")
		self.assertEqual(
			self.stripe.payments[frappe.db.get_value("Payment Intent", refused, "provider_intent_id")].status,
			"canceled",
		)

	def test_what_the_provider_will_not_open_is_refused(self):
		card = self.card()
		with patch("stripe.PaymentIntent.create", side_effect=stripe.error.InvalidRequestError("no", None)):
			answer = self.charge(card)
		self.assertEqual((answer["status"], answer["reason"]), (kept_cards.REFUSED, "not_opened"))
		self.assertEqual(self.charge(card)["status"], kept_cards.PAID)


class TestAnAnswerIsLost(_KeptCardCase):
	def test_paid_all_the_same_it_is_read_and_not_charged_again(self):
		card = self.card()
		self.assertEqual(self.charge(card, says="paid, answer lost")["status"], kept_cards.PAID)
		self.assertEqual(len(self.stripe.confirmed), 1)

	def test_the_provider_silent_nobody_knows_then_the_next_click_finds_it_paid(self):
		card = self.card()
		with patch("stripe.PaymentIntent.retrieve", side_effect=stripe.error.APIConnectionError("no answer")):
			self.assertEqual(self.charge(card, says="paid, answer lost")["status"], kept_cards.UNKNOWN)
		self.assertEqual(self.charge(card)["status"], kept_cards.PAID)
		self.assertEqual((len(self.stripe.confirmed), len(self.stripe.payments)), (1, 1))

	def test_a_payment_opened_long_ago_is_read_too(self):
		"""Refused the day she did not come, charged again ten days later: the payment is the same one."""
		card = self.card()
		with patch("stripe.PaymentIntent.retrieve", side_effect=stripe.error.APIConnectionError("no answer")):
			intent = self.charge(card, says="paid, answer lost")["intent"]
		then = frappe.utils.add_to_date(None, days=-10)
		frappe.db.set_value(
			"Payment Intent", intent, {"creation": then, "modified": then}, update_modified=False
		)
		web_page.read_open_payments()
		self.assertEqual(self.states(card), ["succeeded"])

	def test_nothing_was_taken_the_sweep_says_so_and_leaves_her_the_page(self):
		card = self.card()
		answer = self.charge(card, says="lost")
		self.assertEqual(answer["status"], kept_cards.UNKNOWN)
		then = frappe.utils.add_to_date(None, days=-2)
		frappe.db.set_value(
			"Payment Intent", answer["intent"], {"creation": then, "modified": then}, update_modified=False
		)
		web_page.read_open_payments()
		again = kept_cards.read_charge(answer["intent"])
		self.assertEqual((again["status"], again["reason"]), (kept_cards.REFUSED, "not_charged"))
		self.assertEqual(self.states(card), ["requires_action"])


class TestACardIsRemoved(_KeptCardCase):
	def test_the_provider_forgets_it_and_it_is_charged_no_more(self):
		card = self.card()
		method = self.value(card, "provider_method_id")
		for _ in range(2):
			with as_role("sales_user"):
				kept_cards.remove(card)
		self.assertIsNone(self.stripe.cards[method].customer)
		self.assertEqual(
			(self.value(card, "status"), self.value(card, "provider_method_id")), ("Removed", None)
		)
		self.assertEqual(self.value(card, "accepted_text"), TEXT)
		with self.assertRaises(frappe.ValidationError):
			self.charge(card)

	def test_removed_at_the_provider_is_not_an_error(self):
		card = self.card()
		self.stripe.detach(self.value(card, "provider_method_id"))
		kept_cards.remove(card)
		self.assertEqual(self.value(card, "status"), "Removed")

	def test_a_provider_that_does_not_answer_is_asked_again_until_it_lets_go(self):
		card = self.card()
		method = self.value(card, "provider_method_id")
		self.stripe.down = True
		with as_role("sales_user"):
			self.assertFalse(kept_cards.remove(card))
		self.assertEqual(self.value(card, "status"), "Kept", "never said removed before it is")
		self.assertTrue(self.stripe.cards[method].customer)
		with self.assertRaises(frappe.ValidationError):
			self.charge(card)
		self.assertFalse(self.stripe.payments, "a card asked back is charged no more")

		self.later(card)
		kept_cards.finish_removals()
		self.assertEqual(self.value(card, "status"), "Kept")
		self.stripe.down = False
		self.later(card)
		kept_cards.finish_removals()
		self.assertEqual(self.value(card, "status"), "Removed")
		self.assertIsNone(self.stripe.cards[method].customer)

	def test_asked_and_never_given_its_page_takes_none_any_more(self):
		card = self.ask()
		self.assertTrue(kept_cards.remove(card))
		self.assertEqual(self.stripe.agreements[self.value(card, "provider_reference")].status, "canceled")
		self.assertEqual(self.value(card, "status"), "Removed")

	def test_given_at_the_very_moment_it_was_asked_back(self):
		"""This site still reads « asked », and the provider has the card since a second."""
		card = self.ask()
		self.stripe.give(self.value(card, "provider_reference"))
		self.assertTrue(kept_cards.remove(card))
		((_, given),) = self.stripe.cards.items()
		self.assertIsNone(given.customer)
		self.assertEqual(self.value(card, "status"), "Removed")


class TestACardAskedForIsFollowed(_KeptCardCase):
	def test_she_closed_the_page_as_she_gave_it(self):
		card = self.ask()
		self.stripe.give(self.value(card, "provider_reference"))
		self.later(card)
		kept_cards.read_asked()
		self.assertEqual((self.value(card, "status"), self.value(card, "last4")), ("Kept", "4242"))

	def test_never_given_it_is_closed_after_a_day(self):
		card = self.ask()
		self.later(card, hours=23)
		kept_cards.read_asked()
		self.assertEqual(self.value(card, "status"), "Asked")
		self.later(card, hours=25)
		kept_cards.read_asked()
		self.assertEqual(self.value(card, "status"), "Removed")


SAYS = {"payee": "A house", "lines": [{"label": "You do not come", "value": "CHF 100.00"}]}


class TestThePageWhereACardIsGiven(_KeptCardCase):
	def visit(self, card, token=None, summary=None, **more):
		"""Open the page as the customer: its context, or where it sends her."""
		page = frappe.get_module("payments.www.stripe.card")
		address = parse_qs(urlsplit(web_page.card_address(card)).query)
		context = frappe._dict()
		with (
			as_role("Guest"),
			patch.object(kept_cards, "summary_of", return_value=SAYS if summary is None else summary),
		):
			frappe.local.form_dict = frappe._dict(
				card=card, access_token=token or address["access_token"][0], **more
			)
			try:
				page.get_context(context)
			except frappe.Redirect:
				return frappe.local.flags.redirect_location
		return context

	def test_it_says_what_it_costs_and_hands_the_fields_their_secret(self):
		card = self.ask()
		page = self.visit(card)
		self.assertEqual(page.summary, SAYS)
		agreement = self.stripe.agreements[self.value(card, "provider_reference")]
		self.assertEqual(page.stripe["client_secret"], agreement.client_secret)
		self.assertTrue(page.stripe["keeps"])
		self.assertFalse(page.stripe["refused"])
		self.assertEqual(urlsplit(page.stripe["return_url"]).path, "/stripe/card")

	def test_another_browser_gets_nothing(self):
		page = self.visit(self.ask(), token="0" * 40)
		self.assertEqual(page.view["kind"], "not_found")
		self.assertIsNone(page.get("stripe"))

	def test_the_token_of_a_payment_opens_no_card(self):
		from payments.api.intent_access import web_access_token

		card = self.ask()
		self.assertEqual(self.visit(card, token=web_access_token(card)).view["kind"], "not_found")

	def test_given_she_goes_on(self):
		card = self.ask()
		self.stripe.give(self.value(card, "provider_reference"))
		self.assertEqual(self.visit(card, given="1", summary={"next_url": "/book?done"}), "/book?done")
		self.assertEqual(self.value(card, "status"), "Kept")

	def test_back_from_her_bank_without_a_card_she_is_told_and_may_try_again(self):
		page = self.visit(self.ask(), given="1")
		self.assertTrue(page.stripe["refused"])

	def test_what_it_was_for_is_gone_no_card_is_taken(self):
		page = self.visit(self.ask(), summary={"cancelled": True})
		self.assertIsNone(page.stripe)
		self.assertEqual(page.view["kind"], "not_found")

	def test_the_time_ran_out_while_she_typed_she_is_told(self):
		"""She pressed « Save my card » and was back at the first step of the booking, without a word."""
		card = self.ask()
		self.stripe.give(self.value(card, "provider_reference"))
		gone = {"cancelled": True, "next_url": "/book?service=cut"}
		page = self.visit(card, given="1", summary=gone)
		self.assertEqual(page.view["title"], "This time is no longer held")
		self.assertEqual(page.view["text"], "Nothing was charged.")
		self.assertEqual(page.view["primary"], {"label": "Choose another time", "url": "/book?service=cut"})
		# Cancelled too late and charged: nobody tells her that nothing was
		self.assertEqual(self.visit(card, summary={**gone, "charged": True}), "/book?service=cut")

	def test_asked_back_no_card_is_taken(self):
		card = self.ask()
		kept_cards.remove(card)
		self.assertIsNone(self.visit(card).stripe)

	def test_the_provider_out_of_reach_is_said(self):
		card = self.ask()
		self.stripe.down = True
		page = self.visit(card)
		self.assertIsNone(page.stripe)
		self.assertIsNone(page.get("view"))


class TestThePageOfARefusedCharge(_KeptCardCase):
	"""Her bank refused the charge: she pays that same payment on our page, with another card or by TWINT."""

	def the_page(self, intent, takes=True, modify=None):
		def add(name, payment_method_types=None, **_kwargs):
			self.stripe.payments[name].payment_method_types = payment_method_types
			return self.stripe.payments[name]

		with (
			patch("payments.drivers.stripe.twint.is_taken", return_value=takes),
			patch("stripe.PaymentIntent.modify", modify or add),
		):
			self.visit("pay", intent)
		return self.at_stripe(intent).payment_method_types

	def test_it_takes_twint_where_the_house_does(self):
		refused = self.charge(self.card(), says="insufficient_funds")["intent"]
		self.assertEqual(self.the_page(refused, takes=False), ["card"])
		self.assertEqual(self.the_page(refused), ["card", "twint"])
		# Read again, it is as it was: nothing is asked of Stripe twice
		self.assertEqual(self.the_page(refused, modify=None), ["card", "twint"])

	def test_stripe_says_no_and_the_card_still_pays(self):
		refused = self.charge(self.card(), says="insufficient_funds")["intent"]

		def no(*_args, **_kwargs):
			raise stripe.error.InvalidRequestError("not activated", "payment_method_types")

		self.assertEqual(self.the_page(refused, modify=no), ["card"])

	def test_the_page_of_any_other_payment_is_left_as_it_was_opened(self):
		def never(*_args, **_kwargs):
			raise AssertionError("a payment that is no charge of a kept card was changed")

		self.assertEqual(self.the_page(self.opened(), modify=never), ["card"])


class TestWhoKeepsACard(_KeptCardCase):
	def test_only_a_provider_that_was_proven_does(self):
		self.assertTrue(kept_cards.supports(PROVIDER, CHANNEL))
		for driver in (PayrexxWebDriver, WalleeWebDriver):
			self.assertFalse(driver.keeps_cards)

	def test_the_others_are_refused_before_anything_is_written(self):
		driver = SimpleNamespace(keeps_cards=False)
		before = frappe.db.count("Kept Card")
		with (
			patch.object(kept_cards, "resolve_driver", return_value=driver),
			self.assertRaises(frappe.ValidationError),
		):
			kept_cards.ask("payrexx", "payrexx_web", amount=100, currency="CHF", text=TEXT, text_version="1")
		self.assertEqual(frappe.db.count("Kept Card"), before)

	def test_none_of_it_is_reached_over_http(self):
		for name, function in inspect.getmembers(kept_cards, inspect.isfunction):
			if function.__module__ == kept_cards.__name__:
				with self.subTest(name=name):
					self.assertNotIn(function, frappe.whitelisted)

	def test_the_page_of_the_card_gets_the_secret_of_the_agreement(self):
		card = self.ask()
		fields = resolve_driver(PROVIDER, CHANNEL).for_the_card_page(self.value(card, "provider_reference"))
		self.assertEqual(fields["publishable_key"], "pk_test_unit")
		self.assertTrue(fields["client_secret"].endswith("_secret"))
