# //// Neoffice — added file (no upstream equivalent). One payment can settle several things that are given back one after
# //// the other: the first refund closed it, and the next ones asked the provider for nothing (26.12.2026).
"""A payment given back in several parts: what is left of it, and the name each part has at its provider."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.api import intent as intent_api
from payments.api.refunds import give_back
from payments.drivers.base import DriverResponse
from payments.drivers.mock_driver import MockDriver
from payments.drivers.payrexx.web_driver import _paid_transaction_id
from payments.drivers.twint.web_driver import TwintWebDriver
from payments.drivers.wallee.web_driver import WalleeWebDriver
from payments.tests import test_a_refund_nobody_answered_is_read_at_the_provider as shapes
from payments.tests.test_intent_api import _ensure_mock_setup
from payments.twint_engine import commands
from payments.twint_engine.values import MAX_REFERENCE_LENGTH


class TestWhatIsLeft(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_ensure_mock_setup()

	def setUp(self):
		commit = patch.object(frappe.db, "commit")
		commit.start()
		self.addCleanup(commit.stop)
		self.intent = intent_api.create_intent(
			provider="mock", channel="terminal", amount=1000, currency="CHF"
		)["intent_name"]
		frappe.get_doc("Payment Intent", self.intent).transition_to("succeeded", event_source="api")

	def stands(self):
		return frappe.db.get_value("Payment Intent", self.intent, ["status", "refunded_amount"])

	def refund(self, *args, **kwargs):
		with patch.object(MockDriver, "refund", autospec=True, side_effect=MockDriver.refund) as asked:
			try:
				intent_api.refund_intent(self.intent, *args, **kwargs)
			finally:
				self.asked = asked.call_count

	def refused(self, *args, **kwargs):
		before = self.stands()
		with self.assertRaises(frappe.ValidationError):
			self.refund(*args, **kwargs)
		self.assertEqual((self.asked, self.stands()), (0, before), "the provider is not asked")

	def test_each_part_is_added_and_never_more_than_was_paid(self):
		self.refund(400)
		self.assertEqual(self.stands(), ("refunded", 400))
		self.refused(601, already=400)
		self.refund(350, already=400)
		self.assertEqual(self.stands(), ("refunded", 750))
		self.refund(250, already=750)
		self.assertEqual(self.stands(), ("refunded", 1000))
		self.refused(1, already=1000)
		events = frappe.get_all(
			"Payment Event", {"intent": self.intent, "to_status": "refunded"}, pluck="from_status"
		)
		self.assertEqual(sorted(events), ["refunded", "refunded", "succeeded"])

	def test_a_whole_refund_says_the_whole_amount(self):
		self.refund()
		self.assertEqual(self.stands(), ("refunded", 1000))

	def test_without_what_went_back_a_payment_is_refunded_once(self):
		"""A till that sends its refund again."""
		self.refund(400)
		self.refused(400)
		self.refused()

	def test_what_was_read_before_another_refund_passed_is_refused(self):
		self.refund(400)
		self.refund(100, already=400)
		self.refused(100, already=400)

	def test_a_part_names_its_amount(self):
		self.refund(400)
		self.refused(None, already=400)
		self.refused(-10, already=400)

	def test_a_payment_whose_refund_is_of_an_unknown_amount_gives_nothing_more(self):
		"""Given back from the provider's own page, or before the amount was kept."""
		frappe.get_doc("Payment Intent", self.intent).transition_to("refunded", event_source="webhook")
		self.assertEqual(self.stands(), ("refunded", 0))
		self.refused(100, already=400)

	def test_a_part_that_is_refused_changes_nothing(self):
		self.refund(400)
		no = DriverResponse(status="failed", error_message="declined")
		with patch.object(MockDriver, "refund", return_value=no), self.assertRaises(frappe.ValidationError):
			intent_api.refund_intent(self.intent, 100, already=400)
		self.assertEqual(self.stands(), ("refunded", 400))

	def test_a_part_whose_answer_was_lost_is_found_and_added(self):
		self.refund(400)
		with patch.object(MockDriver, "read_refund", return_value="refunded") as read:
			self.assertEqual(intent_api.read_refund(self.intent, 100, already=400), "refunded")
			self.assertIsNone(intent_api.read_refund(self.intent, 100, already=400), "it is 500 now")
		read.assert_called_once()
		self.assertEqual(read.call_args.kwargs, {"already": 400})
		self.assertEqual(self.stands(), ("refunded", 500))

	def test_a_lost_part_closed_by_the_providers_event_leaves_the_rest(self):
		"""The answer of the first part is lost, then the event closes the payment without a word on how much went back."""
		with (
			patch.object(MockDriver, "refund", side_effect=ConnectionError),
			patch.object(MockDriver, "read_refund", return_value=None),
		):
			self.assertEqual(give_back(self.intent, 400, "the first"), "unknown")
		frappe.get_doc("Payment Intent", self.intent).transition_to("refunded", event_source="webhook")
		self.assertEqual(give_back(self.intent, 600, "the second"), "refunded")
		self.assertEqual(self.stands(), ("refunded", 1000))

	def test_a_save_that_read_it_before_puts_nothing_back(self):
		stale = frappe.get_doc("Payment Intent", self.intent)
		self.refund(400)
		stale.reload()
		stale.refunded_amount = 0
		stale.save(ignore_permissions=True)
		self.assertEqual(self.stands(), ("refunded", 400))


