# //// Neoffice — added file (no upstream equivalent). The fee a provider keeps on a payment: recorded from what the
# //// provider says, estimated at the merchant's rate when it says nothing, and never booked (api/provider_fees.py).
# Copyright (c) 2026, Neoffice and Contributors
# License: MIT. See LICENSE
"""What a payment costs the merchant: told by the provider, else computed at the rate of their contract."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.roles import as_role
from frappe.utils import add_to_date, now_datetime

from payments.api import provider_fees
from payments.tests.test_audit_guards_p2 import (
	PAYREXX_A,
	PAYREXX_HANDLE,
	PAYREXX_KEYS,
	STRIPE_A,
	WALLEE_OPEN,
	_WithIntents,
	hex_hmac,
)

SERIAL = "AUDITP2-N86"
FEE_FIELDS = ["provider_fee_known", "provider_fee", "provider_fee_currency", "provider_fee_reads"]


def delivery(status="confirmed", fee=17, reference="", **transaction) -> bytes:
	return json.dumps(
		{
			"transaction": {
				"id": 1,
				"uuid": f"auditp2-{frappe.generate_hash(length=12)}",
				"amount": 1000,
				"referenceId": reference,
				"status": status,
				"type": "E-Commerce",
				"payrexxFee": fee,
				"invoice": {"currency": "CHF"},
				**transaction,
			}
		}
	).encode()


def on_a_terminal(at=None, **transaction) -> bytes:
	"""A delivery of the terminal channel: no reference, the serial of the machine, the time with its offset."""
	from zoneinfo import ZoneInfo

	from frappe.utils.data import get_system_timezone

	local = (at or now_datetime()).replace(microsecond=0, tzinfo=ZoneInfo(get_system_timezone()))
	return delivery(type="POS-Terminal", posSerialNumber=SERIAL, time=local.isoformat(), **transaction)


class TheFeeOfAPayment(_WithIntents):
	def fee_of(self, intent: str):
		return frappe.db.get_value("Payment Intent", intent, FEE_FIELDS, as_dict=True)

	def payrexx_delivers(self, body: bytes) -> str:
		with patch("payments.api.webhook_payrexx._payrexx_provider_name", return_value=PAYREXX_A):
			answered = self.deliver(
				PAYREXX_HANDLE, body, {"X-Webhook-Signature": hex_hmac(body, PAYREXX_KEYS[PAYREXX_A])}
			)
		log = self.queued_log(answered)
		with as_role("Guest"):  # the provider's delivery has no session
			frappe.get_attr("payments.api.webhook_payrexx.process_event")(log)
		return log


class TestPayrexxTellsItsFee(TheFeeOfAPayment):
	def test_a_confirmed_payment_keeps_the_fee_of_its_delivery_and_books_nothing(self):
		intent = self.intent(PAYREXX_A, "payrexx_web")
		entries = frappe.db.count("GL Entry") if frappe.db.exists("DocType", "GL Entry") else 0
		self.payrexx_delivers(delivery(reference=intent))
		fee = self.fee_of(intent)
		self.assertEqual(
			(fee.provider_fee_known, fee.provider_fee, fee.provider_fee_currency), (1, 17, "CHF")
		)
		self.assertEqual(self.status_of(intent), "succeeded")
		if entries:
			self.assertEqual(frappe.db.count("GL Entry"), entries, "a fee is shown, never booked")

	def test_an_attempt_that_expired_costs_nothing(self):
		intent = self.intent(PAYREXX_A, "payrexx_web")
		with patch("payments.api.webhook_payrexx._gateway_status", return_value="requires_action"):
			self.payrexx_delivers(delivery("expired", reference=intent))
		self.assertEqual(self.fee_of(intent).provider_fee_known, 0)

	def test_a_delivery_that_tells_no_fee_leaves_it_unknown(self):
		intent = self.intent(PAYREXX_A, "payrexx_web")
		self.payrexx_delivers(delivery(reference=intent, fee=None))
		self.assertEqual(self.fee_of(intent).provider_fee_known, 0)

	def test_a_payment_saved_by_who_had_read_it_before_keeps_its_fee(self):
		intent = self.intent(PAYREXX_A, "payrexx_web")
		held = frappe.get_doc("Payment Intent", intent)
		provider_fees.record(intent, 17, "CHF")
		held.save(ignore_permissions=True)
		self.assertEqual(self.fee_of(intent).provider_fee, 17)


class TestALinkedTerminalTellsItsFeeAfterTheTill(TheFeeOfAPayment):
	def setUp(self):
		super().setUp()
		self.device = frappe.get_doc(
			{
				"doctype": "Payment Device",
				"device_label": SERIAL,
				"serial_number": SERIAL,
			}
		)
		self.device.flags.ignore_mandatory = True
		self.device.insert(ignore_permissions=True)
		frappe.db.commit()

	def tearDown(self):
		super().tearDown()
		frappe.db.delete("Payment Device", {"serial_number": SERIAL})
		frappe.db.commit()

	def settled(self, **values) -> str:
		return self.intent(
			PAYREXX_A,
			"payrexx_web",  # the provider of these tests is bound to the hosted page only
			**{"status": "succeeded", "completed_at": now_datetime(), "device": self.device.name, **values},
		)

	def on_the_terminal(self, **values) -> str:
		name = self.settled(**values)
		frappe.db.set_value("Payment Intent", name, "channel", "terminal", update_modified=False)
		frappe.db.commit()
		return name

	def test_the_payment_the_till_has_just_read_gets_the_fee(self):
		intent = self.on_the_terminal()
		log = self.payrexx_delivers(on_a_terminal())
		self.assertEqual(self.fee_of(intent).provider_fee, 17)
		self.assertEqual(
			frappe.db.get_value("Webhook Event Log", log, ["intent", "status"]), (intent, "Processed")
		)

	def test_two_payments_of_one_amount_at_one_moment_keep_their_estimate(self):
		both = [self.on_the_terminal(), self.on_the_terminal()]
		log = self.payrexx_delivers(on_a_terminal())
		self.assertEqual([self.fee_of(intent).provider_fee_known for intent in both], [0, 0])
		self.assertEqual(frappe.db.get_value("Webhook Event Log", log, "status"), "Skipped")

	def test_a_payment_of_another_moment_or_another_amount_is_not_this_one(self):
		earlier = self.on_the_terminal(completed_at=now_datetime() - timedelta(hours=1))
		dearer = self.on_the_terminal(amount=2000)
		self.payrexx_delivers(on_a_terminal())
		self.assertEqual([self.fee_of(i).provider_fee_known for i in (earlier, dearer)], [0, 0])

	def test_a_card_refused_just_before_gives_no_fee_to_the_payment_that_followed(self):
		intent = self.on_the_terminal()
		for ended in ("declined", "cancelled", "expired"):
			self.payrexx_delivers(on_a_terminal(status=ended, fee=99))
		self.assertEqual(self.fee_of(intent).provider_fee_known, 0)
		self.payrexx_delivers(on_a_terminal())
		self.assertEqual(self.fee_of(intent).provider_fee, 17)

	def test_the_deliveries_already_kept_are_read_back_by_the_patch(self):
		from payments.patches.v15_17.keep_the_fees_payrexx_already_told import execute

		intent, at = self.on_the_terminal(), now_datetime()
		frappe.get_doc(
			{
				"doctype": "Webhook Event Log",
				"event_id": f"payrexx_auditp2-{frappe.generate_hash(length=8)}_confirmed",
				"provider": PAYREXX_A,
				"event_type": "transaction.confirmed",
				"signature_valid": 1,
				"status": "Skipped",
				"raw_payload": on_a_terminal(at).decode(),
			}
		).insert(ignore_permissions=True)
		execute()
		self.assertEqual(self.fee_of(intent).provider_fee, 17)


class TestAProviderThatOnlyAnswersWhenAsked(TheFeeOfAPayment):
	def ask(self):
		"""One pass over the payments of these tests alone."""
		mine = provider_fees._payments_to_ask
		with patch.object(
			provider_fees,
			"_payments_to_ask",
			lambda drivers: [row for row in mine(drivers) if row.name in self.intents],
		):
			return provider_fees.read_missing_fees()

	def test_stripe_gives_it_on_the_balance_transaction_of_the_charge(self):
		intent = self.intent(STRIPE_A, status="succeeded", completed_at=now_datetime())
		paid = SimpleNamespace(
			latest_charge=SimpleNamespace(balance_transaction=SimpleNamespace(fee=29, currency="chf"))
		)
		with patch("stripe.PaymentIntent.retrieve", return_value=paid) as read:
			self.assertEqual(self.ask()["recorded"], 1)
		self.assertEqual(read.call_args.kwargs["expand"], ["latest_charge.balance_transaction"])
		fee = self.fee_of(intent)
		self.assertEqual(
			(fee.provider_fee_known, fee.provider_fee, fee.provider_fee_currency), (1, 29, "CHF")
		)

	def test_a_payment_not_settled_yet_is_asked_again_later_and_later(self):
		intent = self.intent(STRIPE_A, status="succeeded", completed_at=now_datetime())
		captured = SimpleNamespace(latest_charge=SimpleNamespace(balance_transaction=None))
		with patch("stripe.PaymentIntent.retrieve", return_value=captured) as read:
			self.ask()
			self.ask()
			self.assertEqual(read.call_count, 1, "not twice in the same hour")
			for reads, hours in ((1, 1), (3, 4)):
				frappe.db.set_value(
					"Payment Intent",
					intent,
					{
						"provider_fee_reads": reads,
						"provider_fee_read_at": add_to_date(now_datetime(), hours=-hours, minutes=-1),
					},
				)
				before = read.call_count
				self.ask()
				self.assertEqual(read.call_count, before + 1)
		self.assertEqual(self.fee_of(intent).provider_fee_known, 0)

	def test_a_provider_that_refuses_one_payment_does_not_stop_the_others(self):
		self.intent(STRIPE_A, status="succeeded", completed_at=now_datetime())
		self.intent(STRIPE_A, status="succeeded", completed_at=now_datetime())
		with patch("stripe.PaymentIntent.retrieve", side_effect=RuntimeError("unreachable")) as read:
			stats = self.ask()
		self.assertEqual((read.call_count, stats["errors"], stats["recorded"]), (2, 2, 0))

	def test_wallee_gives_it_once_the_payment_is_settled(self):
		from wallee.models import Transaction

		from payments.drivers.registry import resolve_driver

		driver = resolve_driver(WALLEE_OPEN, "terminal")
		for settled, told in (
			({}, None),
			({"total_applied_fees": 0.0, "total_settled_amount": 0.0}, None),
			({"total_applied_fees": 1.35, "total_settled_amount": 58.65}, (135, "CHF")),
		):
			transaction = Transaction(id=5, currency="CHF", **settled)
			service = SimpleNamespace(get_payment_transactions_id=lambda *_a, _tx=transaction: _tx)
			with (
				patch.object(type(driver), "_services", return_value=(service,)),
				patch("payments.drivers.wallee.provider.WalleeProvider.space_id", 1),
			):
				self.assertEqual(driver.read_fee("5"), told)


class TestTheFeesOfAPeriod(TheFeeOfAPayment):
	MODE = "_Test Auditp2 Card"

	def setUp(self):
		super().setUp()
		if not frappe.db.exists("DocType", "Mode of Payment"):
			self.skipTest("payments without ERPNext: no company, no mode of payment")
		self.company = frappe.get_all(
			"Company", filters={"default_currency": "CHF"}, pluck="name", limit=1
		) or frappe.get_all("Company", pluck="name", limit=1)
		self.company = self.company[0]
		self.currency = frappe.get_cached_value("Company", self.company, "default_currency")
		for mode, kind in ((self.MODE, "Bank"), (f"{self.MODE} Cash", "Cash")):
			if not frappe.db.exists("Mode of Payment", mode):
				frappe.get_doc({"doctype": "Mode of Payment", "mode_of_payment": mode, "type": kind}).insert()

	def payment(self, amount, name="AUDITP2-INV", **values) -> dict:
		return {
			"doctype": "Sales Invoice",
			"name": name,
			"amount": amount,
			"mode_of_payment": self.MODE,
			**values,
		}

	def paid_by(self, name="AUDITP2-INV", **values) -> str:
		"""A settled payment of an invoice, as the till links it at the sale."""
		doc = frappe.new_doc("Payment Intent")
		doc.update(
			{
				"status": "succeeded",
				"provider": PAYREXX_A,
				"channel": "payrexx_web",
				"amount": 1000,
				"currency": self.currency,
				"provider_intent_id": f"auditp2-{frappe.generate_hash(length=10)}",
				"reference_doctype": "Sales Invoice",
				"reference_name": name,
				**values,
			}
		)
		doc.flags.ignore_links = True
		doc.insert(ignore_permissions=True)
		return doc.name

	def fees(self, *payments):
		return [
			(row["fee"], row["how"]) for row in provider_fees.fees_of_payments(self.company, list(payments))
		]

	def test_nothing_is_said_without_a_fee_or_a_rate_and_cash_costs_nothing(self):
		self.assertEqual(
			self.fees(self.payment(100), self.payment(100, mode_of_payment=f"{self.MODE} Cash")),
			[(0.0, "unknown"), (0.0, "exact")],
		)

	def test_the_rate_of_the_contract_then_the_fee_itself_when_the_provider_gives_it(self):
		provider_fees.save_rate(self.company, self.MODE, 1.5, 0.1)
		self.assertEqual(self.fees(self.payment(10)), [(0.25, "estimated")])
		intent = self.paid_by()
		self.assertEqual(self.fees(self.payment(10)), [(0.25, "estimated")])
		provider_fees.record(intent, 17, self.currency)
		self.assertEqual(self.fees(self.payment(10)), [(0.17, "exact")])

	def test_a_payment_given_back_costs_nothing_and_takes_nothing_off(self):
		provider_fees.save_rate(self.company, self.MODE, 1.5)
		self.assertEqual(self.fees(self.payment(-10)), [(0.0, "exact")])

	def test_two_payments_of_one_invoice_never_share_a_fee(self):
		provider_fees.save_rate(self.company, self.MODE, 2)
		provider_fees.record(self.paid_by(), 17, self.currency)
		self.assertEqual(self.fees(self.payment(10), self.payment(10)), [(0.17, "exact"), (0.2, "estimated")])

	def test_two_payments_of_one_amount_are_told_apart_by_their_provider(self):
		provider_fees.record(self.paid_by(), 17, self.currency)
		provider_fees.record(self.paid_by(provider=STRIPE_A, channel="terminal"), 29, self.currency)
		self.assertEqual(
			self.fees(self.payment(10, provider=STRIPE_A), self.payment(10, provider=PAYREXX_A)),
			[(0.29, "exact"), (0.17, "exact")],
		)

	def test_a_payment_entry_is_found_by_the_number_the_provider_gave(self):
		intent = self.paid_by(name=None, reference_doctype=None)
		provider_fees.record(intent, 17, self.currency)
		number = frappe.db.get_value("Payment Intent", intent, "provider_intent_id")
		entry = {"doctype": "Payment Entry", "name": "AUDITP2-PE", "amount": 10, "mode_of_payment": None}
		self.assertEqual(self.fees({**entry, "reference_no": number}), [(0.17, "exact")])
		self.assertEqual(self.fees({**entry, "reference_no": intent}), [(0.17, "exact")])
		self.assertEqual(self.fees({**entry, "reference_no": "another"}), [(0.0, "unknown")])

	def test_who_keeps_the_accounts_sets_the_rate_and_who_sells_does_not(self):
		with as_role("head_accountant"):
			provider_fees.save_rate(self.company, self.MODE, 1.5)
			provider_fees.save_rate(self.company, self.MODE, 1.3)
		self.assertEqual(provider_fees.rates_of(self.company)[self.MODE].percent, 1.3)
		with as_role("sales_user"), self.assertRaises(frappe.PermissionError):
			provider_fees.save_rate(self.company, self.MODE, 9)

	def test_one_rate_for_a_mode_of_payment_and_never_the_whole_payment(self):
		provider_fees.save_rate(self.company, self.MODE, 1.5)
		again = frappe.get_doc(
			{
				"doctype": "Payment Fee Rate",
				"company": self.company,
				"mode_of_payment": self.MODE,
				"percent": 2,
			}
		)
		self.assertRaises(frappe.DuplicateEntryError, again.insert)
		self.assertRaises(frappe.ValidationError, provider_fees.save_rate, self.company, self.MODE, 100)
