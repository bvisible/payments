# //// Neoffice — added file (no upstream equivalent). The job that reads the state of the Stripe card readers every five
# //// minutes loads Stripe's library only when there is a reader to ask about (2026-12-27).
"""A site without a Stripe card reader does not load Stripe's library every five minutes.

The background worker keeps what its jobs load for as long as it lives: that library is 50 MB of it, on every site.
"""

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.api import terminal

BINDING = f"{terminal.STRIPE_PROVIDER_DEFAULT}-{terminal.TERMINAL_CHANNEL}"


class TestTheReadersJobLoadsStripeOnlyForAReader(FrappeTestCase):
	def setUp(self):
		# Stripe switched on, with nothing but the readers of the test; the job commits, the rows go with the rollback
		for stand_in in (
			patch.object(frappe.db, "commit"),
			patch.object(
				terminal,
				"_resolve_stripe_provider",
				return_value=(SimpleNamespace(secret_key="sk_test_x"), None),
			),
			patch.dict(sys.modules),
		):
			stand_in.start()
			self.addCleanup(stand_in.stop)
		self.addCleanup(frappe.db.rollback)
		self._row(
			"Payment Provider",
			terminal.STRIPE_PROVIDER_DEFAULT,
			enabled=1,
			display_label="Stripe",
			mode="test",
		)
		self._row(
			"Provider Channel Settings",
			BINDING,
			provider=terminal.STRIPE_PROVIDER_DEFAULT,
			channel=terminal.TERMINAL_CHANNEL,
		)
		frappe.db.set_value("Payment Device", {"provider_channel_settings": BINDING}, "enabled", 0)

	def _row(self, doctype, name, **values):
		if frappe.db.exists(doctype, name):
			frappe.db.set_value(doctype, name, values)
			return
		row = frappe.new_doc(doctype)
		row.update(values)
		if doctype == "Payment Provider":
			row.provider_name = name
		row.name = name
		row.db_insert()

	def _reader(self, name, stripe_id):
		self._row(
			"Payment Device",
			name,
			device_label=name,
			enabled=1,
			provider_channel_settings=BINDING,
			provider_device_id=stripe_id,
			status="offline",
		)

	def _stripe(self, status):
		reader = SimpleNamespace(status=status, last_seen_at=None, device_sw_version=None)
		stripe = MagicMock(name="stripe")
		stripe.terminal.Reader.retrieve.return_value = reader
		sys.modules["stripe"] = stripe
		return stripe.terminal.Reader.retrieve

	def _not_loaded(self):
		sys.modules["stripe"] = None  # Python refuses to import it: whoever tries is told so
		try:
			return terminal.sync_stripe_readers_status()
		except ImportError:
			self.fail("Stripe's library was loaded with no reader to ask about")

	def test_without_a_reader_stripe_is_not_loaded(self):
		self.assertEqual(
			self._not_loaded(), {"providers": 1, "devices_checked": 0, "devices_updated": 0, "errors": 0}
		)

	def test_a_reader_stripe_does_not_know_does_not_load_it_either(self):
		self._reader("_T Reader never registered", None)
		self.assertEqual(self._not_loaded()["devices_checked"], 1)

	def test_a_reader_is_asked_about_and_its_state_written(self):
		self._reader("_T Reader at the counter", "tmr_T_counter")
		retrieve = self._stripe("online")
		stats = terminal.sync_stripe_readers_status()
		retrieve.assert_called_once_with("tmr_T_counter", api_key="sk_test_x")
		self.assertEqual(stats, {"providers": 1, "devices_checked": 1, "devices_updated": 1, "errors": 0})
		self.assertEqual(
			frappe.db.get_value("Payment Device", "_T Reader at the counter", "status"), "online"
		)
