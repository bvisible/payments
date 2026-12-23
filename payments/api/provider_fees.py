# //// Neoffice — added file (no upstream equivalent). What each payment costs the merchant. A payment provider keeps its
# //// fee before it pays out, and nothing of it was kept here: a merchant read what their customers paid, never what
# //// reached them. The fee is written on the Payment Intent when the provider gives it (Payrexx in its webhook, Stripe
# //// and Wallee when asked), and counted at the rate of their contract (Payment Fee Rate) where it never does: TWINT
# //// through the bridge, a terminal that is not linked to the till. For information only: nothing is booked.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""The fee the provider keeps on a payment: recorded when it says it, estimated at the merchant's rate otherwise.

- :func:`record` writes it on the Payment Intent. A fee of zero is a fee: ``provider_fee_known`` says it was given.
- :func:`read_missing_fees` (hourly) asks the providers that only answer when asked.
- :func:`fees_of_payments` answers for the payments of a period, one by one: exact, estimated or unknown.

The fee is never given back when a payment is refunded, so a refund costs nothing and takes nothing off.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import frappe
from frappe.utils import add_to_date, cint, flt, get_datetime, now_datetime

# The payments a provider still answers for, how often it is asked, and how many payments one pass reads.
READ_WITHIN_DAYS = 40
MAX_READS = 10
READS_PER_PASS = 100
# A payment taken on a linked terminal and the delivery that tells its fee are the same moment, give or take.
SAME_MOMENT = timedelta(minutes=10)
SETTLED = ("succeeded", "refunded")

EXACT, ESTIMATED, UNKNOWN = "exact", "estimated", "unknown"


def record(intent_name: str, amount: int | None, currency: str | None) -> bool:
	"""Write the fee the provider gave for this payment, in the smallest unit of `currency`. True when it was written.

	A column, not a save: the payment is settled, and saving it would run its bookkeeping again."""
	if amount is None or not intent_name:
		return False
	frappe.db.set_value(
		"Payment Intent",
		intent_name,
		{
			"provider_fee_known": 1,
			"provider_fee": abs(cint(amount)),
			"provider_fee_currency": (currency or "").upper()[:3] or None,
			"provider_fee_read_at": now_datetime(),
		},
		update_modified=False,
	)
	return True


# ---- Payrexx: the fee comes with the webhook -------------------------------------------------------------------------


def payrexx_fee(payload: str | bytes | None) -> dict | None:
	"""{fee, currency, amount, serial, at} of a Payrexx delivery that says a payment was taken, else None.

	Only a confirmed payment has a fee: an attempt that expired carries the one it would have had. A refund says 0."""
	try:
		transaction = (json.loads(payload or "{}") or {}).get("transaction") or {}
	except (ValueError, TypeError, AttributeError):
		return None
	if transaction.get("status") != "confirmed" or transaction.get("payrexxFee") is None:
		return None
	invoice = transaction.get("invoice")
	currency = invoice.get("currencyAlpha3") or invoice.get("currency") if isinstance(invoice, dict) else None
	return {
		"fee": cint(transaction["payrexxFee"]),
		"currency": currency,
		"amount": cint(transaction.get("amount")),
		"serial": transaction.get("posSerialNumber"),
		"at": _local_time(transaction.get("time")),
	}


def record_payrexx_delivery(payload: str | bytes | None, intent_name: str | None = None) -> str | None:
	"""Keep the fee of a proven Payrexx delivery; the Payment Intent it was written on, else None.

	Without an intent (`intent_name`), the payment is looked for among those a terminal has just settled: Payrexx sends no
	reference on that channel, and the till has usually read the outcome before the delivery arrives."""
	told = payrexx_fee(payload)
	if not told:
		return None
	intent_name = intent_name or _settled_on_a_terminal(told)
	if not intent_name:
		return None
	currency = told["currency"] or frappe.db.get_value("Payment Intent", intent_name, "currency")
	return intent_name if record(intent_name, told["fee"], currency) else None


def _settled_on_a_terminal(told: dict) -> str | None:
	"""The one payment of this amount this terminal settled at that moment and whose fee is unknown; None when there is no
	such payment, or more than one: a fee on the wrong payment is worse than an estimate."""
	if not told["serial"] or told["amount"] <= 0 or not told["at"]:
		return None
	device = frappe.db.get_value("Payment Device", {"serial_number": told["serial"]}, "name")
	if not device:
		return None
	found = frappe.get_all(
		"Payment Intent",
		filters=[
			["channel", "=", "terminal"],
			["device", "=", device],
			["amount", "=", told["amount"]],
			["status", "in", SETTLED],
			["provider_fee_known", "=", 0],
			["completed_at", ">=", told["at"] - SAME_MOMENT],
			["completed_at", "<=", told["at"] + SAME_MOMENT],
		],
		pluck="name",
		limit=2,
	)
	return found[0] if len(found) == 1 else None


