# //// Neoffice — added file (no upstream equivalent). Every payment by Stripe goes through our own page: the link of an invoice or
# //// an order, the shop's cart, a course, a paid form (integrations/stripe/payment_link.py, conclusion.py, api.py), and the keys a
# //// site already has need nothing more (api/stripe_setup.pay_on_our_page).
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""A payment link of Stripe opens one payment on our page, at the amount that is owed, and what it paid is recorded once."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import frappe
from frappe.tests.held_commits import hold_commits
from frappe.tests.roles import as_role
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

from payments.api import intent_access, stripe_setup
from payments.integrations.stripe import api as shop_api
from payments.integrations.stripe import conclusion, payment_link, web_page
from payments.integrations.stripe.payment_link import link_of
from payments.patches.v15_20 import pay_stripe_links_on_our_page
from payments.templates.pages import stripe_checkout
from payments.tests.an_invoice import a_submitted_invoice
from payments.tests.test_a_deposit_is_paid_by_stripe_on_our_page import PROVIDER, SECRET, _StripeOnlineCase
from payments.tests.test_stripe_connects_in_one_gesture import ACCOUNT, OTHER, PK, SK

SETTINGS = "_T payment link"
GATEWAY = f"Stripe-{SETTINGS}"
PAID, PAGE = "succeeded", "/stripe/pay"


def the_keys(name: str = SETTINGS, publishable: str = PK, secret: str = SK):
	"""The merchant's keys, as a site that takes cards by Stripe already has them."""
	settings = frappe.new_doc("Stripe Settings")
	settings.update({"gateway_name": name, "publishable_key": publishable, "secret_key": secret})
	settings.flags.laid_down_by_setup = True
	return settings.insert(ignore_permissions=True)


def forget_the_keys() -> None:
	"""The settings and what they lay down, committed by the test before."""
	frappe.db.delete("Payment Gateway Account", {"payment_gateway": GATEWAY})
	frappe.db.delete("Payment Gateway", {"name": GATEWAY})
	frappe.db.delete("Stripe Settings", {"name": SETTINGS})
	frappe.db.delete("__Auth", {"doctype": "Stripe Settings", "name": SETTINGS})


class _ALinkCase(_StripeOnlineCase):
	"""What is played here commits, as it must (a return page is a GET): it is held, and none of it stays on the site."""

	@classmethod
	def setUpClass(cls):
		# Before the providers of the class, which commit too: `HeldCommits` holds after them, and only their removal was held
		cls.addClassCleanup(hold_commits().release)
		super().setUpClass()

	def setUp(self):
		super().setUp()
		forget_the_keys()
		the_keys()
		named = json.dumps({"stripe_settings": SETTINGS, "webhook_secret": SECRET})
		frappe.db.set_value("Payment Provider", PROVIDER, "credentials_json", named)
		frappe.db.commit()

	def a_request(self, amount: float | None = None):
		"""A payment request of an accountant on an invoice of 100, by Stripe."""
		found = a_submitted_invoice()
		if not found:
			self.skipTest("a mode of payment with an account, a customer and a service item are needed")
		self.invoice, mop = found
		frappe.db.commit()
		self.gateway_account = frappe.get_doc(
			{
				"doctype": "Payment Gateway Account",
				"payment_gateway": GATEWAY,
				"payment_account": mop.default_account,
				"currency": self.invoice.currency,
				"company": self.invoice.company,
			}
		).insert(ignore_permissions=True)
		with as_role("head_accountant"):
			request = frappe.get_doc(
				{
					"doctype": "Payment Request",
					"payment_request_type": "Inward",
					"payment_gateway_account": self.gateway_account.name,
					"payment_gateway": GATEWAY,
					"payment_account": mop.default_account,
					"payment_channel": "Email",
					"party_type": "Customer",
					"party": self.invoice.customer,
					"company": self.invoice.company,
					"currency": self.invoice.currency,
					"grand_total": amount or self.invoice.outstanding_amount,
					"email_to": "essais+link@neoemail.ch",
					"subject": f"Invoice {self.invoice.name}",
					"message": "Thank you",
					"mute_email": 1,
					"reference_doctype": "Sales Invoice",
					"reference_name": self.invoice.name,
				}
			).insert()
			# The flag, not the field, stops ERPNext from printing and mailing the request on submit
			# (the print view needs a web request that a test run does not have).
			request.flags.mute_email = True
			request.submit()
		frappe.db.commit()
		return request

	def an_order(self):
		"""An order of 100 of the same customer, submitted."""
		with as_role("sales_manager"):
			order = frappe.get_doc(
				{
					"doctype": "Sales Order",
					"company": self.invoice.company,
					"customer": self.invoice.customer,
					"delivery_date": frappe.utils.nowdate(),
					"items": [{"item_code": self.invoice.items[0].item_code, "qty": 1, "rate": 100}],
				}
			).insert()
			order.submit()
		return order

	def the_office_books(self, request, amount: float) -> None:
		"""A part of the same request received another way, at the counter or by a transfer."""
		with as_role("head_accountant"):
			entry = frappe.get_doc("Payment Request", request.name).create_payment_entry(submit=False)
			entry.paid_amount = entry.received_amount = amount
			entry.references[0].allocated_amount = amount
			entry.insert()
			entry.submit()
		frappe.db.commit()

	def open(self, url: str):
		"""Whoever holds the link opens it: the path she is sent to, or the page that tells her why not."""
		with as_role("Guest"):
			frappe.local.form_dict = frappe._dict(parse_qsl(urlsplit(url).query))
			context = frappe._dict()
			try:
				stripe_checkout.get_context(context)
			except frappe.Redirect:
				self.sent_to = frappe.local.flags.redirect_location
				return urlsplit(self.sent_to).path
		return context.view

	def payments_of(self, request, **filters):
		return frappe.get_all(
			"Payment Intent",
			filters={"reference_name": request.name, **filters},
			fields=["name", "status", "amount"],
			order_by="creation asc",
		)

	def pays(self, request) -> str:
		"""She pays on our page: the payment is done at Stripe, and this site knows nothing of it yet."""
		self.assertEqual(self.open(link_of(request.name)), PAGE)
		(payment,) = self.payments_of(request, status="requires_action")
		self.at_stripe(payment.name).status = "succeeded"
		return payment.name

	def entries(self):
		return frappe.get_all(
			"Payment Entry Reference",
			filters={"reference_name": self.invoice.name, "docstatus": 1},
			pluck="allocated_amount",
		)

	def owed(self) -> float:
		return flt(frappe.db.get_value("Sales Invoice", self.invoice.name, "outstanding_amount"))


