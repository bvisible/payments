# //// Neoffice — added file (no upstream equivalent). TWINT on the page where a customer pays by Stripe. The page asked for the
# //// card alone, so a house whose only online account is Stripe turned away whoever pays by TWINT.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""TWINT beside the card, on the page of Stripe.

It is there by itself when the merchant's Stripe account takes it and the company that is paid has no other way of being paid by
TWINT (its own contract, Payrexx, Wallee): one TWINT, never two. « None », in the Payment settings, leaves the card alone.

Nothing here stops a payment: when Stripe does not say, or says no, the page asks for the card. A card kept to be charged later is
always a card (`web_driver.ask_for_card`): TWINT is never kept.
"""

from __future__ import annotations

import frappe
import stripe
from frappe import _

from payments.drivers.twint.merchant import find_merchant
from payments.setup.provider_setup import shop_company

METHOD = "twint"
CHANNEL = "stripe_web"
CURRENCY = "CHF"
#: What Stripe takes by TWINT in one payment, in hundredths. https://docs.stripe.com/payments/twint
LEAST, MOST = 50, 500_000

_KNOWN_FOR, _ASKED_AGAIN_AFTER = 3600, 300
#: A visitor waits behind this question: a Stripe that does not answer is not waited for as long as for a payment.
_PATIENCE = 5
#: The gateways that collect online, each on its own channel.
_ONLINE = ("stripe", "twint", "payrexx", "wallee")
_BINDING = "Provider Channel Settings"


def is_taken(provider: str, company: str | None) -> bool:
	"""Whether the page of this provider takes TWINT for what is paid to `company`."""
	named = named_methods(provider)
	if named:
		return METHOD in named
	return not other_way(company) and bool(at_stripe(provider))


def fits(amount: int, currency: str) -> bool:
	return currency.upper() == CURRENCY and LEAST <= amount <= MOST


# ---------------------------------------------------------------------------
# What the merchant's account takes
# ---------------------------------------------------------------------------


def at_stripe(provider: str, fresh: bool = False) -> bool | None:
	"""Whether the merchant's account takes TWINT: Stripe activated it, and the merchant left it on in Stripe's dashboard. None when
	Stripe does not say. Remembered for an hour, `fresh` asks again."""
	answers = {"yes": True, "no": False, "unknown": None}
	known = None if fresh else frappe.cache.get_value(_cache(provider), expires=True)
	if known not in answers:
		known = _ask(provider)
		_remember(provider, known)
	return answers[known]


def refused(provider: str, why: str) -> None:
	"""Stripe refused a payment that named TWINT, which it said it takes: the card is asked for alone until it is asked again."""
	_remember(provider, "unknown")
	frappe.log_error("Stripe: a payment was opened without TWINT", f"{provider}: {why}")


def _cache(provider: str) -> str:
	return f"stripe_takes_twint:{provider}"


def _remember(provider: str, answer: str) -> None:
	kept = _ASKED_AGAIN_AFTER if answer == "unknown" else _KNOWN_FOR
	frappe.cache.set_value(_cache(provider), answer, expires_in_sec=kept)


def _ask(provider: str) -> str:
	from payments.drivers.stripe.provider import StripeProvider

	try:
		secret = StripeProvider(frappe.get_doc("Payment Provider", provider)).secret_key
		rows = _configurations(secret)
	except Exception as exc:
		# A restricted key may not read this: said once a day, not at every visitor
		if not frappe.cache.get_value(f"{_cache(provider)}:said", expires=True):
			frappe.cache.set_value(f"{_cache(provider)}:said", 1, expires_in_sec=86400)
			why = f"{type(exc).__name__} {getattr(exc, 'code', None) or ''}"
			frappe.log_error("Stripe: whether it takes TWINT could not be read", f"{provider}: {why}")
		return "unknown"
	# The account's own; a platform it is connected to may have others
	own = next((row for row in rows if row.get("is_default") and not row.get("application")), None)
	method = own and own.get(METHOD)
	return "yes" if method and method.get("available") else "no"


def _configurations(secret: str) -> list:
	client = stripe.StripeClient(
		secret, http_client=stripe.new_default_http_client(timeout=_PATIENCE), max_network_retries=0
	)
	return client.payment_method_configurations.list().data


# ---------------------------------------------------------------------------
# What the merchant chose
# ---------------------------------------------------------------------------


def _binding(provider: str):
	name = frappe.db.get_value(_BINDING, {"provider": provider, "channel": CHANNEL}, "name")
	return name and frappe.get_doc(_BINDING, name)


def named_methods(provider: str) -> list[str]:
	"""What the settings say the page takes, [] when they say nothing."""
	binding = _binding(provider)
	return list((binding.get_config() if binding else {}).get("payment_methods") or [])


def choose(provider: str, on: bool, company: str | None = None) -> None:
	"""Take TWINT on this page, or leave the card alone: the choice of the Payment settings.

	It is written where it would not come by itself: beside a way that stays offered, such as a tile « Payrexx » that shows every
	means of its account."""
	binding = _binding(provider)
	if not binding:
		return
	config = binding.get_config()
	named = [method for method in config.pop("payment_methods", None) or ["card"] if method != METHOD]
	if on and (named != ["card"] or other_way(company)):
		named.append(METHOD)
	if not on or METHOD in named:
		config["payment_methods"] = named
	binding.config_json = frappe.as_json(config) if config else None
	binding.flags.ignore_permissions = True
	binding.save()


# ---------------------------------------------------------------------------
# The other ways
# ---------------------------------------------------------------------------


def other_way(company: str | None) -> str | None:
	"""The gateway by which this company is paid by TWINT without Stripe, None when there is none.

	What counts is what its customer is offered: its accounts in the list of the shop, which the bookings and the invoices show too,
	or all of its online accounts when none is in that list."""
	company = company or shop_company()
	accounts = [row for row in _online_accounts() if (_company_of(row) or company) == company]
	in_the_shop = _shown_in_the_shop()
	offered = [row for row in accounts if row.name in in_the_shop] or accounts
	return next((row.payment_gateway for row in offered if _takes_twint(row.payment_gateway, company)), None)


def _online_accounts() -> list:
	fields = ["name", "payment_gateway", "company", "payment_account"]
	return [
		row
		for row in frappe.get_all("Payment Gateway Account", fields=fields, order_by="creation asc")
		if _kind_of(row.payment_gateway) in _ONLINE
	]


def _kind_of(gateway: str | None) -> str:
	"""« stripe » for « Stripe-Card », « payrexx » for « Payrexx TWINT »."""
	words = (gateway or "").split("-")[0].split()
	return words[0].lower() if words else ""


def _company_of(account) -> str | None:
	return account.company or (
		account.payment_account and frappe.db.get_value("Account", account.payment_account, "company")
	)


def _shown_in_the_shop() -> set[str]:
	from payments.api.payment_settings import _shop_rows

	return {row.payment_gateway_account for row in _shop_rows()}


def _takes_twint(gateway: str, company: str) -> bool:
	"""Whether a customer who chooses this gateway can really pay by TWINT, as the Payment settings judge it."""
	kind = _kind_of(gateway)
	if kind == "stripe" or gateway == "Payrexx Carte":
		return False
	bound = frappe.get_all(_BINDING, {"channel": f"{kind}_web", "enabled": 1}, pluck="provider")
	enabled = {"name": ["in", bound], "enabled": 1}
	working = frappe.get_all("Payment Provider", enabled, ["name", "mode"]) if bound else []
	if kind == "twint":
		# Its own contract pays a merchant account: offered only where one is surely this company's
		return any(find_merchant(row.name, "twint_web", company) for row in working)
	if kind == "wallee":
		return any(row.mode == "live" for row in working)
	return bool(working) and _opened_by_payrexx()


def _opened_by_payrexx() -> bool:
	"""Connecting Payrexx lays a « Payrexx TWINT » down for every company, long before Payrexx opens TWINT to the merchant."""
	from payments.api import payrexx_setup

	online = payrexx_setup._status().get("online") or {}
	return not online.get("checked_at") or payrexx_setup.shop_can_take(online, METHOD)


# ---------------------------------------------------------------------------
# What the customer reads
# ---------------------------------------------------------------------------


def title_of(account: str, title: str, amount: float | None = None, currency: str | None = None) -> str:
	"""The name of a way to pay, where the customer chooses: the merchant's word, and TWINT with it when Stripe's page takes it for this
	`amount` (what is left to pay, in `currency`, the account's when it is not said). Whoever pays only by TWINT would not open « Card »."""
	try:
		return _("{0} or TWINT").format(title) if _is_offered_by(account, title, amount, currency) else title
	except Exception:
		# A word that cannot be found out never hides a way to pay
		frappe.log_error("Stripe: the name of its tile", frappe.get_traceback())
		return title


def _is_offered_by(account: str, title: str, amount: float | None, currency: str | None) -> bool:
	fields = ["payment_gateway", "company", "currency", "payment_account"]
	row = frappe.db.get_value("Payment Gateway Account", account, fields, as_dict=True)
	if not row or _kind_of(row.payment_gateway) != "stripe" or METHOD in title.lower():
		return False
	company = _company_of(row)
	currency = (
		currency or row.currency or frappe.get_cached_value("Company", company, "default_currency") or ""
	)
	if not fits(LEAST if amount is None else round(amount * 100), currency):
		return False
	provider = provider_behind(row.payment_gateway)
	return bool(provider and is_taken(provider, company))


def provider_behind(gateway: str) -> str | None:
	"""The provider that takes the online payments of a gateway of Stripe, None when it takes none."""
	from payments.integrations.stripe.payment_link import online_channel

	couple = online_channel(frappe.db.get_value("Payment Gateway", gateway, "gateway_controller"))
	return couple and couple[0]
