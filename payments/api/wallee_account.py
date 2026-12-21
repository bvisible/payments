# //// Neoffice — added file (no upstream equivalent). A payment account opened from the ERP (Jérémy,
# //// 2026-12-21: « three clicks »): the merchant sends its application from the Wallee page, Neoservice's hub
# //// opens its account at Wallee under the partner account it holds there, and once Wallee has activated it
# //// Neoffice fetches its own access and runs the same « Connect » as a key pasted by hand (wallee_setup.py).
# //// Without the hub's credential, or while the hub offers nothing, the page is what it was.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""The merchant's side of its payment account: what to show, the application, the signature, the set-up.

The hub is the truth: it holds the account, talks to Wallee and says where things stand. This site keeps the
last thing it was told, so that the page still says something when the hub is away, and what it alone knows:
who asked, whether to open the online shop, whether it is set up already.

Three gestures are the merchant's: open the account, send the application, sign on Wallee's page. The rest is
``_go_forward``: called when the page is looked at and every ten minutes until the account is set up.
"""

from __future__ import annotations

import json
import re
from typing import Any

import frappe
import requests
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.translate import print_language
from frappe.utils.synchronization import LockTimeoutError, filelock

from payments.api import wallee_setup

ROLES = wallee_setup.ROLES
STATE_KEY = "wallee_account"
PAGE = "/app/wallee-setup-wizard"

DEFAULT_HUB_URL = "https://neoservice.neoffice.me"
HUB_METHOD = "/api/method/neoffice_devops.api.wallee_partner."
CREDENTIAL_CONF = "instance_credential_wallee_partner"
CREDENTIAL_HEADER = "X-Instance-Credential"
#: Opening an account calls Wallee two or three times in a row; the other gestures ask for one thing.
OPENING_TIMEOUT = 90
TIMEOUT = 30

READY = "Ready"
CONNECTED = "Connected"
CLOSED = "Closed"

#: The card turnover below which the ordinary rate applies: a company whose whole turnover is under it is
#: certainly under it by card.
VOLUME_LIMIT = 250000
UNDER_LIMIT = "Under 250000"

#: What an application holds. The hub checks each value and says what is wrong with it; nothing else is forwarded,
#: and no value longer than any of the hub's limits, so that what this site keeps meanwhile stays small.
APPLICATION_FIELDS = (
	"company_name",
	"company_number",
	"street",
	"postcode",
	"city",
	"country",
	"iban",
	"contact_first_name",
	"contact_last_name",
	"contact_email",
	"contact_phone",
	"website",
	"volume_band",
)
APPLICATION_CHOICES = ("sells_in_shop", "sells_online")
LONGEST_VALUE = 200
#: The hub's own ceiling for one request.
MOST_TERMINALS = 20

_UID = re.compile(r"CHE[-\s]?(\d{3})[.\s]?(\d{3})[.\s]?(\d{3})", re.IGNORECASE)


class HubRefused(Exception):
	"""The hub said no, in words meant for the merchant."""


class HubSilent(Exception):
	"""The hub did not answer, or not to us: nothing the merchant can do about it."""


# ---------------------------------------------------------------------------
# The hub
# ---------------------------------------------------------------------------


def available() -> bool:
	"""Whether this site can ask for an account at all: the platform gave it its credential."""
	return bool(frappe.conf.get(CREDENTIAL_CONF))


def _hub(method: str, timeout: int = TIMEOUT, **payload: Any) -> Any:
	"""The hub's answer; HubRefused with its words, HubSilent for anything else."""
	try:
		answer = requests.post(
			(frappe.conf.get("wallee_hub_url") or DEFAULT_HUB_URL).rstrip("/") + HUB_METHOD + method,
			json=payload,
			headers={
				CREDENTIAL_HEADER: frappe.conf.get(CREDENTIAL_CONF) or "",
				"Accept": "application/json",
				"Accept-Language": frappe.local.lang or "fr",
			},
			timeout=timeout,
		)
	except requests.RequestException as error:
		raise HubSilent(type(error).__name__) from error
	try:
		body = answer.json()
	except ValueError:
		body = {}
	if not isinstance(body, dict):
		body = {}
	if answer.ok:
		return body.get("message")
	if answer.status_code == 417:
		raise HubRefused(_said(body) or _("Your request could not be sent."))
	raise HubSilent(f"HTTP {answer.status_code}")


