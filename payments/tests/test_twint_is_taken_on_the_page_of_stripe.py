# //// Neoffice — added file (no upstream equivalent). TWINT beside the card on the page of Stripe (drivers/stripe/twint.py), the
# //// choice of the merchant (api/payment_settings.py, api/stripe_setup.py) and a refund that comes back (integrations/stripe/
# //// refunds.py). Stripe is played by the double of the payments: nothing leaves the site.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""A house whose only online account is Stripe is paid by TWINT too; one that has TWINT already is not offered it twice."""

from __future__ import annotations

import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import frappe
import stripe
from frappe.tests.held_commits import hold_commits
from frappe.tests.roles import as_role
from frappe.tests.utils import FrappeTestCase

from payments.api import payment_settings, payrexx_setup, refunds, stripe_setup
from payments.api.intent import create_intent
from payments.drivers.stripe import twint
from payments.integrations.stripe import refunds as came_back
from payments.setup.provider_setup import shop_company
from payments.tests.a_bank_account import ensure_a_bank_account
from payments.tests.test_a_deposit_is_paid_by_stripe_on_our_page import (
	CHANNEL,
	PROVIDER,
	SECRET,
	Object,
	_StripeOnlineCase,
)
from payments.tests.test_audit_guards_p2 import ensure_provider

SETTINGS = "_T twint"
STRIPE = f"Stripe-{SETTINGS}"
BINDING = "Provider Channel Settings"
ACCOUNT = "Payment Gateway Account"


class _AHouse(_StripeOnlineCase):
	"""A company whose only way of being paid online is Stripe; a test gives it others. All of it is held, nothing stays."""

	@classmethod
	def setUpClass(cls):
		cls.addClassCleanup(hold_commits().release)
		super().setUpClass()

	def setUp(self):
		super().setUp()
		self.stripe.twint = True
		self.enterContext(patch.object(payrexx_setup, "_status", return_value={}))
		self.company = shop_company() or frappe.get_all("Company", pluck="name")[0]
		bank = {"company": self.company, "account_type": "Bank", "is_group": 0}
		self.paid_into = ensure_a_bank_account(self.company) or frappe.db.get_value("Account", bank)
		frappe.db.delete(ACCOUNT)
		if frappe.db.table_exists("Webshop Payment Method"):
			frappe.db.delete("Webshop Payment Method")
		frappe.db.delete("Stripe Settings", {"name": SETTINGS})
		keys = frappe.new_doc("Stripe Settings")
		keys.update(
			{"gateway_name": SETTINGS, "publishable_key": "pk_test_unit", "secret_key": "sk_test_unit"}
		)
		keys.flags.laid_down_by_setup = True
		keys.insert(ignore_permissions=True)
		frappe.db.set_value(
			"Payment Provider",
			PROVIDER,
			"credentials_json",
			json.dumps({"stripe_settings": SETTINGS, "webhook_secret": SECRET}),
		)
		frappe.db.set_value(BINDING, {"provider": PROVIDER}, "config_json", None)
		self.tile = self.way(STRIPE)
		twint.at_stripe(PROVIDER, fresh=True)

	def way(self, gateway: str, company: str | None = None) -> str:
		"""An account of this gateway, for the company."""
		if not frappe.db.exists("Payment Gateway", gateway):
			frappe.get_doc({"doctype": "Payment Gateway", "gateway": gateway}).insert(ignore_permissions=True)
		row = {"doctype": ACCOUNT, "payment_gateway": gateway, "currency": "CHF"}
		row |= {"company": self.company, "payment_account": self.paid_into}
		doc = frappe.get_doc(row)
		doc.flags.ignore_validate = doc.flags.ignore_links = True
		doc.insert(ignore_permissions=True)
		# The form names its company after the account it is paid into
		frappe.db.set_value(ACCOUNT, doc.name, "company", company or self.company)
		return doc.name

	def works(self, kind: str, on: bool = True) -> None:
		"""A provider of this kind collects online here, or none does."""
		frappe.db.set_value(BINDING, {"channel": f"{kind}_web"}, "enabled", 0)
		if on:
			self.ensure(kind)
			frappe.db.set_value(BINDING, {"provider": f"_t_{kind}_web"}, "enabled", 1)

	def ensure(self, kind: str) -> None:
		driver = f"payments.drivers.{kind}.web_driver.{kind.capitalize()}WebDriver"
		ensure_provider(f"_t_{kind}_web", driver, f"{kind}_web", {})

	def asked(self, amount: int = 3000, currency: str = "CHF", **said) -> list[str]:
		"""What the page takes for this payment, as Stripe was asked."""
		with as_role("Guest"):
			answer = create_intent(
				PROVIDER, CHANNEL, amount, currency, metadata={"company": self.company, **said}
			)
		self.intents.append(answer["intent_name"])
		self.assertEqual(answer["status"], "requires_action")
		return self.stripe.payments[
			frappe.db.get_value("Payment Intent", answer["intent_name"], "provider_intent_id")
		].payment_method_types


