from . import __version__ as app_version

app_name = "payments"
app_title = "Payments"
app_publisher = "Frappe Technologies"
app_description = "Payments app for frappe"
app_email = "hello@frappe.io"
app_license = "MIT"

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/pay/css/pay.css"
# app_include_js = "/assets/pay/js/pay.js"

# include js, css files in header of web template
# //// Neoffice — upstream leaves web_include_css/js commented out; the app ships no
# //// asset of its own. We ship the TWINT checkout overlay (ec69d96, 2026-05-19
# //// "Phase 11 fusion twint_integration → payments"): the QR dialog the shopper
# //// scans lived in the standalone `twint_integration` app, which was folded into
# //// this one, so its CSS/JS must now be served from here — on the website (the
# //// webshop checkout) and on the desk (so the till and the tests can open it).
# TWINT overlay (consumer-flow QR checkout) is loaded both on desk (for tests)
# and on public web pages (for the webshop checkout). Ships the `frappe.twint`
# namespace consumed by `webshop/templates/payments/twint.html`.
# //// Neoffice — `?v=` busts the browser's copy when the dialog changes: /assets is cached an hour, and a dialog
# //// older than its server breaks the checkout (maintenance#1731: the poll and the cancel now send a token;
# //// maintenance#1732: the test-mode simulator too; maintenance#2669: the poll brings the order's page back).
web_include_css = "/assets/payments/css/twint_dialog.css"
web_include_js = "/assets/payments/js/twint_dialog.js?v=5"
app_include_css = "/assets/payments/css/twint_dialog.css"
# //// Neoffice — the same `?v=` on the desk's copy of the dialog (maintenance#1731).
app_include_js = "/assets/payments/js/twint_dialog.js?v=5"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "pay/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "pay.utils.jinja_methods",
# 	"filters": "pay.utils.jinja_filters"
# }

# Installation
# ------------

before_install = "payments.utils.before_install"
# //// Neoffice — upstream: `after_install = "payments.utils.make_custom_fields"`, a
# //// single string. Widened to a list so a fresh site also gets the shipped Payment
# //// Channels (7a0f7ca, 2026-09-03 "provision the shipped Payment Channels on a
# //// fresh site"): the channels are created by patches, and a fresh install runs no
# //// patch — it only stamps them as already applied — so a new instance came up
# //// with the ontology's Channel table empty and every driver lookup failing.
after_install = [
	"payments.utils.make_custom_fields",
	# A fresh site runs no patch, so the shipped Payment Channels are created here.
	"payments.setup.payment_channels.provision_payment_channels",
	# //// Neoffice — the EMV block a card receipt is printed from lived only as Custom
	# //// Fields posted by hand on the instances, so a fresh site had none: the receipt
	# //// wrote onto attributes that are not columns and nothing was persisted (issue
	# //// #192). Created here for a fresh site, by patch v15_09 for the sites that migrate.
	"payments.setup.card_receipt_fields.provision_card_receipt_fields",
]

# Uninstallation
# ------------

before_uninstall = "payments.utils.delete_custom_fields"
# after_uninstall = "pay.uninstall.after_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "pay.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Extend standard doctype classes

# //// Neoffice — upstream's version-15 line moved this to `extend_doctype_class` (7665c57, #164), a hook only frappe v16
# //// reads: on our frappe v15 the Web Form payment class would silently stop applying (no amount check, no payment
# //// link). PaymentWebForm still subclasses WebForm, so the override is right on v15. Take upstream's at v16.
override_doctype_class = {"Web Form": "payments.overrides.payment_webform.PaymentWebForm"}

# Document Events
# ---------------
# //// ▼▼▼ Neoffice — doc_events. Upstream ships this whole block commented out (a
# //// `# doc_events = { "*": {...} }` example); everything below to the closing brace
# //// is ours.
# ////   * Payment Intent.on_update → reconciliation (7dd1ab0, 2026-05-13 "Phase 6 —
# ////     auto-reconciliation Payment Intent → invoice payment row"): a settled
# ////     intent has to land as a payment row on the Sales / POS Invoice, otherwise
# ////     the money is in the PSP and nowhere in the ledger.
# ////   * Payment Intent.on_update → mobile_payments (3788073, 2026-09-03): Apple
# ////     requires Tap to Pay to tell the phone about a decline even after the
# ////     operator has left the screen.
# ////   * Sales Invoice.validate → card_receipt (2c37e66, 2026-08-22): the EMV
# ////     mentions a card receipt must carry live on the Payment Intent and nothing
# ////     copied them onto the invoice, so the till printed a sales receipt where a
# ////     card receipt was required.
# Auto-reconcile a Payment Intent into its reference document (Sales Invoice / POS
# Invoice payments table) every time it is saved in the `succeeded` state.
# Idempotent thanks to a `reconciled_at` flag in `metadata_json`.

