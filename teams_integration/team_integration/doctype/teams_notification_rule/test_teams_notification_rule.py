# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.model.workflow import get_workflow_name
from frappe.tests.utils import FrappeTestCase

from teams_integration.integrations.dynamic_notification import (
	entry_matches,
	resolve_rule_recipients,
)


def make_entry(**kwargs) -> frappe._dict:
	entry = frappe._dict(
		{
			"idx": 1,
			"enabled": 1,
			"condition_type": "Status",
			"condition_value": "Open",
			"condition_docstatus": "Any",
			"approver_type": "User",
			"approver_value": "test@example.com",
		}
	)
	entry.update(kwargs)
	return entry


def make_config(**kwargs) -> frappe._dict:
	config = frappe._dict(
		{
			"name": "Test Config",
			"enabled": 1,
			"target_doctype": "Leave Application",
			"status_field": "status",
			"card_title": "",
			"custom_message": "",
			"webhook_url": "",
			"allow_repeat": 0,
		}
	)
	config.update(kwargs)
	return config


def insert_config(**kwargs) -> str:
	"""Insert a real rule configuration (with rows) and return its name."""
	config = frappe.get_doc(
		{
			"doctype": "Teams Notification Rule",
			"target_doctype": kwargs.pop("target_doctype"),
			"enabled": kwargs.pop("enabled", 1),
			"status_field": kwargs.pop("status_field", "status"),
			"rules": kwargs.pop("rules"),
			**kwargs,
		}
	).insert(ignore_permissions=True)
	return config.name