class TestTwintIsThereByItself(_AHouse):
	def test_beside_the_card_where_the_house_has_only_stripe(self):
		self.assertEqual(self.asked(), ["card", "twint"])

	def test_not_where_the_account_has_it_off(self):
		self.stripe.twint = False
		twint.at_stripe(PROVIDER, fresh=True)
		self.assertEqual(self.asked(), ["card"])

	def test_stripe_silent_takes_the_card(self):
		self.stripe.silent = True
		twint.at_stripe(PROVIDER, fresh=True)
		self.assertEqual(self.asked(), ["card"])

	def test_only_francs_and_only_what_stripe_takes_by_twint(self):
		self.assertEqual(self.asked(currency="EUR"), ["card"])
		self.assertEqual(self.asked(amount=500_000), ["card", "twint"])
		self.assertEqual(self.asked(amount=500_001), ["card"])

	def test_an_account_that_lost_it_since_still_takes_the_card(self):
		"""What the account takes is remembered an hour: a payment refused meanwhile is opened with the card alone."""
		self.stripe.refuses_twint = True
		self.assertEqual(self.asked(), ["card"])
		self.assertEqual([len(a["payment_method_types"]) for a in self.stripe.asked], [2, 1])
		self.assertEqual(self.asked(), ["card"])
		self.assertEqual(len(self.stripe.asked), 3, "TWINT was asked for again")

	def test_a_payment_refused_for_something_else_says_nothing_of_twint(self):
		refused = stripe.error.InvalidRequestError("no such account", None)
		with patch("stripe.PaymentIntent.create", side_effect=refused), self.assertRaises(Exception):
			self.asked()
		self.assertEqual(self.asked(), ["card", "twint"])

	def test_stripe_is_not_asked_at_every_payment(self):
		before = self.stripe.read
		self.asked()
		self.asked()
		self.assertEqual(self.stripe.read, before)

	def test_the_settings_say_what_the_page_takes(self):
		binding = frappe.db.get_value(BINDING, {"provider": PROVIDER}, "name")
		frappe.db.set_value(BINDING, binding, "config_json", '{"payment_methods": ["card"]}')
		self.assertEqual(self.asked(), ["card"])
		self.stripe.twint = False
		twint.at_stripe(PROVIDER, fresh=True)
		frappe.db.set_value(BINDING, binding, "config_json", '{"payment_methods": ["card", "twint"]}')
		self.assertEqual(self.asked(), ["card", "twint"])
		self.assertEqual(self.asked(currency="EUR"), ["card"], "TWINT pays in francs only")


