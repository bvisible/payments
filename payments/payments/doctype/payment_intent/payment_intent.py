# //// Neoffice — added file (no upstream equivalent). `Payment Intent` is the single
# //// fact table of the ontology (ADR-004 §5): one row per payment attempt whatever
# //// the PSP and the channel, plus the state machine (`ALLOWED_TRANSITIONS` and
# //// `transition_to`) that every driver and webhook goes through, writing a
# //// `Payment Event` per move. Upstream keeps no unified transaction record — each
# //// PSP settings doctype tracks its own, so nothing can be reported across PSPs.
# //// The two July fixes explain why `failed` is NOT terminal here: a soft PIN
# //// decline is retried by the PSP on the SAME provider intent, so a `succeeded`
# //// arriving after `payment_failed` was being dropped (card charged, cashier rang
# //// the sale again), and a settled intent kept the earlier decline code and read as
# //// "paid AND refused" in the desk and in reconciliation queries.
# //// Commits: e32ecf5 2026-05-13 "feat(payments): Phase 1 — unified payment driver layer (Provider × Channel × Driver)"
# ////          717f41d 2026-07-27 "fix(intent): failed n'est plus terminal - un refus PIN suivi d'une reprise reussie etait perdu"
# ////          db5d557 2026-07-27 "fix(intent): purger le code de refus quand l'intent finit par etre encaisse"
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE

import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime

# Allowed FSM transitions. Maps current_status -> set of acceptable next statuses.
# Terminal states (succeeded, canceled, refunded) cannot transition further except:
#   succeeded -> refunded (after a successful refund call)
#   failed -> succeeded/processing (PSP retried on the same intent, see below)
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
	"requires_action": {"processing", "succeeded", "failed", "canceled"},
	"processing": {"succeeded", "failed", "canceled"},
	"succeeded": {"refunded"},
	# `failed` is NOT final. Card-present declines are often SOFT: a reader that
	# answers `online_or_offline_pin_required` re-prompts the cardholder for the
	# PIN and the PSP retries on the SAME provider intent. Stripe then emits
	# `payment_intent.succeeded` AFTER `payment_intent.payment_failed`. While
	# `failed` was terminal we dropped that second event: the card was charged,
	# the cashier saw "declined" and rang the sale again -> double charge, and
	# the captured amount never reached the books.
	"failed": {"processing", "succeeded", "canceled"},
	# `canceled` stays final: cancelling is merchant/cardholder initiated and the
	# PSP will not capture afterwards.
	"canceled": set(),
	"refunded": set(),
}

TERMINAL_STATUSES: set[str] = {"succeeded", "failed", "canceled", "refunded"}

FEE_FIELDS = (
	"provider_fee_known",
	"provider_fee",
	"provider_fee_currency",
	"provider_fee_read_at",
	"provider_fee_reads",
)
# //// Neoffice — what is written on its own column, and that the save of another process must not put back
OWN_COLUMNS = (*FEE_FIELDS, "refunded_amount")