class TestTheLinkOfARequest(_ALinkCase):
	def test_the_request_gives_a_link_that_names_nobody(self):
		request = self.a_request()
		url = request.get_payment_url()
		self.assertEqual(urlsplit(url).path, "/stripe_checkout")
		self.assertNotIn("neoemail", url)
		self.assertEqual(self.payments_of(request), [], "a link that is only written opens nothing")

	def test_opened_twice_it_is_one_payment(self):
		request = self.a_request()
		for _visit in range(2):
			self.assertEqual(self.open(link_of(request.name)), PAGE)
		(payment,) = self.payments_of(request)
		self.assertEqual(payment.amount, round(request.grand_total * 100))

	def test_opened_twice_at_once_the_second_waits_before_it_reads_anything(self):
		"""What it read before the lock was the database without the payment of the first: it opened another. Two processes
		opened one link on 2026-12-28 and made two payments; the class of the document is read in a worker that never opened one."""
		request = self.a_request()
		frappe.controllers[frappe.local.site].pop("Payment Request", None)
		db, said = frappe.local.db, []
		real = db.sql

		def sql(query, *args, **kwargs):
			said.append(str(query).strip().lower())
			return real(query, *args, **kwargs)

		with patch.object(db, "sql", sql):
			self.assertEqual(payment_link.locked(request.name).name, request.name)
		read = [query for query in said if query.startswith("select")]
		self.assertIn("for update", read[0], said[:4])

	def test_the_page_says_who_is_paid_and_for_what(self):
		request = self.a_request()
		self.open(link_of(request.name))
		(payment,) = self.payments_of(request)
		page = self.visit("pay", payment.name)
		self.assertEqual((page.payee, page.purpose), (request.company, request.subject))

	def test_a_link_already_sent_still_opens_the_payment(self):
		"""Upstream's address: the amount, the payer and the gateway in it."""
		request = self.a_request()
		sent = {
			"amount": request.grand_total,
			"title": request.company,
			"description": request.subject,
			"reference_doctype": "Payment Request",
			"reference_docname": request.name,
			"payer_email": request.email_to,
			"payer_name": "x",
			"order_id": request.name,
			"currency": request.currency,
			"payment_gateway": GATEWAY,
		}
		self.assertEqual(self.open(f"/stripe_checkout?{frappe.utils.urlencode(sent)}"), PAGE)
		for wrong in ({"payer_email": "somebody@example.com"}, {"amount": 1}, {"payer_email": ""}):
			with self.subTest(**wrong):
				view = self.open(f"/stripe_checkout?{frappe.utils.urlencode({**sent, **wrong})}")
				self.assertEqual(view["text"], "This payment link is not valid.")

	def test_the_links_sent_before_are_opened_a_few_times_a_minute(self):
		"""What they carry can be guessed: a number, an amount, an address."""
		request = self.a_request()
		asked = {
			"payer_email": request.owner,
			"amount": str(request.grand_total),
			"currency": request.currency,
		}
		self.assertFalse(payment_link._is_an_old_link(request.name, asked), "it was sent to somebody else")
		asked["payer_email"] = request.email_to
		saved = {key: getattr(frappe.local, key, None) for key in ("request", "request_ip", "form_dict")}
		self.addCleanup(lambda: [setattr(frappe.local, *kept) for kept in saved.items()])
		frappe.local.request = SimpleNamespace(method="GET")
		frappe.local.request_ip = f"203.0.113.{frappe.generate_hash(length=8)}"
		frappe.local.form_dict = frappe._dict()
		for _time in range(payment_link._OLD_LINKS_PER_MINUTE):
			self.assertTrue(payment_link._is_an_old_link(request.name, asked))
		with self.assertRaises(frappe.RateLimitExceededError):
			payment_link._is_an_old_link(request.name, asked)

	def test_nobody_opens_a_payment_with_a_name_alone(self):
		request = self.a_request()
		for query in (
			f"payment_request={request.name}",
			f"payment_request={request.name}&access_token=wrong",
			"payment_request=ACC-PRQ-NOT-THERE&access_token=wrong",
			"",
		):
			with self.subTest(query=query):
				self.assertEqual(
					self.open(f"/stripe_checkout?{query}")["text"], "This payment link is not valid."
				)
		self.assertEqual(self.payments_of(request), [])

	def a_new_key(self) -> None:
		"""The encryption key of the site is changed: the tokens it makes are others from now on."""
		self.enterContext(patch.object(intent_access, "_signing_key", return_value=b"another key"))

	def test_a_link_sent_before_the_site_changed_its_key_still_opens_the_payment(self):
		"""Sent again, the request sends the same address: it answered « not valid » for good."""
		request = self.a_request()
		sent = frappe.db.get_value("Payment Request", request.name, "payment_url")
		self.assertEqual(sent, link_of(request.name))
		self.a_new_key()
		self.assertNotEqual(sent, link_of(request.name))
		for url in (sent, link_of(request.name)):
			self.assertEqual(self.open(url), PAGE)
		self.assertEqual(len(self.payments_of(request)), 1)

	def test_a_token_of_the_former_key_opens_only_the_request_that_was_sent_with_it(self):
		request = self.a_request()
		sent, another = link_of(request.name), link_of("ACC-PRQ-ANOTHER")
		former, of_another = (dict(parse_qsl(urlsplit(url).query))["access_token"] for url in (sent, another))
		self.a_new_key()
		for kept, token in (
			(sent, of_another),  # the token of another request
			(another, of_another),  # an address that names another request
			("", former),  # a request that keeps no address
			(None, former),
			(f"https://pay.example.com/page?payment_request={request.name}&access_token={former}", former),
			(
				f"https://site.example.com/stripe_checkout?payment_request={request.name}&access_token=",
				former,
			),
		):
			with self.subTest(kept=kept, token=token):
				frappe.db.set_value("Payment Request", request.name, "payment_url", kept)
				frappe.db.commit()
				view = self.open(f"/stripe_checkout?payment_request={request.name}&access_token={token}")
				self.assertEqual(view["text"], "This payment link is not valid.")
		self.assertEqual(self.payments_of(request), [])

	def test_a_request_that_is_closed_opens_nothing_and_its_page_takes_no_card(self):
		request = self.a_request()
		self.open(link_of(request.name))
		(payment,) = self.payments_of(request)
		with as_role("head_accountant"):
			frappe.get_doc("Payment Request", request.name).cancel()
		frappe.db.commit()
		self.assertEqual(self.open(link_of(request.name))["text"], "This payment request is closed.")
		self.assertEqual(self.visit("pay", payment.name), "/stripe/success")
		self.assertEqual(self.at_stripe(payment.name).status, "requires_payment_method")
		self.visit("success", payment.name)
		self.assertEqual(self.at_stripe(payment.name).status, "canceled")
		view = self.visit("success", payment.name).view
		self.assertEqual(view["text"], "This payment request is closed.", "she is not asked to pay again")

	def test_the_page_opened_before_a_part_was_received_takes_no_card(self):
		"""It would charge 100 where 60 are left, and 60 would be booked: the rest was on nobody's account."""
		request = self.a_request()
		self.open(link_of(request.name))
		(payment,) = self.payments_of(request)
		self.the_office_books(request, 40)
		self.assertEqual(self.visit("pay", payment.name), "/stripe/success")
		opened = self.open(link_of(request.name))
		self.assertEqual(opened, PAGE, opened)
		self.assertEqual(self.at_stripe(payment.name).status, "canceled")
		self.assertEqual(
			[(p.status, p.amount) for p in self.payments_of(request)],
			[("canceled", payment.amount), ("requires_action", payment.amount - 4000)],
		)

	def test_an_order_that_was_invoiced_is_paid_on_its_invoice(self):
		"""ERPNext books no payment on it any more: the card was charged and the money booked nowhere."""
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

		request = self.a_request()
		order = self.an_order()
		asked = {
			"reference_doctype": "Sales Order",
			"reference_name": order.name,
			"grand_total": order.rounded_total or order.grand_total,
		}
		frappe.db.set_value("Payment Request", request.name, asked)
		frappe.db.commit()
		self.assertEqual(self.open(link_of(request.name)), PAGE)
		with as_role("head_accountant"):
			invoice = make_sales_invoice(order.name)
			invoice.insert()
			invoice.submit()
		frappe.db.commit()
		self.assertIn("is on its invoice", self.open(link_of(request.name))["text"])

	def test_an_invoice_paid_in_part_since_is_not_asked_whole(self):
		"""The money would come for more than is owed, and could not be booked."""
		request = self.a_request()
		frappe.db.set_value(
			"Sales Invoice", self.invoice.name, "outstanding_amount", 40, update_modified=False
		)
		frappe.db.commit()
		self.assertIn("ask for a new payment link", self.open(link_of(request.name))["text"])

	def test_a_payment_of_another_amount_left_open_is_closed_first(self):
		request = self.a_request()
		self.open(link_of(request.name))
		(first,) = self.payments_of(request)
		frappe.db.set_value("Payment Intent", first.name, "amount", 5, update_modified=False)
		frappe.db.commit()
		self.assertEqual(self.open(link_of(request.name)), PAGE)
		self.assertEqual(self.at_stripe(first.name).status, "canceled")
		self.assertEqual([p.status for p in self.payments_of(request)], ["canceled", "requires_action"])

	def test_a_payment_being_confirmed_is_not_paid_a_second_time(self):
		request = self.a_request()
		payment = self.pays(request)
		self.at_stripe(payment).status = "processing"
		frappe.db.set_value("Payment Intent", payment, "status", "processing", update_modified=False)
		frappe.db.commit()
		self.assertEqual(self.open(link_of(request.name)), "/stripe/success")
		self.assertEqual(len(self.payments_of(request)), 1)

	def test_a_channel_switched_off_takes_nothing(self):
		request = self.a_request()
		binding = {"provider": PROVIDER, "channel": "stripe_web"}
		frappe.db.set_value("Provider Channel Settings", binding, "enabled", 0)
		frappe.db.commit()
		try:
			self.assertEqual(
				self.open(link_of(request.name))["text"], "Card payment is not available right now."
			)
		finally:
			frappe.db.set_value("Provider Channel Settings", binding, "enabled", 1)
			frappe.db.commit()  # the provider is the class's, not this test's

	def test_a_subscription_is_refused_when_its_link_is_asked(self):
		request = self.a_request()
		frappe.db.set_value("Payment Request", request.name, "is_a_subscription", 1)
		with self.assertRaises(frappe.ValidationError):
			request.get_payment_url()


