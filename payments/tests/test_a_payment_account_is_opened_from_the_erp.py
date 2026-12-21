# //// Neoffice — added file (no upstream equivalent). The payment account opened from the Wallee page
# //// (payments/api/wallee_account.py): what the merchant is shown, what leaves for Neoservice's hub, and the
# //// set-up that follows on its own. The hub is played at the HTTP call: no test reaches it or Wallee.
"""The merchant opens its payment account in three gestures; the rest happens once, and says so when it cannot."""

import json
from unittest.mock import patch

import frappe
import requests
from frappe.tests.roles import as_role
from frappe.tests.utils import FrappeTestCase

from payments.api import payment_settings, wallee_account, wallee_setup

OFFER = {
	"rates": [
		{"band": "Under 250000", "label": "1.2 %", "details": ""},
		{"band": "From 250000", "label": "1 %", "details": ""},
	],
	"fees": "Terminal: CHF 5.00 a month.",
	"texts": [
		{"kind": "remuneration", "version": "R1", "title": "R", "summary": "", "text": "r"},
		{"kind": "data_processing", "version": "D1", "title": "D", "summary": "s", "text": "d"},
	],
}
NOTHING_YET = {"open": True, "state": None, "offer": OFFER}
APPLICATION = {"company_name": "_Test Merchant", "iban": "CH9300762011623852957", "sells_online": 1}
AGREED = {"remuneration": "R1", "data_processing": "D1"}


def _told(state: str, **more) -> dict:
	return {"open": True, "state": state, "waiting_for": "Wallee", "company_name": "_Test Merchant", **more}


class _Answer:
	def __init__(self, status_code: int, body: dict):
		self.status_code = status_code
		self.ok = status_code < 400
		self._body = body

	def json(self):
		return self._body


class Hub:
	"""Neoservice's hub as this site sees it: one answer per method, every call remembered."""

	def __init__(self, **answers):
		self.answers = answers
		self.calls = []

	def post(self, url, json=None, headers=None, timeout=None):
		method = url.rsplit(".", 1)[1]
		self.calls.append((method, json, headers))
		answer = self.answers.get(method)
		if isinstance(answer, Exception):
			raise answer
		if isinstance(answer, _Answer):
			return answer
		return _Answer(200, {"message": answer})

	def asked(self, method: str) -> list[dict]:
		return [payload for name, payload, _headers in self.calls if name == method]


