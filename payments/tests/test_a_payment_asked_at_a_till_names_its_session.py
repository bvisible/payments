# //// Neoffice — added file (no upstream equivalent). A payment asked at an open till names its session (31.12.2026).
# Copyright (c) 2026, Neoffice and Contributors
# License: MIT. See LICENSE
"""An invoice collected in Auto by somebody whose till is open: the provider answers minutes later, and the payment booked then names the
session it was asked at (`metadata.till_session`), so that its closing counts it.

What the session answers is POS Next's (its own tests), and the whole way is played by neoffice_activity.test_collect_in_the_open_till, where
the three applications are. Here: a site without a till, or with one that does not know the question yet, books as before.
"""

from __future__ import annotations

import sys
from types import ModuleType
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.api import reconciliation


def an_intent(**metadata):
	return frappe._dict(name="PI-TEST-TILL", get_metadata=lambda: metadata)


def the_till(**answers):
	"""POS Next as this app sees it: its one module, with the answers given."""
	module = ModuleType("pos_next.counter_payments")
	for name, answer in answers.items():
		setattr(module, name, answer)
	return patch.dict(sys.modules, {"pos_next": ModuleType("pos_next"), "pos_next.counter_payments": module})


def installed(*apps):
	return patch.object(frappe, "get_installed_apps", return_value=["frappe", "erpnext", "payments", *apps])


class TestAPaymentAskedAtATillNamesItsSession(FrappeTestCase):
	def named(self, intent):
		return reconciliation._session_of_the_till(intent, "A Company", "Card")

	def test_the_session_is_asked_with_the_company_and_the_mode_of_payment(self):
		asked = []

		def still_open(*args):
			asked.append(args)
			return {"posa_pos_opening_shift": "SHIFT-1"}

		with installed("pos_next"), the_till(count_if_still_open=still_open):
			self.assertEqual(
				self.named(an_intent(till_session="SHIFT-1")), {"posa_pos_opening_shift": "SHIFT-1"}
			)

		self.assertEqual(asked, [("SHIFT-1", "A Company", "Card")])

	def test_a_payment_asked_at_no_till_asks_nothing(self):
		with installed("pos_next"), the_till():
			self.assertEqual(self.named(an_intent(mode_of_payment="Card")), {})

	def test_without_a_till_application_the_payment_is_booked_as_before(self):
		with installed():
			self.assertEqual(self.named(an_intent(till_session="SHIFT-1")), {})

	def test_a_till_application_of_before_does_not_stop_the_booking(self):
		with installed("pos_next"), the_till():
			self.assertEqual(self.named(an_intent(till_session="SHIFT-1")), {})
