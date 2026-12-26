# //// Neoffice — added file (no upstream equivalent). A refund whose answer was lost may have left: the provider is asked
# //// what became of it, and nothing is sent. The gateway below is the shape Payrexx gave for a real refund (12.11.2026).
"""read_refund: what each provider shows of a refund, and what the Payment Intent learns from it."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.api import intent as intent_api
from payments.drivers.mock_driver import MockDriver
from payments.drivers.payrexx.web_driver import PayrexxWebDriver
from payments.drivers.stripe.terminal_driver import StripeTerminalDriver
from payments.drivers.twint.web_driver import TwintWebDriver
from payments.drivers.wallee.terminal_driver import WalleeTerminalDriver
from payments.drivers.wallee.web_driver import WalleeWebDriver
from payments.tests.test_intent_api import _ensure_mock_setup

DECLINED = {"id": 1, "amount": 560, "status": "declined", "refundable": False}
PAID = {"id": 2, "amount": 560, "status": "confirmed", "refundable": True}
GIVEN_BACK = {**PAID, "refundable": False}
REFUND = {"id": 3, "amount": -560, "status": "refunded", "refundable": False, "originalTransactionId": 2}


def build(driver_class):
	return driver_class(MagicMock(), MagicMock())


class TestWhatPayrexxShows(FrappeTestCase):
	def read(self, *transactions, counted=0, amount=560, already=0):
		first = {"refundedAmount": 0, "transactions": [DECLINED]}
		client = MagicMock()
		client.__enter__.return_value = client
		client.gateway.retrieve.return_value = SimpleNamespace(
			raw={"invoices": [first, {"refundedAmount": counted, "transactions": list(transactions)}]}
		)
		with patch.object(PayrexxWebDriver, "_client", return_value=client):
			said = build(PayrexxWebDriver).read_refund("38897841", amount, already)
		client.transaction.refund.assert_not_called()
		return said

	def test_a_refund_that_left_is_a_transaction_of_its_own(self):
		self.assertEqual(self.read(GIVEN_BACK, REFUND, counted=560), "refunded")

	def test_a_payment_still_whole_was_not_given_back(self):
		self.assertEqual(self.read(PAID), "none")

	def test_a_refund_under_way_is_not_over(self):
		self.assertEqual(self.read({**PAID, "status": "refund_pending"}), "processing")

	def test_what_does_not_match_is_left_to_a_person(self):
		self.assertIsNone(self.read(GIVEN_BACK, REFUND, counted=560, amount=200))
		self.assertIsNone(self.read(GIVEN_BACK, {**REFUND, "status": "error"}))
		self.assertIsNone(self.read(GIVEN_BACK))
		self.assertIsNone(self.read())

	def test_a_part_is_found_by_its_amount(self):
		part = {**REFUND, "amount": -200, "status": "partially-refunded"}
		self.assertEqual(self.read(PAID, part, counted=200, amount=200), "refunded")

	def test_the_next_part_is_read_on_the_whole_that_went_back(self):
		"""Payrexx keeps no name of ours on a refund: two parts of 200 are told apart by what they come to."""
		part = {**REFUND, "amount": -200, "status": "partially-refunded"}
		again, after = {**part, "id": 4}, {"amount": 200, "already": 200}
		self.assertEqual(self.read(PAID, part, counted=200, **after), "none")
		self.assertEqual(self.read(PAID, part, again, counted=400, **after), "refunded")
		self.assertIsNone(self.read(PAID, part, counted=300, **after))
		self.assertIsNone(self.read(PAID, {**part, "status": "error"}, counted=200, **after))


class TestWhatWalleeShows(FrappeTestCase):
	NAME = "pi_4711_rf_560"
	DRIVER = WalleeWebDriver

	def services(self, transactions, refunds):
		"""What the driver speaks to Wallee through: payments first, refunds last."""
		return (transactions, refunds)

	def refund(self, name, day=20, of=9, state="SUCCESSFUL", amount=5.6):
		made = SimpleNamespace(
			external_id=name, state=state, created_on=datetime(2026, 12, day), amount=amount
		)
		made.transaction = SimpleNamespace(id=of) if of else None
		return made

	def read(self, *listed, more=False, amount=560, already=0):
		"""What is said of a refund of payment 4711, made on the 10th."""
		transactions, refunds = MagicMock(), MagicMock()
		payment = SimpleNamespace(id=4711, created_on=datetime(2026, 12, 10))
		transactions.get_payment_transactions_id.return_value = payment
		refunds.get_payment_refunds.return_value = SimpleNamespace(data=list(listed), has_more=more)
		with patch.object(self.DRIVER, "_services", return_value=self.services(transactions, refunds)):
			driver = build(self.DRIVER)
			with patch.object(self.DRIVER, "_wallee_provider", SimpleNamespace(space_id=1)):
				said = driver.read_refund("4711", amount, already)
		refunds.post_payment_refunds.assert_not_called()
		asked = refunds.get_payment_refunds.call_args.kwargs
		self.assertEqual((asked["order"].value, asked["expand"]), ("DESC", ["transaction"]))
		return said

	def test_the_refund_is_found_by_the_name_it_was_given(self):
		for state, said in (
			("SUCCESSFUL", "refunded"),
			("FAILED", "none"),
			("PENDING", "processing"),
			("MANUAL_CHECK", "processing"),
		):
			with self.subTest(state):
				found = self.refund(self.NAME, of=4711, state=state)
				self.assertEqual(self.read(self.refund("pi_9_rf_100"), found, more=True), said)

	def test_the_name_is_the_one_the_refund_was_sent_with(self):
		sent = MagicMock()
		with patch.object(self.DRIVER, "_services", return_value=self.services(MagicMock(), sent)):
			driver = build(self.DRIVER)
			with patch.object(self.DRIVER, "_wallee_provider", SimpleNamespace(space_id=1)):
				driver.refund("4711", 115)
		made = sent.post_payment_refunds.call_args.args[1]
		found = self.refund(made.external_id, of=4711, amount=made.amount)
		self.assertEqual(self.read(found, amount=115), "refunded")
		self.assertIsNone(self.read(found, amount=114))  # 1.14 and 1.15 have one name

	def test_it_never_left_when_the_list_goes_back_to_before_the_payment(self):
		another = self.refund("pi_9_rf_100")
		self.assertEqual(self.read(), "none")
		self.assertEqual(self.read(another), "none")
		self.assertEqual(self.read(another, self.refund("pi_8_rf_100", day=9), more=True), "none")

	def test_a_list_that_stops_after_the_payment_proves_nothing(self):
		self.assertIsNone(self.read(self.refund("pi_9_rf_100"), more=True))
		self.assertIsNone(self.read(more=None))

	def test_another_refund_of_the_payment_is_left_to_a_person(self):
		self.assertIsNone(self.read(self.refund("pi_4711_rf_200", of=4711)))
		self.assertIsNone(self.read(self.refund(None, of=4711)))

	def test_the_next_part_is_not_the_first_one_of_the_same_amount(self):
		first, second = self.refund(self.NAME, of=4711), self.refund(f"{self.NAME}_560", of=4711)
		self.assertEqual(self.read(first, already=560), "none")
		self.assertEqual(self.read(second, first, already=560), "refunded")

	def test_parts_that_do_not_add_up_are_left_to_a_person(self):
		first, waiting = self.refund(self.NAME, of=4711), self.refund("by hand", of=4711, state="PENDING")
		self.assertIsNone(self.read(first, already=300))
		self.assertIsNone(self.read(first, waiting, already=560))
		self.assertIsNone(self.read(already=560))

	def test_a_refund_that_does_not_name_its_payment_may_be_this_one(self):
		self.assertIsNone(self.read(self.refund("made-in-the-portal", of=None)))


class TestWhatWalleeShowsOfATerminal(TestWhatWalleeShows):
	"""A terminal's transaction is one of the space like any other: the till reads its refund the same way."""

	DRIVER = WalleeTerminalDriver

	def services(self, transactions, refunds):
		return (transactions, MagicMock(), refunds)


