# //// Neoffice — added file (no upstream equivalent). A TWINT payment on the web is asked on the account of the company
# //// it is for (drivers/twint/merchant.py). TWINT is never reached: its engine is replaced.
from unittest.mock import patch

import frappe
from frappe.tests.roles import as_role
from frappe.tests.utils import FrappeTestCase

from payments.api import intent as intent_api
from payments.drivers.twint.php_bridge_driver import TwintPHPBridgeDriver
from payments.integrations.twint import api as twint_web

PROVIDER = "zz_twint_two_companies"
BINDING = "Provider Channel Settings"
ACCOUNT = "Twint Bridge Settings"
SHOP, OTHER = "ZZ Twint Shop Company", "ZZ Twint Other Company"
WEB = "payments.drivers.twint.web_driver.TwintWebDriver"
MOBILE = "payments.drivers.twint.mobile_driver.TwintMobileDriver"


def lay(doctype: str, name: str, **values):
	"""A bare row: what is tested reads its fields, not how it was made."""
	doc = frappe.new_doc(doctype)
	doc.update({"name": name, **values})
	doc.db_insert()
	return name


class TestATwintPaymentGoesToTheCompanyItIsFor(FrappeTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		self.addCleanup(frappe.db.rollback)
		# Other accounts are switched off below: nothing of this may stay on the site.
		self.enterContext(patch.object(frappe.db, "commit"))
		self.asked, self.sent = [], []
		self.enterContext(patch.object(TwintPHPBridgeDriver, "_call_bridge", self.answer))
		self.enterContext(patch.object(frappe, "enqueue"))
		frappe.db.set_value(ACCOUNT, {"enabled": 1}, "enabled", 0)
		twint = {"driver_class": ("like", "payments.drivers.twint.%")}
		frappe.db.set_value("Payment Provider", twint, "enabled", 0)
		for company in (SHOP, OTHER):
			lay("Company", company, company_name=company, abbr=company, default_currency="CHF")
			lay("Sales Invoice", self.invoice_of(company), company=company)
		self.add_provider(PROVIDER)
		self.add_account("zz-shop", linked_company=SHOP)
		self.name_on_provider("zz-shop")

	def answer(self, command, merchant_uuid, params):
		self.asked.append((command, merchant_uuid))
		self.sent.append(params)
		return {
			"success": True,
			"order_id": frappe.generate_hash(),
			"pairing_token": "12345",
			"status": "SUCCESS",
		}

	def add_provider(self, name: str, mode: str = "live"):
		lay("Payment Provider", name, provider_name=name, enabled=1, mode=mode, driver_class=WEB)
		for channel, driver in (("twint_web", WEB), ("twint_mobile", MOBILE)):
			values = {"provider": name, "channel": channel, "enabled": 1, "driver_class": driver}
			lay(BINDING, f"{name}-{channel}", **values)

	def add_account(self, name: str, **values):
		account = {"enabled": 1, "environment": "production", "store_uuid": "zz", **values}
		return lay(ACCOUNT, name, merchant_uuid=name, display_label=name, **account)

	def name_on_provider(self, account: str):
		credentials = frappe.as_json({"service_url": "https://hub.invalid", "default_merchant_uuid": account})
		frappe.db.set_value("Payment Provider", PROVIDER, "credentials_json", credentials)

	@staticmethod
	def invoice_of(company: str) -> str:
		return f"ZZ-{company}"

	def pay(self, invoice_of: str | None = None, channel: str = "twint_web", **metadata) -> dict:
		paid = {"reference_doctype": "Sales Invoice", "reference_name": self.invoice_of(invoice_of)}
		with as_role("Guest"):
			return intent_api.create_intent(
				PROVIDER, channel, 1500, "CHF", metadata=metadata, **(paid if invoice_of else {})
			)

	def assert_refused(self, answer: dict):
		self.assertEqual((answer["status"], answer["error_code"]), ("failed", "no_merchant_uuid"))
		self.assertEqual(self.asked, [])

	def test_the_invoice_of_each_company_is_paid_on_its_own_account(self):
		self.add_account("zz-other", linked_company=OTHER)

		self.pay(SHOP)
		self.pay(OTHER)

		self.assertEqual(self.asked, [("register_payment", "zz-shop"), ("register_payment", "zz-other")])

	def test_a_company_with_no_account_that_is_surely_its_own_is_not_paid_by_twint(self):
		self.assert_refused(self.pay(OTHER))
		for name, values in {
			"zz-no-company": {},
			"zz-switched-off": {"linked_company": OTHER, "enabled": 0},
			"zz-trial": {"linked_company": OTHER, "environment": "sandbox"},
		}.items():
			with self.subTest(name):
				self.add_account(name, **values)
				self.assert_refused(self.pay(OTHER))
				self.name_on_provider(name)
				self.assert_refused(self.pay(OTHER))

	def test_between_two_accounts_of_a_company_the_one_that_is_named_is_paid_or_none(self):
		self.add_account("zz-shop-b", linked_company=SHOP)
		self.pay(SHOP)
		self.assertEqual(self.asked.pop(), ("register_payment", "zz-shop"))
		self.name_on_provider("")

		self.assert_refused(self.pay(SHOP))

	def test_between_two_live_providers_nothing_is_guessed(self):
		self.add_provider("zz_twint_b")
		self.assert_refused(self.pay(SHOP))

		frappe.db.set_value("Payment Provider", "zz_twint_b", "mode", "test")
		self.pay(SHOP)

		self.assertEqual(self.asked, [("register_payment", "zz-shop")])

	def test_a_down_payment_says_its_company_as_it_pays_no_document(self):
		self.assert_refused(self.pay())

		self.pay(company=SHOP)

		self.assertEqual(self.asked, [("register_payment", "zz-shop")])

	def test_the_company_of_the_document_is_believed_before_the_one_that_is_said(self):
		self.assert_refused(self.pay(OTHER, company=SHOP))

	def test_an_account_named_by_its_caller_is_never_another_companys(self):
		self.assert_refused(self.pay(OTHER, twint_merchant_uuid="zz-shop"))

	def test_a_payment_is_given_back_on_the_account_that_took_it(self):
		intent = self.pay(SHOP)["intent_name"]
		self.add_account("zz-shop-b", linked_company=SHOP)
		self.name_on_provider("zz-shop-b")

		frappe.db.set_value("Payment Intent", intent, "status", "succeeded")
		with as_role("head_accountant"):
			intent_api.refund_intent(intent, 500)

		self.assertEqual(self.asked, [("register_payment", "zz-shop"), ("refund_payment", "zz-shop")])

	def test_a_refund_with_no_amount_gives_the_whole_payment_back(self):
		"""What a booking paid twice or too late asks for, by itself: TWINT alone refused it."""
		intent = self.pay(SHOP)["intent_name"]
		frappe.db.set_value("Payment Intent", intent, "status", "succeeded")

		with as_role("Guest"):
			self.assertEqual(intent_api.refund_intent(intent)["status"], "refunded")

		order = frappe.db.get_value("Payment Intent", intent, "provider_intent_id")
		self.assertEqual(self.asked[1:], [("refund_payment", "zz-shop")])
		self.assertEqual(self.sent[1:], [{"order_id": order, "amount": 1500}])

	def test_the_web_bound_without_a_driver_of_its_own_pays_the_company_too(self):
		"""Bound by hand: the driver of the till took it, on the default account of the provider."""
		self.add_account("zz-other", linked_company=OTHER)
		frappe.db.set_value(BINDING, f"{PROVIDER}-twint_web", "driver_class", None)
		till = "payments.drivers.twint.php_bridge_driver.TwintPHPBridgeDriver"
		frappe.db.set_value("Payment Provider", PROVIDER, "driver_class", till)

		self.assertTrue(self.pay(OTHER)["next_action_payload"]["qr_svg"])

		self.assertEqual(self.asked, [("register_payment", "zz-other")])

	def test_an_account_named_in_another_case_is_the_same(self):
		self.add_account("zz-shop-b", linked_company=SHOP)
		self.name_on_provider("ZZ-Shop")

		self.pay(SHOP)

		self.assertEqual(self.asked, [("register_payment", "zz-shop")])

	def test_the_phone_of_the_staff_stays_on_the_account_set_for_it(self):
		self.pay(channel="twint_mobile")

		self.assertEqual(self.asked, [("register_payment", "zz-shop")])

	def test_the_old_shop_takes_the_account_of_its_company_and_never_one_of_another(self):
		choose = twint_web._resolve_merchant_uuid_for_provider
		with as_role("Guest"):
			self.assertIsNone(choose(PROVIDER, OTHER))
			self.assertEqual(choose(PROVIDER, SHOP), "zz-shop")
			self.add_account("zz-other", linked_company=OTHER)
			self.assertEqual(choose(PROVIDER, OTHER), "zz-other")

	def test_the_old_shop_of_one_company_keeps_the_account_linked_to_its_provider(self):
		"""The account named on the provider is often the till's: the shop's money does not move to it."""
		from payments.drivers.twint import merchant

		self.add_account("zz-linked", linked_payment_provider=PROVIDER)
		with patch.object(merchant, "find_only_company", return_value=SHOP):
			chosen = twint_web._resolve_merchant_uuid_for_provider(PROVIDER, SHOP)

		self.assertEqual(chosen, "zz-linked")

	def test_on_a_site_of_one_company_its_account_needs_no_company(self):
		from payments.drivers.twint import merchant

		self.add_account("zz-only")
		self.name_on_provider("zz-only")
		with patch.object(merchant, "find_only_company", return_value=SHOP):
			self.pay(SHOP)
			self.pay()

		self.assertEqual(self.asked, [("register_payment", "zz-only")] * 2)

	def test_an_account_that_names_no_company_is_said_when_it_is_saved(self):
		doc = frappe.new_doc(ACCOUNT)
		doc.update(
			{"merchant_uuid": "zz-said", "display_label": "zz", "store_uuid": "zz", "p12_password": "zz"}
		)
		with patch.object(frappe, "msgprint") as said:
			doc.insert()
			self.assertEqual(said.call_count, 1)
			doc.linked_company = SHOP
			doc.save()
			self.assertEqual(said.call_count, 1)
