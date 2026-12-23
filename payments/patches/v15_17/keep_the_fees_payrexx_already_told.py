# //// Neoffice — added file (no upstream equivalent). Payrexx has always told its fee in the webhook, and every delivery is
# //// kept whole in Webhook Event Log: the fee of the payments already taken is read back from there, so that a merchant's
# //// figures do not start at zero (payments/api/provider_fees.py). Books nothing, asks Payrexx nothing. Idempotent.
import frappe

PAGE = 500


def execute():
	"""Write on each Payrexx payment already taken the fee its webhook gave."""
	from payments.api.provider_fees import record_payrexx_delivery

	last, kept = "", 0
	while True:
		rows = frappe.get_all(
			"Webhook Event Log",
			filters={
				"name": [">", last],
				"signature_valid": 1,
				"event_type": "transaction.confirmed",
				"raw_payload": ["like", "%payrexxFee%"],
			},
			fields=["name", "intent", "raw_payload"],
			order_by="name asc",
			limit_page_length=PAGE,
		)
		if not rows:
			break
		for row in rows:
			intent = row.intent if row.intent and frappe.db.exists("Payment Intent", row.intent) else None
			if record_payrexx_delivery(row.raw_payload, intent):
				kept += 1
		last = rows[-1].name
	if kept:
		print(f"Payrexx fees read back on {kept} payments")