class TestWhatStripeShows(FrappeTestCase):
	def read(self, *listed, amount=560, already=0, more=False):
		stripe = MagicMock()
		stripe.Refund.list.return_value = SimpleNamespace(
			data=[SimpleNamespace(amount=cents, status=status) for cents, status in listed], has_more=more
		)
		with (
			patch.object(StripeTerminalDriver, "_stripe", stripe),
			patch.object(StripeTerminalDriver, "_api_key", "zz"),
		):
			said = build(StripeTerminalDriver).read_refund("pi_zz", amount, already)
		self.assertEqual(stripe.Refund.list.call_args.kwargs["payment_intent"], "pi_zz")
		stripe.Refund.create.assert_not_called()
		return said

	def test_a_refund_is_read_on_what_went_back(self):
		self.assertEqual(self.read(), "none")
		self.assertEqual(self.read((560, "succeeded")), "refunded")
		self.assertEqual(self.read((560, "failed"), (560, "canceled")), "none")
		self.assertEqual(self.read((560, "pending")), "processing")

	def test_the_next_part_is_not_the_first_one_of_the_same_amount(self):
		self.assertEqual(self.read((560, "succeeded"), already=560), "none")
		self.assertEqual(self.read((560, "succeeded"), (560, "succeeded"), already=560), "refunded")

	def test_what_does_not_add_up_is_left_to_a_person(self):
		self.assertIsNone(self.read((200, "succeeded")))
		self.assertIsNone(self.read((560, "succeeded"), more=True))


