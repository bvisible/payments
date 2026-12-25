# //// Neoffice — added file (no upstream equivalent). Webshop-facing pivot for TWINT QR
# //// checkout, ported in when the retired `twint_integration` app was folded into
# //// `payments` (Phase 11). Guest-callable: `create_web_transaction` creates the
# //// Payment Intent on the `twint_web` channel and returns the QR SVG + pairing token,
# //// `get_intent_state` is the poll the checkout JS falls back on when its SocketIO
# //// subscription drops. Upstream has no TWINT integration to pivot to.
# //// Commits: ec69d96 2026-05-19 "feat(twint): Phase 11 fusion twint_integration → payments (webshop QR consumer + dialog)"
# ////          ffaa216 2026-05-28 "feat(twint): dev-only 'simulate success' button in the checkout dialog"
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""TWINT webshop helpers — pivot between ``payment_handler.create_payment_request``
and the unified ``payments.api.intent.create_intent``.

Mirrors :mod:`payments.integrations.wallee.api` (added in Phase 10). Two
endpoints are whitelisted for guest checkout:

- :func:`create_web_transaction` — pivot called by the JS dialog right after the
  generic ``payment_handler.create_payment_request`` succeeds; creates the
  Payment Intent on the ``twint_web`` channel and returns the QR SVG + pairing
  token for the buyer to scan.
- :func:`get_intent_state` — lightweight fallback the JS can poll if the
  SocketIO subscription drops mid-flow (the realtime push remains the primary
  status-change signal — see :func:`payments.api.twint.fast_poll_intent`).
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe import _
# //// Neoffice — rate_limit and web_checkout serve create_web_transaction, see there.
from frappe.rate_limiter import rate_limit

from payments.integrations.web_checkout import (
	failure_message,
	WEB_TRANSACTIONS_PER_MINUTE,
	refusal,
	require_own_request,
	require_provider_choice,
)


def _resolve_twint_provider_name(provider: str | None = None) -> str:
	"""Return a TWINT Payment Provider name — explicit, else first enabled."""
	if provider:
		return provider
	# //// Neoffice — maintenance#2296: by a rule that does not move, not the provider saved last (pick_provider).
	from payments.drivers.registry import pick_provider

	name = pick_provider("payments.drivers.twint.%", "twint_web")
	if not name:
		frappe.throw(_("No enabled TWINT Payment Provider found"))
	return name


def _resolve_merchant_uuid_for_provider(provider_name: str, company: str | None = None) -> str | None:
	"""First Twint Bridge Settings record linked to the given Payment Provider.

	Falls back to any enabled ``Twint Bridge Settings`` row when no explicit link
	exists (single-merchant deployments on Osiris).
	"""
	# //// Neoffice — maintenance#2296: an enabled merchant only, and by name, not the one saved last: a save of
	# //// another record sent the shop's next TWINT payments to that merchant, a disabled one included. Several
	# //// left is a guess, said in the Error Log once an hour.
	# //// Neoffice — on a site of several companies, the account of the request's company comes first, and one that says
	# //// another company never takes it. With one company the order above stays: its shop keeps the account it has.
	from payments.drivers.twint.merchant import find_merchant, find_only_company, is_another_companys

	certain = None if find_only_company() else find_merchant(provider_name, "twint_web", company)
	if certain:
		return certain
	for filters in ({"linked_payment_provider": provider_name, "enabled": 1}, {"enabled": 1}):
		merchants = frappe.get_all("Twint Bridge Settings", filters=filters, order_by="name asc", pluck="name")
		merchants = [name for name in merchants if not is_another_companys(name, company)]
		if merchants:
			if len(merchants) > 1:
				from payments.api.webhook_common import log_once_an_hour

				log_once_an_hour(
					"TWINT merchant is ambiguous",
					f"provider={provider_name} merchants={merchants}: {merchants[0]} is used. Link each "
					"merchant to its provider, or disable the ones the shop must not use.",
				)
			return merchants[0]
	return None


