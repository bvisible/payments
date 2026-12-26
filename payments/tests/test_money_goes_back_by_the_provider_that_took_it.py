# //// Neoffice — added file (no upstream equivalent). What api/refunds.py promises the till and the bookings (26.12.2026).
"""Giving back a part of what a document was paid: never twice, never more than it holds, and said as it is."""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from payments.api import refunds
from payments.api.refunds import NONE, REFUNDED, UNKNOWN
from payments.tests.a_gateway import PROVIDER, Gateway, a_payment

# What was paid: any document of the site, whose payments are read by its name
PAID = ("User", "Guest")


class GivenBack(FrappeTestCase):
	def setUp(self):
		self.gateway = Gateway()
		self.enterContext(self.gateway.installed())
		self.enterContext(patch.object(frappe.db, "commit"))
		self.addCleanup(frappe.db.rollback)

	def paid(self, amount=10, reference="p-1", of=PAID, **values):
		doctype, name = of
		return a_payment(name, amount, reference, **{"reference_doctype": doctype, **values})

	def back(self, amount, purpose="return-1", **more):
		"""What a document gives back: `[(payment, amount, said)]`."""
		parts = refunds.give_back_from(*PAID, amount, purpose=purpose, **more)
		return [(part.payment.provider_intent_id, part.amount, part.said) for part in parts]

	def left(self):
		return [(row.already, row.left) for row in refunds.payments_of(*PAID)]


class TestAPartAfterTheOther(GivenBack):
	def test_each_part_is_asked_and_the_payment_holds_the_rest(self):
		self.paid()
		self.assertEqual(self.back(400), [("p-1", 400, REFUNDED)])
		self.assertEqual(self.left(), [(400, 600)])
		self.assertEqual(self.back(400, "return-2"), [("p-1", 400, REFUNDED)])
		self.assertEqual(self.left(), [(800, 200)])
		self.assertEqual(self.back(400, "return-3"), [("p-1", 200, REFUNDED)], "it holds no more")
		self.assertEqual(self.back(400, "return-4"), [])
		self.assertEqual((self.gateway.asked, self.gateway.gave_back()), ([4, 4, 2], 10))

	def test_several_payments_are_asked_oldest_first(self):
		self.paid(6, "p-new")
		self.paid(4, "p-old", creation=add_to_date(now_datetime(), hours=-1))
		self.assertEqual(self.back(700), [("p-old", 400, REFUNDED), ("p-new", 300, REFUNDED)])

	def test_only_the_provider_that_is_named_is_asked(self):
		self.paid()
		self.paid(5, "p-other", provider="zz-another")
		self.assertEqual(self.back(1500, provider=PROVIDER), [("p-1", 1000, REFUNDED)])
		self.assertEqual(self.gateway.gave_back("p-other"), 0)

	def test_what_was_never_settled_holds_nothing(self):
		self.paid(status="canceled")
		self.assertEqual((self.left(), self.back(500), self.gateway.asked), ([], [], []))

	def test_what_was_closed_at_the_provider_is_looked_for_there_and_asked_of_nobody(self):
		"""Somebody gave the money back from the provider's own page: nobody wrote how much, and it may be all of it."""
		self.paid(10, "p-closed", status="refunded")
		self.assertEqual(self.left(), [(None, 0)])
		self.assertEqual(self.back(500), [("p-closed", 500, UNKNOWN)])
		# What another payment still holds is asked for; the rest is said as unknown, never as money that is still here
		self.paid(4, "p-open")
		self.assertEqual(self.back(500), [("p-open", 400, REFUNDED), ("p-closed", 100, UNKNOWN)])
		self.assertEqual((self.gateway.asked, self.gateway.gave_back("p-closed")), ([4], 0))

	def test_a_whole_payment_is_asked_whole(self):
		payment = self.paid()
		self.assertEqual(refunds.give_back(payment), REFUNDED)
		self.assertEqual((self.gateway.asked, self.left()), ([10], [(1000, 0)]))

	def test_more_than_it_holds_is_not_asked(self):
		payment = self.paid()
		self.assertEqual(refunds.give_back(payment, 1001), NONE)
		self.assertEqual(self.gateway.asked, [])