def _local_time(text) -> datetime | None:
	"""A provider's time (ISO, with its offset) in the site's time, as `completed_at` is written."""
	from zoneinfo import ZoneInfo

	from frappe.utils.data import get_system_timezone

	try:
		at = datetime.fromisoformat(str(text))
	except (ValueError, TypeError):
		return None
	if not at.tzinfo:
		at = at.replace(tzinfo=timezone.utc)
	return at.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)


# ---- Stripe and Wallee: the fee is asked for --------------------------------------------------------------------------


def read_missing_fees() -> dict:
	"""Scheduler, hourly: ask the providers that answer (a driver with `reads_fee`) the fee of the payments that have none.

	A provider knows the fee when it settles the payment, minutes or days later: each payment is asked again after one
	hour, two, four… and left at the tenth time, three weeks later. Most recent first, `READS_PER_PASS` at most."""
	stats = {"read": 0, "recorded": 0, "errors": 0}
	drivers = _drivers_that_answer()
	for row in _payments_to_ask(drivers)[:READS_PER_PASS]:
		driver = drivers[(row.provider, row.channel)]
		stats["read"] += 1
		try:
			told = driver.read_fee(row.provider_intent_id)
		except Exception as exc:  # one payment the provider refuses must not stop the others
			told = None
			stats["errors"] += 1
			from payments.api.webhook_common import log_once_an_hour

			log_once_an_hour("The fee of a payment could not be read", f"{row.name}: {exc!r}")
		if told and record(row.name, *told):
			stats["recorded"] += 1
		else:
			frappe.db.set_value(
				"Payment Intent",
				row.name,
				{
					"provider_fee_reads": cint(row.provider_fee_reads) + 1,
					"provider_fee_read_at": now_datetime(),
				},
				update_modified=False,
			)
		frappe.db.commit()
	return stats


def _without_a_fee() -> dict:
	return {
		"status": ["in", SETTLED],
		"provider_fee_known": 0,
		"provider_fee_reads": ["<", MAX_READS],
		"provider_intent_id": ["is", "set"],
		"completed_at": [">", add_to_date(now_datetime(), days=-READ_WITHIN_DAYS)],
	}


def _drivers_that_answer() -> dict:
	"""{(provider, channel): driver}, of the payments with no fee, for the drivers that can ask for it."""
	from payments.drivers.registry import resolve_driver

	drivers = {}
	for pair in frappe.get_all(
		"Payment Intent", filters=_without_a_fee(), fields=["provider", "channel"], distinct=True
	):
		try:
			driver = resolve_driver(pair.provider, pair.channel)
		except Exception:  # a provider switched off or no longer bound: its fees stay unknown
			continue
		if driver.reads_fee:
			drivers[(pair.provider, pair.channel)] = driver
	return drivers


def _payments_to_ask(drivers: dict) -> list:
	"""The payments of those drivers whose turn has come, the most recent first."""
	if not drivers:
		return []
	now = now_datetime()
	rows = frappe.get_all(
		"Payment Intent",
		filters={**_without_a_fee(), "provider": ["in", sorted({provider for provider, _ in drivers})]},
		fields=[
			"name",
			"provider",
			"channel",
			"provider_intent_id",
			"provider_fee_reads",
			"provider_fee_read_at",
		],
		order_by="completed_at desc",
		limit_page_length=0,
	)
	return [
		row
		for row in rows
		if (row.provider, row.channel) in drivers
		and (
			not row.provider_fee_read_at
			or get_datetime(row.provider_fee_read_at)
			+ timedelta(hours=2 ** max(cint(row.provider_fee_reads) - 1, 0))
			<= now
		)
	]


# ---- The rate of the merchant's contract ------------------------------------------------------------------------------


def rates_of(company: str) -> dict:
	"""{mode of payment: {name, percent, fixed_amount}}: what the merchant said their provider keeps."""
	rows = frappe.get_all(
		"Payment Fee Rate",
		filters={"company": company},
		fields=["name", "mode_of_payment", "percent", "fixed_amount"],
	)
	return {row.mode_of_payment: row for row in rows}


def save_rate(company: str, mode_of_payment: str, percent: float, fixed_amount: float = 0) -> str:
	"""Write the rate of a mode of payment, with the caller's own rights (not a web method: a screen has its own)."""
	name = frappe.db.get_value("Payment Fee Rate", {"company": company, "mode_of_payment": mode_of_payment})
	rate = frappe.get_doc("Payment Fee Rate", name) if name else frappe.new_doc("Payment Fee Rate")
	rate.update(
		{
			"company": company,
			"mode_of_payment": mode_of_payment,
			"percent": flt(percent),
			"fixed_amount": flt(fixed_amount),
		}
	)
	rate.save()
	return rate.name