# //// Neoffice — POST only (maintenance#1721): it creates (or cancels) a TWINT order through create_intent /
# //// cancel_intent, and Frappe rolls a GET's transaction back: the PSP would act and the intent would not change.
@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=WEB_TRANSACTIONS_PER_MINUTE, seconds=60, methods=["POST"])
def create_web_transaction(
	payment_request_id: str,
	provider: str | None = None,
) -> dict[str, Any]:
	"""Webshop pivot — create the Payment Intent via :class:`TwintWebDriver`.

	Wraps :func:`payments.api.intent.create_intent` to align the response shape
	with what ``payments/public/js/twint_dialog.js`` expects. The PHP bridge on
	neoservice handles the actual TWINT SDK call (``Client::startOrder``); we
	wrap the returned pairing token as an inline SVG QR on the way out.

	Args:
	  payment_request_id: name of the Frappe Payment Request created by
	    ``webshop.controllers.payment_handler.create_payment_request``
	  provider: optional TWINT Payment Provider name; first enabled otherwise.

	Returns: ``{status, payment_request_id, payment_intent, transaction_id,
	  qr_svg, pairing_token}``.
	"""
	from payments.api.intent import create_intent
	from payments.api.intent_access import web_access_token
	from payments.drivers.twint.merchant import find_company

	# //// Neoffice — it opened a transaction on any request a guest named, at the provider a guest named,
	# //// with no limit. The request must be the caller's, see web_checkout.py; an unknown name answers like
	# //// a stranger's.
	pr = require_own_request(payment_request_id)
	require_provider_choice(provider)
	refused = refusal(pr, payment_request_id, "twint_web")
	if refused:
		return {"status": "error", "message": refused, "payment_request_id": payment_request_id}

	provider_name = _resolve_twint_provider_name(provider)
	company = find_company("Payment Request", payment_request_id, {})
	merchant_uuid = _resolve_merchant_uuid_for_provider(provider_name, company)
	if not merchant_uuid:
		return {
			"status": "error",
			"message": _("No Twint Bridge Settings configured for provider {0}").format(provider_name),
			"payment_request_id": payment_request_id,
		}

	# Amount in minor units (rappen for CHF) — same convention as Stripe/Wallee.
	amount_minor = int(round((pr.grand_total or 0) * 100))

	intent = create_intent(
		provider=provider_name,
		channel="twint_web",
		amount=amount_minor,
		currency=pr.currency,
		reference_doctype="Payment Request",
		reference_name=payment_request_id,
		metadata={
			"twint_merchant_uuid": merchant_uuid,
			"description": f"Webshop {payment_request_id}",
		},
	)

	if intent.get("status") in ("failed", "canceled"):
		# //// Neoffice — the PSP's own reason named its host and our instance to the buyer: see failure_message.
		return {
			"status": "error",
			"message": failure_message(intent, _("TWINT transaction creation failed")),
			"payment_request_id": payment_request_id,
		}

	payload = intent.get("next_action_payload") or {}
	return {
		"status": "success",
		"payment_request_id": payment_request_id,
		"payment_intent": intent.get("intent_name"),
		# //// Neoffice — the dialog sends it back to poll and to cancel (maintenance#1731): only the browser
		# //// that created the intent may touch it, a guest naming another one is refused.
		"access_token": web_access_token(intent.get("intent_name")),
		"transaction_id": intent.get("provider_intent_id"),
		"pairing_token": payload.get("pairing_token"),
		"qr_svg": payload.get("qr_svg"),
		"merchant_uuid": merchant_uuid,
		# Convenience for the JS overlay: when the buyer cancels in-app we
		# also want a fallback URL for "back to cart".
		"failed_url": frappe.utils.get_url() + "/cart",
		# Dev-only hook: when the site has ``enable_e2e_simulators=True`` the
		# overlay shows a "simulate success" button so a human (or automated
		# test) can validate the post-payment flow without a real TWINT app.
		"simulators_enabled": bool(frappe.conf.get("enable_e2e_simulators")),
	}


