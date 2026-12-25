# //// Neoffice — added file (no upstream equivalent). `payments` ships three DocTypes under the names the retired
# //// `wallee_integration` app gave them. Where that app was taken off a site by deleting its DocType rows alone, their
# //// fields stayed in `tabDocField`; the next migrate found no DocType of that name, created it, and put our fields
# //// beside the old ones. Nothing heals it: a migrate skips a file that has not changed, and each field shows twice.
# Copyright (c) 2026, Neoffice and contributors
# License: MIT. See LICENSE
"""Write the definition of the three Wallee DocTypes again where their fields are there twice.

Frappe's own reload removes every field of the DocType, whichever app left it, then writes those of our file. The
records, their columns and the rights set on the site stay. Idempotent: a clean definition is not reloaded.
"""

from collections import Counter

import frappe

SHARED_WITH_THE_RETIRED_APP = ("Wallee Settings", "Wallee Location", "Wallee Terminal Configuration")


def execute() -> None:
	for doctype in SHARED_WITH_THE_RETIRED_APP:
		if fields_there_twice(doctype):
			frappe.reload_doc("payments", "doctype", frappe.scrub(doctype), force=True)


def fields_there_twice(doctype: str) -> list[str]:
	fields = frappe.get_all(
		"DocField", filters={"parent": doctype, "parenttype": "DocType"}, pluck="fieldname"
	)
	return sorted(name for name, times in Counter(fields).items() if name and times > 1)
