# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

import secrets

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint


class TeamsIntegrationSettings(Document):
	def validate(self):
		if cint(self.request_timeout_seconds) <= 0:
			self.request_timeout_seconds = 15

		for fieldname in ("approver_webhook_url", "employee_webhook_url", "erpnext_base_url"):
			value = (self.get(fieldname) or "").strip()
			if value and not value.startswith(("https://", "http://")):
				frappe.throw(_("{0} must start with https:// or http://").format(self.meta.get_label(fieldname)))
			self.set(fieldname, value.rstrip("/") if fieldname == "erpnext_base_url" else value)

		if cint(self.enabled) and not (self.approver_webhook_url or "").strip():
			frappe.throw(_("Approver Notification Webhook URL is required when Teams Integration is enabled."))


@frappe.whitelist()
def generate_callback_secret() -> str:
	"""Generate a cryptographically random secret token for Power Automate callbacks."""
	frappe.only_for(("System Manager", "HR Manager"))
	return secrets.token_urlsafe(32)
