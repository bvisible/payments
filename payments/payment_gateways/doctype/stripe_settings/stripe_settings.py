# Copyright (c) 2017, Frappe Technologies and contributors
# License: MIT. See LICENSE

# //// Neoffice — no charge is made here any more (2026-12-28). Upstream charges the card's token on the spot
# //// (`create_request`, `create_charge_on_stripe`, `finalize_request`) and tells the document from the browser's request: a
# //// charge no Payment Intent knew of, that nothing could give back, booked only while the payer's tab stayed open. What asks for
# //// a payment here (an invoice, an order, a course, a paid form) sends its payer to our page now
# //// (integrations/stripe/payment_link.py), and what it was for is recorded by integrations/stripe/conclusion.py.
# //// Stripe's own subscriptions went with it (payment_gateways/stripe_integration.py): no site has one.
from types import MappingProxyType

import frappe
from frappe import _

# //// Neoffice — what upstream imports for its charge (create_request_log, urlencode, cint, get_url) went with it: see above.
from frappe.integrations.utils import make_get_request
from frappe.model.document import Document
from frappe.utils import call_hook_method, flt

# //// Neoffice — nothing else of ours is needed here (stripe_receipt, all_or_nothing, require_text): see above.
from payments.utils import create_payment_gateway

currency_wise_minimum_charge_amount = {
	"JPY": 50,
	"MXN": 10,
	"DKK": 2.50,
	"HKD": 4.00,
	"NOK": 3.00,
	"SEK": 3.00,
	"USD": 0.50,
	"AUD": 0.50,
	"BRL": 0.50,
	"CAD": 0.50,
	"CHF": 0.50,
	"EUR": 0.50,
	"GBP": 0.30,
	"NZD": 0.50,
	"SGD": 0.50,
}


class StripeSettings(Document):
	supported_currencies = (
		"AED",
		"ALL",
		"ANG",
		"ARS",
		"AUD",
		"AWG",
		"BBD",
		"BDT",
		"BIF",
		"BMD",
		"BND",
		"BOB",
		"BRL",
		"BSD",
		"BWP",
		"BZD",
		"CAD",
		"CHF",
		"CLP",
		"CNY",
		"COP",
		"CRC",
		"CVE",
		"CZK",
		"DJF",
		"DKK",
		"DOP",
		"DZD",
		"EGP",
		"ETB",
		"EUR",
		"FJD",
		"FKP",
		"GBP",
		"GIP",
		"GMD",
		"GNF",
		"GTQ",
		"GYD",
		"HKD",
		"HNL",
		"HRK",
		"HTG",
		"HUF",
		"IDR",
		"ILS",
		"INR",
		"ISK",
		"JMD",
		"JPY",
		"KES",
		"KHR",
		"KMF",
		"KRW",
		"KYD",
		"KZT",
		"LAK",
		"LBP",
		"LKR",
		"LRD",
		"MAD",
		"MDL",
		"MNT",
		"MOP",
		"MRO",
		"MUR",
		"MVR",
		"MWK",
		"MXN",
		"MYR",
		"NAD",
		"NGN",
		"NIO",
		"NOK",
		"NPR",
		"NZD",
		"PAB",
		"PEN",
		"PGK",
		"PHP",
		"PKR",
		"PLN",
		"PYG",
		"QAR",
		"RUB",
		"SAR",
		"SBD",
		"SCR",
		"SEK",
		"SGD",
		"SHP",
		"SLL",
		"SOS",
		"STD",
		"SVC",
		"SZL",
		"THB",
		"TOP",
		"TTD",
		"TWD",
		"TZS",
		"UAH",
		"UGX",
		"USD",
		"UYU",
		"UZS",
		"VND",
		"VUV",
		"WST",
		"XAF",
		"XOF",
		"XPF",
		"YER",
		"ZAR",
	)

	currency_wise_minimum_charge_amount = MappingProxyType(currency_wise_minimum_charge_amount)

	def on_update(self):
		create_payment_gateway(
			"Stripe-" + self.gateway_name,
			settings="Stripe Settings",
			controller=self.gateway_name,
		)
		# //// Neoffice — saved by the setup page (api/stripe_setup.py): it has proven the keys, and gives the gateway the
		# //// provider's own clearing account, where this hook has ERPNext add a bank account named after the gateway.
		if self.flags.laid_down_by_setup:
			return
		call_hook_method("payment_gateway_enabled", gateway="Stripe-" + self.gateway_name)
		if not self.flags.ignore_mandatory:
			self.validate_stripe_credentails()
		# //// Neoffice — keys typed in this form serve our page too: nothing else to fill in (api/stripe_setup.py).
		from payments.api.stripe_setup import pay_on_our_page

		pay_on_our_page(self)

	def validate_stripe_credentails(self):
		if self.publishable_key and self.secret_key:
			header = {
				"Authorization": "Bearer {}".format(
					self.get_password(fieldname="secret_key", raise_exception=False)
				)
			}
			try:
				make_get_request(url="https://api.stripe.com/v1/charges", headers=header)
			except Exception:
				frappe.throw(_("Seems Publishable Key or Secret Key is wrong !!!"))
			# //// Neoffice — upstream tries the secret key alone: a publishable key cut in the pasting was saved, and no card
			# //// could be typed on the page of payment any more.
			from payments.api.stripe_setup import refuses_publishable

			if refused := refuses_publishable(self.publishable_key):
				frappe.throw(refused)

	def validate_transaction_currency(self, currency):
		if currency not in self.supported_currencies:
			frappe.throw(
				_(
					"Please select another payment method. Stripe does not support transactions in currency '{0}'"
				).format(currency)
			)

	def validate_minimum_transaction_amount(self, currency, amount):
		if currency in self.currency_wise_minimum_charge_amount:
			if flt(amount) < self.currency_wise_minimum_charge_amount.get(currency, 0.0):
				frappe.throw(
					_("For currency {0}, the minimum transaction amount should be {1}").format(
						currency, self.currency_wise_minimum_charge_amount.get(currency, 0.0)
					)
				)

	# //// Neoffice — the address of our own page, whose payment is a Payment Intent: see the head of this file.
	def get_payment_url(self, **kwargs):
		from payments.integrations.stripe.payment_link import address_for

		return address_for(self.name, kwargs)  # //// Neoffice — see above