doc_events = {
	"Payment Intent": {
		"on_update": [
			"payments.api.reconciliation.on_payment_intent_after_update",
			# The phone that took a payment on site learns of a decline even
			# after leaving the screen (Apple Tap to Pay requirement 5.12).
			"payments.api.mobile_payments.on_intent_update",
		],
	},
	"Sales Invoice": {
		# The card mentions a receipt must carry — masked PAN, scheme, AID,
		# authorisation. They live on the Payment Intent and nothing copied them
		# onto the invoice, so the till printed a sales receipt where a card receipt
		# was required. On validate rather than on_submit: a draft POS invoice is
		# printed too.
		"validate": "payments.api.card_receipt.fill_card_details",
	},
}

# Scheduled Tasks
# ---------------

scheduler_events = {
	"all": [
		"payments.payment_gateways.doctype.razorpay_settings.razorpay_settings.capture_payment",
	],
	# //// Neoffice — upstream's scheduler_events has only the "all" entry above. This
	# //// "cron" key and everything in it is ours (0efe5ef, 2026-05-13 "Phase 2 — Stripe
	# //// Terminal server-driven driver"): Stripe marks a reader offline after ~2
	# //// minutes of silence, and nothing tells us — the till would keep pushing
	# //// payments at a dead terminal. ▼▼▼ ours to the end of the file, see below.
	"cron": {
		# Refresh online/offline status of registered Stripe Terminal readers.
		# Stripe flips Reader.status to offline after ~2 minutes without contact.
		"*/5 * * * *": [
			"payments.api.terminal.sync_stripe_readers_status",
		],
	},
}

# //// ▼▼▼ Neoffice — the five blocks below have no upstream equivalent: upstream
# //// ends scheduler_events at the dict above. Each one is a fallback for a PSP that
# //// cannot be trusted to tell us on its own, in a fork where a lost notification
# //// means a paid order that never becomes a Sales Order.
# ////   * TWINT poll  — 258f8cf, 2026-05-13 (Phase 4): the bridge has no webhook
# ////     stream at all, polling is the ONLY way to learn a QR was paid.
# ////   * Wallee poll — 49af519, 2026-05-18 / 23a7fc1, 2026-05-20: webhook first,
# ////     poll as the net when the buyer closes the tab before Wallee settles.
# ////   * Payrexx poll — 4c05756, 2026-08-11: every 5 min, not every minute, because
# ////     Payrexx rate-limits at ~600 requests / 5 min per account.
# ////   * TWINT cert expiry — cf61f54, 2026-06-21: TWINT certificates last ~3 years
# ////     and expire in silence, taking the till's card payments down with them.
# ////   * Stripe retry — maintenance#2296 (audit Q11), 2026-11-11: a Stripe event whose job
# ////     never finished is queued again every 5 min, 5 times at most, then reported.
# //// ▲▲▲ block ends at the `# Testing` divider below.
# TWINT has no webhook stream, so we poll the bridge each minute for any
# Payment Intent in qr_bridge channel still in requires_action/processing.
scheduler_events["cron"]["* * * * *"] = [
	"payments.api.twint.poll_pending_twint_transactions",
]

# Wallee: webhook is primary, scheduler poll is the fallback. Runs every
# minute (not 5) — webshop wallee_web intents need the Sales Order finalized
# promptly when the buyer closed the /wallee/success tab before the Wallee
# sandbox settled the transaction. Covers both `terminal` and `wallee_web`.
# Idempotent.
scheduler_events["cron"]["* * * * *"].append(
	"payments.drivers.wallee.terminal_driver.poll_pending_transactions"
)

# Payrexx: the webhook is primary (one stream covers web, terminal and Tap to Pay).
# This poll only rescues web intents left non-final for 5+ minutes — a lost webhook,
# or a shopper who closed the tab before the return page ran. Kept every 5 minutes
# rather than every minute because Payrexx rate-limits at ~600 requests / 5 min per
# account, which a fleet of tills would otherwise burn through.
scheduler_events["cron"]["*/5 * * * *"].append(
	"payments.api.webhook_payrexx.poll_pending_payrexx_transactions"
)

# //// Neoffice — a hosted page stays open after a refused card: every hour, those pages are read again for a week, in case the
# //// customer paid there with another card and the webhook never came. A read costs one request, and moves nothing else.
scheduler_events["hourly_long"] = ["payments.api.webhook_payrexx.poll_refused_payrexx_pages"]