class TestWhatItPaidIsRecorded(_ALinkCase):
	def test_the_return_page_books_the_invoice_once(self):
		request = self.a_request()
		payment = self.pays(request)
		for _visit in range(2):
			page = self.visit("success", payment)
			self.assertEqual(page.view["kind"], "success")
		self.assertEqual(frappe.db.get_value("Payment Request", request.name, "status"), "Paid")
		self.assertEqual((self.owed(), len(self.entries())), (0, 1))
		self.assertEqual(self.open(link_of(request.name))["text"], "This has already been paid.")

	def test_the_event_books_it_for_a_tab_that_was_closed(self):
		request = self.a_request()
		payment = self.pays(request)
		self.stripe_says(payment, "payment_intent.succeeded")
		self.stripe_says(payment, "payment_intent.succeeded")
		self.assertEqual((self.owed(), len(self.entries())), (0, 1))

	def test_what_failed_is_undone_said_and_done_again_by_the_sweep(self):
		request = self.a_request()
		payment = self.pays(request)
		frappe.cache.delete_value(f"stripe_not_concluded:{payment}")
		title = "Stripe: a payment arrived and could not be concluded"
		before = frappe.db.count("Error Log", {"method": title})
		with patch(
			"erpnext.accounts.doctype.payment_request.payment_request.PaymentRequest.create_payment_entry",
			side_effect=frappe.ValidationError("no fiscal year"),
		):
			page = self.visit("success", payment)
			self.visit("success", payment)
		self.assertEqual(page.view["kind"], "unconfirmed", "the money is there and nothing is recorded")
		self.assertIsNone(page.view["secondary"], "nobody is asked to pay a second time")
		self.assertEqual(frappe.db.count("Error Log", {"method": title}), before + 1, "said once an hour")
		self.assertEqual(len(self.entries()), 0)
		web_page.read_open_payments()
		self.assertEqual((self.owed(), len(self.entries())), (0, 1))

	def left_to_the_office(self, request, payment: str, paid_by_others: float) -> None:
		"""The money of this payment is kept, whoever paid is told to write, and the office is told once."""
		title = "Stripe: a payment to give back or to book by hand"
		before = frappe.db.count("Error Log", {"method": title})
		with as_role("accountant") as accountant:
			pass
		with patch("payments.api.reconciliation._accountants_of", return_value=[accountant]) as told:
			for _visit in range(2):
				view = self.visit("success", payment).view
				self.assertEqual(
					(view["kind"], view["detail"]),
					("error", "The amount asked for changed while you were paying."),
				)
			self.stripe_says(payment, "payment_intent.succeeded")
			web_page.read_open_payments()
		told.assert_called_once_with(self.invoice.company)
		self.assertEqual(frappe.db.count("Error Log", {"method": title}), before + 1)
		notes = {"document_type": "Payment Request", "document_name": request.name, "type": "Alert"}
		self.assertEqual(frappe.db.count("Notification Log", notes), 1)
		self.assertEqual(
			self.entries(), [paid_by_others], "nothing is booked for another amount than the one received"
		)

	def test_a_part_received_while_the_card_was_confirmed_is_not_guessed(self):
		request = self.a_request()
		payment = self.pays(request)
		self.the_office_books(request, 40)
		self.left_to_the_office(request, payment, 40)
		self.assertEqual(self.owed(), flt(request.grand_total) - 40)
		self.assertEqual(self.open(link_of(request.name)), "/stripe/success", "nobody pays a second time")

	def test_a_request_paid_another_way_while_the_card_was_confirmed_is_said(self):
		"""The second payment was stamped as recorded: 100 kept, and not a word anywhere."""
		request = self.a_request()
		payment = self.pays(request)
		self.the_office_books(request, request.grand_total)
		self.left_to_the_office(request, payment, request.grand_total)

	def test_a_site_whose_shop_is_off_books_it_too(self):
		"""The shop's hook on a request answers nothing there: the money came and the invoice stayed to pay."""
		request = self.a_request()
		payment = self.pays(request)
		with patch(f"{type(request).__module__}.{type(request).__name__}.on_payment_authorized", create=True):
			self.visit("success", payment)
		self.assertEqual((self.owed(), len(self.entries())), (0, 1))

	def test_whoever_paid_goes_on_to_the_page_the_merchant_asks_for(self):
		request = self.a_request()
		frappe.db.set_value("Stripe Settings", SETTINGS, "redirect_url", "/thanks")
		payment = self.pays(request)
		self.assertEqual(self.visit("success", payment), "/thanks")
		self.assertEqual(self.owed(), 0)

	def test_left_unpaid_the_way_back_is_the_link_and_not_a_cart(self):
		request = self.a_request()
		self.open(link_of(request.name))
		(payment,) = self.payments_of(request)
		self.at_stripe(payment.name).status = "canceled"
		view = self.visit("success", payment.name).view
		self.assertEqual((view["kind"], view["primary"]["url"]), ("canceled", link_of(request.name)))


