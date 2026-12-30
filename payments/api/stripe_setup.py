# //// Neoffice — added file (no upstream equivalent). Backend of the Stripe setup page, on the layout of the Wallee and Payrexx
# //// ones. Stripe had no page: a form of upstream's (Stripe Settings) for the shop, records written by hand for the rest. Two
# //// keys and « Connect » now lay everything down: the shop's page, the down payments, the ERP side, the webhook.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""Stripe in one gesture: paste the two keys, connect; or connect with those the shop already has.

The keys live in one place, ``Stripe Settings``, which the shop's page reads; the Payment Provider names that record
(``stripe_settings`` in its credentials) and keeps the webhook's secret, which only it uses.
"""

from __future__ import annotations

import json
import re
from itertools import chain, count
from typing import Any

import frappe
from frappe import _

from payments.drivers.stripe import twint
from payments.drivers.stripe.web_driver import CHANNEL
from payments.setup.provider_setup import (
	companies_in_use,
	ensure_clearing_account,
	ensure_gateway_account,
	read_state,
	shop_company,
	shop_gateway_account,
	write_state,
)

ROLES = ("System Manager", "Accounts Manager")
STATUS_KEY = "stripe_setup_status"
DRIVER = "payments.drivers.stripe.web_driver.StripeWebDriver"

_KEY = re.compile(r"^(?P<kind>pk|sk|rk)_(?P<mode>test|live)_(?P<rest>\w+)$")


def _provider_name() -> str:
	"""The Stripe provider of this site: an enabled one first, a live one before a test one, else « stripe »."""
	return (
		frappe.db.get_value(
			"Payment Provider",
			{"driver_class": ["like", "payments.drivers.stripe.%"]},
			"name",
			order_by="enabled desc, mode asc",
		)
		or "stripe"
	)


def provider_of(settings: str) -> str | None:
	"""The enabled provider these Stripe Settings work through: the one that names them, else one with the same secret key."""
	names = frappe.get_all(
		"Payment Provider",
		filters={"driver_class": ["like", "payments.drivers.stripe.%"], "enabled": 1},
		pluck="name",
		order_by="creation asc",
	)
	own = {name: frappe.get_doc("Payment Provider", name).get_credentials() for name in names}
	named = next((name for name in names if own[name].get("stripe_settings") == settings), None)
	if named:
		return named
	secret = _secret_of(frappe.get_doc("Stripe Settings", settings))
	return next((name for name in names if secret and own[name].get("secret_key") == secret), None)


def pay_on_our_page(settings) -> None:
	"""Keys that were typed in the form of Stripe Settings, or were there before our page: their payments go through a provider like
	those of « Connect », and there is nothing else to fill in. Asks nothing of Stripe: without its webhook, the return page and the
	sweep read each payment.

	A provider or a channel somebody switched off stays off."""
	publishable, secret = settings.publishable_key or "", _secret_of(settings)
	name = provider_of(settings.name)
	if _what_is_wrong(publishable, secret) or (not name and _switched_off(settings.name)):
		return
	provider = name and frappe.get_doc("Payment Provider", name)
	if not provider or provider.get_credentials().get("stripe_settings") != settings.name:
		provider = _save_provider(provider, settings.name, publishable)
	if not frappe.db.exists("Provider Channel Settings", {"provider": provider.name, "channel": CHANNEL}):
		_bind(provider.name)


def _switched_off(settings: str) -> bool:
	return any(
		frappe.get_doc("Payment Provider", name).get_credentials().get("stripe_settings") == settings
		for name in frappe.get_all(
			"Payment Provider",
			filters={"driver_class": ["like", "payments.drivers.stripe.%"], "enabled": 0},
			pluck="name",
		)
	)


def _provider():
	name = _provider_name()
	return frappe.get_doc("Payment Provider", name) if frappe.db.exists("Payment Provider", name) else None


def _settings(provider=None):
	"""The Stripe Settings the provider names, else the one whose tile is in the shop, else the first; None without any."""
	named = provider and provider.get_credentials().get("stripe_settings")
	if named and frappe.db.exists("Stripe Settings", named):
		return frappe.get_doc("Stripe Settings", named)
	names = frappe.get_all("Stripe Settings", pluck="name", order_by="creation asc")
	if not names:
		return None
	from payments.api.payment_settings import _shop_rows

	shown = {
		frappe.db.get_value("Payment Gateway Account", row.payment_gateway_account, "payment_gateway")
		for row in _shop_rows()
	}
	return frappe.get_doc("Stripe Settings", next((n for n in names if _gateway(n) in shown), names[0]))


def shop_account() -> dict[str, Any] | None:
	"""The Stripe account the page shows, for a shop with a screen of its own (Commera): it reads its keys there at each payment.

	« on »: it takes payments, nobody switched its provider or the online channel off. « tells »: Stripe tells this site of
	each payment. None without any account."""
	settings = _settings(_provider())
	if not settings:
		return None
	provider = provider_of(settings.name)
	own = frappe.get_doc("Payment Provider", provider).get_credentials() if provider else {}
	return {
		"settings": settings.name,
		"on": bool(provider and _is_bound(provider)),
		"tells": bool(own.get("webhook_secret")),
	}


def _is_bound(provider: str) -> bool:
	return bool(
		frappe.db.exists(
			"Provider Channel Settings", {"provider": provider, "channel": CHANNEL, "enabled": 1}
		)
	)


def _gateway(settings: str) -> str:
	return f"Stripe-{settings}"


def _secret_of(settings) -> str:
	return (settings and settings.get_password("secret_key", raise_exception=False)) or ""


def _mode_of(key: str | None) -> str | None:
	found = _KEY.match(key or "")
	return found and found["mode"]


def _account_of(key: str | None) -> str | None:
	"""What the two keys of one Stripe account share: its number, which every key made since 2018 begins with (« 51… »)."""
	rest = (_KEY.match(key or "") or {"rest": ""})["rest"]
	return rest[:16] if rest.startswith("51") else None


def _what_is_wrong(publishable: str, secret: str) -> str | None:
	"""Why these two keys cannot work together, before anything is asked of Stripe."""
	if not publishable or not secret:
		return _("The publishable key and the secret key are both required")
	first, second = _KEY.match(publishable), _KEY.match(secret)
	if not first or first["kind"] != "pk":
		return _("The publishable key begins with « pk_ »")
	if not second or second["kind"] == "pk":
		return _("The secret key begins with « sk_ »")
	if first["mode"] != second["mode"]:
		return _("One key is a test key and the other a live key")
	if _account_of(publishable) and _account_of(secret) and _account_of(publishable) != _account_of(secret):
		return _("The two keys come from two Stripe accounts")
	return None


def _another_account_works_here(provider, secret: str) -> str | None:
	"""Why the shop's keys, which nobody pasted, may not take the place of the provider's own: a card reader set up by hand may work
	on another Stripe account, or for real while the shop is on test keys. It would stop, and its payments could not go back."""
	own = provider and provider.get_credentials()
	if not own or own.get("stripe_settings") or own.get("secret_key") in (None, "", secret):
		return None
	same_account = _account_of(own["secret_key"]) and _account_of(own["secret_key"]) == _account_of(secret)
	if same_account and _mode_of(own["secret_key"]) == _mode_of(secret):
		return None
	return _("Another Stripe account is already in use here: paste the two keys to use")


def refuses_publishable(key: str) -> str | None:
	"""A publishable key cut in the pasting has the right form and is of no use: every page of payment would then open on fields
	Stripe does not draw. Nothing can be read with it, so Stripe is asked for a token of nothing: a key it knows is told what is
	missing, and nothing is made."""
	import stripe

	try:
		stripe.Token.create(api_key=key)
	except stripe.error.InvalidRequestError:
		return None
	except stripe.error.AuthenticationError:
		return _("Stripe refused the publishable key")
	except stripe.error.StripeError as exc:
		return str(exc)[:300] or _("Connection failed")
	return None


def _what_stripe_refuses(publishable: str, secret: str) -> str | None:
	import stripe

	try:
		stripe.Balance.retrieve(api_key=secret)
	except stripe.error.AuthenticationError:
		return _("Stripe refused the secret key")
	except stripe.error.StripeError as exc:
		return str(exc)[:300] or _("Connection failed")
	return refuses_publishable(publishable)


# //// Neoffice — POST only (maintenance#1721): it saves credentials and acts at Stripe.
@frappe.whitelist(methods=["POST"])
def connect(publishable_key: str | None = None, secret_key: str | None = None) -> dict[str, Any]:
	"""Prove the keys, save them, bind the online channel, lay down the ERP side, set up the webhook.

	A key left empty is the one already there: a shop that takes cards by Stripe connects without pasting anything. A key that is
	refused changes nothing.
	"""
	frappe.only_for(ROLES)
	provider = _provider()
	settings = _settings(provider)
	publishable = (publishable_key or "").strip() or (settings and settings.publishable_key) or ""
	secret = (secret_key or "").strip() or _secret_of(settings)
	problem = (
		_what_is_wrong(publishable, secret)
		or (not (secret_key or "").strip() and _another_account_works_here(provider, secret))
		or _what_stripe_refuses(publishable, secret)
	)
	if problem:
		return {"ok": False, "error": _("{0}. Nothing was changed.").format(problem), **get_status()}

	settings = _save_settings(settings, publishable, secret)
	provider = _save_provider(provider, settings.name, publishable)
	_bind(provider.name)
	status = read_state(STATUS_KEY)
	status["accounts"] = _prepare_erp(_gateway(settings.name))
	status["connected_by"] = frappe.session.user
	status["webhook"] = _ensure_webhook(provider.name)
	write_state(STATUS_KEY, status)
	frappe.db.commit()
	return {"ok": True, **get_status()}


def _save_settings(settings, publishable: str, secret: str):
	if not settings:
		settings = frappe.new_doc("Stripe Settings")
		settings.gateway_name = _("Card", lang=_site_lang())
	settings.publishable_key = publishable
	settings.secret_key = secret
	# Proven already, and its account comes from `_prepare_erp`
	settings.flags.laid_down_by_setup = True
	settings.flags.ignore_permissions = True
	settings.save()
	return settings


def _save_provider(provider, settings: str, publishable: str):
	if not provider:
		provider = frappe.new_doc("Payment Provider")
		names = chain(["stripe"], (f"stripe_{number}" for number in count(2)))
		provider.provider_name = next(n for n in names if not frappe.db.exists("Payment Provider", n))
		provider.display_label = "Stripe"
		provider.driver_class = DRIVER
	before = provider.get_credentials()
	kept = {k: before[k] for k in ("webhook_secret", "webhook_endpoint") if before.get(k)}
	if before.get("publishable_key") and _account_of(before["publishable_key"]) != _account_of(publishable):
		kept = {}
	provider.credentials_json = json.dumps({**kept, "stripe_settings": settings})
	provider.mode = _mode_of(publishable)
	provider.enabled = 1
	provider.flags.ignore_permissions = True
	provider.save()
	return provider


def _bind(provider: str) -> None:
	from payments.setup.payment_channels import provision_payment_channels

	provision_payment_channels(codes=[CHANNEL])
	existing = frappe.db.exists("Provider Channel Settings", {"provider": provider, "channel": CHANNEL})
	doc = (
		frappe.get_doc("Provider Channel Settings", existing)
		if existing
		else frappe.new_doc("Provider Channel Settings")
	)
	doc.update({"provider": provider, "channel": CHANNEL, "driver_class": DRIVER, "enabled": 1})
	doc.flags.ignore_permissions = True
	doc.save()


def _prepare_erp(gateway: str) -> dict[str, str]:
	from payments.setup import clearing_accounts

	accounts = {}
	for company in companies_in_use():
		account = ensure_clearing_account(company, clearing_accounts.label("Stripe"), gateway=gateway)
		if account:
			ensure_gateway_account(gateway, company, account)
			accounts[company] = account
	return accounts


def _ensure_webhook(provider: str) -> dict[str, Any]:
	from payments.api.terminal import ensure_stripe_webhook

	try:
		return {"endpoint_id": ensure_stripe_webhook(provider)["endpoint_id"]}
	except Exception as exc:  # said on the page; the sweep reads the payments meanwhile
		frappe.log_error("Stripe webhook setup failed", frappe.get_traceback())
		return {"error": str(exc)[:300] or _("Connection failed")}


def _site_lang() -> str:
	return frappe.db.get_single_value("System Settings", "language") or "en"


@frappe.whitelist()
def get_status() -> dict[str, Any]:
	"""What the page shows: the keys that are there (never the secret one), and each part's state."""
	frappe.only_for(ROLES)
	provider = _provider()
	settings = _settings(provider)
	state = read_state(STATUS_KEY)
	bound = bool(provider and provider.enabled and _is_bound(provider.name))
	gateway_account = settings and shop_gateway_account(_gateway(settings.name))
	twint_state, twint_detail = _twint(provider.name) if bound else ("todo", None)
	accounts = [a for a in (state.get("accounts") or {}).values() if frappe.db.exists("Account", a)]
	webhook = state.get("webhook") or {}
	screen = _shop_screen()
	return {
		"provider": settings
		and {
			"name": provider and provider.name,
			"publishable_key": settings.publishable_key,
			"has_key": bool(_secret_of(settings)),
			"connected": bound,
		},
		"rows": [
			{"key": "account", "state": "ok" if bound else "todo"},
			{
				"key": "accounting",
				"state": "ok" if accounts and gateway_account else "todo",
				"detail": ", ".join(accounts),
			},
			{"key": "online", "state": "ok" if bound else "todo"},
			{"key": "twint", "state": twint_state, "detail": twint_detail},
			{
				"key": "shop",
				"state": "ok" if (screen["on"] if screen else gateway_account) else "todo",
				"screen": screen,
			},
			{
				"key": "webhook",
				"state": "ok" if webhook.get("endpoint_id") else "error" if webhook.get("error") else "todo",
				"detail": webhook.get("error"),
			},
		],
		"mode": (settings and _mode_of(settings.publishable_key)) or "unknown",
	}


