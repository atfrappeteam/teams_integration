# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, nowdate

from teams_integration.integrations.leave_approval import (
	approve_leave_application,
	process_leave_decision,
	reject_leave_application,
)
from teams_integration.integrations.teams_notification import (
	build_approver_payload,
	build_employee_status_payload,
	on_leave_application_update,
	send_employee_status_notification,
	send_leave_approval_notification,
)
from teams_integration.setup import ensure_custom_fields


class TestTeamsIntegrationSettings(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_custom_fields()

	def setUp(self):
		super().setUp()
		self.settings = frappe.get_doc("Teams Integration Settings")
		self.settings.enabled = 1
		self.settings.approver_webhook_url = "https://example.invalid/powerautomate/approver"
		self.settings.employee_webhook_url = "https://example.invalid/powerautomate/employee"
		self.settings.send_employee_status_notification = 1
		self.settings.require_callback_secret = 1
		self.settings.callback_secret = "test-teams-secret-123"
		self.settings.require_rejection_reason = 0
		self.settings.request_timeout_seconds = 10
		self.settings.save(ignore_permissions=True)

	def test_approver_and_employee_payload_builders(self):
		fake_doc = SimpleNamespace(
			name="HR-LAP-2026-00001",
			employee="HR-EMP-00001",
			employee_name="Rahul Kulkarni",
			department="Engineering",
			company="Assimilate Technologies",
			leave_type="Casual Leave",
			from_date=getdate("2026-12-15"),
			to_date=getdate("2026-12-17"),
			half_day=0,
			half_day_date=None,
			total_leave_days=3.0,
			leave_balance=8.0,
			description="Personal work",
			status="Open",
			posting_date=getdate("2026-12-09"),
			leave_approver="Administrator",
			leave_approver_name="Administrator",
			custom_teams_action_by="Administrator",
			custom_teams_action_source="Microsoft Teams",
			custom_teams_rejection_reason="Sprint deadline",
		)

		with (
			patch("teams_integration.integrations.teams_notification.resolve_user_email", return_value="manager@example.com"),
			patch("teams_integration.integrations.teams_notification.resolve_employee_teams_email", return_value="rahul@example.com"),
		):
			approver_payload = build_approver_payload(fake_doc, self.settings)
			employee_payload = build_employee_status_payload(fake_doc, self.settings)

		self.assertEqual(approver_payload["event"], "leave_application_pending")
		self.assertEqual(approver_payload["leave_application"], "HR-LAP-2026-00001")
		self.assertEqual(approver_payload["leave_approver_email"], "manager@example.com")
		self.assertEqual(approver_payload["employee_email"], "rahul@example.com")
		self.assertEqual(approver_payload["total_leave_days"], 3.0)
		self.assertEqual(approver_payload["reason"], "Personal work")

		self.assertEqual(employee_payload["event"], "leave_application_status_updated")
		self.assertEqual(employee_payload["action_source"], "Microsoft Teams")
		self.assertEqual(employee_payload["rejection_reason"], "Sprint deadline")

	def test_secret_validation_and_leave_approval_lifecycle(self):
		approver_user = self._ensure_user("teams_approver@example.com", "Teams Approver", ["Leave Approver", "Employee"])
		employee_user = self._ensure_user("teams_employee@example.com", "Teams Employee", ["Employee"])
		company = self._ensure_company()
		leave_type = self._ensure_leave_type("Teams Test Leave")
		employee = self._ensure_employee(employee_user, approver_user, company)
		self._ensure_leave_allocation(employee, leave_type, company)

		leave_doc = frappe.get_doc(
			{
				"doctype": "Leave Application",
				"employee": employee,
				"leave_type": leave_type,
				"from_date": add_days(nowdate(), 5),
				"to_date": add_days(nowdate(), 6),
				"leave_approver": approver_user,
				"description": "Family trip",
				"status": "Open",
			}
		)
		leave_doc.flags.skip_teams_notification = True
		leave_doc.insert(ignore_permissions=True)

		# Invalid callback secret must fail
		with patch("frappe.get_request_header", return_value="wrong-secret"), patch.object(
			frappe.local, "request", object(), create=True
		):
			with self.assertRaises(frappe.AuthenticationError):
				approve_leave_application(leave_doc.name, approver_email=approver_user)

		# Wrong approver must fail
		with patch("frappe.get_request_header", return_value="test-teams-secret-123"), patch.object(
			frappe.local, "request", object(), create=True
		):
			with self.assertRaises(frappe.PermissionError):
				approve_leave_application(leave_doc.name, approver_email=employee_user)

		# Valid approver approves via Teams API
		with (
			patch("frappe.get_request_header", return_value="test-teams-secret-123"),
			patch.object(frappe.local, "request", object(), create=True),
			patch("frappe.enqueue") as mock_enqueue,
		):
			result = approve_leave_application(leave_doc.name, approver_email=approver_user)

		self.assertTrue(result["ok"])
		self.assertFalse(result["already_processed"])
		self.assertEqual(result["status"], "Approved")
		self.assertEqual(result["docstatus"], 1)
		self.assertTrue(mock_enqueue.called)

		leave_doc.reload()
		self.assertEqual(leave_doc.status, "Approved")
		self.assertEqual(leave_doc.docstatus, 1)
		self.assertEqual(leave_doc.custom_teams_action_by, approver_user)
		self.assertEqual(leave_doc.custom_teams_action_source, "Microsoft Teams")

		# Duplicate click returns already_processed without failing or changing state
		with patch("frappe.get_request_header", return_value="test-teams-secret-123"), patch.object(
			frappe.local, "request", object(), create=True
		):
			duplicate_result = approve_leave_application(leave_doc.name, approver_email=approver_user)

		self.assertFalse(duplicate_result["ok"])
		self.assertTrue(duplicate_result["already_processed"])
		self.assertEqual(duplicate_result["status"], "Approved")

	def test_rejection_with_required_reason_and_notifications(self):
		approver_user = self._ensure_user("teams_approver2@example.com", "Teams Approver 2", ["Leave Approver", "Employee"])
		employee_user = self._ensure_user("teams_employee2@example.com", "Teams Employee 2", ["Employee"])
		company = self._ensure_company()
		leave_type = self._ensure_leave_type("Teams Test Leave")
		employee = self._ensure_employee(employee_user, approver_user, company)
		self._ensure_leave_allocation(employee, leave_type, company)

		self.settings.require_rejection_reason = 1
		self.settings.save(ignore_permissions=True)

		leave_doc = frappe.get_doc(
			{
				"doctype": "Leave Application",
				"employee": employee,
				"leave_type": leave_type,
				"from_date": add_days(nowdate(), 10),
				"to_date": add_days(nowdate(), 10),
				"leave_approver": approver_user,
				"description": "Personal errand",
				"status": "Open",
			}
		)
		leave_doc.flags.skip_teams_notification = True
		leave_doc.insert(ignore_permissions=True)

		# Test approver notification enqueue & execution
		with patch("frappe.enqueue") as mock_enqueue:
			on_leave_application_update(leave_doc)
			self.assertEqual(mock_enqueue.call_count, 1)
			# Calling again should not enqueue a duplicate notification
			leave_doc.reload()
			on_leave_application_update(leave_doc)
			self.assertEqual(mock_enqueue.call_count, 1)

		with patch("teams_integration.integrations.teams_notification.post_to_power_automate") as mock_post:
			send_leave_approval_notification(leave_doc.name)
			self.assertTrue(mock_post.called)
			leave_doc.reload()
			self.assertEqual(leave_doc.custom_teams_notification_status, "Sent")

		# Missing rejection reason must fail when require_rejection_reason=1
		with patch("frappe.get_request_header", return_value="test-teams-secret-123"), patch.object(
			frappe.local, "request", object(), create=True
		):
			with self.assertRaises(frappe.ValidationError):
				reject_leave_application(leave_doc.name, approver_email=approver_user, rejection_reason="")

			result = process_leave_decision(
				leave_doc.name,
				action="Reject",
				approver_email=approver_user,
				rejection_reason="Critical release scheduled",
			)

		self.assertTrue(result["ok"])
		self.assertEqual(result["status"], "Rejected")
		self.assertEqual(result["rejection_reason"], "Critical release scheduled")

		with patch("teams_integration.integrations.teams_notification.post_to_power_automate") as mock_post:
			send_employee_status_notification(leave_doc.name)
			self.assertTrue(mock_post.called)
			leave_doc.reload()
			self.assertEqual(leave_doc.custom_teams_employee_notified, 1)

	def _ensure_user(self, email: str, first_name: str, roles: list[str]) -> str:
		if not frappe.db.exists("User", email):
			user = frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": first_name,
					"enabled": 1,
					"send_welcome_email": 0,
					"roles": [{"role": r} for r in roles],
				}
			)
			user.insert(ignore_permissions=True)
		return email

	def _ensure_company(self) -> str:
		company = frappe.db.get_single_value("Global Defaults", "default_company")
		if company:
			return company
		existing = frappe.db.get_value("Company", {}, "name")
		if existing:
			return existing
		doc = frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": "Teams Test Company",
				"abbr": "TTC",
				"default_currency": "INR",
				"country": "India",
			}
		)
		doc.insert(ignore_permissions=True)
		return doc.name

	def _ensure_leave_type(self, name: str) -> str:
		if not frappe.db.exists("Leave Type", name):
			doc = frappe.get_doc(
				{
					"doctype": "Leave Type",
					"leave_type_name": name,
					"is_carry_forward": 0,
					"allow_negative": 0,
				}
			)
			doc.insert(ignore_permissions=True)
		return name

	def _ensure_employee(self, user_id: str, leave_approver: str, company: str) -> str:
		existing = frappe.db.get_value("Employee", {"user_id": user_id}, "name")
		if existing:
			return existing
		doc = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": user_id.split("@")[0],
				"gender": "Male",
				"date_of_birth": "1995-01-01",
				"date_of_joining": "2020-01-01",
				"company": company,
				"status": "Active",
				"user_id": user_id,
				"company_email": user_id,
				"leave_approver": leave_approver,
			}
		)
		doc.insert(ignore_permissions=True)
		return doc.name

	def _ensure_leave_allocation(self, employee: str, leave_type: str, company: str):
		from_date = add_days(nowdate(), -30)
		to_date = add_days(nowdate(), 180)
		if frappe.db.exists(
			"Leave Allocation",
			{"employee": employee, "leave_type": leave_type, "docstatus": 1},
		):
			return
		doc = frappe.get_doc(
			{
				"doctype": "Leave Allocation",
				"employee": employee,
				"leave_type": leave_type,
				"company": company,
				"from_date": from_date,
				"to_date": to_date,
				"new_leaves_allocated": 12,
			}
		)
		doc.insert(ignore_permissions=True)
		doc.submit()