class TestAnyOtherDocument(_ALinkCase):
	"""A course, a paid form: a To Do stands for it, whose controller is told as theirs is."""

	def setUp(self):
		super().setUp()
		self.document = frappe.get_doc({"doctype": "ToDo", "description": "_T a course"}).insert(
			ignore_permissions=True
		)
		self.told = []

	def asked_by(self, role: str):
		with as_role(role) as user:
			self.payer = frappe.session.user
			url = frappe.get_doc("Stripe Settings", SETTINGS).get_payment_url(
				amount=19.90,
				title="Payment for a course",
				description="A course",
				reference_doctype="ToDo",
				reference_docname=self.document.name,
				payer_email=user,
				payer_name="x",
				currency="CHF",
				payment_gateway=GATEWAY,
				redirect_to="/courses/one",
				payment="LMS-PAY-1",
			)
		frappe.db.commit()
		self.assertEqual(urlsplit(url).path, PAGE)
		(payment,) = self.payments_of(self.document)
		self.assertEqual(payment.amount, 1990)
		self.at_stripe(payment.name).status = "succeeded"
		return payment.name

	def being_told(self, answer=None):
		def on_payment_authorized(_document, status):
			self.told.append((status, frappe.session.user, frappe.flags.data))
			return answer

		return patch(
			"frappe.desk.doctype.todo.todo.ToDo.on_payment_authorized", on_payment_authorized, create=True
		)

	def test_its_document_is_told_once_as_whoever_paid(self):
		payment = self.asked_by("portal_customer")
		with self.being_told():
			self.stripe_says(payment, "payment_intent.succeeded")
			self.assertEqual(len(self.told), 1)
			self.assertEqual(self.visit("success", payment), "/courses/one")
		((status, account, data),) = self.told
		self.assertEqual((status, account), ("Completed", self.payer))
		self.assertEqual((data.payment, data.payment_gateway), ("LMS-PAY-1", GATEWAY))
		self.assertEqual(data.stripe_token_id, self.at_stripe(payment).id)
		self.assertIsNone(frappe.flags.data)

	def test_its_own_page_comes_before_the_one_it_asked_for(self):
		payment = self.asked_by("Guest")
		with self.being_told("/courses/one/lesson"):
			self.assertEqual(self.visit("success", payment), "/courses/one/lesson")


