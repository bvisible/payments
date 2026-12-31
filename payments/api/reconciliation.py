# //// Neoffice — added file (no upstream equivalent). Turns a succeeded Payment Intent
# //// into the ERPNext payment record — a `Sales Invoice Payment` row on the POS or Sales
# //// Invoice, with the right mode of payment — idempotently, stamped by `reconciled_at`
# //// in the intent's metadata. Called from the Payment Intent doc_event wired in
# //// hooks.py, so callers never invoke it. Upstream stops at Payment Request /
# //// Integration Request and books nothing against the source document.
# //// Commits: 7dd1ab0 2026-05-13 "feat(payments): Phase 6 — auto-reconciliation Payment Intent → invoice payment row"
# ////          d904c00 2026-08-11 "fix(payments): do not reconcile a cancelled Payment Intent"
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""Auto-reconciliation — turn a succeeded Payment Intent into an ERPNext payment record.

When a Payment Intent transitions to ``succeeded`` we want the source-of-truth
document (Sales Invoice, POS Invoice, Web Form, …) to reflect the money it just
received. This module centralizes that logic:

- **POS Invoice / Sales Invoice**: append a ``Sales Invoice Payment`` line in
  the ``payments`` child table with the right ``mode_of_payment`` and amount.
- **A submitted Sales Invoice** takes no such row: its payment is a submitted
  ``Payment Entry`` against it, booked once per provider intent.
- Otherwise: log + skip (custom integrations can plug their own logic via
  ``doc_events`` on Payment Intent).

Reconciliation is **idempotent**: a flag ``reconciled_at`` is stored in the
Payment Intent's ``metadata_json``. A second invocation is a no-op.

