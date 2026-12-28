# //// Neoffice — added file (no upstream equivalent). A card a customer agreed to have kept, so that a sum she accepted can be
# //// charged later (payments/api/kept_cards.py). The card is at the provider: here are its reference, what names it on a screen
# //// (brand, last four digits, expiry) and the text she accepted, with its version, its date and its amount.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE

import frappe
from frappe import _
from frappe.model.document import Document

#: What was accepted is a proof: written once, with the card's own reference.
PROOF = ("accepted_text", "text_version", "accepted_on", "amount", "currency", "provider", "channel")


class KeptCard(Document):
	def validate(self):
		if (self.amount or 0) <= 0:
			frappe.throw(_("The amount accepted must be more than zero"))
		if not (self.accepted_text or "").strip():
			frappe.throw(_("A card is kept with the text its owner accepted"))
		if self.is_new():
			return
		before = self.get_doc_before_save()
		for field in PROOF:
			if before and before.get(field) and str(before.get(field)) != str(self.get(field)):
				frappe.throw(_("What was accepted cannot be changed: ask for the card again"))