class TestOneTwintNeverTwo(_AHouse):
	def test_payrexx_takes_it_already(self):
		self.works("payrexx")
		self.way("Payrexx Carte")
		self.assertIsNone(twint.other_way(self.company), "that tile is the card")
		self.assertEqual(self.asked(), ["card", "twint"])
		self.way("Payrexx TWINT")
		self.assertEqual(twint.other_way(self.company), "Payrexx TWINT")
		self.assertEqual(self.asked(), ["card"])

	def test_payrexx_counts_once_it_has_opened_twint(self):
		"""Connecting Payrexx lays its « Payrexx TWINT » down before Payrexx opens TWINT to the merchant."""
		self.works("payrexx")
		self.way("Payrexx TWINT")
		for online, takes in (
			({"checked_at": "2026-12-28", "card": True}, ["card", "twint"]),
			({"checked_at": "2026-12-28", "twint": True, "test_banner": True}, ["card", "twint"]),
			({"checked_at": "2026-12-28", "twint": True}, ["card"]),
			({}, ["card"]),
		):
			with patch.object(payrexx_setup, "_status", return_value={"online": online}):
				self.assertEqual(self.asked(), takes, online)

	def test_wallee_takes_it_already_unless_it_collects_nothing(self):
		self.way("Wallee")
		self.works("wallee")
		self.assertEqual(self.asked(), ["card", "twint"], "in test, it takes nobody's money")
		frappe.db.set_value("Payment Provider", "_t_wallee_web", "mode", "live")
		self.assertEqual(self.asked(), ["card"])
		self.works("wallee", on=False)
		self.assertEqual(self.asked(), ["card", "twint"])

	def test_its_own_contract_counts_only_when_it_pays_this_company(self):
		self.way("Twint")
		self.works("twint")
		with patch("payments.drivers.stripe.twint.find_merchant", return_value="its account"):
			self.assertEqual(self.asked(), ["card"])
		with patch("payments.drivers.stripe.twint.find_merchant", return_value=None):
			self.assertEqual(self.asked(), ["card", "twint"])

	def test_the_twint_of_another_company_is_not_this_ones(self):
		self.works("payrexx")
		self.way("Payrexx TWINT", company="Another house")
		self.assertEqual(self.asked(), ["card", "twint"])
		self.assertEqual(self.asked(company="Another house"), ["card"])

	def test_what_the_merchant_does_not_show_in_the_shop_does_not_count(self):
		self.works("payrexx")
		hidden = self.way("Payrexx TWINT")
		with patch("payments.drivers.stripe.twint._shown_in_the_shop", return_value={self.tile}):
			self.assertEqual(self.asked(), ["card", "twint"])
		with patch("payments.drivers.stripe.twint._shown_in_the_shop", return_value={self.tile, hidden}):
			self.assertEqual(self.asked(), ["card"])


class TestTheNameOfTheTile(_AHouse):
	def test_it_says_twint_when_the_page_takes_it(self):
		self.assertEqual(twint.title_of(self.tile, "Card"), "Card or TWINT")
		self.assertEqual(twint.title_of(self.tile, "Card", 5000), "Card or TWINT")
		self.assertEqual(twint.title_of(self.tile, "Card", 5000.05), "Card")
		self.assertEqual(twint.title_of(self.tile, "Card", 50, "EUR"), "Card")

	def test_it_stays_the_merchants_word_otherwise(self):
		self.assertEqual(twint.title_of(self.tile, "Card, Twint"), "Card, Twint")
		self.works("payrexx")
		other = self.way("Payrexx TWINT")
		self.assertEqual(twint.title_of(self.tile, "Card"), "Card")
		self.assertEqual(twint.title_of(other, "Payrexx"), "Payrexx")

	def test_a_word_that_cannot_be_found_hides_no_tile(self):
		with patch("payments.drivers.stripe.twint.is_taken", side_effect=ValueError("broken")):
			self.assertEqual(twint.title_of(self.tile, "Card"), "Card")