# ---- The fees of a period ---------------------------------------------------------------------------------------------


def fees_of_payments(company: str, payments: list[dict]) -> list[dict]:
	"""For each payment, in the same order: {"fee": amount in the company's currency, "how": exact | estimated | unknown}.

	A payment is {"doctype": "Sales Invoice" | "POS Invoice" | "Payment Entry", "name", "amount" in the company's currency,
	"mode_of_payment"} and, when known, "reference_no" (a Payment Entry's), "rate" (the document's exchange rate) and
	"provider" (the one its mode of payment is linked to at the till, which tells two payments of one amount apart).

	Cash costs nothing, nor does what is given back: the provider keeps the fee of a refunded payment."""
	currency = frappe.get_cached_value("Company", company, "default_currency")
	cash = set(frappe.get_all("Mode of Payment", filters={"type": "Cash"}, pluck="name"))
	rates = rates_of(company)
	intents = _intents_of(payments)
	answers = []
	for payment in payments:
		amount = flt(payment["amount"])
		mode = payment.get("mode_of_payment")
		if amount <= 0 or mode in cash:
			answers.append({"fee": 0.0, "how": EXACT})
			continue
		intent = _take_intent(intents, payment)
		fee = _fee_told(intent, currency, flt(payment.get("rate")) or 1) if intent else None
		if fee is not None:
			answers.append({"fee": fee, "how": EXACT})
		elif mode in rates:
			rate = rates[mode]
			answers.append(
				{
					"fee": flt(amount * flt(rate.percent) / 100 + flt(rate.fixed_amount), 2),
					"how": ESTIMATED,
				}
			)
		else:
			answers.append({"fee": 0.0, "how": UNKNOWN})
	return answers


def _fee_told(intent, company_currency: str, rate: float) -> float | None:
	if not cint(intent.provider_fee_known):
		return None
	fee = cint(intent.provider_fee) / 100
	said_in = intent.provider_fee_currency or intent.currency
	if said_in == company_currency:
		return flt(fee, 2)
	# told in the currency of the payment, which the document converts; in a third one, nothing here can
	return flt(fee * rate, 2) if said_in == intent.currency else None


def _intents_of(payments: list[dict]) -> dict:
	"""{(doctype, name): [the settled Payment Intents of that document]}."""
	fields = [
		"name",
		"provider",
		"amount",
		"currency",
		"provider_intent_id",
		"reference_doctype",
		"reference_name",
		"provider_fee_known",
		"provider_fee",
		"provider_fee_currency",
	]
	found = defaultdict(list)
	for doctype in ("Sales Invoice", "POS Invoice"):
		names = {p["name"] for p in payments if p["doctype"] == doctype}
		for some in _by_thousand(names):
			for row in frappe.get_all(
				"Payment Intent",
				filters={
					"status": ["in", SETTLED],
					"reference_doctype": doctype,
					"reference_name": ["in", some],
				},
				fields=fields,
			):
				found[(doctype, row.reference_name)].append(row)
	# A Payment Entry holds the provider's number of the payment, the intent's own name, or its Payment Request's.
	entries = defaultdict(list)
	for payment in payments:
		if payment["doctype"] == "Payment Entry" and payment.get("reference_no"):
			entries[payment["reference_no"]].append(payment["name"])
	for some in _by_thousand(entries):
		for key, also in (
			("provider_intent_id", {}),
			("name", {}),
			("reference_name", {"reference_doctype": "Payment Request"}),
		):
			for row in frappe.get_all(
				"Payment Intent",
				filters={"status": ["in", SETTLED], key: ["in", some], **also},
				fields=fields,
			):
				for name in entries[row[key]]:
					held = found[("Payment Entry", name)]
					if row.name not in [other.name for other in held]:
						held.append(row)
	return found


def _take_intent(intents: dict, payment: dict):
	"""The Payment Intent of this payment, taken once: two payments of one invoice never share a fee."""
	held = intents.get((payment["doctype"], payment["name"]))
	if not held:
		return None
	paid = round(flt(payment["amount"]) / (flt(payment.get("rate")) or 1) * 100)
	same = [row for row in held if cint(row.amount) == paid]
	if not same:
		return None
	named = [row for row in same if row.provider == payment.get("provider")]
	taken = (named or same)[0]
	held.remove(taken)
	return taken


def _by_thousand(names) -> list[list]:
	names = sorted(names)
	return [names[i : i + 1000] for i in range(0, len(names), 1000)]
