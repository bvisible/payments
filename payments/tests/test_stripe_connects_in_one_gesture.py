# //// Neoffice — added file (no upstream equivalent). The Stripe setup page (api/stripe_setup.py): two keys and « Connect » lay
# //// down the shop's page, the down payments, the accounts and the webhook; a refused key changes nothing.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""Stripe « Connect »: everything is laid down once, the keys live in one place, and the secret one is never shown."""

import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import frappe
import stripe
from frappe.tests.roles import as_role
from frappe.tests.utils import FrappeTestCase

from payments.api import payment_settings, stripe_setup
from payments.drivers.stripe.provider import StripeProvider
from payments.payment_gateways.doctype.stripe_settings import stripe_settings
from payments.setup import provider_setup
from payments.tests.a_bank_account import ensure_a_bank_account

ACCOUNT, OTHER = "51ABCDEFGHIJKLMN", "51ZYXWVUTSRQPONM"
PK, SK = f"pk_test_{ACCOUNT}pub", f"sk_test_{ACCOUNT}sec"


class StripeAccount:
	"""The merchant's side at Stripe: the keys it accepts, the endpoints it holds."""

	def __init__(self, *keys):
		self.keys, self.endpoints, self.asked = set(keys), [], 0
		self.publishable = {PK}

	def balance(self, api_key):
		self.asked += 1
		if api_key not in self.keys:
			raise stripe.error.AuthenticationError("Invalid API Key provided")

	def token_of_nothing(self, api_key):
		"""What Stripe answers a token asked for nothing: a key it knows is told what is missing."""
		if api_key not in self.publishable:
			raise stripe.error.AuthenticationError("Invalid API Key provided")
		raise stripe.error.InvalidRequestError("You must supply either a card, customer...", None)

	def add_endpoint(self, url, **_kwargs):
		number = len(self.endpoints) + 1
		endpoint = SimpleNamespace(id=f"we_{number}", url=url, secret=f"whsec_{number}")
		self.endpoints.append(endpoint)
		return endpoint

	def remove_endpoint(self, name, **_kwargs):
		self.endpoints = [e for e in self.endpoints if e.id != name]

	@contextmanager
	def answering(self):
		with (
			patch("stripe.Balance.retrieve", self.balance),
			patch("stripe.Token.create", self.token_of_nothing),
			patch("stripe.WebhookEndpoint.list", lambda **_: SimpleNamespace(data=list(self.endpoints))),
			patch("stripe.WebhookEndpoint.create", self.add_endpoint),
			patch("stripe.WebhookEndpoint.delete", self.remove_endpoint),
			patch("payments.drivers.stripe.twint._configurations", lambda _secret: []),
		):
			yield