class TestPaymentAccount(FrappeTestCase):
	def setUp(self):
		self.hold(patch.object(frappe.db, "commit"))
		self.addCleanup(frappe.db.rollback)
		self.addCleanup(frappe.set_user, "Administrator")
		self.addCleanup(self._conf, frappe.conf.get(wallee_account.CREDENTIAL_CONF))
		frappe.set_user("Administrator")  # the scene only
		self._conf("_test-credential")
		frappe.db.set_global(wallee_account.STATE_KEY, "{}")
		self.own_access(None)

	def hold(self, context):
		"""A patch in place until the end of the test."""
		value = context.__enter__()
		self.addCleanup(context.__exit__, None, None, None)
		return value

	def _conf(self, credential):
		frappe.conf[wallee_account.CREDENTIAL_CONF] = credential

	def own_access(self, mode: str | None):
		"""The access pasted by hand this site has: none, one in test, one in production."""
		self.hold(
			patch.object(wallee_setup, "_settings_name", return_value="_test-settings" if mode else None)
		)
		self.hold(patch.object(wallee_account, "_has_live_access", return_value=mode == "live"))

	def with_hub(self, **answers) -> Hub:
		hub = Hub(**answers)
		self.hold(patch.object(wallee_account.requests, "post", hub.post))
		return hub

	def keep(self, **state):
		frappe.db.set_global(wallee_account.STATE_KEY, json.dumps(state))

	def set_up_with(self, ok: bool = True, error: str = "") -> dict:
		"""The « Connect » of the page, watched: it has its own tests."""
		seen = {"connect": [], "mode": []}

		def connect(space_id, user_id, authentication_key=None):
			seen["connect"].append((space_id, user_id, authentication_key))
			return {"ok": ok, "error": error}

		self.hold(patch.object(wallee_setup, "connect", connect))
		self.hold(patch.object(wallee_setup, "set_mode", lambda mode: seen["mode"].append(mode)))
		self.hold(patch.object(wallee_setup, "get_status", lambda: {"rows": [], "mode": "live"}))
		return seen

	def look(self):
		with as_role("head_accountant"):
			return wallee_account.get_account()

	# ---- what the page shows ----

	def test_without_the_hubs_credential_the_page_is_what_it_was(self):
		self._conf(None)
		hub = self.with_hub()
		self.assertEqual(self.look(), {"view": "own"})
		self.assertEqual(hub.calls, [])

	def test_a_merchant_who_takes_payments_already_is_offered_nothing(self):
		self.own_access("live")
		hub = self.with_hub()
		self.assertEqual(self.look(), {"view": "own"})
		self.assertEqual(hub.calls, [])

	def test_a_merchant_without_an_access_reads_the_offer_and_its_file_filled_in(self):
		hub = self.with_hub(status=NOTHING_YET)
		shown = self.look()
		self.assertEqual(shown["view"], "offer")
		self.assertEqual(shown["offer"], OFFER)
		self.assertTrue(shown["prefill"]["company_name"])
		self.assertEqual(hub.calls[0][2][wallee_account.CREDENTIAL_HEADER], "_test-credential")

	def test_an_access_still_in_test_keeps_its_page_with_the_offer_beside_it(self):
		self.own_access("test")
		self.with_hub(status=NOTHING_YET)
		shown = self.look()
		self.assertEqual((shown["view"], shown["offer"]), ("own", OFFER))

	def test_while_the_hub_offers_nothing_or_does_not_answer_the_page_is_what_it_was(self):
		self.with_hub(status={"open": False, "state": None, "offer": None})
		self.assertEqual(self.look(), {"view": "own"})
		self.with_hub(status=requests.ConnectionError("away"))
		self.assertEqual(self.look(), {"view": "own"})
		self.with_hub(status=_Answer(502, {}))
		self.assertEqual(self.look(), {"view": "own"})

	def test_an_account_on_its_way_is_still_shown_while_the_hub_is_away(self):
		self.keep(account=_told("To Sign"))
		self.with_hub(status=requests.Timeout("away"))
		shown = self.look()
		self.assertEqual(
			(shown["view"], shown["account"]["state"], shown["stale"]), ("account", "To Sign", True)
		)

	def test_the_gestures_are_refused_to_someone_who_does_not_keep_the_accounts(self):
		self.with_hub(status=NOTHING_YET)
		with as_role("accountant"):
			for gesture in (
				wallee_account.get_account,
				wallee_account.signing_link,
				lambda: wallee_account.open_account(APPLICATION, AGREED),
				lambda: wallee_account.ask_terminal(1),
			):
				self.assertRaises(frappe.PermissionError, gesture)

	# ---- the application ----

	def test_the_application_leaves_with_the_two_agreements_and_who_gave_them(self):
		hub = self.with_hub(request_account=_told("To Sign"), status=_told("To Sign"))
		with as_role("head_accountant") as user:
			shown = wallee_account.open_account(json.dumps(APPLICATION), json.dumps(AGREED))
		(sent,) = hub.asked("request_account")
		self.assertEqual(sent["application"], APPLICATION)
		self.assertEqual(sent["accepted"], AGREED)
		self.assertEqual(sent["person"]["email"], frappe.db.get_value("User", user, "email"))
		self.assertTrue(sent["person"]["name"])
		self.assertEqual(shown["account"]["state"], "To Sign")
		kept = wallee_account._state()
		self.assertEqual((kept["asked_by"], kept["sells_online"]), (user, 1))
		self.assertNotIn("application", kept, "the merchant's file is not kept once its account exists")

	def test_only_the_application_leaves_each_value_short(self):
		hub = self.with_hub(request_account=_told("To Sign"), status=_told("To Sign"))
		much = {**APPLICATION, "street": "x" * 300000, "city": ["a", "list"], "owner_id": "smuggled"}
		with as_role("head_accountant"):
			wallee_account.open_account(json.dumps(much), json.dumps(AGREED))
		(asked,) = hub.asked("request_account")
		self.assertNotIn("owner_id", asked["application"])
		self.assertEqual(len(asked["application"]["street"]), 200)
		self.assertNotIn("city", asked["application"], "a list is no text")

	def test_what_is_no_application_is_refused_in_words(self):
		hub = self.with_hub()
		for sent in ("hello", "", "[1, 2]", "{}", '{"owner_id": 1}'):
			with self.subTest(sent), as_role("head_accountant"):
				with self.assertRaises(frappe.ValidationError):
					wallee_account.open_account(sent, json.dumps(AGREED))
		self.assertEqual(hub.calls, [])

	def test_a_number_of_terminals_nobody_can_order_never_leaves(self):
		hub = self.with_hub()
		for quantity in (0, -1, 21, "abc", ""):
			with self.subTest(quantity), as_role("head_accountant"):
				with self.assertRaises(frappe.ValidationError):
					wallee_account.ask_terminal(quantity)
		self.assertEqual(hub.calls, [])

	def test_a_refusal_is_said_in_the_hubs_own_words(self):
		words = json.dumps([json.dumps({"message": "This IBAN does not exist: a character is wrong."})])
		self.with_hub(request_account=_Answer(417, {"_server_messages": words}))
		with as_role("head_accountant"), self.assertRaisesRegex(frappe.ValidationError, "This IBAN does not"):
			wallee_account.open_account(APPLICATION, AGREED)

	def test_an_answer_that_came_too_late_is_heard_by_the_next_look(self):
		self.with_hub(request_account=requests.ReadTimeout("slow"))
		with as_role("head_accountant") as user, self.assertRaises(frappe.ValidationError):
			wallee_account.open_account(APPLICATION, AGREED)
		self.with_hub(status=_told("To Sign"))
		wallee_account.follow_account()
		kept = wallee_account._state()
		self.assertEqual((kept["account"]["state"], kept["asked_by"]), ("To Sign", user))

	def test_the_signature_opens_wallees_page_and_nothing_else(self):
		self.with_hub(signing_link={"url": "https://app-wallee.com/x"})
		with as_role("head_accountant"):
			self.assertEqual(wallee_account.signing_link(), "https://app-wallee.com/x")
			self.with_hub(signing_link={"url": "javascript:alert(1)"})
			self.assertRaises(frappe.ValidationError, wallee_account.signing_link)

	# ---- the set-up ----

	def active(self, **state):
		self.keep(account=_told("In Review"), asked_by="Administrator", **state)
		return self.with_hub(
			status=_told("Ready"),
			access={"space_id": 12, "user_id": 34, "key": "_the-key"},
			confirm_connected=_told("Connected"),
		)

	def test_an_active_account_sets_the_site_up_once_and_goes_to_production(self):
		hub = self.active()
		seen = self.set_up_with()
		wallee_account.follow_account()
		self.assertEqual(seen, {"connect": [("12", "34", "_the-key")], "mode": ["live"]})
		self.assertEqual(len(hub.asked("confirm_connected")), 1)
		self.assertNotIn("_the-key", json.dumps(wallee_account._state()))
		self.assertTrue(
			frappe.db.exists("Notification Log", {"for_user": "Administrator", "link": wallee_account.PAGE})
		)

		before = len(hub.calls)
		wallee_account.follow_account()
		shown = self.look()
		self.assertEqual(len(hub.calls), before, "a site that is set up asks nothing more")
		self.assertEqual((shown["view"], shown["set_up"]), ("account", True))
		self.assertEqual(len(seen["connect"]), 1)

	def test_an_access_wallee_refuses_is_said_and_tried_again(self):
		hub = self.active()
		seen = self.set_up_with(ok=False, error="Wallee refused the access.")
		shown = self.look()
		self.assertEqual((shown["set_up"], shown["problem"]), (False, "Wallee refused the access."))
		self.assertEqual((seen["mode"], hub.asked("confirm_connected")), ([], []))
		wallee_account.follow_account()
		self.assertEqual(len(seen["connect"]), 2)

	def test_a_hub_that_did_not_hear_the_end_is_told_again_without_a_second_set_up(self):
		hub = self.active()
		seen = self.set_up_with()
		hub.answers["confirm_connected"] = requests.ConnectionError("away")
		wallee_account.follow_account()
		hub.answers["confirm_connected"] = _told("Connected")
		wallee_account.follow_account()
		self.assertEqual((len(seen["connect"]), len(hub.asked("confirm_connected"))), (1, 2))
		self.assertNotIn("untold", wallee_account._state())
		self.assertTrue(wallee_account._is_settled(wallee_account._state()))

	def test_an_access_that_takes_payments_already_is_never_replaced(self):
		hub = self.active()
		seen = self.set_up_with()
		self.own_access("live")
		shown = self.look()
		self.assertIn("another Wallee account", shown["problem"])
		self.assertEqual((seen["connect"], seen["mode"], hub.asked("confirm_connected")), ([], [], []))

	def shop_with(self, card: str, twint: str) -> list:
		chosen = []
		options = [{"key": "wallee", "available": True}]
		means = {
			"card": {"options": options, "current": card},
			"twint": {"options": options, "current": twint},
		}
		self.hold(patch.object(wallee_account, "_has_a_shop", return_value=True))
		self.hold(patch.object(payment_settings, "_shop", return_value=means))
		self.hold(
			patch.object(
				payment_settings, "set_shop_method", lambda method, key: chosen.append((method, key))
			)
		)
		return chosen

	def test_the_shop_gets_wallee_only_where_nobody_takes_the_means(self):
		self.active(sells_online=1)
		self.set_up_with()
		chosen = self.shop_with(card="none", twint="twint_direct")
		wallee_account.follow_account()
		self.assertEqual(chosen, [("card", "wallee")])

	def test_a_merchant_who_does_not_sell_online_sees_its_shop_untouched(self):
		self.active(sells_online=0)
		self.set_up_with()
		chosen = self.shop_with(card="none", twint="none")
		wallee_account.follow_account()
		self.assertEqual(chosen, [])

	def test_a_slow_answer_never_wipes_out_the_set_up_another_pass_finished(self):
		hub = self.active()
		seen = self.set_up_with()
		ready = hub.answers["status"]

		def meanwhile(url, **kwargs):
			if url.endswith(".status"):
				self.keep(account=ready, asked_by="Administrator", set_up=True)
			return hub.post(url, **kwargs)

		self.hold(patch.object(wallee_account.requests, "post", meanwhile))
		wallee_account.follow_account()
		self.assertEqual(seen["connect"], [], "set up once, by the other pass")

	def test_a_cache_left_behind_never_brings_an_old_state_back(self):
		self.addCleanup(frappe.cache.hdel, "defaults", "__global")
		self.keep(set_up=True, account=_told("Connected"))
		frappe.cache.hset("defaults", "__global", {wallee_account.STATE_KEY: "{}"})
		self.assertTrue(wallee_account._is_settled(wallee_account._state()))

	def test_the_schedule_asks_nothing_without_an_account_on_its_way(self):
		hub = self.with_hub()
		wallee_account.follow_account()
		self.keep(account=_told("Closed"))
		wallee_account.follow_account()
		self.assertEqual(hub.calls, [])

	def test_the_schedule_speaks_the_merchants_language(self):
		hub = self.active()
		self.set_up_with()
		seen = []
		post = hub.post

		def heard(url, **kwargs):
			seen.append(kwargs["headers"]["Accept-Language"])
			return post(url, **kwargs)

		self.hold(patch.object(wallee_account.requests, "post", heard))
		self.hold(patch.object(wallee_account, "_language_of", lambda user: "fr"))
		before = frappe.local.lang
		self.addCleanup(setattr, frappe.local, "lang", before)
		frappe.local.lang = "en"
		wallee_account.follow_account()
		self.assertEqual(set(seen), {"fr"})
		self.assertEqual(frappe.local.lang, "en", "the job's own language is given back")

	# ---- what the ERP fills in ----

	def test_a_qr_iban_is_never_proposed_for_the_payouts(self):
		def rows(doctype, **kwargs):
			return (
				["CH4431999123000889012", "CH93 0076 2011 6238 5295 7"] if doctype == "Bank Account" else []
			)

		with patch.object(wallee_account.frappe, "get_all", rows):
			self.assertEqual(wallee_account._payout_iban("_Test Company"), "CH93 0076 2011 6238 5295 7")

	def test_the_company_number_is_read_out_of_the_vat_number(self):
		company = frappe._dict(ch_uid_bfs="", tax_id="CHE123456789 TVA")
		self.assertEqual(wallee_account._company_number(company), "CHE-123.456.789")
		self.assertEqual(wallee_account._company_number(frappe._dict(tax_id="FR40303265045")), "")

	def test_the_volume_is_chosen_only_when_the_turnover_makes_it_certain(self):
		for turnover, band in ((0, ""), (120000, "Under 250000"), (250000, ""), (900000, "")):
			with patch.object(wallee_account, "_invoiced_in_a_year", return_value=turnover):
				self.assertEqual(wallee_account._volume_band("_Test Company"), band, turnover)

	def test_the_turnover_is_what_was_invoiced_in_the_year_on_every_frappe(self):
		# Asked of the database for real: a sum written as text in `get_all` runs on Frappe 15 and stops the page on Frappe 16.
		since = frappe.utils.add_days(frappe.utils.nowdate(), -365)
		for company in frappe.get_all("Company", pluck="name"):
			invoiced = frappe.get_all(
				"Sales Invoice",
				filters={"company": company, "docstatus": 1, "is_return": 0, "posting_date": [">", since]},
				pluck="base_grand_total",
			)
			self.assertAlmostEqual(wallee_account._invoiced_in_a_year(company), sum(invoiced), 2, company)
