# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

"""Restore the Attendance Regularization DocType permissions.

The biometric app's ``create_biometric_roles_and_permissions`` patch inserts
Custom DocPerm rows for Attendance Regularization. Frappe *replaces* a DocType's own
permissions as soon as any Custom DocPerm row exists, so every other role (HR Manager,
HR User, Projects Manager, Employee, ...) silently loses read/write access. That also
blocks Workflow transitions - approving/rejecting from Microsoft Teams fails with an
empty PermissionError ("Could not approve ATR-xxxx:").

This patch moves those Custom DocPerm rows into regular DocPerm rows, so the biometric
roles keep their access *and* the DocType's own permissions apply again.
"""

import frappe

DOCTYPES = ("Attendance Regularization",)


def execute():
	for doctype in DOCTYPES:
		_restore_doctype_permissions(doctype)


def _restore_doctype_permissions(doctype: str) -> None:
	if not frappe.db.exists("Custom DocPerm", {"parent": doctype}):
		return

	docperm_fields = {df.fieldname for df in frappe.get_meta("DocPerm").fields}

	for perm in frappe.get_all("Custom DocPerm", filters={"parent": doctype}, fields=["*"]):
		if frappe.db.exists(
			"DocPerm", {"parent": doctype, "role": perm.role, "permlevel": perm.permlevel}
		):
			continue

		row = {key: value for key, value in perm.items() if key in docperm_fields}
		row.update(
			{
				"doctype": "DocPerm",
				"parent": doctype,
				"parenttype": "DocType",
				"parentfield": "permissions",
			}
		)
		frappe.get_doc(row).insert(ignore_permissions=True)

	frappe.db.delete("Custom DocPerm", {"parent": doctype})
	frappe.clear_cache(doctype=doctype)
	frappe.db.commit()
