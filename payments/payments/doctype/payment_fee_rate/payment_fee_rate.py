# //// Neoffice — added file (no upstream equivalent). What a payment provider keeps, as the merchant knows it from their
# //// contract: a percentage and a fixed amount per payment, for one mode of payment of one company. A terminal that is
# //// not linked to the till, and TWINT, never tell the fee of a payment, so a figure of the fees has nothing else to
# //// read (payments/api/provider_fees.py). It books nothing.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt


class PaymentFeeRate(Document):
	def validate(self):
		if flt(self.percent) >= 100:
			frappe.throw(_("The fee must be less than 100% of the payment."))
		other = frappe.db.get_value(
			"Payment Fee Rate",
			{
				"company": self.company,
				"mode_of_payment": self.mode_of_payment,
				"name": ["!=", self.name or ""],
			},
		)
		if other:
			frappe.throw(
				_("{0} already has a fee rate in {1}: change that one.").format(
					_(self.mode_of_payment), self.company
				),
				frappe.DuplicateEntryError,
			)