def _shop_screen() -> dict[str, Any] | None:
	"""Where the shop's own switch for Stripe is, and how it stands ({"on", "url"}); None with a shop set up in the ERP."""
	found = frappe.get_hooks("payments_shop_screen")
	return frappe.get_attr(found[-1])() if found else None


def _twint(provider: str) -> tuple[str, str | None]:
	"""TWINT beside the card: « ok » when the page takes it, else why not. Stripe is asked again each time: the merchant opens this
	page when she comes back from switching it on there."""
	at_stripe = twint.at_stripe(provider, fresh=True)
	named = twint.named_methods(provider)
	if named and twint.METHOD not in named:
		return "off", None
	other = None if named else twint.other_way(shop_company())
	if other:
		return "elsewhere", _name_of(other)
	if at_stripe is None:
		return "unknown", None
	return ("ok" if at_stripe else "todo"), None


def _name_of(gateway: str) -> str:
	"""« Payrexx » for « Payrexx TWINT »: the provider, as the Payment settings name it."""
	return _("TWINT direct") if gateway.lower().startswith("twint") else gateway.split("-")[0].split()[0]


# //// Neoffice — POST only (maintenance#1721): it acts at Stripe.
@frappe.whitelist(methods=["POST"])
def setup_webhook() -> dict[str, Any]:
	"""Set the webhook up again (after a failure or a change of address)."""
	frappe.only_for(ROLES)
	provider = _provider()
	if not provider:
		frappe.throw(_("Stripe is not connected yet"))
	state = read_state(STATUS_KEY)
	state["webhook"] = _ensure_webhook(provider.name)
	write_state(STATUS_KEY, state)
	frappe.db.commit()
	return get_status()
