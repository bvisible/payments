# //// Neoffice — added file (no upstream equivalent). Unit tests for the Payrexx web
# //// and terminal drivers with the client stubbed: the HTTP layer is the standalone
# //// `payrexx` library's job and is tested there against a live account, so these
# //// only cover what this app owns — the request built from an IntentRequest, the FSM
# //// status derived, and that a transport failure reads as *unknown*, never as a
# //// clean rejection.
# //// Commits: 4c05756 2026-08-11 "feat(payrexx): add Payrexx as a third payment provider"
# ////          ac59479 2026-08-11 "fix(payrexx): read the terminal serial from the right Payment Device field"
# Copyright (c) 2026, Neoffice and Contributors
# License: MIT. See LICENSE
"""Unit tests for the Payrexx drivers.

The HTTP layer is the ``payrexx`` library's job and is tested there against a live
account. These tests stub the client and check what this app is responsible for:

- the request the driver builds from an ``IntentRequest``
- the FSM status it derives from a Payrexx status
- that a transport failure is reported as *unknown*, never as a clean rejection
- that a statuses with no FSM equivalent does **not** move the Payment Intent
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from payments.drivers.base import IntentRequest
from payments.drivers.payrexx._common import NEEDS_HUMAN, map_status
from payments.drivers.payrexx.terminal_driver import PayrexxTerminalDriver
from payments.drivers.payrexx.web_driver import PayrexxWebDriver

PROVIDER_NAME = "payrexx_test_unit"
WEB_CHANNEL = "payrexx_web"
TERMINAL_CHANNEL = "terminal"
DEVICE_LABEL = "Payrexx Terminal (unit-tests)"
SERIAL = "SN-N86-UNIT"


def _ensure_fixtures() -> None:
	if not frappe.db.exists("Payment Provider", PROVIDER_NAME):
		frappe.get_doc(
			{
				"doctype": "Payment Provider",
				"provider_name": PROVIDER_NAME,
				"display_label": "Payrexx (unit-tests)",
				"enabled": 1,
				"mode": "test",
				"driver_class": "payments.drivers.payrexx.web_driver.PayrexxWebDriver",
				"credentials_json": json.dumps(
					{
						"instance": "demo",
						"api_secret": "unit_secret",
						"pos_api_secret": "unit_pos_secret",
						"webhook_signing_key": "unit_signing_key",
					}
				),
			}
		).insert(ignore_permissions=True)

	for code, label, ui_kind in (
		(WEB_CHANNEL, "Payrexx Web Checkout", "redirect"),
		(TERMINAL_CHANNEL, "POS Terminal", "card_present_modal"),
	):
		if not frappe.db.exists("Payment Channel", code):
			frappe.get_doc(
				{
					"doctype": "Payment Channel",
					"channel_code": code,
					"display_label": label,
					"ui_kind": ui_kind,
					"capabilities_json": json.dumps({"supports_refund": True}),
				}
			).insert(ignore_permissions=True)

		if not frappe.db.get_value(
			"Provider Channel Settings", {"provider": PROVIDER_NAME, "channel": code}, "name"
		):
			frappe.get_doc(
				{
					"doctype": "Provider Channel Settings",
					"provider": PROVIDER_NAME,
					"channel": code,
					"enabled": 1,
				}
			).insert(ignore_permissions=True)

	# Payment Device is autonamed from a naming series, so it is looked up by its
	# label rather than by a fixed name.
	if not frappe.db.exists("Payment Device", {"device_label": DEVICE_LABEL}):
		binding = frappe.db.get_value(
			"Provider Channel Settings",
			{"provider": PROVIDER_NAME, "channel": TERMINAL_CHANNEL},
			"name",
		)
		frappe.get_doc(
			{
				"doctype": "Payment Device",
				"device_label": DEVICE_LABEL,
				"provider_channel_settings": binding,
				"serial_number": SERIAL,
				"provider_device_id": SERIAL,
				"enabled": 1,
			}
		).insert(ignore_permissions=True)


def _device_name() -> str:
	"""The autonamed Payment Device record name for our fixture."""
	return frappe.db.get_value("Payment Device", {"device_label": DEVICE_LABEL}, "name")


def _fake_gateway(**overrides):
	gateway = MagicMock()
	gateway.id = overrides.get("id", 36085448)
	gateway.hash = overrides.get("hash", "aaaa1111")
	gateway.link = overrides.get("link", "https://demo.payrexx.com/?payment=aaaa1111")
	gateway.app_link = overrides.get("app_link")
	gateway.status = overrides.get("status", "waiting")
	gateway.payment_methods = overrides.get("payment_methods", ())
	gateway.filter_was_applied = bool(gateway.payment_methods)
	gateway.raw = overrides.get("raw", {})
	return gateway


def _client_stub(**attrs):
	"""A context-manager stub standing in for PayrexxClient."""
	client = MagicMock()
	client.__enter__ = MagicMock(return_value=client)
	client.__exit__ = MagicMock(return_value=False)
	for key, value in attrs.items():
		setattr(client, key, value)
	return client


class TestPayrexxStatusMapping(FrappeTestCase):
	def test_documented_statuses_map_to_the_fsm(self):
		self.assertEqual(map_status("waiting"), "requires_action")
		self.assertEqual(map_status("confirmed"), "succeeded")
		self.assertEqual(map_status("cancelled"), "canceled")
		self.assertEqual(map_status("expired"), "canceled")
		self.assertEqual(map_status("declined"), "failed")
		self.assertEqual(map_status("error"), "failed")
		self.assertEqual(map_status("refunded"), "refunded")
		self.assertEqual(map_status("partially-refunded"), "refunded")
		self.assertEqual(map_status("authorized"), "processing")
		self.assertEqual(map_status("reserved"), "processing")
		self.assertEqual(map_status("refund_pending"), "processing")

	def test_sdk_only_statuses_are_known(self):
		"""`initiated` appears in the PHP SDK constants and in no documentation."""
		self.assertEqual(map_status("initiated"), "requires_action")

	def test_disputes_never_map_onto_refunded(self):
		"""A chargeback is not a refund — conflating them misstates the books."""
		for status in ("chargeback", "disputed", "insecure", "uncaptured"):
			self.assertIsNone(map_status(status), f"{status} must not drive a transition")
			self.assertIn(status, NEEDS_HUMAN)

	def test_unknown_status_returns_none_rather_than_guessing(self):
		self.assertIsNone(map_status("some-status-payrexx-adds-in-2027"))
		self.assertIsNone(map_status(None))
		self.assertIsNone(map_status(""))


class TestPayrexxWebDriver(FrappeTestCase):
	def setUp(self):
		_ensure_fixtures()
		self.driver = PayrexxWebDriver.from_docs(
			frappe.get_doc("Payment Provider", PROVIDER_NAME),
			frappe.get_doc("Payment Channel", WEB_CHANNEL),
			frappe.get_doc(
				"Provider Channel Settings",
				frappe.db.get_value(
					"Provider Channel Settings",
					{"provider": PROVIDER_NAME, "channel": WEB_CHANNEL},
					"name",
				),
			),
		)

	def test_create_intent_sends_the_intent_name_as_reference(self):
		"""referenceId is the only anchor from a Payrexx transaction back to us."""
		client = _client_stub()
		client.gateway.create.return_value = _fake_gateway()

		with patch.object(PayrexxWebDriver, "_client", return_value=client):
			response = self.driver.create_intent(
				IntentRequest(intent_name="PI-TEST-0001", amount=1500, currency="CHF")
			)

		kwargs = client.gateway.create.call_args.kwargs
		self.assertEqual(kwargs["reference_id"], "PI-TEST-0001")
		self.assertEqual(kwargs["amount"], 1500)
		self.assertEqual(kwargs["currency"], "CHF")
		self.assertEqual(response.status, "requires_action")
		self.assertEqual(response.next_action_type, "redirect_to_url")
		self.assertIn("payment=", response.next_action_payload["url"])

	def test_all_three_return_urls_point_at_our_success_page(self):
		"""The page reads the real status, so it must own failure and cancel too."""
		client = _client_stub()
		client.gateway.create.return_value = _fake_gateway()

		with patch.object(PayrexxWebDriver, "_client", return_value=client):
			self.driver.create_intent(IntentRequest(intent_name="PI-TEST-0002", amount=100, currency="CHF"))

		kwargs = client.gateway.create.call_args.kwargs
		for key in ("success_redirect_url", "failed_redirect_url", "cancel_redirect_url"):
			self.assertIn("/payrexx/success?payment_intent=PI-TEST-0002", kwargs[key])

	# //// Neoffice — maintenance#1731: the return page serves only the browser holding the intent's token,
	# //// and the URL Payrexx sends the shopper back to is how that browser gets it.
	def test_the_return_urls_carry_the_intents_token(self):
		from urllib.parse import parse_qs, urlparse

		from payments.api.intent_access import web_access_token

		client = _client_stub()
		client.gateway.create.return_value = _fake_gateway()

		with patch.object(PayrexxWebDriver, "_client", return_value=client):
			self.driver.create_intent(IntentRequest(intent_name="PI-TEST-0003", amount=100, currency="CHF"))

		kwargs = client.gateway.create.call_args.kwargs
		for key in ("success_redirect_url", "failed_redirect_url", "cancel_redirect_url"):
			query = parse_qs(urlparse(kwargs[key]).query)
			self.assertEqual(query["access_token"], [web_access_token("PI-TEST-0003")])

	def test_dropped_payment_method_filter_is_logged(self):
		"""A silently-dropped filter lets a shopper pay by an unrecorded method."""
		client = _client_stub()
		client.gateway.create.return_value = _fake_gateway(payment_methods=())

		with (
			patch.object(PayrexxWebDriver, "_client", return_value=client),
			patch("frappe.log_error") as log_error,
		):
			self.driver.create_intent(
				IntentRequest(
					intent_name="PI-TEST-0003",
					amount=100,
					currency="CHF",
					metadata={"payment_methods": ["twint"]},
				)
			)

		self.assertTrue(log_error.called)
		self.assertIn("filter", log_error.call_args.args[0].lower())

	def test_honoured_filter_logs_nothing(self):
		client = _client_stub()
		client.gateway.create.return_value = _fake_gateway(payment_methods=("twint",))

		with (
			patch.object(PayrexxWebDriver, "_client", return_value=client),
			patch("frappe.log_error") as log_error,
		):
			self.driver.create_intent(
				IntentRequest(
					intent_name="PI-TEST-0004",
					amount=100,
					currency="CHF",
					metadata={"payment_methods": ["twint"]},
				)
			)

		self.assertFalse(log_error.called)

	def test_transport_failure_is_reported_as_unknown_not_declined(self):
		"""The distinction decides whether it is safe to act on the result."""
		from payrexx.errors import PayrexxTransportError

		client = _client_stub()
		client.gateway.create.side_effect = PayrexxTransportError("connection reset")

		with patch.object(PayrexxWebDriver, "_client", return_value=client):
			response = self.driver.create_intent(
				IntentRequest(intent_name="PI-TEST-0005", amount=100, currency="CHF")
			)

		self.assertEqual(response.status, "failed")
		self.assertEqual(response.error_code, "transport_error")

	def test_get_status_maps_a_confirmed_gateway(self):
		client = _client_stub()
		client.gateway.retrieve.return_value = _fake_gateway(status="confirmed")

		with patch.object(PayrexxWebDriver, "_client", return_value=client):
			response = self.driver.get_status("36085448")

		self.assertEqual(response.status, "succeeded")

	def test_get_status_of_a_disputed_gateway_stays_processing(self):
		"""No FSM state exists for a dispute, so the intent must not be moved."""
		client = _client_stub()
		client.gateway.retrieve.return_value = _fake_gateway(status="chargeback")

		with patch.object(PayrexxWebDriver, "_client", return_value=client):
			response = self.driver.get_status("36085448")

		self.assertEqual(response.status, "processing")

	# ------------------------------------------------------------------ refund

	def _refund(self, client, amount=None):
		with (
			patch.object(PayrexxWebDriver, "_client", return_value=client),
			patch("payments.drivers.payrexx.web_driver._reference_of", return_value="PI-TEST-0009"),
		):
			return self.driver.refund("36085448", amount)

	def test_a_refund_targets_the_payment_the_gateway_carries(self):
		"""A refused attempt and the payment after it sit on one gateway: the paid one goes back.

		Without asking the account's list, whose unsorted page is its oldest one.
		"""
		client = _client_stub()
		attempts = [
			{"id": 701, "status": "declined"},
			{"id": 702, "status": "confirmed"},
			{"id": 700, "status": "expired"},
		]
		client.gateway.retrieve.return_value = _fake_gateway(
			status="confirmed", raw={"invoices": [{"transactions": attempts}]}
		)
		client.transaction.refund.return_value = MagicMock(status="refunded", raw={})

		response = self._refund(client, 560)

		client.transaction.refund.assert_called_once_with(702, amount=560)
		client.transaction.list.assert_not_called()
		client.transaction.find_by_reference.assert_not_called()
		self.assertEqual(response.status, "refunded")

	def test_a_gone_gateway_is_found_in_the_newest_page_of_the_account(self):
		"""Unsorted, Payrexx answers its oldest page: the fallback asks for the newest first."""
		client = _client_stub()
		client.gateway.retrieve.side_effect = RuntimeError("No Gateway found (HTTP 404)")
		client.transaction.list.return_value = [
			MagicMock(id=910, status="confirmed", reference_id="PI-OTHER"),
			MagicMock(id=905, status="confirmed", reference_id="PI-TEST-0009"),
			MagicMock(id=903, status="expired", reference_id="PI-TEST-0009"),
		]
		client.transaction.refund.return_value = MagicMock(status="refunded", raw={})

		response = self._refund(client)

		self.assertEqual(client.transaction.list.call_args.kwargs.get("order_by_time"), "DESC")
		client.transaction.refund.assert_called_once_with(905, amount=None)
		self.assertEqual(response.status, "refunded")

	def test_a_payment_with_no_paid_transaction_is_said_and_nothing_goes_back(self):
		client = _client_stub()
		client.gateway.retrieve.return_value = _fake_gateway(
			raw={"invoices": [{"transactions": [{"id": 700, "status": "expired"}]}]}
		)
		client.transaction.list.return_value = [
			MagicMock(id=700, status="expired", reference_id="PI-TEST-0009")
		]

		response = self._refund(client)

		client.transaction.refund.assert_not_called()
		self.assertEqual(response.status, "failed")
		self.assertEqual(response.error_code, "transaction_not_found")


class TestPayrexxTerminalDriver(FrappeTestCase):
	def setUp(self):
		_ensure_fixtures()
		self.driver = PayrexxTerminalDriver.from_docs(
			frappe.get_doc("Payment Provider", PROVIDER_NAME),
			frappe.get_doc("Payment Channel", TERMINAL_CHANNEL),
			frappe.get_doc(
				"Provider Channel Settings",
				frappe.db.get_value(
					"Provider Channel Settings",
					{"provider": PROVIDER_NAME, "channel": TERMINAL_CHANNEL},
					"name",
				),
			),
		)

	def _payment_stub(self, status="pending"):
		payment = MagicMock()
		payment.payment_id = "pay_unit_1"
		payment.status = status
		payment.slip = ()
		payment.raw = {}
		return payment

	def test_create_intent_resolves_the_serial_from_the_device(self):
		client = _client_stub()
		client.ecr.create_payment.return_value = self._payment_stub()

		with patch.object(PayrexxTerminalDriver, "_client", return_value=client):
			response = self.driver.create_intent(
				IntentRequest(
					intent_name="PI-TERM-0001",
					amount=1500,
					currency="CHF",
					device_id=_device_name(),
					metadata={"payment_method": "twint", "purpose": "Table 4"},
				)
			)

		args, kwargs = client.ecr.create_payment.call_args
		self.assertEqual(args[0], SERIAL)
		self.assertEqual(kwargs["payment_reference"], "PI-TERM-0001")
		self.assertEqual(kwargs["payment_method"], "twint")
		self.assertEqual(kwargs["purpose"], "Table 4")
		self.assertEqual(response.next_action_type, "display_card_present_modal")
		self.assertEqual(response.provider_intent_id, "pay_unit_1")

	def test_missing_device_fails_cleanly(self):
		response = self.driver.create_intent(
			IntentRequest(intent_name="PI-TERM-0002", amount=100, currency="CHF")
		)
		self.assertEqual(response.status, "failed")
		self.assertEqual(response.error_code, "missing_device")

	def test_terminal_status_never_drives_the_fsm(self):
		"""payment_status has no documented vocabulary, so it stays informational."""
		client = _client_stub()
		client.ecr.get_payment.return_value = self._payment_stub(status="approved")

		with (
			patch.object(PayrexxTerminalDriver, "_client", return_value=client),
			patch.object(PayrexxTerminalDriver, "_device_for_intent", return_value=_device_name()),
		):
			response = self.driver.get_status("pay_unit_1")

		self.assertEqual(response.status, "processing")
		self.assertEqual(response.next_action_payload["terminal_status"], "approved")

	def test_transport_failure_on_a_terminal_payment_is_flagged_unknown(self):
		"""The case that would charge a customer twice if treated as a failure."""
		from payrexx.errors import PayrexxTransportError

		client = _client_stub()
		client.ecr.create_payment.side_effect = PayrexxTransportError("timeout")

		with patch.object(PayrexxTerminalDriver, "_client", return_value=client):
			response = self.driver.create_intent(
				IntentRequest(
					intent_name="PI-TERM-0003",
					amount=1500,
					currency="CHF",
					device_id=_device_name(),
				)
			)

		self.assertEqual(response.error_code, "transport_error")

	def test_pairing_returns_the_terminal_reported_configuration(self):
		"""Reading currency and tipping off the device beats assuming per client."""
		pairing = MagicMock()
		pairing.serial_number = SERIAL
		pairing.paired = True
		pairing.cashier_name = "Till 1"
		pairing.currency = "CHF"
		pairing.language = "fr"
		pairing.point_of_sale_name = "Boutique"
		pairing.timezone = "Europe/Zurich"
		pairing.has_tipping = True

		client = _client_stub()
		client.ecr.get_pairing.return_value = pairing

		with patch.object(PayrexxTerminalDriver, "_client", return_value=client):
			result = self.driver.pair_terminal(SERIAL, "QP3U58", cashier_name="Till 1")

		self.assertTrue(result["paired"])
		self.assertEqual(result["currency"], "CHF")
		self.assertTrue(result["has_tipping"])
		client.ecr.pair.assert_called_once()


# ---------------------------------------------------------------------------------------------- maintenance#2579
class _Account:
	"""A Payrexx account's transactions as the API serves them: unsorted, its OLDEST page; ``orderByTime=DESC``,
	its newest; ``filterDatetimeUtcGreaterThan``, those taken since. ``find_by_reference`` is the library's own, which
	filters the unsorted list."""

	PAGE = 10

	def __init__(self, rows):
		self.rows = rows  # oldest first

	def list(self, *, limit=None, order_by_time=None, datetime_utc_greater_than="", **_filters):
		rows = [tx for tx in self.rows if tx.time > datetime_utc_greater_than]
		rows = list(reversed(rows)) if order_by_time == "DESC" else rows
		return rows[: limit or self.PAGE]

	def find_by_reference(self, reference_id):
		return [tx for tx in self.list() if tx.reference_id == reference_id]


def _an_account_with(newest):
	"""120 older transactions of other payments, then `newest`."""
	from types import SimpleNamespace

	older = [
		SimpleNamespace(
			id=1000 + n,
			reference_id=f"PI-OLD-{n}",
			pos_serial_number="SN-OTHER",
			amount=700,
			status="confirmed",
			time="2026-11-01 08:00:00",
		)
		for n in range(120)
	]
	client = _client_stub()
	client.transaction = _Account([*older, newest])
	return client


class TestAPayrexxLookupReadsTheNewestTransactions(FrappeTestCase):
	"""The terminal's refund and the Tap to Pay lookup found a payment only among the account's oldest transactions."""

	def setUp(self):
		_ensure_fixtures()
		self.terminal = PayrexxTerminalDriver.from_docs(
			frappe.get_doc("Payment Provider", PROVIDER_NAME),
			frappe.get_doc("Payment Channel", TERMINAL_CHANNEL),
			frappe.get_doc(
				"Provider Channel Settings",
				frappe.db.get_value(
					"Provider Channel Settings",
					{"provider": PROVIDER_NAME, "channel": TERMINAL_CHANNEL},
					"name",
				),
			),
		)

	def _paid(self, reference="", id=5000, minute=5, amount=1500, status="confirmed", refundable=True):
		"""A payment taken `minute` minutes after the one looked for was started."""
		from types import SimpleNamespace

		return SimpleNamespace(
			id=id,
			reference_id=reference,
			pos_serial_number=SERIAL,
			amount=amount,
			status=status,
			refundable=refundable,
			time=f"2026-11-12 09:{30 + minute}:00",
		)

	def _started(self):
		"""The payment looked for: started at 9:30 UTC."""
		from frappe.utils import convert_utc_to_system_timezone, get_datetime

		at = convert_utc_to_system_timezone(get_datetime("2026-11-12 09:30:00")).replace(tzinfo=None)
		return frappe._dict(name="PI-TERM-NEW", device=_device_name(), amount=1500, creation=at)

	def _located(self, *taken):
		client = _an_account_with(taken[0])
		client.transaction.rows += taken[1:]
		found = self.terminal._locate_transaction(client, self._started(), "pay_unit_new")
		return found and found.id

	def test_the_terminal_finds_its_payment_by_reference(self):
		self.assertEqual(self._located(self._paid("PI-TERM-NEW")), 5000)

	def test_the_terminal_finds_its_payment_by_serial_amount_and_time(self):
		# a POS-Terminal delivery carries no reference: the serial, the amount and the time are what is left
		self.assertEqual(self._located(self._paid()), 5000)

	def test_the_next_customer_of_the_same_amount_is_not_the_one_refunded(self):
		before, after = self._paid(id=4999, minute=-10), self._paid(id=5001, minute=20)
		self.assertEqual(self._located(before, self._paid(), after), 5000)
		self.assertIsNone(self._located(before), "an earlier payment is somebody else's")

	def test_a_refused_card_and_a_refund_are_no_payment(self):
		declined = self._paid(id=4998, minute=1, status="declined")
		back = self._paid(id=5002, minute=9, amount=-1500, status="refunded")
		self.assertEqual(self._located(declined, self._paid(), back), 5000)

	def test_what_the_terminal_shows_of_a_refund(self):
		"""Its refunds name no payment. The absence of any of that amount says that nothing left; a payment that can no longer
		be refunded, that one of them is its own: it is not asked a second time."""
		part = self._paid(id=5002, minute=9, amount=-500, status="refunded")
		cases = (
			([self._paid()], "none"),
			([self._paid(refundable=False)], "none"),
			([self._paid(), part], None),
			([self._paid(refundable=False), part], "processing"),
		)
		for rows, said in cases:
			client = _an_account_with(rows[0])
			client.transaction.rows += rows[1:]
			client.__enter__.return_value = client
			with (
				self.subTest(said=said, refundable=rows[0].refundable),
				patch.object(PayrexxTerminalDriver, "_client", return_value=client),
				patch.object(PayrexxTerminalDriver, "_intent_of", return_value=self._started()),
			):
				self.assertEqual(self.terminal.read_refund("pay_unit_new", 500), said)
				self.assertEqual(self.terminal.read_refund("pay_unit_new", 400), "none")

	def test_tap_to_pay_finds_its_payment_by_reference(self):
		from payments.drivers.payrexx.tap_to_pay_driver import PayrexxTapToPayDriver

		client = _an_account_with(self._paid("PI-TAP-NEW"))
		driver = object.__new__(PayrexxTapToPayDriver)  # only its client is used here
		with patch.object(PayrexxTapToPayDriver, "_client", return_value=client):
			found = driver._find_transaction("PI-TAP-NEW")
		self.assertIsNotNone(found)
		self.assertEqual(found.id, 5000)