The entry point ``reconcile_payment_intent`` is called from
:func:`payments.utils.hook.on_payment_intent_update` (wired in ``hooks.py``)
so callers don't need to know about it.
"""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe import _
from frappe.utils import flt, now_datetime, nowdate

from payments.utils.acting_as import acting_as


def reconcile_payment_intent(intent_name: str, commit: bool = True) -> dict[str, Any]:
	"""Idempotently reconcile a succeeded Payment Intent with its reference doc.

	Returns a dict ``{action, target_doctype, target_name, message}`` summarizing
	what happened. ``action`` is one of: ``skipped_not_succeeded``,
	``skipped_already_reconciled``, ``skipped_no_reference``,
	``invoice_payment_recorded``, ``unsupported_reference``.

	``commit=False`` is the doc_event's: it runs inside the save of the intent, and the
	transition that saved it commits once its Payment Event is written (``transition_to``).
	"""
	doc = frappe.get_doc("Payment Intent", intent_name)

	if doc.status != "succeeded":
		return {"action": "skipped_not_succeeded", "status": doc.status}

	md = doc.get_metadata() if hasattr(doc, "get_metadata") else {}
	if md.get("reconciled_at"):
		return {
			"action": "skipped_already_reconciled",
			"reconciled_at": md["reconciled_at"],
		}

	if not doc.reference_doctype or not doc.reference_name:
		return {"action": "skipped_no_reference"}

	ref_dt = doc.reference_doctype
	ref_name = doc.reference_name

	# Mode of payment selection priority:
	# 1. explicit metadata.mode_of_payment (set by POSNext.pos_start_payment)
	# 2. fall back to the channel-specific default if configured
	mode_of_payment = (md.get("mode_of_payment") or "").strip() or None

	result: dict[str, Any]
	if ref_dt == "POS Invoice":
		result = _reconcile_pos_invoice(doc, ref_name, mode_of_payment)
	elif ref_dt == "Sales Invoice":
		result = _reconcile_sales_invoice(doc, ref_name, mode_of_payment)
	elif ref_dt == "Payment Request":
		# Webshop checkout intents point at a Payment Request; the webshop's
		# own ``payment_handler.handle_payment_success`` is responsible for
		# finalising the linked Sales Order. There is nothing for us to
		# reconcile on this side — silently skip (no log_error noise).
		result = {"action": "skipped_payment_request_webshop_owned", "reference_name": ref_name}
	elif ref_dt == "Gateway Payment Request":
		# //// Neoffice — Commera's checkout places and books the order itself (commera_swiss_payments/bridge.py).
		result = {"action": "skipped_gateway_payment_request", "reference_name": ref_name}
	else:
		frappe.log_error(
			"reconcile_payment_intent unsupported reference",
			f"intent={intent_name} ref_doctype={ref_dt} ref_name={ref_name}",
		)
		result = {"action": "unsupported_reference", "reference_doctype": ref_dt}

	# Always stamp reconciliation flag so the doc_event doesn't loop, even for
	# skipped / unsupported paths. ``db_update`` bypasses doc_events so we won't
	# trigger ourselves recursively.
	md["reconciled_at"] = str(now_datetime())
	md["reconciliation_action"] = result.get("action")
	doc.metadata_json = json.dumps(md)
	doc.db_update()
	# //// Neoffice — maintenance#2296: from the doc_event this commit ended the save of the intent half-way: its
	# //// version, its search entry and the Payment Event of its transition came after it, and a failure there left
	# //// a succeeded intent with no event. The doc_event passes commit=False; a direct caller keeps the commit.
	if commit:
		frappe.db.commit()

	return result


# ----------------------------------------------------------------------------
# POS Invoice path — append a Sales Invoice Payment row in `payments` child table
# ----------------------------------------------------------------------------


def _reconcile_pos_invoice(intent, name: str, mode_of_payment: str | None) -> dict[str, Any]:
	if not frappe.db.exists("POS Invoice", name):
		return {
			"action": "skipped_missing_target",
			"reference_doctype": "POS Invoice",
			"reference_name": name,
		}

	pos_doc = frappe.get_doc("POS Invoice", name)
	# If already paid for the same provider_intent_id, skip.
	for row in pos_doc.get("payments") or []:
		if (row.get("reference_no") or "") == (intent.provider_intent_id or ""):
			return {
				"action": "skipped_already_paid",
				"reference_no": row.get("reference_no"),
			}

	mop = mode_of_payment or _default_mode_of_payment(pos_doc)
	if not mop:
		return {"action": "skipped_no_mode_of_payment"}

	major_amount = flt(intent.amount) / 100.0
	pos_doc.append(
		"payments",
		{
			"mode_of_payment": mop,
			"amount": major_amount,
			"reference_no": intent.provider_intent_id or intent.name,
		},
	)
	# Save without submit — POS Invoice submission is owned by POSNext logic.
	pos_doc.save(ignore_permissions=True)
	return {
		"action": "invoice_payment_recorded",
		"target_doctype": "POS Invoice",
		"target_name": name,
		"mode_of_payment": mop,
		"amount": major_amount,
	}


# ----------------------------------------------------------------------------
# Sales Invoice path — same idea (Sales Invoice has the same `payments` table when is_pos)
# ----------------------------------------------------------------------------


def _reconcile_sales_invoice(intent, name: str, mode_of_payment: str | None) -> dict[str, Any]:
	if not frappe.db.exists("Sales Invoice", name):
		return {
			"action": "skipped_missing_target",
			"reference_doctype": "Sales Invoice",
			"reference_name": name,
		}

	si = frappe.get_doc("Sales Invoice", name)
	# A submitted invoice refuses a new `payments` row (« Cannot edit a submitted document »): the save failed and
	# was logged again at every later save of the intent. A card taken for an invoice already sent — a garage's at
	# the car's handover — is a Payment Entry against it, as the office would book it (21.10).
	if si.docstatus == 1:
		return _payment_entry(intent, si, mode_of_payment)
	if si.docstatus == 2:
		return {
			"action": "skipped_cancelled_target",
			"reference_doctype": "Sales Invoice",
			"reference_name": name,
		}
	# Skip if already paid via this provider_intent_id.
	for row in si.get("payments") or []:
		if (row.get("reference_no") or "") == (intent.provider_intent_id or ""):
			return {"action": "skipped_already_paid", "reference_no": row.get("reference_no")}

	mop = mode_of_payment or _default_mode_of_payment(si)
	if not mop:
		return {"action": "skipped_no_mode_of_payment"}

	major_amount = flt(intent.amount) / 100.0
	si.append(
		"payments",
		{
			"mode_of_payment": mop,
			"amount": major_amount,
			"reference_no": intent.provider_intent_id or intent.name,
		},
	)
	si.save(ignore_permissions=True)
	return {
		"action": "invoice_payment_recorded",
		"target_doctype": "Sales Invoice",
		"target_name": name,
		"mode_of_payment": mop,
		"amount": major_amount,
	}


def _system_rights():
	"""The name neoffice_theme and neoffice_activity ask for."""
	return acting_as("Administrator")


def _payment_entry(intent, si, mode_of_payment: str | None) -> dict[str, Any]:
	"""The payment of a submitted Sales Invoice: a Payment Entry against it, at the intent's amount, through the
	mode of payment's account, with the provider's id as its reference — and never twice for one intent."""
	reference = intent.provider_intent_id or intent.name
	existing = frappe.db.get_value(
		"Payment Entry", {"reference_no": reference, "docstatus": ["<", 2]}, "name"
	)
	if existing:
		return {"action": "skipped_already_paid", "reference_no": reference, "payment_entry": existing}
	mop = mode_of_payment or _default_mode_of_payment(si)
	# //// Neoffice — a Sales Invoice that is no sale of a till (a booking paid on the web page) has no POS profile to
	# //// read a mode of payment from: its payment was never booked (« skipped_no_mode_of_payment », the intent
	# //// stamped as done, maintenance#2528). The one who opened the payment may say which gateway account the customer
	# //// chose (`metadata.gateway_account`), and its account takes the money.
	gateway_account = None if mop else _account_of_the_gateway(intent, si.company)
	if not mop and not gateway_account:
		return {"action": "skipped_no_mode_of_payment"}
	# //// Neoffice — maintenance#3019: two pages of one invoice paid 1.4 s apart. The second request read the invoice
	# //// before the first payment was saved (MariaDB's REPEATABLE READ shows a request its first snapshot), booked a
	# //// second entry, and died on the appointment's timestamp; its money came back by a side effect, with an Error Log
	# //// row. What is owed is read under a lock: the second waits for the first, finds the invoice paid, and books nothing.
	owed = frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount", for_update=True)
	if flt(owed) <= 0:
		# paid meanwhile, by another way: the money is there. Said once what may give it back has run (the booking's rule
		# gives back an appointment's second payment): the office has a row for a payment that is still kept, and only then.
		frappe.enqueue(
			"payments.api.reconciliation.report_a_payment_left_over",
			queue="short",
			intent_name=intent.name,
			invoice=si.name,
			reference=reference,
			enqueue_after_commit=True,
		)
		return {"action": "skipped_invoice_already_paid", "target_name": si.name}

	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	# //// Neoffice — erpnext 15.129 (upstream a7032457a1) made get_bank_cash_account, a method the browser may call,
	# //// ask the SESSION for the right to select the Company and the Mode of Payment. A card is booked in the session
	# //// of whoever saves the succeeded intent: a provider's webhook (Guest) or a portal customer has neither right, the
	# //// doc_event logged a PermissionError and the money captured was left unbooked against its invoice. The account is
	# //// read here through the helper upstream split out for the server's own callers (its set_account_for_mode_of_payment
	# //// does the same); an erpnext before 15.129 has no such helper, and its get_bank_cash_account checked no right.
	try:
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import (
			get_mode_of_payment_account,
		)
	except ImportError:
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import (
			get_bank_cash_account as get_mode_of_payment_account,
		)

	# //// Neoffice — neoffice-maintenance#2747: the clearing account a gateway or a till mode books to can be gone
	# //// (removed outside frappe on one site): the payment was refused (« is not permitted under Payment Entry »), its
	# //// invoice stayed unpaid with one line in the Error Log. The account is put back by the rule of the repair
	# //// sequence (clearing_accounts.put_back), the payment books to it, and the accountants are told.
	paid_to = gateway_account or get_mode_of_payment_account(mop, si.company)["account"]
	put_back = []
	if paid_to and not frappe.db.exists("Account", paid_to):
		put_back = _put_back_the_clearing_accounts(si.company)
		gateway_account = None if mop else _account_of_the_gateway(intent, si.company)
		paid_to = gateway_account or get_mode_of_payment_account(mop, si.company)["account"]

	major_amount = flt(intent.amount) / 100.0
	# The mode of payment's account for the invoice's company (it says so when it has none), the provider's id as
	# the reference: Neoffice's ERPNext takes both (get_payment_entry, its `//// Neoffice` arguments).
	# //// Neoffice — with the rights of the system, whoever the session is (see payments/utils/acting_as.py): upstream no longer
	# //// takes `ignore_permissions` and asks the session user for the right to create the entry.
	with acting_as("Administrator"):
		pe = get_payment_entry(
			"Sales Invoice",
			si.name,
			party_amount=major_amount,
			# //// Neoffice — past any early payment discount: the card was charged `major_amount`, ERPNext took the
			# //// discount off what is written, or refused the entry of a company without a discount account
			# //// (neoffice-maintenance#3945). The entry's own reference date is today's, below.
			reference_date="9999-12-31",
			reference_no=reference,
			mode_of_payment=mop,
			paid_to=paid_to,
		)
		pe.reference_date = nowdate()
		# //// Neoffice — a page opened before a part of the invoice was credited, or paid another way, takes more than the
		# //// invoice still asks. ERPNext allocates the whole of `party_amount` and refuses the entry (« Allocated Amount
		# //// cannot be greater than outstanding amount »): the card was charged and nothing was booked. What is over is
		# //// booked too, unallocated, for whoever gives it back. To drop when get_payment_entry caps what it allocates.
		_ask_no_more_than_is_owed(pe, flt(owed))
		pe.update(_session_of_the_till(intent, si.company, mop))
		pe.flags.ignore_permissions = True
		pe.insert()
		pe.submit()
	if put_back:
		_tell_the_accountants(put_back, si)
	return {
		"action": "payment_entry_submitted",
		"target_doctype": "Sales Invoice",
		"target_name": si.name,
		"payment_entry": pe.name,
		"mode_of_payment": mop,
		"amount": major_amount,
	}


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------


def _session_of_the_till(intent, company: str, mode_of_payment: str | None) -> dict[str, Any]:
	"""The till session this payment was asked at (`metadata.till_session`, neoffice_activity's « Collect », 31.12.2026), for its closing to
	count it: nothing without one, without a till application, or once the session is closed. It never stops the booking of money already
	taken; a lock error goes up, and the booking is done again (`on_payment_intent_after_update`)."""
	session = (intent.get_metadata() or {}).get("till_session")
	if not session or not mode_of_payment or "pos_next" not in frappe.get_installed_apps():
		return {}
	try:
		from pos_next.counter_payments import count_if_still_open
	except ImportError:  # a POS Next of before this question
		return {}
	return count_if_still_open(session, company, mode_of_payment)


def _ask_no_more_than_is_owed(entry, owed: float) -> None:
	"""The rows of a payment brought down, in their order, to what its invoice still asks."""
	for row in entry.references:
		row.allocated_amount = min(flt(row.allocated_amount), owed)
		owed = flt(owed - row.allocated_amount, 2)
	entry.set("references", [row for row in entry.references if row.allocated_amount])


def report_a_payment_left_over(intent_name: str, invoice: str, reference: str) -> None:
	"""A card payment for an invoice already paid, still kept once the save that found it is over (maintenance#3019): the
	office gives it back or books it. One given back meanwhile (an appointment's second payment) is no case for the office.
	"""
	if frappe.db.get_value("Payment Intent", intent_name, "status") == "refunded":
		return
	frappe.log_error(
		"Card payment for an invoice already paid",
		f"intent={intent_name} invoice={invoice} reference={reference}",
	)


def _account_of_the_gateway(intent, company: str) -> str | None:
	"""The account of the Payment Gateway Account the intent says the customer paid by (`metadata.gateway_account`), when it is a gateway
	of this company with an account; else None."""
	name = (
		(intent.get_metadata() or {}).get("gateway_account") if hasattr(intent, "get_metadata") else None
	)
	if not name:
		return None
	return (
		frappe.db.get_value(
			"Payment Gateway Account", {"name": name, "company": company}, "payment_account"
		)
		or None
	)


#: Who is told that a clearing account was put back: the company's accountants (frappe.tests.roles « accountant »,
#: « head_accountant »).
ACCOUNTANT_ROLES = ("Accounts Manager", "Accounts User")


def _put_back_the_clearing_accounts(company: str) -> list[dict]:
	"""The company's clearing accounts that went missing, put back by the repair's own rule (never by hand)."""
	from payments.setup import clearing_accounts

	with acting_as("Administrator"):
		return clearing_accounts.put_back(only=[company])


def _accountants_of(company: str) -> list[str]:
	"""The enabled desk users with an accounting role who may see this company (no user permission keeps them out)."""
	from frappe.core.doctype.user_permission.user_permission import get_user_permissions

	users = set(
		frappe.get_all(
			"Has Role", filters={"parenttype": "User", "role": ["in", ACCOUNTANT_ROLES]}, pluck="parent"
		)
	)
	out = []
	for user in sorted(users - {"Administrator", "Guest"}):
		row = frappe.db.get_value("User", user, ["enabled", "user_type"], as_dict=True)
		if not row or not row.enabled or row.user_type != "System User":
			continue
		allowed = get_user_permissions(user).get("Company")
		if allowed and company not in {entry.get("doc") for entry in allowed}:
			continue
		out.append(user)
	return out


def _tell_the_accountants(reports: list[dict], si) -> None:  # noqa: ANN001 - a Sales Invoice
	"""Never in silence: each accountant of the company is told the clearing account was missing, put back, and took
	the invoice's payment; with no accountant to tell, the Error Log says it."""
	from frappe.desk.doctype.notification_log.notification_log import make_notification_logs

	lang = frappe.db.get_single_value("System Settings", "language") or "en"
	users = _accountants_of(si.company)
	for report in reports:
		for provider, entry in report["providers"].items():
			if not entry.get("target"):
				continue
			subject = _(
				"The clearing account of {0} was missing. {1} was put back and the payment of invoice {2} was booked to it.",
				lang=lang,
			).format(provider, entry["target"], si.name)
			if not users:
				frappe.log_error("A clearing account was put back and no accountant was told", subject)
				continue
			make_notification_logs(
				{
					"subject": subject,
					"type": "Alert",
					"document_type": "Sales Invoice",
					"document_name": si.name,
					"from_user": "Administrator",
				},
				users,
			)


def _default_mode_of_payment(invoice_doc) -> str | None:
	"""Read the default Mode of Payment from the POS Profile when available."""
	profile = getattr(invoice_doc, "pos_profile", None)
	if not profile:
		return None
	try:
		profile_doc = frappe.get_doc("POS Profile", profile)
	except Exception:  # noqa: BLE001
		return None
	# POS Profile.payments is a child table with `mode_of_payment` + `default`.
	for row in getattr(profile_doc, "payments", []) or []:
		if row.get("default"):
			return row.get("mode_of_payment")
	# Fallback to the first row.
	rows = getattr(profile_doc, "payments", []) or []
	if rows:
		return rows[0].get("mode_of_payment")
	return None


# ----------------------------------------------------------------------------
# Frappe doc_event entry point
# ----------------------------------------------------------------------------


def on_payment_intent_after_update(doc, method=None):  # noqa: ANN001 — Frappe signature
	"""Wired in ``hooks.py`` ``doc_events``. Reconciles on every save where status=succeeded."""
	if not getattr(doc, "status", None) == "succeeded":
		return
	# A cancelled intent has nothing to reconcile, and reconcile_payment_intent ends
	# with db_update() to stamp its flag — which Frappe refuses on a cancelled
	# document ("Cannot edit cancelled document"). Without this guard, every
	# cancellation of a paid order logs an error that is pure noise, and noise in
	# Error Log is what hides the entries that matter.
	if getattr(doc, "docstatus", 0) == 2:
		return
	from payments.utils.all_or_nothing import all_or_nothing

	try:
		# //// Neoffice — maintenance#2296: a booking that failed half-way (a Payment Entry inserted, its submit
		# //// refused by frozen books or a missing fiscal year) was only logged, and what it had written committed
		# //// with the save: a submitted payment with no GL entry, which a later save took for « already paid ».
		# //// It is undone now: the invoice stays to pay, the intent stays unstamped, and its next save tries again.
		with all_or_nothing(f"reconcile {doc.name}"):
			reconcile_payment_intent(doc.name, commit=False)
	# //// Neoffice — maintenance#1831: a deadlock (1213) makes InnoDB roll the WHOLE transaction back, the write
	# //// of the intent's status that triggered this doc_event included. Catching it below turned that rollback
	# //// into a silent success: the request answered normally, the intent was still not paid and nothing said so
	# //// to the caller. A lock error is transient and says "do it again": it goes up, the request fails visibly,
	# //// and the caller (the webhook the provider resends, the poller's next pass, the till) tries again.
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		raise
	except Exception as exc:  # noqa: BLE001 — never break the save
		# The traceback matters more than the message here: this runs inside a
		# doc_event, so the failing write is usually several frames away from the
		# reconcile call, and "Cannot edit cancelled document" says nothing about
		# which document. Logging only repr(exc) cost a diagnosis already.
		frappe.log_error(
			"reconcile_payment_intent failed in doc_event",
			f"intent={doc.name} status={getattr(doc, 'status', '?')} "
			f"docstatus={getattr(doc, 'docstatus', '?')}: {exc!r}\n\n{frappe.get_traceback()}",
		)