class TestStripeConnects(FrappeTestCase):
	def setUp(self):
		self.enterContext(patch.object(frappe.db, "commit"))
		self.addCleanup(frappe.db.rollback)
		frappe.set_user("Administrator")  # the scene only
		for doctype in ("Provider Channel Settings", "Payment Provider", "Stripe Settings"):
			filters = {"provider" if "Channel" in doctype else "name": ["like", "stripe%"]}
			frappe.db.delete(doctype, None if doctype == "Stripe Settings" else filters)
		frappe.db.delete("Payment Gateway Account", {"payment_gateway": ["like", "Stripe%"]})
		frappe.db.set_global(stripe_setup.STATUS_KEY, "{}")
		self.shop_app = None  # the shop app's answer, where one has its own screen for the ways to pay
		self.enterContext(patch.object(stripe_setup, "_shop_screen", lambda: self.shop_app))
		ensure_a_bank_account(provider_setup.shop_company())
		self.account = StripeAccount(SK)
		self.enterContext(self.account.answering())

	def connect(self, *keys):
		with as_role("head_accountant"):
			return stripe_setup.connect(*keys)

	def states(self, status):
		return {row["key"]: row["state"] for row in status["rows"]}

	def test_two_keys_lay_everything_down(self):
		answer = self.connect(PK, SK)
		self.assertTrue(answer["ok"])
		states = self.states(answer)
		self.assertIn(states.pop("twint"), ("todo", "elsewhere"), "this account has it off")
		self.assertEqual(set(states.values()), {"ok"})
		self.assertEqual(answer["mode"], "test")

		from payments.drivers.registry import resolve_driver

		driver = resolve_driver("stripe", "stripe_web")
		self.assertEqual((driver.provider.publishable_key, driver.provider.secret_key), (PK, SK))
		self.assertEqual(driver.provider.webhook_secret, "whsec_1")

		company = provider_setup.shop_company()
		gateway_account = frappe.db.get_value(
			"Payment Gateway Account",
			{"payment_gateway": ["like", "Stripe-%"], "company": company},
			"payment_account",
		)
		self.assertIn("Stripe", gateway_account)
		self.assertEqual(frappe.db.get_value("Account", gateway_account, "company"), company)

	def test_the_secret_key_is_in_one_place_and_never_shown(self):
		answer = self.connect(PK, SK)
		self.assertNotIn(SK, frappe.as_json(answer))
		self.assertNotIn(SK, frappe.db.get_value("Payment Provider", "stripe", "credentials_json"))
		name = frappe.db.get_value("Stripe Settings", {}, "name")
		self.assertNotEqual(frappe.db.get_value("Stripe Settings", name, "secret_key"), SK)

	def test_a_shop_with_its_own_screen_says_whether_it_offers_the_card(self):
		self.shop_app = {"on": False, "url": "/shop/payments"}
		answer = self.connect(PK, SK)
		self.assertEqual(self.states(answer)["shop"], "todo", "connected is not offered")
		self.assertIn(self.shop_app, [row.get("screen") for row in answer["rows"]])
		self.shop_app = {"on": True, "url": "/shop/payments"}
		self.assertEqual(self.states(stripe_setup.get_status())["shop"], "ok")

	def test_the_shop_is_told_the_account_the_page_shows(self):
		self.assertIsNone(stripe_setup.shop_account())
		self.connect(PK, SK)
		account = stripe_setup.shop_account()
		self.assertEqual(frappe.db.get_value("Stripe Settings", account["settings"], "publishable_key"), PK)
		self.assertEqual((account["on"], account["tells"]), (True, True))
		# Another account in the ERP, older than the page's: the one the provider names is the one connected
		other = frappe.get_doc({"doctype": "Stripe Settings", "gateway_name": "ZZ Other"})
		other.update({"publishable_key": f"pk_test_{OTHER}pub", "secret_key": f"sk_test_{OTHER}sec"})
		other.flags.laid_down_by_setup = True
		other.insert(ignore_permissions=True)
		frappe.db.set_value("Stripe Settings", other.name, "creation", "2020-01-01")
		self.assertEqual(stripe_setup.shop_account(), account)

	def test_an_account_somebody_switched_off_takes_no_payment_of_the_shop(self):
		"""The page says to connect, and the shop is told the same; which account it was is still known, for what it took before."""
		self.connect(PK, SK)
		account = stripe_setup.shop_account()
		channel = {"provider": "stripe", "channel": stripe_setup.CHANNEL}
		for doctype, which in (("Provider Channel Settings", channel), ("Payment Provider", "stripe")):
			frappe.db.set_value(doctype, which, "enabled", 0)
			self.assertEqual(self.states(stripe_setup.get_status())["account"], "todo")
			told = stripe_setup.shop_account()
			self.assertEqual((told["settings"], told["on"]), (account["settings"], False))
			frappe.db.set_value(doctype, which, "enabled", 1)
		self.assertTrue(stripe_setup.shop_account()["on"])

	def test_the_shop_is_told_when_stripe_tells_nobody_of_its_payments(self):
		self.connect(PK, SK)
		provider = frappe.get_doc("Payment Provider", "stripe")
		kept = {k: v for k, v in provider.get_credentials().items() if not k.startswith("webhook")}
		frappe.db.set_value("Payment Provider", "stripe", "credentials_json", json.dumps(kept))
		self.assertEqual(stripe_setup.shop_account()["tells"], False)

	def test_a_refused_key_changes_nothing(self):
		self.connect(PK, SK)
		answer = self.connect(PK, f"sk_test_{ACCOUNT}wrong")
		self.assertFalse(answer["ok"])
		self.assertIn("refused", answer["error"])
		provider = StripeProvider(frappe.get_doc("Payment Provider", "stripe"))
		self.assertEqual(provider.secret_key, SK)

	def test_a_publishable_key_cut_in_the_pasting_is_refused_too(self):
		"""It has the right form, and goes with the secret one: only Stripe tells. Kept, no page of payment could draw a card any more."""
		self.connect(PK, SK)
		answer = self.connect(PK[:-2], SK)
		self.assertFalse(answer["ok"])
		self.assertIn("publishable", answer["error"])
		name = frappe.db.get_value("Stripe Settings", {}, "name")
		self.assertEqual(frappe.db.get_value("Stripe Settings", name, "publishable_key"), PK)

	def test_the_form_of_the_settings_refuses_it_as_the_page_does(self):
		settings = frappe.new_doc("Stripe Settings")
		settings.update({"gateway_name": "_T form", "publishable_key": PK, "secret_key": SK})
		with patch(f"{stripe_settings.__name__}.make_get_request", return_value={}):
			settings.validate_stripe_credentails()
			settings.publishable_key = PK[:-2]
			with self.assertRaisesRegex(frappe.ValidationError, "publishable"):
				settings.validate_stripe_credentails()

	def test_two_keys_that_do_not_go_together_are_refused_before_stripe_is_asked(self):
		for publishable, secret in (
			(SK, PK),
			(PK, f"sk_live_{ACCOUNT}sec"),
			(PK, f"sk_test_{OTHER}sec"),
			(PK, ""),
		):
			with self.subTest(publishable=publishable, secret=secret):
				self.assertFalse(self.connect(publishable, secret)["ok"])
		self.assertEqual(self.account.asked, 0)
		self.assertFalse(frappe.db.exists("Payment Provider", "stripe"))

	def test_a_shop_that_takes_cards_by_stripe_connects_without_its_keys(self):
		shop = frappe.get_doc(
			{"doctype": "Stripe Settings", "gateway_name": "_T shop", "publishable_key": PK, "secret_key": SK}
		)
		shop.flags.laid_down_by_setup = True
		shop.insert(ignore_permissions=True)
		with as_role("head_accountant"):
			before = stripe_setup.get_status()
		self.assertEqual(self.states(before)["account"], "todo")
		self.assertTrue(before["provider"]["has_key"])
		self.assertTrue(self.connect()["ok"])
		self.assertEqual(frappe.db.count("Stripe Settings"), 1)
		with as_role("head_accountant"):
			(card,) = [p for p in payment_settings.get_overview()["providers"] if p["key"] == "stripe"]
		self.assertEqual((card["mode"], card["route"]), ("test", "/app/stripe-setup-wizard"))

	def a_reader_and_a_shop(self, reader_key: str, *shop_keys: str) -> None:
		"""A card reader whose keys were written by hand, and the shop's own keys."""
		frappe.get_doc(
			{
				"doctype": "Payment Provider",
				"provider_name": "stripe",
				"display_label": "Stripe",
				"driver_class": "payments.drivers.stripe.terminal_driver.StripeTerminalDriver",
				"mode": "test",
				"enabled": 1,
				"credentials_json": frappe.as_json({"secret_key": reader_key}),
			}
		).insert(ignore_permissions=True)
		shop = frappe.get_doc({"doctype": "Stripe Settings", "gateway_name": "_T shop"})
		shop.update({"publishable_key": shop_keys[0], "secret_key": shop_keys[1]})
		shop.flags.laid_down_by_setup = True
		shop.insert(ignore_permissions=True)

	def reader_key(self) -> str:
		return StripeProvider(frappe.get_doc("Payment Provider", "stripe")).secret_key

	def test_the_shops_keys_never_take_the_place_of_a_readers_on_another_account(self):
		"""The reader would stop, and nothing it took could go back any more."""
		self.a_reader_and_a_shop(f"sk_test_{OTHER}sec", PK, SK)
		answer = self.connect()
		self.assertFalse(answer["ok"])
		self.assertIn("Another Stripe account", answer["error"])
		self.assertEqual(self.reader_key(), f"sk_test_{OTHER}sec")
		self.assertTrue(self.connect(PK, SK)["ok"], "pasted, the two keys are what the merchant wants")
		self.assertEqual(self.reader_key(), SK)

	def test_a_reader_that_works_for_real_is_not_put_on_test_keys(self):
		self.a_reader_and_a_shop(f"sk_live_{ACCOUNT}sec", PK, SK)
		self.assertFalse(self.connect()["ok"])
		self.assertEqual(self.reader_key(), f"sk_live_{ACCOUNT}sec")

	def test_a_reader_on_the_shops_own_account_takes_its_keys(self):
		self.a_reader_and_a_shop(f"sk_test_{ACCOUNT}another", PK, SK)
		self.assertTrue(self.connect()["ok"])
		self.assertEqual(self.reader_key(), SK)

	def test_connecting_again_doubles_nothing(self):
		self.connect(PK, SK)
		self.connect(PK, "")
		self.assertEqual(len(self.account.endpoints), 1)
		self.assertEqual(frappe.db.count("Provider Channel Settings", {"provider": "stripe"}), 1)
		self.assertEqual(frappe.db.count("Stripe Settings"), 1)

	def test_an_endpoint_whose_secret_is_lost_is_made_again(self):
		"""Left as « already present », every event would be refused for its signature."""
		self.account.add_endpoint(f"{frappe.utils.get_url()}/api/method/payments.api.webhook_stripe.handle")
		self.connect(PK, SK)
		(endpoint,) = self.account.endpoints
		provider = StripeProvider(frappe.get_doc("Payment Provider", "stripe"))
		self.assertEqual(provider.webhook_secret, endpoint.secret)

	def test_a_webhook_stripe_refuses_is_said_and_the_rest_stands(self):
		with patch(
			"stripe.WebhookEndpoint.create", side_effect=stripe.error.StripeError("not a public address")
		):
			answer = self.connect(PK, SK)
		self.assertTrue(answer["ok"])
		self.assertEqual((self.states(answer)["webhook"], self.states(answer)["online"]), ("error", "ok"))

	def test_whoever_does_not_keep_the_accounts_does_not_set_it_up(self):
		for call in (stripe_setup.get_status, stripe_setup.connect, stripe_setup.setup_webhook):
			with self.subTest(call=call.__name__), as_role("sales_user"):
				self.assertRaises(frappe.PermissionError, call)


class TestTheShopsOwnScreen(FrappeTestCase):
	def test_the_app_of_the_shop_answers_through_its_hook(self):
		answer = {"on": True, "url": "/shop/payments"}
		with (
			patch.object(
				frappe,
				"get_hooks",
				lambda name=None, *_, **__: ["shop.screen"] if name == "payments_shop_screen" else [],
			),
			patch.object(frappe, "get_attr", lambda path: lambda: answer if path == "shop.screen" else None),
		):
			self.assertEqual(stripe_setup._shop_screen(), answer)

	def test_no_such_app_is_a_shop_set_up_in_the_erp(self):
		with patch.object(frappe, "get_hooks", lambda *_, **__: []):
			self.assertIsNone(stripe_setup._shop_screen())
