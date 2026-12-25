# //// Neoffice — added file (no upstream equivalent). See provision_twint_web_channel.py.
import frappe
from frappe.tests.utils import FrappeTestCase

from payments.patches.v15_04 import merge_twint_integration
from payments.patches.v15_18 import provision_twint_web_channel as patch

CHANNEL = "twint_web"
ANOTHER = "wallee_web"


class TestTheShopsTwintChannelIsCreated(FrappeTestCase):
	def setUp(self):
		frappe.db.savepoint("before_the_channel")
		self.addCleanup(frappe.db.rollback, save_point="before_the_channel")
		for channel in (CHANNEL, ANOTHER):
			frappe.db.delete("Provider Channel Settings", {"channel": channel})
			frappe.db.delete("Payment Channel", {"name": channel})

	def test_a_site_that_never_had_the_old_app_receives_the_channel_and_nothing_else(self):
		self.assertNotIn("twint_integration", frappe.get_installed_apps())
		merge_twint_integration.execute()
		self.assertFalse(frappe.db.exists("Payment Channel", CHANNEL))
		others = ("Payment Provider", "Provider Channel Settings")
		before = [frappe.db.count(doctype) for doctype in others]

		patch.execute()

		channel = frappe.get_doc("Payment Channel", CHANNEL)
		self.assertEqual(channel.ui_kind, "qr_display")
		self.assertTrue(frappe.parse_json(channel.capabilities_json)["requires_qr_scan"])
		self.assertFalse(frappe.db.exists("Payment Channel", ANOTHER))
		self.assertEqual([frappe.db.count(doctype) for doctype in others], before)

	def test_a_channel_already_there_is_left_as_it_is(self):
		patch.execute()
		frappe.db.set_value("Payment Channel", CHANNEL, "display_label", "TWINT of the shop")

		patch.execute()

		self.assertEqual(
			frappe.db.get_value("Payment Channel", CHANNEL, "display_label"), "TWINT of the shop"
		)

	def test_the_patch_is_listed(self):
		with open(frappe.get_app_path("payments", "patches.txt")) as listed:
			self.assertIn(patch.__name__, listed.read().split())