def _said(body: dict) -> str:
	"""The words of a refusal, out of what Frappe answers."""
	try:
		messages = json.loads(body.get("_server_messages") or "[]")
		first = json.loads(messages[0]) if messages else {}
	except (ValueError, TypeError, IndexError):
		return ""
	return frappe.utils.strip_html(str(first.get("message") or "")) if isinstance(first, dict) else ""


# ---------------------------------------------------------------------------
# What this site keeps
# ---------------------------------------------------------------------------


def _state() -> dict[str, Any]:
	from payments.setup.provider_setup import read_state

	return read_state(STATE_KEY)


def _keep(state: dict[str, Any]) -> None:
	from payments.setup.provider_setup import write_state

	write_state(STATE_KEY, state)
	frappe.db.commit()


def _hear(told: dict[str, Any]) -> dict[str, Any]:
	"""Keep what the hub said of the account; the application itself goes once the account exists.

	The state is read again here, after the hub's answer: the page and the schedule ask at the same time, and one
	that wrote what it had read before asking would wipe out the set-up the other finished meanwhile.
	"""
	frappe.db.commit()  # what follows reads what the others have written since this request began
	state = _state()
	if told.get("state"):
		state["account"] = {key: value for key, value in told.items() if key not in ("open", "offer")}
		if not told.get("offer"):
			state.pop("application", None)
	else:
		state = {}
	_keep(state)
	return state


def _has_live_access() -> bool:
	name = wallee_setup._provider_name()
	return bool(
		wallee_setup._settings_name(name)
		and frappe.db.get_value("Payment Provider", {"name": name, "enabled": 1}, "mode") == "live"
	)


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------


# //// Neoffice — every method here is POST only (maintenance#1721): each keeps what the hub says, and looking at
# //// the page on the day the account becomes active sets it up.
@frappe.whitelist(methods=["POST"])
def get_account() -> dict[str, Any]:
	"""What the Wallee page shows.

	``view``: ``own`` (the page where one pastes one's own access), ``offer`` (nothing yet: open an account),
	``account`` (where the account stands). With ``own``, an ``offer`` may come along: a connection that takes no
	real payment yet does not hide the account Neoservice can open.
	"""
	frappe.only_for(ROLES)
	state = _state()
	if not available() or (not state.get("account") and _has_live_access()):
		return {"view": "own"}
	if _is_settled(state):
		return _account_view(state)
	try:
		told = _hub("status") or {}
	except (HubRefused, HubSilent):
		return _account_view(state, stale=True) if state.get("account") else {"view": "own"}

	if state or told.get("state"):
		state = _hear(told)
	if not told.get("state"):
		if not told.get("open"):
			return {"view": "own"}
		connected = wallee_setup._settings_name(wallee_setup._provider_name())
		return {
			"view": "own" if connected else "offer",
			"offer": told.get("offer"),
			"prefill": prefill(),
		}
	state = _go_forward(state)
	return _account_view(state, offer=told.get("offer"))


def _is_settled(state: dict[str, Any]) -> bool:
	return bool(state.get("set_up") and (state.get("account") or {}).get("state") == CONNECTED)


def _account_view(state: dict[str, Any], stale: bool = False, offer: dict | None = None) -> dict[str, Any]:
	view = {
		"view": "account",
		"account": state.get("account") or {},
		"set_up": bool(state.get("set_up")),
		"problem": state.get("problem") or "",
		"stale": stale,
	}
	if state.get("set_up"):
		view["setup"] = wallee_setup.get_status()
	if offer:
		view["offer"] = offer
		view["prefill"] = {**prefill(), **(state.get("application") or {})}
	return view


# ---------------------------------------------------------------------------
# What the ERP already knows
# ---------------------------------------------------------------------------


def prefill() -> dict[str, Any]:
	"""The application as far as this site can fill it; what is not known stays empty, for the merchant to say."""
	from payments.setup.provider_setup import companies_in_use

	company = next(iter(companies_in_use()), None)
	if not company:
		return _person()
	details = frappe.get_cached_doc("Company", company)
	return {
		"company_name": details.company_name or company,
		"company_number": _company_number(details),
		"website": details.get("website") or (frappe.utils.get_url() if _has_a_shop() else ""),
		**_address(company),
		"iban": _payout_iban(company),
		**_person(),
		"sells_in_shop": int(bool(frappe.db.exists("POS Profile", {"disabled": 0}))),
		"sells_online": int(_has_a_shop()),
		"volume_band": _volume_band(company),
	}


