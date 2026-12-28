# //// Neoffice — added file (no upstream equivalent). A refund Stripe accepted and could not make was known to nobody but Stripe.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""The refunds that did not arrive.

Stripe accepts a refund first and makes it afterwards: some minutes later by TWINT, some days later for a card that was closed. When
it cannot, the money is on the merchant's balance at Stripe again, and whoever paid was told that it was on its way. So the refunds of
the last weeks are read once a day, on every site, whether Stripe's events arrive there or not.
"""

from __future__ import annotations

import json

import frappe
import stripe
from frappe import _
from frappe.utils import add_to_date, get_datetime, now_datetime

from payments.drivers.stripe.provider import StripeProvider
from payments.integrations.stripe.conclusion import notify_accountants, site_lang

#: Stripe can give a refund up for a month after it accepted it. https://docs.stripe.com/refunds#failed-refunds
_WATCHED_FOR_DAYS = 35
_GIVEN_UP = ("failed", "canceled")
#: Where a payment keeps the refunds its merchant was told of: a key of its metadata.
_TOLD = "refunds_that_came_back"


def tell_those_that_came_back() -> None:
	"""Scheduler, every day. Without a payment given back lately, one query and no request."""
	since = add_to_date(now_datetime(), days=-_WATCHED_FOR_DAYS)
	ours = {"enabled": 1, "driver_class": ["like", "payments.drivers.stripe.%"]}
	for provider in frappe.get_all("Payment Provider", ours, pluck="name"):
		lately = {"provider": provider, "status": "refunded", "modified": [">", since]}
		if not frappe.db.exists("Payment Intent", lately):
			continue
		try:
			for refund in _given_up(provider, since):
				_tell(provider, refund)
				frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error("Stripe: its refunds could not be read", f"{provider}\n{frappe.get_traceback()}")
			frappe.db.commit()


def _given_up(provider: str, since) -> list:
	secret = StripeProvider(frappe.get_doc("Payment Provider", provider)).secret_key
	listed = stripe.Refund.list(
		api_key=secret, limit=100, created={"gte": int(get_datetime(since).timestamp())}
	)
	return [refund for refund in listed.auto_paging_iter() if refund.status in _GIVEN_UP]


def _tell(provider: str, refund) -> None:
	"""Once, to the accountants of the company that was paid, on the document it was paid for."""
	from payments.drivers.twint.merchant import find_company
	from payments.utils.payment_return import money

	of_it = {"provider": provider, "provider_intent_id": refund.payment_intent, "status": "refunded"}
	name = refund.payment_intent and frappe.db.get_value("Payment Intent", of_it, "name")
	if not name:
		return
	intent = frappe.get_doc("Payment Intent", name, for_update=True)
	metadata = intent.get_metadata()
	told = metadata.get(_TOLD) or []
	if refund.id in told:
		return
	metadata[_TOLD] = [*told, refund.id]
	intent.db_set("metadata_json", json.dumps(metadata), update_modified=False)

	amount = money(refund.amount / 100, intent.currency)
	frappe.log_error("Stripe: a refund did not arrive", f"{name}: {amount}, {refund.id}")
	subject = _(
		"{0} given back by Stripe did not arrive: the money is on your Stripe balance again. Give it back another way.",
		lang=site_lang(),
	).format(amount)
	paid = (intent.reference_doctype, intent.reference_name)
	company = find_company(*paid, metadata)
	notify_accountants(company, subject, *(paid if all(paid) else (intent.doctype, name)))
