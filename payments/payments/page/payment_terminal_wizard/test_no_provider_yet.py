# //// Neoffice — added file (no upstream equivalent): the terminal wizard without a payment provider.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE

"""No payment provider yet: whoever may add one adds it from the wizard, and nobody is sent to an address of the desk."""

import re
import unittest
from pathlib import Path

SOURCE = (Path(__file__).parent / "payment_terminal_wizard.js").read_text(encoding="utf-8")


class TestNoProviderYet(unittest.TestCase):
	def test_the_first_provider_is_added_from_here(self):
		piece = SOURCE[SOURCE.index("No payment provider is switched on yet.") - 400 :][:1000]
		self.assertIn('frappe.model.can_create("Payment Provider")', piece)
		self.assertIn('frappe.new_doc("Payment Provider")', piece)

	def test_no_text_gives_an_address_of_the_desk(self):
		said = re.findall(r'__\(\s*"([^"]*)"', SOURCE)
		self.assertEqual([text for text in said if "/app/" in text or "/desk/" in text], [])


if __name__ == "__main__":
	unittest.main()