def _company_number(company) -> str:
	for fieldname in ("ch_uid_bfs", "tax_id"):
		found = _UID.search(str(company.get(fieldname) or ""))
		if found:
			return "CHE-{}.{}.{}".format(*found.groups())
	return ""


def _address(company: str) -> dict[str, str]:
	rows = frappe.get_all(
		"Address",
		filters=[
			["Dynamic Link", "link_doctype", "=", "Company"],
			["Dynamic Link", "link_name", "=", company],
			["Address", "disabled", "=", 0],
		],
		fields=["address_line1", "address_line2", "pincode", "city", "country"],
		order_by="is_your_company_address desc, is_primary_address desc, `tabAddress`.creation asc",
		limit=1,
	)
	if not rows:
		return {}
	row = rows[0]
	country = (frappe.db.get_value("Country", row.country, "code") or "ch") if row.country else "ch"
	return {
		"street": " ".join(part for part in (row.address_line1, row.address_line2) if part),
		"postcode": row.pincode or "",
		"city": row.city or "",
		"country": country.upper(),
	}


def _payout_iban(company: str) -> str:
	"""The company's own account, the default one first. A QR-IBAN receives QR-bills only: never proposed."""
	found = frappe.get_all(
		"Bank Account",
		filters={"is_company_account": 1, "company": company, "disabled": 0, "iban": ["is", "set"]},
		order_by="is_default desc, creation asc",
		pluck="iban",
	)
	if frappe.get_meta("Account").has_field("iban"):
		found += frappe.get_all(
			"Account",
			filters={"company": company, "disabled": 0, "iban": ["is", "set"]},
			order_by="creation asc",
			pluck="iban",
		)
	for iban in found:
		text = re.sub(r"\s+", "", iban or "").upper()
		if re.fullmatch(r"(CH|LI)\d{7}[0-9A-Z]{12}", text) and not 30000 <= int(text[4:9]) <= 31999:
			return " ".join(text[i : i + 4] for i in range(0, len(text), 4))
	return ""


def _person() -> dict[str, str]:
	user = frappe.get_cached_doc("User", frappe.session.user)
	return {
		"contact_first_name": user.first_name or "",
		"contact_last_name": user.last_name or "",
		"contact_email": user.email or "",
		"contact_phone": user.mobile_no or user.phone or "",
	}


def _has_a_shop() -> bool:
	return bool(
		frappe.db.exists("DocType", "Webshop Settings")
		and frappe.db.get_single_value("Webshop Settings", "enabled")
	)


def _volume_band(company: str) -> str:
	"""Chosen only when it is certain: a company that invoiced less than the limit in a year took less by card."""
	return UNDER_LIMIT if 0 < _invoiced_in_a_year(company) < VOLUME_LIMIT else ""


def _invoiced_in_a_year(company: str) -> float:
	"""By the query builder: Frappe 16 refuses a sum written as text in the fields of `get_all`, Frappe 15 has no other."""
	invoice = frappe.qb.DocType("Sales Invoice")
	total = (
		frappe.qb.from_(invoice)
		.select(Sum(invoice.base_grand_total))
		.where(invoice.company == company)
		.where(invoice.docstatus == 1)
		.where(invoice.is_return == 0)
		.where(invoice.posting_date > frappe.utils.add_days(frappe.utils.nowdate(), -365))
	).run()
	return frappe.utils.flt(total[0][0]) if total else 0.0


# ---------------------------------------------------------------------------
# The merchant's gestures
# ---------------------------------------------------------------------------


def _asked(method: str, timeout: int = TIMEOUT, **payload: Any) -> Any:
	"""A gesture at the hub; whatever it does not do is said to the merchant."""
	if not available():
		frappe.throw(_("Payment accounts cannot be opened from this Neoffice yet."))
	try:
		return _hub(method, timeout=timeout, **payload)
	except HubRefused as refusal:
		frappe.throw(str(refusal))
	except HubSilent as silence:
		frappe.log_error("Payment account: the hub did not answer", f"{method}: {silence}")
		frappe.throw(_("Neoservice does not answer right now. Try again in a few minutes."))


