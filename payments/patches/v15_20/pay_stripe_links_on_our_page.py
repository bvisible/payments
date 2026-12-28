# //// Neoffice — added file (no upstream equivalent). The sites that already take cards by Stripe pay on our own page now
# //// (integrations/stripe/payment_link.py): their keys need a provider and the online channel, which nobody has to set up.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""Give each Stripe Settings of the site its provider and its online channel, without asking Stripe anything.

A provider or a channel somebody switched off stays off. Idempotent.
"""

import frappe

from payments.api.stripe_setup import pay_on_our_page


def execute() -> None:
	for name in frappe.get_all("Stripe Settings", pluck="name", order_by="creation asc"):
		pay_on_our_page(frappe.get_doc("Stripe Settings", name))