# //// Neoffice — guarded (maintenance#1731): it answered for whatever intent a guest named. Now a `twint_web`
# //// intent only, with the token create_web_transaction gave the dialog, or a desk user allowed to read it.
@frappe.whitelist(allow_guest=True)
def get_intent_state(intent_name: str, access_token: str | None = None) -> dict[str, Any]:
	"""Lightweight status read for the JS dialog (SocketIO drop fallback)."""
	from payments.api.intent_access import require_web_access

	pi = require_web_access(intent_name, access_token, "twint_web", "read")
	return {
		"intent_name": pi.name,
		"status": pi.status,
		"error_code": pi.error_code,
		"error_message": pi.error_message,
		# maintenance#2669: without it the dialog sent a buyer who had just paid to an address the thank-you page
		# cannot read (`?payment_intent=`), which said "order unavailable".
		"redirect_to": _paid_order_page(pi),
	}


def _paid_order_page(pi) -> str | None:
	"""The thank-you page of the order a succeeded webshop intent paid, once that order is submitted.

	The intent pays a Payment Request, which is made for the order (renamed on submit, the request follows). The page
	itself decides who may read the order; this only names it, to the browser holding the intent's token.
	"""
	if pi.status != "succeeded" or pi.reference_doctype != "Payment Request" or not pi.reference_name:
		return None
	ref = frappe.db.get_value(
		"Payment Request", pi.reference_name, ["reference_doctype", "reference_name"], as_dict=True
	)
	if not ref or ref.reference_doctype != "Sales Order" or not ref.reference_name:
		return None
	if frappe.db.get_value("Sales Order", ref.reference_name, "docstatus") != 1:
		return None
	return f"/thank-you?sales_order={ref.reference_name}"


# Canonical list of Swiss bank-issued TWINT app URL schemes (iOS only).
# Ported from the legacy ``twint_integration.api.twint_settings.get_ios_schemes``
# which used to call the TWINT SDK to fetch them dynamically — but the list
# is stable and small enough that hard-coding avoids a PHP round-trip on
# every checkout. Update when TWINT publishes new issuer schemes.
_IOS_SCHEMES: list[dict[str, str]] = [
	{"scheme": "twint-issuer1", "display_name": "UBS TWINT"},
	{"scheme": "twint-issuer2", "display_name": "Raiffeisen TWINT"},
	{"scheme": "twint-issuer3", "display_name": "PostFinance TWINT"},
	{"scheme": "twint-issuer4", "display_name": "ZKB TWINT"},
	{"scheme": "twint-issuer5", "display_name": "Credit Suisse TWINT"},
	{"scheme": "twint-issuer6", "display_name": "BCV TWINT"},
	{"scheme": "twint-issuer7", "display_name": "Other TWINT"},
]


@frappe.whitelist(allow_guest=True)
def get_ios_schemes() -> dict[str, Any]:
	"""Return TWINT iOS deep-link schemes for the in-app launcher buttons.

	Mirrors the legacy ``twint_integration`` API shape so the dialog JS can
	keep its existing iOS / bank-icon selector unchanged.
	"""
	return {"success": True, "schemes": list(_IOS_SCHEMES)}


# //// Neoffice — POST only (maintenance#1721): it creates (or cancels) a TWINT order through create_intent /
# //// cancel_intent, and Frappe rolls a GET's transaction back: the PSP would act and the intent would not change.
# //// Neoffice — guarded (maintenance#1731): it acted on whatever intent a guest named, and cancel_intent resolves
# //// that intent's own driver, whatever its channel. Now a `twint_web` intent only, with the token
# //// create_web_transaction gave the dialog, or a desk user allowed to write it.
@frappe.whitelist(allow_guest=True, methods=["POST"])
def cancel_web_transaction(intent_name: str, access_token: str | None = None) -> dict[str, Any]:
	"""Compat alias for the legacy ``cancel_payment(order_uuid)`` JS call.

	Delegates to :func:`payments.api.intent.cancel_intent` which calls the
	driver's ``cancel_intent`` (which routes through the bridge).
	"""
	from payments.api.intent import cancel_intent
	from payments.api.intent_access import require_web_access

	require_web_access(intent_name, access_token, "twint_web", "write")
	res = cancel_intent(intent_name)
	# Adapt to the {success, message} shape the legacy JS expects.
	if res.get("status") == "canceled":
		return {"success": True, "message": "Payment cancelled"}
	return {"success": False, "message": res.get("error_message") or "cancel failed"}