class PaymentIntent(Document):
	"""A unified fact-table row representing one payment attempt.

	Created on `create_intent()`, updated by webhook handlers or polls.
	"""

	def before_insert(self):
		# Stamp created_at if missing.
		if not self.created_at:
			self.created_at = now_datetime()

	def on_trash(self):
		# //// Neoffice — the number of a deleted payment is never given again. Frappe hands the last one back to the next document,
		# //// and providers know a payment by it: Stripe answered the next buyer of the same amount with the payment of an emptied
		# //// cart, already canceled, and Payrexx would name that number for a page still open somewhere.
		self.naming_series = None

	def before_save(self):
		# //// Neoffice — the fee is written on its columns alone, by payments/api/provider_fees.py, sometimes between the
		# //// moment another process read this payment and the moment it saves it: that save would put the old value back.
		# //// The same for what went back of it (gave_back).
		if not self.is_new():
			self.update(frappe.db.get_value(self.doctype, self.name, OWN_COLUMNS, as_dict=True) or {})

	def validate(self):
		self._validate_amount()
		self._validate_currency()
		self._validate_metadata_json()
		self._validate_next_action_payload()

	def _validate_amount(self):
		if self.amount is None or self.amount <= 0:
			frappe.throw(_("Amount must be a positive integer (smallest currency unit)"))

	def _validate_currency(self):
		if not self.currency:
			frappe.throw(_("Currency is required"))
		code = self.currency.strip().upper()
		if len(code) != 3 or not code.isalpha():
			frappe.throw(_("Currency must be an ISO 4217 3-letter code (got: {0})").format(self.currency))
		self.currency = code

	def _validate_metadata_json(self):
		if not self.metadata_json:
			return
		try:
			value = json.loads(self.metadata_json)
		except (ValueError, TypeError) as exc:
			frappe.throw(_("Metadata JSON is invalid: {0}").format(str(exc)))
		if not isinstance(value, dict):
			frappe.throw(_("Metadata JSON must be a JSON object (dict)"))

	def _validate_next_action_payload(self):
		if not self.next_action_payload:
			return
		try:
			json.loads(self.next_action_payload)
		except (ValueError, TypeError) as exc:
			frappe.throw(_("Next Action Payload JSON is invalid: {0}").format(str(exc)))

	# --------------------------------------------------------------------------------
	# FSM helpers
	# --------------------------------------------------------------------------------

	def transition_to(
		self,
		new_status: str,
		*,
		event_source: str = "api",
		webhook_event_log: str | None = None,
		payload_excerpt: str | None = None,
		error_code: str | None = None,
		error_message: str | None = None,
		ignore_invalid: bool = False,
	) -> bool:
		"""Atomically move this Intent to `new_status`, logging a Payment Event.

		Returns True if the transition happened, False if it was rejected by the FSM
		and `ignore_invalid=True`. Raises if `ignore_invalid=False` and the transition
		is not allowed.
		"""
		current = self.status
		if new_status == current:
			# Idempotent — webhook replays should not fail.
			return False

		allowed = ALLOWED_TRANSITIONS.get(current, set())
		if new_status not in allowed:
			# //// Neoffice — maintenance#3019: a payment already given back keeps sending the states of its transaction
			# //// (Wallee's FULFILL and COMPLETED after the refund): its money has gone back, nothing is lost, and each of them
			# //// wrote a row (33 in a night of tests). `canceled -> succeeded` and the rest stay written: money nobody booked.
			if ignore_invalid and current == "refunded" and new_status == "succeeded":
				return False
			if ignore_invalid:
				# Never drop a rejected transition silently: a swallowed
				# `succeeded` means money captured by the PSP that nobody
				# booked. Callers pass ignore_invalid to survive replays, not
				# to hide state loss.
				frappe.log_error(
					"Payment Intent: rejected FSM transition",
					f"intent={self.name} {current} -> {new_status} "
					f"(source={event_source}, webhook_event_log={webhook_event_log})\n"
					f"payload={payload_excerpt or ''}",
				)
				return False
			frappe.throw(
				_("Invalid FSM transition for Payment Intent {0}: {1} -> {2}").format(
					self.name, current, new_status
				)
			)

		# Update fields atomically.
		self.status = new_status
		if error_code is not None:
			self.error_code = error_code
		if error_message is not None:
			self.error_message = error_message
		if new_status == "succeeded" and error_code is None and error_message is None:
			# A settled intent must not keep the decline reason of an earlier
			# attempt: it would read as "paid AND refused" in the desk and in
			# any reconciliation query filtering on error_code.
			self.error_code = None
			self.error_message = None
		if new_status in TERMINAL_STATUSES:
			# Always re-stamp: a `failed` intent that the PSP later settles must
			# carry the time of the SETTLEMENT, not of the earlier decline.
			self.completed_at = now_datetime()
		self.save(ignore_permissions=True)

		self._log_event(current, new_status, event_source, payload_excerpt, webhook_event_log)
		# //// Neoffice — maintenance#2296: a settled payment is committed once the move is whole (its status, its
		# //// booking, its Payment Event). The doc_event of reconciliation committed it from inside the save, before
		# //// this event was written, so a failure here left a succeeded intent with no event. The commit stays (a
		# //// return page is a GET, which Frappe rolls back): it comes after the event now.
		if new_status == "succeeded":
			frappe.db.commit()
		return True

	# //// Neoffice — a payment can go back in several parts: one sheet, paid once, whose bookings are cancelled one after the
	# //// other. The status is « refunded » from the first part on, and said nothing of the rest: the second cancellation
	# //// announced its amount and asked for nothing (26.12.2026). `refunded_amount` says how much went back; a payment given
	# //// back before this column existed, or from the provider's own page, keeps 0: how much went back is not known here.
	def gave_back(self, amount: int, *, event_source: str, payload_excerpt: str, **details) -> None:
		"""`amount` (smallest unit) went back at the provider: added to `refunded_amount`, the payment « refunded »."""
		self.db_set("refunded_amount", (self.refunded_amount or 0) + int(amount), update_modified=False)
		if self.status == "refunded":
			self._log_event("refunded", "refunded", event_source, payload_excerpt)
			return
		self.transition_to(
			"refunded",
			event_source=event_source,
			payload_excerpt=payload_excerpt,
			ignore_invalid=True,
			**details,
		)

	def _log_event(
		self,
		from_status: str,
		to_status: str,
		event_source: str,
		payload_excerpt: str | None = None,
		webhook_event_log: str | None = None,
	) -> None:
		"""One row of `Payment Event`, the history of this payment."""
		frappe.get_doc(
			{
				"doctype": "Payment Event",
				"intent": self.name,
				"from_status": from_status,
				"to_status": to_status,
				"event_source": event_source,
				"webhook_event_log": webhook_event_log,
				"payload_excerpt": (payload_excerpt or "")[:140],
			}
		).insert(ignore_permissions=True)

	def get_metadata(self) -> dict:
		"""Return parsed metadata dict."""
		if not self.metadata_json:
			return {}
		try:
			return json.loads(self.metadata_json)
		except (ValueError, TypeError):
			return {}