class TestTheMerchantChooses(_AHouse):
	def setUp(self):
		super().setUp()
		if not frappe.db.exists("DocType", "Webshop Settings"):
			self.skipTest("webshop is not installed")
		self.works("payrexx", on=False)
		self.enterContext(patch.object(stripe_setup, "_provider_name", return_value=PROVIDER))
		self.enterContext(patch.object(payment_settings, "_wallee_provider", return_value=None))
		self.shows(self.tile)

	def shows(self, *accounts):
		settings = frappe.get_doc("Webshop Settings")
		settings.set("payment_methods", [{"payment_gateway_account": name} for name in accounts])
		# The account of a real shop, which `setUp` has taken away with the others
		settings.payment_gateway_account = self.tile
		settings.flags.ignore_mandatory = settings.flags.ignore_validate = settings.flags.ignore_links = True
		settings.save(ignore_permissions=True)

	def twint_of(self, overview) -> str:
		return overview["shop"]["twint"]["current"]

	def choose(self, method, provider):
		with as_role("head_accountant"):
			return payment_settings.set_shop_method(method=method, provider=provider)

	def option(self) -> dict:
		return next(o for o in payment_settings._shop_options()["twint"] if o["key"] == "stripe")

	def test_none_leaves_the_card_alone_and_stripe_brings_it_back(self):
		self.assertEqual(self.twint_of({"shop": payment_settings._shop()}), "stripe")
		self.assertEqual(self.twint_of(self.choose("twint", "none")), "none")
		self.assertEqual(self.asked(), ["card"])
		self.assertEqual([r.payment_gateway_account for r in payment_settings._shop_rows()], [self.tile])
		self.assertEqual(self.twint_of(self.choose("twint", "stripe")), "stripe")
		self.assertEqual(self.asked(), ["card", "twint"])
		self.assertIsNone(frappe.db.get_value(BINDING, {"provider": PROVIDER}, "config_json"))

	def test_her_choice_counts_where_another_way_stays_in_the_shop(self):
		"""The tile « Payrexx » of an older shop shows every means and the settings do not manage it: « Stripe » was saved for TWINT, and
		read « None » again."""
		self.works("payrexx")
		self.shows(self.tile, self.way("Payrexx"))
		self.assertEqual(self.asked(), ["card"], "nothing chosen: one TWINT, never two")
		self.assertEqual(self.twint_of(self.choose("twint", "stripe")), "stripe")
		self.assertEqual(self.asked(), ["card", "twint"])
		self.assertEqual(self.twint_of(self.choose("twint", "none")), "none")
		self.assertEqual(self.asked(), ["card"])

	def test_it_cannot_be_chosen_where_the_account_has_it_off(self):
		self.stripe.twint = False
		twint.at_stripe(PROVIDER, fresh=True)
		self.assertIn("not switched on", self.option()["reason"])
		with self.assertRaises(frappe.ValidationError):
			self.choose("twint", "stripe")

	def test_it_goes_with_the_card(self):
		self.shows(self.way("Payrexx Carte"))
		self.assertIn("for the card first", self.option()["reason"])

	def test_what_else_the_page_takes_is_kept(self):
		binding = frappe.db.get_value(BINDING, {"provider": PROVIDER}, "name")
		frappe.db.set_value(BINDING, binding, "config_json", '{"payment_methods": ["card", "link"], "x": 1}')
		self.choose("twint", "stripe")
		config = json.loads(frappe.db.get_value(BINDING, binding, "config_json"))
		self.assertEqual(config, {"payment_methods": ["card", "link", "twint"], "x": 1})
		self.choose("twint", "none")
		self.assertEqual(twint.named_methods(PROVIDER), ["card", "link"])

	def test_the_page_of_stripe_says_where_it_stands(self):
		def row():
			with as_role("head_accountant"):
				rows = stripe_setup.get_status()["rows"]
			return next((r["state"], r["detail"]) for r in rows if r["key"] == "twint")

		self.assertEqual(row(), ("ok", None))
		self.stripe.twint = False
		self.assertEqual(row(), ("todo", None), "she comes back from her account: it is asked again")
		self.stripe.silent = True
		self.assertEqual(row(), ("unknown", None))
		self.stripe.silent, self.stripe.twint = False, True
		self.assertEqual(row(), ("ok", None))
		self.choose("twint", "none")
		self.assertEqual(row(), ("off", None))
		twint.choose(PROVIDER, True)
		self.works("payrexx")
		self.shows(self.tile, self.way("Payrexx TWINT"))
		self.assertEqual(row(), ("elsewhere", "Payrexx"))


