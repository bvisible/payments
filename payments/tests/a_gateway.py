# //// Neoffice — added file (no upstream equivalent).
"""A payment provider for the tests, in the place of the driver `payments` asks: nothing leaves the site, and all the rest is real.

It holds money as the real ones do: it knows what it sent back of each payment, sends back no more than it took, and finds
a refund again by its name (its amount, and what had gone back before it). A test that replaced `refund_intent` itself could
not see that `payments` closes a payment at its first refund (26.12.2026). The till's and the bookings' tests take it from
here, so that the three apps speak of one provider.
"""

from unittest import mock

import frappe
from frappe.utils import cint, flt, now_datetime

# What a provider writes, which nobody at a counter and no customer is to read
RAW = "[HTTP 401] Permission denied: Cannot find a matching user (id 4711)"
PROVIDER, CHANNEL = "zz-gateway", "zz-gateway-web"


def installed_provider() -> None:
	"""This provider and its channel, as documents of the site."""
	for doctype, name, values in (
		("Payment Provider", PROVIDER, {"provider_name": PROVIDER, "enabled": 1, "mode": "test"}),
		("Payment Channel", CHANNEL, {"channel_code": CHANNEL, "ui_kind": "redirect"}),
	):
		if not frappe.db.exists(doctype, name):
			doc = frappe.get_doc({"doctype": doctype, "display_label": name, **values})
			doc.flags.ignore_mandatory = doc.flags.ignore_validate = True
			doc.insert(ignore_permissions=True, set_name=name)


def a_payment(invoice, amount, reference, **values) -> str:
	"""A payment this provider took, in francs: its Payment Intent. `invoice` is None for one the till has not linked to its
	sale yet, `reference` the name the provider gave it."""
	installed_provider()
	intent = frappe.get_doc(
		{
			"doctype": "Payment Intent",
			"status": "succeeded",
			"amount": round(flt(amount) * 100),
			"currency": "CHF",
			"provider": PROVIDER,
			"channel": CHANNEL,
			"provider_intent_id": reference,
			"reference_doctype": "Sales Invoice" if invoice else None,
			"reference_name": invoice,
			"completed_at": now_datetime(),
			**values,
		}
	)
	intent.name = "PI-TEST-" + frappe.generate_hash(length=10)
	intent.owner = intent.modified_by = "Administrator"
	# Written on its table alone: its arrival is not what is tested, and booking it is the test's own scenery
	intent.db_insert()
	return intent.name


class Gateway:
	def __init__(self):
		self.asked = []  # every request, in francs, sent or not
		self.sent = {}  # payment: {(amount, gone before): amount}
		self.refuses = False  # it answers no
		self.loses_the_answer = False  # it sends the money back, and nobody hears it
		self.is_down = False  # it answers nothing, whatever it is asked

	def __call__(self, provider, channel):
		return self

	def installed(self):
		"""The context where `payments` finds this provider behind every payment."""
		return mock.patch("payments.api.intent.resolve_driver", side_effect=self)

	def refund(self, payment, amount=None, already=0):
		from payments.drivers.base import DriverResponse

		taken = cint(frappe.db.get_value("Payment Intent", {"provider_intent_id": payment}, "amount"))
		amount = amount or taken
		self.asked.append(flt(amount / 100, 2))
		if self.is_down:
			raise OSError("Read timed out")
		sent = self.sent.setdefault(payment, {})
		# A name it already has is the refund it already made
		if (amount, already) not in sent:
			if self.refuses or sum(sent.values()) + amount > taken:
				return DriverResponse(
					status="failed", provider_intent_id=payment, error_code="refused", error_message=RAW
				)
			sent[(amount, already)] = amount
		if self.loses_the_answer:
			raise OSError("Read timed out")
		return DriverResponse(status="refunded", provider_intent_id=payment)

	def read_refund(self, payment, amount, already=0):
		if self.is_down or self.loses_the_answer:
			raise OSError("Read timed out")
		return "refunded" if (amount, already) in self.sent.get(payment, {}) else "none"

	def gave_back(self, payment=None):
		"""What really left, in francs."""
		sent = [self.sent.get(payment, {})] if payment else self.sent.values()
		return flt(sum(sum(parts.values()) for parts in sent) / 100, 2)
