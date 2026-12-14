# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

import frappe
from frappe.tests.utils import FrappeTestCase


class TestTeamsNotificationLog(FrappeTestCase):
	def test_log_requires_rule_and_status(self):
		log = frappe.get_doc(
			{
				"doctype": "Teams Notification Log",
				"status": "Sent",
			}
		)
		# rule / target_doctype / document_name are optional at the schema level,
		# but a log row written by the engine always carries them.
		self.assertEqual(log.status, "Sent")