class TestWhoeverComesBackFromTwint(_AHouse):
	def test_she_reads_that_it_did_not_go_through(self):
		"""A card refused is said on the page itself; TWINT is left on another page, and she came back to ours without a word."""
		intent = self.opened()
		self.assertEqual(self.visit("success", intent, redirect_status="failed"), "/stripe/pay")
		back_to = parse_qs(urlsplit(frappe.local.flags.redirect_location).query)
		self.assertEqual(back_to["refused"], ["1"])
		self.assertTrue(self.visit("pay", intent, refused="1").stripe["refused"])

	def test_a_page_opened_for_the_first_time_says_nothing_of_it(self):
		intent = self.opened()
		page = self.visit("pay", intent).stripe
		self.assertTrue(page["several_ways"], "the card and TWINT, one line each")
		self.assertFalse(page["refused"])
		self.visit("success", intent)
		self.assertNotIn("refused", parse_qs(urlsplit(frappe.local.flags.redirect_location).query))


class TestARefundThatComesBack(_AHouse):
	def given_back(self, amount: int = 3000) -> str:
		"""A payment given back, as the till and the bookings do it."""
		intent = self.opened(amount=amount)
		self.at_stripe(intent).status = "succeeded"
		self.visit("success", intent)
		self.assertEqual(refunds.give_back(intent), refunds.REFUNDED)
		return intent

	def read(self) -> None:
		with as_role("accountant") as accountant:
			pass
		with patch("payments.api.reconciliation._accountants_of", return_value=[accountant]) as asked:
			came_back.tell_those_that_came_back()
		self.told = [call.args[0] for call in asked.call_args_list]

	def said_of(self, name: str) -> list[str]:
		return frappe.get_all("Notification Log", {"document_name": name}, pluck="subject")

	def test_the_office_is_told_once_and_the_payment_stays_as_it_is(self):
		intent, arrived = self.given_back(), self.given_back(4000)
		self.read()
		self.assertEqual(self.said_of(intent), [], "it is on its way")
		self.stripe.refunds[0].status = "failed"
		self.read()
		self.read()
		(said,) = self.said_of(intent)
		self.assertIn("CHF 30.00", said)
		self.assertEqual(self.said_of(arrived), [])
		self.assertEqual(self.status_of(intent), "refunded")

	def test_the_accountants_are_those_of_the_company_that_was_paid(self):
		intent = self.given_back()
		invoice = frappe.get_doc(
			{"doctype": "Sales Invoice", "name": "_T twint invoice", "company": self.company}
		)
		invoice.db_insert()
		paid = {"reference_doctype": "Sales Invoice", "reference_name": invoice.name}
		frappe.db.set_value("Payment Intent", intent, paid, update_modified=False)
		self.stripe.refunds[0].status = "failed"
		self.read()
		self.assertEqual(self.told, [self.company])
		self.assertEqual(
			len(self.said_of(invoice.name)), 1, "told on the invoice, which an accountant can open"
		)

	def test_stripe_is_not_asked_without_a_payment_given_back_and_its_silence_stops_nothing(self):
		with patch("stripe.Refund.list", side_effect=stripe.error.APIConnectionError("no answer")) as asked:
			others = {"provider": PROVIDER, "status": "refunded"}
			frappe.db.set_value("Payment Intent", others, "modified", "2020-01-01", update_modified=False)
			self.read()
			self.assertFalse(
				[call for call in asked.call_args_list if call.kwargs["api_key"] == "sk_test_unit"]
			)
			with patch("stripe.Refund.list", self.stripe.listed):
				self.given_back()
			self.read()
			self.assertTrue(asked.called)


class TestTheConfigurationThatCounts(FrappeTestCase):
	def test_the_accounts_own_not_the_one_of_a_platform(self):
		def row(on, **more):
			return Object(**{"is_default": True, "application": None, "twint": Object(available=on), **more})

		cases = [
			([row(True)], "yes"),
			([row(False)], "no"),
			([row(True, application="ca_1"), row(False)], "no"),
			([row(True, is_default=False)], "no"),
			([Object(is_default=True, application=None)], "no"),
			([], "no"),
		]
		for rows, says in cases:
			with (
				patch("payments.drivers.stripe.provider.StripeProvider.secret_key", "sk_test_unit"),
				patch.object(twint.frappe, "get_doc"),
				patch.object(twint, "_configurations", return_value=rows),
			):
				self.assertEqual(twint._ask("_T"), says)