class TestWhatTheProviderDoes(GivenBack):
	def test_what_it_refuses_is_asked_of_the_next_payment(self):
		self.paid(4, "p-old", creation=add_to_date(now_datetime(), hours=-1))
		self.paid(6, "p-new")
		gateway, takes = self.gateway.refund, []

		def refuses_the_old_one(payment, amount=None, already=0):
			takes.append(payment)
			self.gateway.refuses = payment == "p-old"
			return gateway(payment, amount, already=already)

		self.gateway.refund = refuses_the_old_one
		self.assertEqual(self.back(400), [("p-old", 400, NONE), ("p-new", 400, REFUNDED)])
		self.assertEqual(takes, ["p-old", "p-new"])

	def test_what_it_may_have_sent_is_asked_of_nobody_else(self):
		self.paid(4, "p-old", creation=add_to_date(now_datetime(), hours=-1))
		self.paid(6, "p-new")
		self.gateway.loses_the_answer = True
		self.assertEqual(self.back(400), [("p-old", 400, UNKNOWN)])
		self.assertEqual(self.gateway.gave_back("p-new"), 0)

	def test_a_refund_it_made_already_is_found_and_not_asked(self):
		"""The request that asked for it died before it wrote it."""
		self.paid()
		self.gateway.sent["p-1"] = {(400, 0): 400}
		self.assertEqual(self.back(400), [("p-1", 400, REFUNDED)])
		self.assertEqual((self.gateway.asked, self.left()), ([], [(400, 600)]))


class TestARefundNobodyAnswered(GivenBack):
	def lost(self, purpose="return-1"):
		self.paid()
		self.gateway.loses_the_answer = True
		self.assertEqual(self.back(400, purpose), [("p-1", 400, UNKNOWN)])
		self.assertEqual(self.left(), [(0, 1000)], "nothing is written that nobody knows")

	def test_asked_again_for_the_same_thing_it_is_found(self):
		self.lost()
		self.gateway.loses_the_answer = False
		self.assertEqual(self.back(400), [("p-1", 400, REFUNDED)])
		self.assertEqual((self.gateway.gave_back(), self.left()), (4, [(400, 600)]))

	def test_the_next_thing_of_the_same_amount_does_not_take_it_for_its_own(self):
		self.lost()
		self.gateway.loses_the_answer = False
		self.assertEqual(self.back(400, "return-2"), [("p-1", 400, REFUNDED)])
		self.assertEqual((self.gateway.gave_back(), self.left()), (8, [(800, 200)]))

	def test_the_next_thing_asks_for_no_more_than_what_it_leaves(self):
		self.lost()
		self.gateway.loses_the_answer = False
		self.assertEqual(self.back(900, "return-2"), [("p-1", 600, REFUNDED)])
		self.assertEqual(self.gateway.gave_back(), 10)

	def test_until_it_is_known_nothing_more_is_asked(self):
		self.lost()
		self.gateway.loses_the_answer, self.gateway.is_down = False, True
		asked = list(self.gateway.asked)
		self.assertEqual(self.back(400, "return-2"), [("p-1", 400, UNKNOWN)])
		self.assertEqual(self.gateway.asked, asked)

	def test_one_that_never_left_is_forgotten(self):
		self.paid()
		self.gateway.is_down = True
		self.assertEqual(self.back(400), [("p-1", 400, UNKNOWN)])
		self.gateway.is_down = False
		self.assertEqual(self.back(300, "return-2"), [("p-1", 300, REFUNDED)])
		self.assertEqual((self.gateway.gave_back(), self.left()), (3, [(300, 700)]))


class TestTheNameOfAProvider(GivenBack):
	def test_without_the_note_of_its_label(self):
		self.paid()
		for label, said in (("Zz (moved from zz_integration)", "Zz"), ("Zz Pay", "Zz Pay"), ("(zz)", "(zz)")):
			with self.subTest(label):
				frappe.db.set_value("Payment Provider", PROVIDER, "display_label", label)
				self.assertEqual(refunds.name_of(PROVIDER), said)
		self.assertEqual(refunds.name_of(None), "")
