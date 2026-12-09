# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class TeamsUserMapping(Document):
	def validate(self):
		if self.email:
			self.email = self.email.strip().lower()
		if not self.user and self.email:
			matched_user = frappe.db.get_value("User", {"email": self.email, "enabled": 1}, "name") or (
				self.email if frappe.db.exists("User", self.email) else None
			)
			if matched_user:
				self.user = matched_user