def _signed_in_person() -> dict[str, str]:
	"""Who makes the gesture: the proof of an agreement names a person (contract with Wallee, § 6.4)."""
	return {
		"name": frappe.utils.get_fullname(frappe.session.user),
		"email": frappe.db.get_value("User", frappe.session.user, "email") or "",
		"ip": getattr(frappe.local, "request_ip", None) or "",
	}


def _parsed(value: Any) -> dict[str, Any]:
	"""What the page sent as an object; empty for anything else, never an error nobody can read."""
	try:
		value = frappe.parse_json(value)
	except ValueError:
		return {}
	return value if isinstance(value, dict) else {}


def _as_sent(application: dict[str, Any]) -> dict[str, Any]:
	"""The application with its own fields only, each a short text or a choice."""
	kept: dict[str, Any] = {}
	for field in APPLICATION_FIELDS:
		if isinstance(application.get(field), str | int):
			kept[field] = str(application[field]).strip()[:LONGEST_VALUE]
	for field in APPLICATION_CHOICES:
		if field in application:
			kept[field] = int(frappe.utils.cint(application[field]) == 1)
	return kept


@frappe.whitelist(methods=["POST"])
def open_account(application: str | dict, accepted: str | dict) -> dict[str, Any]:
	"""Send the application and the two agreements; the account is opened at Wallee within the same call."""
	frappe.only_for(ROLES)
	application = _as_sent(_parsed(application))
	if not application:
		frappe.throw(_("The application is empty."))
	state = {
		"asked_by": frappe.session.user,
		"sells_online": application.get("sells_online", 0),
		"application": application,
	}
	# Kept before the hub is asked: an answer that comes after we stopped waiting is heard by the next look.
	_keep(state)
	told = _asked(
		"request_account",
		timeout=OPENING_TIMEOUT,
		application=application,
		accepted=_parsed(accepted),
		person=_signed_in_person(),
	)
	_hear(told or {})
	return get_account()


@frappe.whitelist(methods=["POST"])
def signing_link() -> str:
	"""Wallee's page where the merchant reviews its file and signs; asked for at each click, it may expire."""
	frappe.only_for(ROLES)
	url = str((_asked("signing_link") or {}).get("url") or "")
	if not url.startswith("https://"):
		frappe.throw(_("Wallee does not answer right now. Try again in a few minutes."))
	return url


@frappe.whitelist(methods=["POST"])
def ask_terminal(quantity: int | str, note: str | None = None) -> dict[str, Any]:
	"""Ask Neoservice for payment terminals; it orders them at Wallee for this account."""
	frappe.only_for(ROLES)
	count = frappe.utils.cint(quantity)
	if not 1 <= count <= MOST_TERMINALS:
		frappe.throw(_("Say how many terminals you need, from 1 to 20."))
	told = _asked("request_terminal", quantity=count, note=note or "", person=_signed_in_person())
	return _account_view(_hear(told or {}))


# ---------------------------------------------------------------------------
# On its own, once Wallee has activated the account
# ---------------------------------------------------------------------------


def _go_forward(state: dict[str, Any]) -> dict[str, Any]:
	"""Set this site up with its own access as soon as the account is active, then tell the hub it is done.

	One hand at a time: the page and the schedule can arrive together, and the hub makes a new key when the one
	it holds was handed over already. Whatever fails is said on the page and tried again at the next pass.
	"""
	if (state.get("account") or {}).get("state") not in (READY, CONNECTED) or _is_settled(state):
		return state
	try:
		with filelock("wallee_account_set_up", timeout=1):
			state = _state()
			if not state.get("set_up"):
				problem = _set_up(state)
				if problem:
					if problem != state.get("problem"):
						frappe.log_error("Payment account: not set up yet", problem)
					state["problem"] = problem
					_keep(state)
					return state
				state["set_up"] = True
				state.pop("problem", None)
				_keep(state)
				_tell_the_merchant(state)
			state = _hear(_hub("confirm_connected") or {})
			if state.pop("untold", None):
				_keep(state)
	except LockTimeoutError:
		pass  # another request is at it
	except (HubRefused, HubSilent) as answer:
		if str(answer) != state.get("untold"):  # once in the log, not at every pass
			frappe.log_error("Payment account: the hub was not told", str(answer))
			state["untold"] = str(answer)
			_keep(state)
	return state


