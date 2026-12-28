# //// Neoffice — added file (no upstream equivalent). The shop's checkout pays by Stripe on our page, as it goes to Payrexx's and
# //// Wallee's (integrations/payrexx/api.py). Until 2026-12-28 its tile took the card inside the checkout and made a charge no
# //// Payment Intent knew of.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""From the shop's cart to our Stripe page: the second step of the checkout, after `payment_handler.create_payment_request`."""

from __future__ import annotations

from typing import Any

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit

from payments.drivers.stripe.web_driver import CHANNEL
from payments.integrations.stripe.payment_link import NothingToPay, link_of, locked, open_payment_of
from payments.integrations.web_checkout import WEB_TRANSACTIONS_PER_MINUTE, refusal, require_own_request


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=WEB_TRANSACTIONS_PER_MINUTE, seconds=60, methods=["POST"])
def create_web_transaction(  # permission-check: ok a buyer's own request alone (require_own_request)
	payment_request_id: str,
) -> dict[str, Any]:
	"""Open the payment of the buyer's own request and say where it is paid: `{status, redirect_url}`, or `{status, message}`.

	The amount is what the request asks: `payment_handler` raised it on the cart, and compares the two before it makes the order. A
	request that is no cart's (an invoice, an order already made) is paid by its link, which asks what is still owed."""
	require_own_request(payment_request_id)
	request = locked(payment_request_id)
	refused = refusal(request, payment_request_id, CHANNEL)
	if refused:
		return {"status": "error", "message": refused}
	if not _is_a_carts(request):
		return {"status": "success", "redirect_url": link_of(request.name)}
	try:
		return {
			"status": "success",
			"redirect_url": open_payment_of(request, request.grand_total, cart=1),
		}
	except NothingToPay as why:
		return {"status": "error", "message": str(why)}
	except Exception:
		frappe.log_error("Stripe web transaction failed", f"{payment_request_id}\n{frappe.get_traceback()}")
		return {"status": "error", "message": _("Card payment is not available right now.")}


def _is_a_carts(request) -> bool:
	"""Whether this request stands on a cart: on the draft the shop keeps for it, or on its quotation. Its order is made once paid."""
	return request.reference_doctype == "Quotation" or (
		request.reference_doctype == "Sales Order"
		and frappe.db.get_value("Sales Order", request.reference_name, "docstatus") == 0
	)