class TestWhatTwintShows(FrappeTestCase):
	def read(self, **answer):
		with (
			patch.object(TwintWebDriver, "_guess_merchant_uuid_from_intent", return_value="zz-merchant"),
			patch.object(TwintWebDriver, "_call_bridge", return_value=answer) as engine,
		):
			said = build(TwintWebDriver).read_refund("zz-order", 560)
		engine.assert_called_once_with("find_refund", "zz-merchant", {"order_id": "zz-order", "amount": 560})
		return said

	def test_the_refund_is_an_order_of_its_own(self):
		self.assertEqual(self.read(success=True, statuses=["SUCCESS"]), "refunded")
		self.assertEqual(self.read(success=True, statuses=["IN_PROGRESS"]), "processing")
		self.assertEqual(self.read(success=True, statuses=["FAILURE"]), "none")

	def test_one_that_went_through_is_enough_when_it_was_asked_again(self):
		self.assertEqual(self.read(success=True, statuses=["FAILURE", "SUCCESS"]), "refunded")
		self.assertEqual(self.read(success=True, statuses=["FAILURE", "IN_PROGRESS"]), "processing")

	def test_a_reversal_that_failed_is_not_money_given_back(self):
		for state, said in (("SUCCESS", "refunded"), ("IN_PROGRESS", "refunded"), ("FAILURE", "failed")):
			answer = {"success": True, "order_id": "zz-reversal", "reversal_status": state}
			with (
				self.subTest(state),
				patch.object(TwintWebDriver, "_guess_merchant_uuid_from_intent", return_value="zz-merchant"),
				patch.object(TwintWebDriver, "_call_bridge", return_value=answer),
			):
				self.assertEqual(build(TwintWebDriver).refund("zz-order", 560).status, said)

	def test_an_order_twint_does_not_find_says_nothing(self):
		self.assertIsNone(self.read(success=False, error="Order not found"))
		self.assertIsNone(self.read(success=True, statuses=[]))


class TestWhatTheIntentLearns(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_ensure_mock_setup()

	def setUp(self):
		commit = patch.object(frappe.db, "commit")
		commit.start()
		self.addCleanup(commit.stop)
		self.intent = intent_api.create_intent(
			provider="mock", channel="terminal", amount=560, currency="CHF"
		)["intent_name"]
		frappe.get_doc("Payment Intent", self.intent).transition_to("succeeded", event_source="api")

	def read(self, said):
		with (
			patch.object(MockDriver, "read_refund", **said) as read,
			patch.object(MockDriver, "refund") as refund,
		):
			answer = intent_api.read_refund(self.intent, 560)
		refund.assert_not_called()
		self.asked = read.call_count
		return answer, frappe.db.get_value("Payment Intent", self.intent, "status")

	def test_only_a_refund_the_provider_shows_moves_the_intent(self):
		for said in ("none", "processing", None):
			with self.subTest(said):
				self.assertEqual(self.read({"return_value": said}), (said, "succeeded"))
		self.assertEqual(self.read({"return_value": "refunded"}), ("refunded", "refunded"))
		self.assertEqual(self.read({"return_value": None}), ("refunded", "refunded"))
		self.assertEqual(self.asked, 0)

	def test_a_provider_that_does_not_answer_says_nothing(self):
		self.assertEqual(self.read({"side_effect": OSError("Read timed out")}), (None, "succeeded"))

	def test_a_provider_that_cannot_be_asked_says_nothing(self):
		self.assertIsNone(intent_api.read_refund(self.intent, 560))