class TestTheNameOfEachPart(FrappeTestCase):
	def test_wallee(self):
		sent = MagicMock()
		with (
			patch.object(WalleeWebDriver, "_services", return_value=(MagicMock(), sent)),
			patch.object(WalleeWebDriver, "_wallee_provider", SimpleNamespace(space_id=1)),
		):
			driver = shapes.build(WalleeWebDriver)
			driver.refund("4711", 560)
			driver.refund("4711", 560, already=560)
		names = [call.args[1].external_id for call in sent.post_payment_refunds.call_args_list]
		self.assertEqual(names[0], shapes.TestWhatWalleeShows.NAME, "the first keeps the name it always had")
		self.assertNotEqual(names[0], names[1])

	def test_twint(self):
		order = str(uuid.uuid4())
		client = MagicMock()
		client.reverse_order.return_value = {"order_id": order, "order_status": "SUCCESS"}
		for already in ({}, {"already": 500000}):
			params = {"order_id": order, "amount": 500000, **already}
			commands._refund_payment(client, params)
			commands._find_refund(client, params)
		sent = [call.args[0] for call in client.reverse_order.call_args_list]
		read = [call.args[0] for call in client.find_order_statuses.call_args_list]
		self.assertEqual(sent, read, "it is found by the name it was sent with")
		self.assertEqual(sent[0], f"rev_{order}_500000")
		self.assertNotEqual(sent[0], sent[1])
		self.assertLessEqual(len(sent[1]), MAX_REFERENCE_LENGTH)

	def test_twint_is_told_only_of_a_payment_already_given_back_in_part(self):
		answer = {"success": True, "reversal_status": "SUCCESS", "statuses": ["SUCCESS"]}
		with (
			patch.object(TwintWebDriver, "_guess_merchant_uuid_from_intent", return_value="zz-merchant"),
			patch.object(TwintWebDriver, "_call_bridge", return_value=answer) as engine,
		):
			driver = shapes.build(TwintWebDriver)
			for already, told in ((0, {}), (200, {"already": 200})):
				driver.refund("zz-order", 560, already=already)
				driver.read_refund("zz-order", 560, already=already)
				for call in engine.call_args_list[-2:]:
					self.assertEqual(call.args[2], {"order_id": "zz-order", "amount": 560, **told})


class TestWhereANextPartIsAsked(FrappeTestCase):
	PART = {**shapes.REFUND, "amount": -200, "status": "partially-refunded"}

	def test_the_next_part_is_asked_of_the_payment_and_not_of_the_first_refund(self):
		client = MagicMock()
		client.gateway.retrieve.return_value = SimpleNamespace(
			raw={"invoices": [{"transactions": [shapes.PAID, self.PART]}]}
		)
		self.assertEqual(_paid_transaction_id(client, "38897841", None), shapes.PAID["id"])
		client.gateway.retrieve.side_effect = OSError("gone")
		client.transaction.list.return_value = [
			SimpleNamespace(id=row["id"], reference_id="PI-1", status=row["status"], amount=row["amount"])
			for row in (self.PART, shapes.PAID)
		]
		self.assertEqual(_paid_transaction_id(client, "38897841", "PI-1"), shapes.PAID["id"])