class TestTheShopsCart(_ALinkCase):
	def a_cart(self):
		request = self.a_request()
		self.told = []

		def handle_payment_success(payment_request_id):
			self.told.append((payment_request_id, frappe.session.user))
			if self.shop_says["status"] == "success":
				frappe.db.set_value("Payment Request", payment_request_id, "status", self.leaves_it)
			return self.shop_says

		self.leaves_it = "Paid"
		self.shop_says = {"status": "success", "redirect_to": "/thank-you?sales_order=SO-1"}
		self.enterContext(patch.object(shop_api, "_is_a_carts", return_value=True))
		self.enterContext(
			patch.dict(
				sys.modules,
				{
					"webshop.controllers.payment_handler": SimpleNamespace(
						handle_payment_success=handle_payment_success
					)
				},
			)
		)
		return request

	def pressed(self, request):
		"""The buyer presses « Pay »: the request is hers, which `require_own_request` has its own tests for."""
		with patch.object(shop_api, "require_own_request"), as_role("Guest"):
			return shop_api.create_web_transaction(request.name)

	def test_pay_goes_to_our_page_and_the_order_is_made_once_paid(self):
		request = self.a_cart()
		answer = self.pressed(request)
		self.assertEqual((answer["status"], urlsplit(answer["redirect_url"]).path), ("success", PAGE))
		self.assertEqual(self.pressed(request)["redirect_url"], answer["redirect_url"], "pressed twice")
		(payment,) = self.payments_of(request)
		self.at_stripe(payment.name).status = "succeeded"
		self.assertEqual(self.visit("success", payment.name), "/thank-you")
		self.stripe_says(payment.name, "payment_intent.succeeded")
		self.assertEqual(self.told, [(request.name, "Administrator")])
		self.assertEqual(len(self.entries()), 0, "the shop books its own order")

	def test_an_order_that_could_not_be_made_is_tried_again(self):
		request = self.a_cart()
		self.pressed(request)
		(payment,) = self.payments_of(request)
		self.at_stripe(payment.name).status = "succeeded"
		done, self.shop_says = self.shop_says, {"status": "error", "message": "out of stock"}
		self.assertEqual(self.visit("success", payment.name).view["kind"], "unconfirmed")
		self.shop_says = done
		web_page.read_open_payments()
		self.assertEqual(self.visit("success", payment.name), "/thank-you")
		self.assertEqual(len(self.told), 2)

	def test_a_cart_that_changed_is_left_to_the_office_as_the_shop_noted_it(self):
		"""What the shop wrote on the request was undone with the rest: nothing said why the order was never made."""
		request = self.a_cart()
		self.pressed(request)
		(payment,) = self.payments_of(request)
		self.at_stripe(payment.name).status = "succeeded"

		def handle_payment_success(payment_request_id):
			frappe.db.set_value("Payment Request", payment_request_id, "status", "Partially Paid")
			self.told.append(payment_request_id)
			return {"status": "error", "message": "The cart changed."}

		sys.modules["webshop.controllers.payment_handler"].handle_payment_success = handle_payment_success
		view = self.visit("success", payment.name).view
		self.assertEqual((view["kind"], view["detail"]), ("error", "The cart changed."))
		web_page.read_open_payments()
		self.assertEqual(self.told, [request.name], "told once, tried no more")
		self.assertEqual(frappe.db.get_value("Payment Request", request.name, "status"), "Partially Paid")

	def test_a_tab_left_open_takes_no_card_once_the_cart_was_paid_in_another(self):
		"""Found on screen on 2026-12-28: the order made and paid, the page of an earlier click still asked CHF 26.90."""
		request = self.a_cart()
		self.pressed(request)
		(payment,) = self.payments_of(request)
		# What the shop does with the other requests of a cart when its order is made (`pending_order.move_request_to`)
		followed = {
			"docstatus": 0,
			"status": "Draft",
			"reference_doctype": "Sales Order",
			"reference_name": self.an_order().name,
		}
		frappe.db.set_value("Payment Request", request.name, followed)
		other = frappe.copy_doc(frappe.get_doc("Payment Request", request.name))
		other.flags.ignore_validate = other.flags.ignore_links = True
		other.insert(ignore_permissions=True)
		other.db_set({"status": "Paid", "docstatus": 1})
		frappe.db.commit()
		self.assertEqual(self.visit("pay", payment.name), "/stripe/success")
		view = self.visit("success", payment.name).view
		self.assertEqual(self.at_stripe(payment.name).status, "canceled")
		self.assertEqual(view["text"], "This has already been paid.", "nor asked to pay again")

	def test_a_cart_paid_twice_at_once_is_said_to_the_office(self):
		"""The shop answers « already processed » and books nothing: the second payment was thanked for, and kept in silence."""
		request = self.a_cart()
		self.pressed(request)
		(payment,) = self.payments_of(request)
		self.at_stripe(payment.name).status = "succeeded"
		self.leaves_it = "Draft"
		with patch.object(conclusion, "_tell_the_office") as told:
			view = self.visit("success", payment.name).view
			web_page.read_open_payments()
		self.assertEqual((view["kind"], view["detail"]), ("error", "This has already been paid."))
		self.assertEqual(told.call_count, 1)
		self.assertEqual(len(self.told), 1, "told once, tried no more")

	def test_a_request_that_is_no_carts_is_paid_by_its_link(self):
		"""Opened as a cart, the payment of an invoice was handed to the shop, which had no order to make: booked nowhere."""
		request = self.a_request()
		self.assertEqual(self.pressed(request), {"status": "success", "redirect_url": link_of(request.name)})
		self.assertEqual(self.payments_of(request), [])
		on = {"Quotation": True, "Sales Invoice": False}
		for doctype, is_a_cart in on.items():
			row = frappe._dict(reference_doctype=doctype, reference_name="X")
			self.assertIs(shop_api._is_a_carts(row), is_a_cart)
		for docstatus, is_a_cart in {0: True, 1: False, 2: False}.items():
			row = frappe._dict(reference_doctype="Sales Order", reference_name="X")
			with patch.object(frappe.db, "get_value", return_value=docstatus):
				self.assertIs(shop_api._is_a_carts(row), is_a_cart)

	def test_a_request_that_is_closed_is_refused_in_words(self):
		request = self.a_cart()
		frappe.db.set_value("Payment Request", request.name, "status", "Paid")
		answer = self.pressed(request)
		self.assertEqual((answer["status"], self.payments_of(request)), ("error", []))
		self.assertTrue(answer["message"])

	def test_a_stranger_opens_nothing_on_a_request_that_is_not_hers(self):
		request = self.a_cart()
		with as_role("Guest"), self.assertRaises(frappe.PermissionError):
			shop_api.create_web_transaction(request.name)


