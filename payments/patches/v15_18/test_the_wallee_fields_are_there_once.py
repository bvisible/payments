# //// Neoffice — added file (no upstream equivalent). See drop_the_wallee_fields_left_by_the_retired_app.py.
import json
from unittest.mock import patch as replaced

import frappe
from frappe.tests.held_commits import HeldCommits
from frappe.tests.utils import FrappeTestCase

from payments.patches.v15_18 import drop_the_wallee_fields_left_by_the_retired_app as patch

DOCTYPE = "Wallee Location"


def fields_of(doctype):
	return frappe.get_all(
		"DocField",
		filters={"parent": doctype, "parenttype": "DocType"},
		order_by="idx asc, creation asc",
		pluck="fieldname",
	)


def fields_of_the_file(doctype):
	name = frappe.scrub(doctype)
	with open(frappe.get_app_path("payments", "payments", "doctype", name, f"{name}.json")) as definition:
		return [field["fieldname"] for field in json.load(definition)["fields"]]


class TestTheWalleeFieldsAreThereOnce(HeldCommits, FrappeTestCase):
	def setUp(self):
		super().setUp()
		patch.execute()

	def leave_the_old_fields(self, doctype):
		"""What the retired app left behind: its own rows for the same fields, older than ours."""
		for name in frappe.get_all(
			"DocField", filters={"parent": doctype, "parenttype": "DocType"}, pluck="name"
		):
			old = frappe.copy_doc(frappe.get_doc("DocField", name))
			old.update({"name": frappe.generate_hash(length=10), "parent": doctype, "parenttype": "DocType"})
			old.update({"parentfield": "fields", "creation": "2024-12-10 12:00:00"})
			old.db_insert()
		frappe.clear_cache(doctype=doctype)

	def test_the_fields_of_the_retired_app_go_and_ours_stay(self):
		for doctype in patch.SHARED_WITH_THE_RETIRED_APP:
			with self.subTest(doctype):
				self.leave_the_old_fields(doctype)
				expected = fields_of_the_file(doctype)
				self.assertEqual(len(fields_of(doctype)), 2 * len(expected))

				patch.execute()

				self.assertEqual(fields_of(doctype), expected)
				served = [field.fieldname for field in frappe.get_meta(doctype, cached=False).fields]
				self.assertEqual(served, expected)

	def test_the_records_and_the_rights_set_on_the_site_stay(self):
		frappe.get_doc({"doctype": DOCTYPE, "name": "a location kept"}).db_insert()
		right = {"parent": DOCTYPE, "parenttype": "DocType", "parentfield": "permissions", "read": 1}
		frappe.get_doc(
			{"doctype": "Custom DocPerm", "name": "a right kept", "role": "Accounts User", **right}
		).db_insert()
		self.leave_the_old_fields(DOCTYPE)

		patch.execute()

		self.assertTrue(frappe.db.exists(DOCTYPE, "a location kept"))
		self.assertTrue(frappe.db.exists("Custom DocPerm", "a right kept"))

	def test_a_clean_definition_is_not_reloaded(self):
		with replaced.object(frappe, "reload_doc") as reload_doc:
			patch.execute()
		reload_doc.assert_not_called()

	def test_the_patch_is_listed(self):
		with open(frappe.get_app_path("payments", "patches.txt")) as listed:
			self.assertIn(patch.__name__, listed.read().split())