class TestTeamsNotificationRule(FrappeTestCase):
	# ------------------------------------------------------------------ #
	# Validation
	# ------------------------------------------------------------------ #
	def test_validation_requires_at_least_one_row(self):
		config = frappe.get_doc(
			{
				"doctype": "Teams Notification Rule",
				"target_doctype": "Leave Application",
				"rules": [],
			}
		)
		self.assertRaises(frappe.ValidationError, config.insert)

	def test_validation_requires_condition_value(self):
		config = frappe.get_doc(
			{
				"doctype": "Teams Notification Rule",
				"target_doctype": "Leave Application",
				"rules": [
					{
						"condition_type": "Status",
						"condition_value": "",
						"approver_type": "User",
						"approver_value": "test@example.com",
					}
				],
			}
		)
		self.assertRaises(frappe.ValidationError, config.insert)

	def test_validation_rejects_unknown_user(self):
		config = frappe.get_doc(
			{
				"doctype": "Teams Notification Rule",
				"target_doctype": "Leave Application",
				"rules": [
					{
						"condition_type": "Status",
						"condition_value": "Open",
						"approver_type": "User",
						"approver_value": "no-such-user-xyz",
					}
				],
			}
		)
		self.assertRaises(frappe.ValidationError, config.insert)

	def test_validation_rejects_unknown_role(self):
		config = frappe.get_doc(
			{
				"doctype": "Teams Notification Rule",
				"target_doctype": "Leave Application",
				"rules": [
					{
						"condition_type": "Status",
						"condition_value": "Open",
						"approver_type": "Role",
						"approver_value": "No Such Role 98765",
					}
				],
			}
		)
		self.assertRaises(frappe.ValidationError, config.insert)

	def test_validation_rejects_unknown_document_field(self):
		config = frappe.get_doc(
			{
				"doctype": "Teams Notification Rule",
				"target_doctype": "Leave Application",
				"rules": [
					{
						"condition_type": "Status",
						"condition_value": "Open",
						"approver_type": "Document Field",
						"approver_value": "custom_does_not_exist",
					}
				],
			}
		)
		self.assertRaises(frappe.ValidationError, config.insert)

	def test_validation_rejects_unknown_employee_field(self):
		config = frappe.get_doc(
			{
				"doctype": "Teams Notification Rule",
				"target_doctype": "Leave Application",
				"rules": [
					{
						"condition_type": "Status",
						"condition_value": "Open",
						"approver_type": "Employee Approver",
						"approver_value": "custom_missing_employee",
					}
				],
			}
		)
		self.assertRaises(frappe.ValidationError, config.insert)

	def test_validation_rejects_unknown_workflow_state(self):
		if not get_workflow_name("Attendance Regularization"):
			self.skipTest("Site has no Attendance Regularization workflow")

		config = frappe.get_doc(
			{
				"doctype": "Teams Notification Rule",
				"target_doctype": "Attendance Regularization",
				"rules": [
					{
						"condition_type": "Workflow State",
						"condition_value": "Definitely Not A Real State",
						"approver_type": "User",
						"approver_value": "test@example.com",
					}
				],
			}
		)
		self.assertRaises(frappe.ValidationError, config.insert)

	# ------------------------------------------------------------------ #
	# Condition matching
	# ------------------------------------------------------------------ #
	def test_entry_matches_workflow_state(self):
		entry = make_entry(condition_type="Workflow State", condition_value="Pending Approval")
		matching = frappe._dict(workflow_state="Pending Approval", docstatus=0)
		other = frappe._dict(workflow_state="Approved", docstatus=0)

		self.assertTrue(entry_matches(entry, matching, "status"))
		self.assertFalse(entry_matches(entry, other, "status"))

	def test_entry_matches_status_field(self):
		entry = make_entry(condition_type="Status", condition_value="Draft")
		matching = frappe._dict(approval_status="Draft", docstatus=0)
		other = frappe._dict(approval_status="Approved", docstatus=0)

		self.assertTrue(entry_matches(entry, matching, "approval_status"))
		self.assertFalse(entry_matches(entry, other, "approval_status"))

	def test_entry_matches_docstatus_filter(self):
		entry = make_entry(condition_docstatus="Draft")
		draft = frappe._dict(status="Open", docstatus=0)
		submitted = frappe._dict(status="Open", docstatus=1)

		self.assertTrue(entry_matches(entry, draft, "status"))
		self.assertFalse(entry_matches(entry, submitted, "status"))

	def test_entry_without_value_never_matches(self):
		entry = make_entry(condition_value="")
		self.assertFalse(entry_matches(entry, frappe._dict(status="Open", docstatus=0), "status"))

	# ------------------------------------------------------------------ #
	# Recipient resolution
	# ------------------------------------------------------------------ #
	def test_resolve_document_field_recipient(self):
		entry = make_entry(approver_type="Document Field", approver_value="leave_approver")
		doc = frappe._dict(leave_approver="someone@example.com")

		recipients = resolve_rule_recipients(entry, doc)
		self.assertEqual([r["email"] for r in recipients], ["someone@example.com"])

	def test_resolve_employee_approver_recipient(self):
		employee = frappe.db.get_value("Employee", {}, "name", order_by="creation asc")
		approver = frappe.db.get_value(
			"User",
			{"enabled": 1, "name": ["not in", ["Administrator", "Guest"]]},
			"name",
			order_by="creation asc",
		)
		if not employee or not approver:
			self.skipTest("Site has no Employee / User records to reuse")

		previous_approver = frappe.db.get_value("Employee", employee, "leave_approver")
		frappe.db.set_value("Employee", employee, "leave_approver", approver)
		self.addCleanup(
			frappe.db.set_value, "Employee", employee, "leave_approver", previous_approver or ""
		)

		entry = make_entry(approver_type="Employee Approver", approver_value="")
		recipients = resolve_rule_recipients(entry, frappe._dict(employee=employee))

		self.assertEqual([r["user"] for r in recipients], [approver])
		self.assertTrue(recipients[0]["email"])

	# ------------------------------------------------------------------ #
	# End to end (stubbed delivery)
	# ------------------------------------------------------------------ #
	def test_end_to_end_rule_flow_with_stubbed_delivery(self):
		"""Config save -> wildcard hook -> job -> card delivery -> log + de-duplication."""
		from teams_integration.integrations import dynamic_notification as dn

		user = frappe.db.get_value(
			"User",
			{"enabled": 1, "name": ["not in", ["Administrator", "Guest"]]},
			"name",
			order_by="creation asc",
		)
		if not user:
			self.skipTest("Site has no enabled User to notify")

		rule_name = insert_config(
			target_doctype="ToDo",
			status_field="status",
			rules=[
				{
					"enabled": 1,
					"condition_type": "Status",
					"condition_value": "Open",
					"condition_docstatus": "Any",
					"approver_type": "User",
					"approver_value": user,
				}
			],
		)
		self.addCleanup(
			frappe.delete_doc,
			"Teams Notification Rule",
			rule_name,
			ignore_permissions=True,
			force=True,
		)

		# The cache must expose the rule's DocType right after the config is saved.
		self.assertIn("ToDo", dn.get_rule_doctypes())

		settings = SimpleNamespace(
			integration_mode="Direct Microsoft Teams Bot",
			bot_app_id="app-id",
			bot_tenant_id="tenant-id",
			erpnext_base_url="https://example.com",
			request_timeout_seconds=15,
		)

		# The hook fires during insert, so the patch must be active for that too.
		with (
			patch("frappe.enqueue") as enqueue,
			patch.object(dn, "get_teams_settings", return_value=settings),
		):
			todo = frappe.get_doc(
				{"doctype": "ToDo", "description": "Rule engine test", "status": "Open"}
			).insert(ignore_permissions=True)
			self.assertTrue(enqueue.called)
			self.assertIn("send_rule_notification", str(enqueue.call_args))

		self.addCleanup(
			frappe.delete_doc, "ToDo", todo.name, ignore_permissions=True, force=True
		)
		self.addCleanup(frappe.db.delete, dn.LOG_DOCTYPE, {"document_name": todo.name})

		# The job delivers the card and writes a Sent log row...
		with (
			patch.object(dn, "get_teams_settings", return_value=settings),
			patch.object(
				dn,
				"send_bot_adaptive_card",
				return_value={
					"activity_id": "act-1",
					"conversation_id": "conv-1",
					"service_url": "https://smba.trafficmanager.net/in/",
				},
			),
		):
			dn.send_rule_notification(rule_name, "ToDo", todo.name)

			logs = frappe.get_all(
				dn.LOG_DOCTYPE,
				filters={"rule": rule_name, "document_name": todo.name},
				fields=["status", "recipient_email", "activity_id", "trigger_value"],
			)
			self.assertEqual(len(logs), 1)
			self.assertEqual(logs[0].status, "Sent")
			self.assertEqual(logs[0].trigger_value, "Open")
			self.assertEqual(logs[0].recipient_email, frappe.db.get_value("User", user, "email"))

			# ...and a second run for the same document is de-duplicated.
			dn.send_rule_notification(rule_name, "ToDo", todo.name)
			self.assertEqual(
				frappe.db.count(dn.LOG_DOCTYPE, {"rule": rule_name, "document_name": todo.name}),
				1,
			)