def _set_up(state: dict[str, Any]) -> str:
	"""« Connect » with the access the hub holds for this site, then production; the reason when it fails."""
	try:
		access = _hub("access") or {}
	except (HubRefused, HubSilent):
		return _("Neoservice could not hand over the access yet.")
	if _takes_payments_elsewhere(access.get("space_id")):
		return _("This Neoffice already takes payments with another Wallee account: nothing was changed.")
	try:
		answer = wallee_setup.connect(
			space_id=str(access.get("space_id") or ""),
			user_id=str(access.get("user_id") or ""),
			authentication_key=access.get("key"),
		)
		if answer.get("ok"):
			wallee_setup.set_mode("live")
	except Exception:  # said on the page and tried again, never a page that does not open
		frappe.db.rollback()
		frappe.clear_messages()
		frappe.log_error("Payment account: the set-up stopped", frappe.get_traceback())
		return _("Connection failed")
	if not answer.get("ok"):
		return str(answer.get("error") or _("Connection failed"))
	if state.get("sells_online"):
		_open_the_shop()
	return ""


def _takes_payments_elsewhere(space_id) -> bool:
	"""A live access to another space, pasted while the account was on its way: what takes payments is never replaced."""
	if not _has_live_access():
		return False
	ours = wallee_setup._settings_name(wallee_setup._provider_name())
	return frappe.utils.cint(frappe.db.get_value("Wallee Settings", ours, "space_id")) != frappe.utils.cint(
		space_id
	)


def _open_the_shop() -> None:
	"""The merchant said it sells online: a payment means nobody takes in its shop yet goes to Wallee.

	One another provider takes stays with it: changing that is the merchant's choice, in « Payment settings ».
	"""
	from payments.api import payment_settings

	if not _has_a_shop():
		return
	try:
		for method in payment_settings.METHODS:
			means = payment_settings._shop()[method]
			ready = any(option["key"] == "wallee" and option["available"] for option in means["options"])
			if means["current"] == "none" and ready:
				payment_settings.set_shop_method(method, "wallee")
	except Exception:  # the till is ready all the same; the page links to « Payment settings »
		frappe.db.rollback()
		frappe.log_error("Payment account: the shop was not opened", frappe.get_traceback())


def _language_of(user: str | None) -> str:
	return (user and frappe.db.get_value("User", user, "language")) or wallee_setup._site_lang()


def _tell_the_merchant(state: dict[str, Any]) -> None:
	"""The person who asked learns it can take payments, days later, without having to come back and look."""
	user = state.get("asked_by")
	if not user or not frappe.db.get_value("User", user, "enabled"):
		return
	lang = _language_of(user)
	subject = _("You can take card and TWINT payments", lang=lang)
	email = frappe.db.get_value("User", user, "email")
	try:
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"subject": subject,
				"link": PAGE,
			}
		).insert(ignore_permissions=True)
		if email and frappe.utils.validate_email_address(email):
			frappe.sendmail(
				recipients=[email],
				subject=subject,
				message="<p>{}</p><p><a href='{}'>{}</a></p>".format(
					_("Your payment account is active: Neoffice set up the rest on its own.", lang=lang),
					frappe.utils.get_url(PAGE),
					_("Open the Wallee page", lang=lang),
				),
			)
		frappe.db.commit()
	except Exception:  # the account works whether or not the message left
		frappe.db.rollback()
		frappe.log_error("Payment account: the merchant was not told", frappe.get_traceback())


def follow_account() -> None:
	"""Every ten minutes (hooks.py): ask where the account stands while it is on its way, set it up when it is active."""
	state = _state()
	if not state or _is_settled(state) or not available():
		return
	if (state.get("account") or {}).get("state") == CLOSED:
		return
	# A scheduled job speaks English; what it keeps (« not set up yet, because… ») is read on the page by the merchant.
	with print_language(_language_of(state.get("asked_by"))):
		try:
			told = _hub("status") or {}
		except (HubRefused, HubSilent):
			return  # the next pass asks again
		state = _hear(told)
		if state:
			_go_forward(state)
