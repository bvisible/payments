# //// Neoffice — added file (no upstream equivalent). Which TWINT account a payment on the web goes to. The driver took
# //// the account the provider names by default, the till's, whatever the company of the invoice: on a site of several
# //// companies, a booking of one could be paid to another. Read by the shop, the bookings and the page of an invoice.
"""The TWINT account of a company: the only one that is surely its own, or none."""

import frappe
from frappe.utils import cstr

ACCOUNT = "Twint Bridge Settings"
BINDING = "Provider Channel Settings"
MERCHANT_KEY = "default_merchant_uuid"


def find_merchant(provider: str, channel: str, company: str | None) -> str | None:
	"""The account `company` is surely paid on. None is no default to fall back from: the payment must not start.

	The account named on the binding, then on the provider, comes first and is held to the same as the others."""
	company = company or find_only_company()
	provider_doc = frappe.get_doc("Payment Provider", provider)
	if not company or not is_only_provider(provider_doc, channel):
		return None
	binding = frappe.db.get_value(BINDING, {"provider": provider, "channel": channel}, "name")
	config = frappe.get_doc(BINDING, binding).get_config() if binding else {}
	named = read_named(config) or read_named(provider_doc.get_credentials())
	return find_account(provider_doc, company, "" if is_another_companys(named, company) else named)


def find_company(reference_doctype: str | None, reference_name: str | None, metadata: dict) -> str | None:
	"""The company a payment is for: that of the document it pays, else the one its caller says (a down payment has no
	document yet)."""
	paid = reference_name and reference_doctype
	of_the_document = (
		frappe.db.get_value(paid, reference_name, "company")
		if paid and frappe.get_meta(paid).has_field("company")
		else None
	)
	return of_the_document or metadata.get("company")


def is_another_companys(merchant: str, company: str | None) -> bool:
	owner = merchant and frappe.db.get_value(ACCOUNT, merchant, "linked_company")
	return bool(owner and company) and owner != company


def find_only_company() -> str | None:
	companies = frappe.get_all("Company", pluck="name", limit=2)
	return companies[0] if len(companies) == 1 else None


def is_only_provider(provider, channel: str) -> bool:
	"""Between several bound to the channel, the first by name acts: that is a guess."""
	providers = {"enabled": 1, "driver_class": ("like", "payments.drivers.twint.%")}
	others = [
		other
		for other in frappe.get_all("Payment Provider", providers, ["name", "mode"])
		if other.name != provider.name
	]
	bindings = frappe.get_all(BINDING, {"channel": channel}, ["provider", "enabled"])
	if provider.name not in [row.provider for row in bindings]:
		return not bindings and not others
	bound = [row.provider for row in bindings if row.enabled]
	return not [other for other in others if other.name in bound and other.mode == provider.mode]


def read_named(values: dict) -> str:
	return cstr(values.get(MERCHANT_KEY)).strip()


def find_account(provider, company: str, named: str) -> str | None:
	# An account that names no company is surely this one's only where there is no other.
	companies = {company} | ({None, ""} if find_only_company() else set())
	fields = ["name", "enabled", "environment", "linked_payment_provider", "linked_company"]
	accounts = [row for row in frappe.get_all(ACCOUNT, fields=fields) if row.linked_company in companies]
	if named:
		# As the database compares names: this one was typed.
		accounts = [account for account in accounts if account.name.lower() == named.lower()]
	else:
		# The provider's own account, even switched off, is not replaced by another.
		accounts = [account for account in accounts if account.linked_payment_provider == provider.name] or [
			account for account in accounts if not account.linked_payment_provider
		]
	usable = [
		account.name
		for account in accounts
		if account.enabled and (account.environment != "sandbox" or provider.mode == "test")
	]
	return usable[0] if len(usable) == 1 else None