class TestTheKeysAreEnough(FrappeTestCase):
	"""One place for the keys: whoever has them there pays on our page, with nothing else to fill in."""

	def setUp(self):
		self.enterContext(patch.object(frappe.db, "commit"))
		self.addCleanup(frappe.db.rollback)
		frappe.set_user("Administrator")  # the scene only
		frappe.db.delete("Provider Channel Settings", {"channel": "stripe_web"})
		frappe.db.delete("Payment Provider", {"driver_class": ["like", "payments.drivers.stripe.%"]})
		frappe.db.delete("Stripe Settings")

	def a_provider(self, name="reader", enabled=1, **credentials):
		return frappe.get_doc(
			{
				"doctype": "Payment Provider",
				"provider_name": name,
				"display_label": name,
				"driver_class": "payments.drivers.stripe.terminal_driver.StripeTerminalDriver",
				"mode": "test",
				"enabled": enabled,
				"credentials_json": json.dumps(credentials),
			}
		).insert(ignore_permissions=True)

	def channels(self):
		return frappe.get_all(
			"Provider Channel Settings",
			filters={"channel": "stripe_web"},
			fields=["provider", "enabled"],
			order_by="creation asc",
		)

	def works_through(self, settings: str) -> str | None:
		from payments.drivers.registry import resolve_driver

		provider = stripe_setup.provider_of(settings)
		return provider and resolve_driver(provider, "stripe_web").provider.secret_key

	def test_a_site_that_already_takes_cards_has_nothing_to_do(self):
		the_keys("_T shop")
		for _time in range(2):
			pay_stripe_links_on_our_page.execute()
		self.assertEqual([(row.provider, row.enabled) for row in self.channels()], [("stripe", 1)])
		self.assertEqual(self.works_through("_T shop"), SK)
		self.assertNotIn(SK, frappe.db.get_value("Payment Provider", "stripe", "credentials_json"))

	def test_keys_typed_in_the_form_serve_our_page(self):
		settings = frappe.new_doc("Stripe Settings")
		settings.update({"gateway_name": "_T typed", "publishable_key": PK, "secret_key": SK})
		with (
			patch.object(type(settings), "validate_stripe_credentails"),
			patch("payments.payment_gateways.doctype.stripe_settings.stripe_settings.call_hook_method"),
			as_role("client_admin"),
		):
			settings.insert(ignore_permissions=True)
		self.assertEqual(self.works_through("_T typed"), SK)

	def test_a_reader_on_the_same_keys_keeps_its_provider(self):
		self.a_provider(secret_key=SK, webhook_secret="whsec_1")
		the_keys("_T shop")
		pay_stripe_links_on_our_page.execute()
		(row,) = self.channels()
		self.assertEqual(row.provider, "reader")
		provider = frappe.get_doc("Payment Provider", "reader")
		self.assertEqual(provider.get_credentials()["stripe_settings"], "_T shop")

	def test_two_accounts_stay_two(self):
		self.a_provider("stripe", secret_key=f"sk_test_{OTHER}sec")
		the_keys("_T one")
		the_keys("_T two", f"pk_test_{OTHER}pub", f"sk_test_{OTHER}another")
		pay_stripe_links_on_our_page.execute()
		self.assertEqual(self.works_through("_T one"), SK)
		self.assertEqual(self.works_through("_T two"), f"sk_test_{OTHER}another")
		own = frappe.get_doc("Payment Provider", "stripe").get_credentials()
		self.assertEqual(own, {"secret_key": f"sk_test_{OTHER}sec"}, "the reader's keys are not touched")

	def test_what_somebody_switched_off_stays_off(self):
		the_keys("_T shop")
		pay_stripe_links_on_our_page.execute()
		frappe.db.set_value("Provider Channel Settings", {"provider": "stripe"}, "enabled", 0)
		pay_stripe_links_on_our_page.execute()
		self.assertEqual([row.enabled for row in self.channels()], [0])
		frappe.db.set_value("Payment Provider", "stripe", "enabled", 0)
		pay_stripe_links_on_our_page.execute()
		self.assertEqual(len(self.channels()), 1)

	def test_a_provider_nobody_can_read_does_not_stop_the_update(self):
		self.a_provider("broken", enabled=0)
		frappe.db.set_value("Payment Provider", "broken", "credentials_json", "{not json")
		the_keys("_T shop")
		pay_stripe_links_on_our_page.execute()
		self.assertEqual(self.works_through("_T shop"), SK)

	def test_keys_that_cannot_work_lay_nothing_down(self):
		the_keys("_T half", PK, f"sk_live_{ACCOUNT}sec")
		pay_stripe_links_on_our_page.execute()
		self.assertEqual(self.channels(), [])
