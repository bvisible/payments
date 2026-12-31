# //// Neoffice — added file (no upstream equivalent). Wallee's fields are drawn in the shop's page, like Stripe's, on a
# //// transaction opened before the buyer pays; and Wallee is told what the buyer already typed.
"""One transaction from the fields to the payment, and never two payments on one transaction."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.drivers.base import IntentRequest
from payments.drivers.wallee.web_driver import WalleeWebDriver

PROVIDER = "zz_wallee_form"
BUYER = {
	"email_address": "essais+wallee-form@neoemail.ch",
	"given_name": "Claire",
	"family_name": "Morel",
	"street": "Rue du Midi 10",
	"postcode": "1950",
	"city": "Sion",
	"country": "ch",
	"phone_number": "+41 27 322 00 00",
}


class TestAWalleeFormIsDrawnBeforeThePayment(FrappeTestCase):
	def setUp(self):
		self.transactions = MagicMock()
		self.transactions.post_payment_transactions.return_value = self.transaction(501, "PENDING", 1)
		self.transactions.get_payment_transactions_id_payment_page_url.return_value = (
			"https://wallee.test/pay"
		)
		self.driver = WalleeWebDriver(
			SimpleNamespace(provider_doc=SimpleNamespace(name=PROVIDER), space_id=7), MagicMock()
		)
		for target, value in (("_services", (self.transactions, MagicMock())), ("_wallee_provider", None)):
			if value is None:
				patcher = patch.object(WalleeWebDriver, target, SimpleNamespace(space_id=7))
			else:
				patcher = patch.object(WalleeWebDriver, target, return_value=value)
			patcher.start()
			self.addCleanup(patcher.stop)

	def transaction(self, number: int, state: str, version: int):
		return SimpleNamespace(id=number, state=state, version=version)

	def request(self, amount: int = 4100, intent_name: str = "PI-ZZ-FORM", **metadata) -> IntentRequest:
		return IntentRequest(
			intent_name=intent_name,
			amount=amount,
			currency="CHF",
			metadata={"billing_address": BUYER, **metadata},
		)

	def created(self):
		return self.transactions.post_payment_transactions.call_args.args[1]

	def test_wallee_is_told_what_the_buyer_typed(self):
		delivery = {
			**BUYER,
			"given_name": "Marc",
			"street": "Avenue de la Gare 2",
			"organization_name": "Atelier Morel",
		}

		self.driver.create_intent(self.request(shipping_address=delivery, language="fr"))

		sent = self.created()
		self.assertEqual((sent.billing_address.postcode, sent.billing_address.country), ("1950", "CH"))
		self.assertEqual(sent.billing_address.phone_number, "+41 27 322 00 00")
		self.assertEqual(sent.shipping_address.given_name, "Marc")
		self.assertEqual(sent.shipping_address.street, "Avenue de la Gare 2")
		self.assertEqual(sent.shipping_address.organization_name, "Atelier Morel")
		self.assertEqual(sent.customer_email_address, BUYER["email_address"])
		self.assertEqual(sent.language, "fr")

	def test_an_address_longer_than_wallee_takes_does_not_stop_the_payment(self):
		self.driver.create_intent(self.request(billing_address={**BUYER, "given_name": "C" * 300}))

		self.assertEqual(len(self.created().billing_address.given_name), 100)

	def test_the_name_of_a_country_is_not_cut_to_the_code_of_another(self):
		self.driver.create_intent(self.request(billing_address={**BUYER, "country": "Germany"}))

		self.assertIsNone(self.created().billing_address.country)
		self.assertEqual(self.created().billing_address.city, BUYER["city"])

	def test_a_buyer_who_said_nothing_yet_is_no_empty_address(self):
		self.driver.create_intent(self.request(billing_address={}, shipping_address=None))

		self.assertIsNone(self.created().billing_address)
		self.assertIsNone(self.created().shipping_address)

	def test_the_payment_takes_the_transaction_its_fields_were_drawn_on(self):
		opened = self.driver.open_form(self.request(amount=4100, intent_name=""))
		self.transactions.get_payment_transactions_id.return_value = self.transaction(501, "PENDING", 3)
		self.transactions.post_payment_transactions_id_confirm.return_value = self.transaction(
			501, "CONFIRMED", 4
		)
		self.assertFalse(self.created().auto_confirmation_enabled, "no payment yet: its fields take no money")
		self.assertTrue(self.created().line_items[0].unique_id, "Wallee refuses a line without its id")
		self.assertIsNone(self.created().merchant_reference)
		self.transactions.post_payment_transactions.reset_mock()

		answer = self.driver.create_intent(self.request(amount=2900, transaction_id=opened))

		self.transactions.post_payment_transactions.assert_not_called()
		number, _space, changes = self.transactions.post_payment_transactions_id_confirm.call_args.args
		self.assertEqual((number, changes.version), (501, 3))
		self.assertEqual(changes.line_items[0].amount_including_tax, 29.0, "the amount is the one to pay now")
		self.assertEqual(changes.merchant_reference, "PI-ZZ-FORM")
		self.assertIn("payment_intent=PI-ZZ-FORM", changes.success_url)
		self.assertEqual(answer.provider_intent_id, "501")
		self.assertEqual(answer.next_action_payload["url"], "https://wallee.test/pay")

	def test_fields_wallee_no_longer_takes_leave_a_payment_of_its_own(self):
		"""Paid, given up, or changed by somebody else meanwhile."""
		for state, refusal in (("CONFIRMED", None), ("FAILED", None), ("PENDING", ValueError("409"))):
			with self.subTest(state=state):
				self.transactions.get_payment_transactions_id.return_value = self.transaction(400, state, 3)
				self.transactions.post_payment_transactions_id_confirm.side_effect = refusal

				answer = self.driver.create_intent(self.request(transaction_id="400"))

				self.assertEqual(answer.provider_intent_id, "501")
				self.assertTrue(self.created().auto_confirmation_enabled, "paid on Wallee's page")

	def test_a_transaction_that_has_its_payment_is_never_given_to_another(self):
		"""Two payments on one transaction: both would read « paid », for one sum of money."""
		self.transactions.get_payment_transactions_id.return_value = self.transaction(400, "PENDING", 3)
		with patch.object(frappe.db, "exists", return_value="PI-OTHER") as asked:
			answer = self.driver.create_intent(self.request(transaction_id="400"))

		self.assertEqual(asked.call_args.args[1], {"provider": PROVIDER, "provider_intent_id": "400"})
		self.transactions.post_payment_transactions_id_confirm.assert_not_called()
		self.assertEqual(answer.provider_intent_id, "501")

	def test_fields_drawn_again_keep_their_transaction(self):
		self.transactions.get_payment_transactions_id.return_value = self.transaction(400, "PENDING", 3)
		self.transactions.patch_payment_transactions_id.return_value = self.transaction(400, "PENDING", 4)

		self.assertEqual(self.driver.open_form(self.request(), kept="400"), "400")
		self.transactions.post_payment_transactions.assert_not_called()

	def test_a_new_account_draws_its_fields_in_the_page(self):
		meta = frappe.get_meta("Wallee Settings")

		self.assertEqual(meta.get_field("payment_mode").default, "iFrame")