# //// Neoffice — Stripe: the webhook is the only channel at the till, and a delivery Stripe was answered « ok » for is never sent
# //// again. A row its job never finished (a restart, a queue emptied) is queued again every five minutes, five times
# //// at most, then reported (maintenance#2296, audit Q11). Idempotent.
scheduler_events["cron"]["*/5 * * * *"].append("payments.api.webhook_stripe.retry_lost_events")

# //// Neoffice — Stripe online: the payments left open five minutes ago are read again, for the customer who closed the page
# //// as she paid on a site whose webhook does not arrive. Without one open, one query and no request.
scheduler_events["cron"]["*/5 * * * *"].append("payments.integrations.stripe.web_page.read_open_payments")

# //// Neoffice — the cards kept for a time that was booked (payments/api/kept_cards.py): one given as the page was closed is read, and
# //// one asked back is asked again until its provider has let it go. Without any, two queries and no request.
scheduler_events["cron"]["*/5 * * * *"] += [
	"payments.api.kept_cards.read_asked",
	"payments.api.kept_cards.finish_removals",
]

# //// Neoffice — the payment account opened from the ERP (payments/api/wallee_account.py): while Wallee examines it,
# //// ask Neoservice's hub every ten minutes where it stands, and set the site up the day it is active. Without an
# //// account on its way it reads one value and stops.
scheduler_events["cron"]["*/10 * * * *"] = ["payments.api.wallee_account.follow_account"]

# //// Neoffice — the fee of a payment, for the providers that only give it when asked (Stripe, Wallee): each settled payment
# //// that has none is asked for again at longer and longer intervals (payments/api/provider_fees.py).
scheduler_events["hourly_long"].append("payments.api.provider_fees.read_missing_fees")

# TWINT: daily certificate-expiry check → reminder email in the 45 days before
# the cert's notAfter (TWINT certs last ~3 years and expire silently).
scheduler_events["daily"] = [
	"payments.payment_gateways.doctype.twint_bridge_settings.twint_bridge_settings.check_certificate_expiry",
	# //// Neoffice — Payrexx opens a shop's online sales on its own schedule; the setup page promises
	# //// an e-mail the morning it happens. Reads a test payment page, changes nothing in the shop.
	"payments.api.payrexx_setup.daily_online_check",
	# //// Neoffice — Stripe accepts a refund, then may fail to make it: the merchant is told, whether its events arrive or not.
	"payments.integrations.stripe.refunds.tell_those_that_came_back",
]

# Testing
# -------

before_tests = "erpnext.setup.utils.before_tests"  # To setup company and accounts

# Overriding Methods
# ------------------------------
#
override_whitelisted_methods = {
	"frappe.website.doctype.web_form.web_form.accept": "payments.overrides.payment_webform.accept",
	# //// Neoffice — maintenance#1732: the HTTP paths of the Payment Intent API answer through doors that ask for the
	# //// Payment Intent permissions; the functions themselves stay the unchecked Python API of the checkouts.
	"payments.api.intent.create_intent": "payments.api.intent_http.create_intent",
	"payments.api.intent.get_intent_status": "payments.api.intent_http.get_intent_status",
	"payments.api.intent.cancel_intent": "payments.api.intent_http.cancel_intent",
	"payments.api.intent.refund_intent": "payments.api.intent_http.refund_intent",
	"payments.api.terminal.attach_intent_to_reader": "payments.api.intent_http.attach_intent_to_reader",
}
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "pay.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]


# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"pay.auth.validate"
# ]

# Translation
# --------------------------------

# Make link fields search translated document names for these DocTypes
# Recommended only for DocTypes which have limited documents with untranslated names
# For example: Role, Gender, etc.
# translated_search_doctypes = []

# //// Neoffice — the payment pages stay open while the website is in maintenance (Website Profile maintenance_mode, an
# //// instance without a showcase site): a customer reaches them from a payment link sent by e-mail or from an invoice,
# //// and the provider sends them back to the success, failure and cancel pages. Read by frappe/website/path_resolver.py
# //// (website_route_stays_open, neoffice-maintenance#2171).
website_maintenance_open_routes = [
	"payrexx",
	"wallee",
	"stripe",  # //// Neoffice — our own page of a payment by Stripe, and its return page
	"stripe_checkout",
	"braintree_checkout",
	"gocardless_checkout",
	"gocardless_confirmation",
	"paytm_checkout",
	"razorpay_checkout",
	"payment-success",
	"payment_success",
	"payment-failed",
	"payment-cancel",
	"payment_cancel",
]
