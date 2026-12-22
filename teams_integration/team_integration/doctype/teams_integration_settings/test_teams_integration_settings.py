# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, nowdate

from teams_integration.integrations.attendance_regularization_approval import (
	execute_attendance_regularization_decision,
	get_employee_leave_approver,
)
from teams_integration.integrations.expense_claim_approval import (
	execute_expense_claim_decision,
	process_expense_claim_decision,
	reject_expense_claim,
)
from teams_integration.integrations.leave_approval import (
	approve_leave_application,
	process_leave_decision,
	reject_leave_application,
)
from teams_integration.integrations.teams_bot import (
	BOT_ENDPOINT_PATH,
	_handle_bot_activity,
	build_attendance_regularization_approval_card,
	build_attendance_regularization_resolved_card,
	build_employee_status_card,
	build_expense_claim_approval_card,
	build_expense_claim_employee_status_card,
	build_expense_claim_resolved_card,
	build_leave_approval_card,
	build_leave_resolved_card,
	download_teams_manifest_zip,
	validate_bot_auth_hook,
)
from teams_integration.integrations.teams_notification import (
	build_approver_payload,
	build_attendance_regularization_approver_payload,
	build_employee_status_payload,
	build_expense_claim_approver_payload,
	build_expense_claim_employee_status_payload,
	on_attendance_regularization_update,
	on_expense_claim_update,
	on_leave_application_update,
	send_attendance_regularization_approval_notification,
	send_employee_status_notification,
	send_expense_claim_approval_notification,
	send_expense_claim_employee_status_notification,
	send_leave_approval_notification,
)
from teams_integration.setup import ensure_custom_fields


class _FakeDoc(SimpleNamespace):
	"""Test double that also supports Document-style ``doc.get(field)`` access."""

	def get(self, key, default=None):
		return getattr(self, key, default)


class TestTeamsIntegrationSettings(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_custom_fields()

	def setUp(self):
		super().setUp()
		self.settings = frappe.get_doc("Teams Integration Settings")
		self.settings.enabled = 1
		self.settings.integration_mode = "Power Automate Webhook"
		self.settings.approver_webhook_url = "https://example.invalid/powerautomate/approver"
		self.settings.employee_webhook_url = "https://example.invalid/powerautomate/employee"
		self.settings.send_employee_status_notification = 1
		self.settings.require_callback_secret = 1
		self.settings.callback_secret = "test-teams-secret-123"
		self.settings.require_rejection_reason = 0
		self.settings.request_timeout_seconds = 10
		self.settings.bot_tenant_id = "11111111-1111-1111-1111-111111111111"
		self.settings.bot_app_id = "22222222-2222-2222-2222-222222222222"
		self.settings.bot_app_secret = "test-bot-secret"
		self.settings.erpnext_base_url = "https://erp.example.com"
		self.settings.save(ignore_permissions=True)

	def test_approver_and_employee_payload_and_card_builders(self):
		fake_doc = _FakeDoc(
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
		self.assertNotIn("cost_center", approver_payload)

		approval_card = build_leave_approval_card(approver_payload)
		self.assertEqual(approval_card["type"], "AdaptiveCard")
		self.assertEqual(approval_card["actions"][0]["data"]["action"], "Approve")
		self.assertEqual(approval_card["actions"][1]["type"], "Action.ShowCard")
		self.assertNotIn("Cost Center", json.dumps(approval_card))

		resolved_card = build_leave_resolved_card(fake_doc, self.settings)
		self.assertEqual(len(resolved_card["actions"]), 1)
		self.assertEqual(resolved_card["actions"][0]["type"], "Action.OpenUrl")

		status_card = build_employee_status_card(employee_payload)
		self.assertEqual(status_card["type"], "AdaptiveCard")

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

		with patch("frappe.get_request_header", return_value="wrong-secret"), patch.object(
			frappe.local, "request", object(), create=True
		):
			with self.assertRaises(frappe.AuthenticationError):
				approve_leave_application(leave_doc.name, approver_email=approver_user)

		with patch("frappe.get_request_header", return_value="test-teams-secret-123"), patch.object(
			frappe.local, "request", object(), create=True
		):
			with self.assertRaises(frappe.PermissionError):
				approve_leave_application(leave_doc.name, approver_email=employee_user)

		with (
			patch("frappe.get_request_header", return_value="test-teams-secret-123"),
			patch.object(frappe.local, "request", object(), create=True),
			patch("frappe.enqueue") as mock_enqueue,
		):
			result = approve_leave_application(
				leave_doc.name, approver_email=approver_user
			)

		self.assertTrue(result["ok"])
		self.assertFalse(result["already_processed"])
		self.assertEqual(result["status"], "Approved")
		self.assertEqual(result["docstatus"], 1)
		self.assertTrue(mock_enqueue.called)

		leave_doc.reload()
		self.assertEqual(leave_doc.status, "Approved")
		self.assertEqual(leave_doc.docstatus, 1)
		self.assertFalse(leave_doc.meta.has_field("cost_center"))
		self.assertEqual(leave_doc.custom_teams_action_by, approver_user)
		self.assertEqual(leave_doc.custom_teams_action_source, "Microsoft Teams")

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

		with patch("frappe.enqueue") as mock_enqueue:
			on_leave_application_update(leave_doc)
			self.assertEqual(mock_enqueue.call_count, 1)
			leave_doc.reload()
			on_leave_application_update(leave_doc)
			self.assertEqual(mock_enqueue.call_count, 1)

		with patch("teams_integration.integrations.teams_notification.post_to_power_automate") as mock_post:
			send_leave_approval_notification(leave_doc.name)
			self.assertTrue(mock_post.called)
			leave_doc.reload()
			self.assertEqual(leave_doc.custom_teams_notification_status, "Sent")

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

	def test_direct_teams_bot_flow_and_manifest_zip(self):
		self.settings.integration_mode = "Direct Microsoft Teams Bot"
		self.settings.save(ignore_permissions=True)

		approver_user = self._ensure_user("teams_bot_approver@example.com", "Bot Approver", ["Leave Approver", "Employee"])
		employee_user = self._ensure_user("teams_bot_employee@example.com", "Bot Employee", ["Employee"])
		company = self._ensure_company()
		leave_type = self._ensure_leave_type("Teams Test Leave")
		employee = self._ensure_employee(employee_user, approver_user, company)
		self._ensure_leave_allocation(employee, leave_type, company)

		leave_doc = frappe.get_doc(
			{
				"doctype": "Leave Application",
				"employee": employee,
				"leave_type": leave_type,
				"from_date": add_days(nowdate(), 15),
				"to_date": add_days(nowdate(), 15),
				"leave_approver": approver_user,
				"description": "Doctor appointment",
				"status": "Open",
			}
		)
		leave_doc.flags.skip_teams_notification = True
		leave_doc.insert(ignore_permissions=True)

		with patch(
			"teams_integration.integrations.teams_notification.send_bot_adaptive_card",
			return_value={
				"activity_id": "act-123",
				"conversation_id": "conv-123",
				"service_url": "https://smba.trafficmanager.net/in/",
			},
		) as mock_bot_send:
			send_leave_approval_notification(leave_doc.name)
			self.assertTrue(mock_bot_send.called)
			leave_doc.reload()
			self.assertEqual(leave_doc.custom_teams_card_activity_id, "act-123")
			self.assertEqual(leave_doc.custom_teams_notification_status, "Sent")

		activity = {
			"type": "message",
			"serviceUrl": "https://smba.trafficmanager.net/in/",
			"replyToId": "act-123",
			"from": {
				"id": "29:bot-approver-1",
				"name": "Bot Approver",
				"aadObjectId": "aad-approver-1",
				"email": approver_user,
			},
			"conversation": {
				"id": "conv-123",
				"tenantId": self.settings.bot_tenant_id,
			},
			"value": {
				"action": "Approve",
				"leave_application": leave_doc.name,
			},
		}

		with (
			patch("teams_integration.integrations.teams_bot.update_bot_adaptive_card") as mock_update_card,
			patch("teams_integration.integrations.teams_bot.send_bot_text_reply") as mock_reply,
			patch("frappe.enqueue"),
		):
			result = _handle_bot_activity(activity, self.settings)

		self.assertTrue(result["ok"])
		self.assertEqual(result["status"], "Approved")
		self.assertTrue(mock_update_card.called)
		self.assertTrue(mock_reply.called)
		self.assertTrue(frappe.db.exists("Teams User Mapping", {"email": approver_user}))

		download_teams_manifest_zip()
		with zipfile.ZipFile(io.BytesIO(frappe.response["filecontent"]), "r") as zf:
			self.assertIn("manifest.json", zf.namelist())
			self.assertIn("color.png", zf.namelist())
			self.assertIn("outline.png", zf.namelist())
			manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
			self.assertEqual(manifest["id"], self.settings.bot_app_id)

	def test_bot_auth_hook_handles_bearer_jwt_before_oauth_rejection(self):
		from frappe.auth import validate_auth

		self.settings.integration_mode = "Direct Microsoft Teams Bot"
		self.settings.verify_bot_jwt = 1
		self.settings.save(ignore_permissions=True)

		payload_bytes = json.dumps({"type": "message", "serviceUrl": "https://smba.trafficmanager.net/in/"}).encode()
		fake_request = SimpleNamespace(
			path=BOT_ENDPOINT_PATH,
			method="POST",
			url=f"https://erp.example.com{BOT_ENDPOINT_PATH}",
			headers={"Authorization": "Bearer fake-ms-bot-jwt"},
			content_type="application/json",
			get_data=lambda as_text=False: payload_bytes.decode() if as_text else payload_bytes,
		)

		original_user = frappe.session.user
		try:
			frappe.set_user("Guest")
			with (
				patch.object(frappe.local, "request", fake_request, create=True),
				patch("frappe.get_request_header", return_value="Bearer fake-ms-bot-jwt"),
				patch(
					"teams_integration.integrations.teams_bot.verify_bot_jwt_token",
					return_value={"aud": self.settings.bot_app_id},
				) as mock_verify,
			):
				validate_auth()
				self.assertTrue(mock_verify.called)
				self.assertTrue(getattr(frappe.local, "teams_bot_jwt_verified", False))
				self.assertEqual(frappe.session.user, "Administrator")

			frappe.set_user("Guest")
			frappe.local.teams_bot_jwt_verified = False
			with (
				patch.object(frappe.local, "request", fake_request, create=True),
				patch("frappe.get_request_header", return_value="Bearer bad-jwt"),
				patch(
					"teams_integration.integrations.teams_bot.verify_bot_jwt_token",
					side_effect=frappe.AuthenticationError("Invalid signature"),
				),
				patch("frappe.log_error") as mock_log_error,
			):
				with self.assertRaises(frappe.AuthenticationError):
					validate_bot_auth_hook()
				self.assertTrue(mock_log_error.called)
				self.assertEqual(frappe.session.user, "Guest")
		finally:
			frappe.set_user(original_user)
			frappe.local.teams_bot_jwt_verified = False

	def test_expense_claim_payload_and_card_builders(self):
		expense_meta = frappe.get_meta("Expense Claim")
		for fieldname in (
			"custom_teams_notification_sent",
			"custom_teams_notification_status",
			"custom_teams_notified_approver",
			"custom_teams_action_by",
			"custom_teams_rejection_reason",
			"custom_teams_card_activity_id",
		):
			self.assertTrue(expense_meta.has_field(fieldname), f"Missing custom field {fieldname} on Expense Claim")

		fake_rows = [
			SimpleNamespace(
				expense_date=getdate("2026-12-10"),
				expense_type="Travel",
				custom_attach="/files/cab_receipt.pdf",
				description="<p>Client cab fare</p>",
				amount=1500.0,
				sanctioned_amount=1500.0,
			)
		]
		fake_claim = SimpleNamespace(
			name="HR-EXP-2026-00001",
			employee="HR-EMP-00001",
			employee_name="Rahul Kulkarni",
			department="Engineering",
			company="",
			posting_date=getdate("2026-12-10"),
			total_claimed_amount=1500.0,
			total_sanctioned_amount=1500.0,
			total_taxes_and_charges=0.0,
			total_advance_amount=0.0,
			grand_total=1500.0,
			remark="Client visit travel",
			status="Draft",
			approval_status="Draft",
			expense_approver="Administrator",
			modified_by="Administrator",
			expenses=fake_rows,
			get=lambda key, default=None: {
				"expenses": fake_rows,
				"custom_teams_action_by": "Administrator",
				"custom_teams_rejection_reason": "Missing receipt",
			}.get(key, default),
		)

		with (
			patch("teams_integration.integrations.teams_notification.resolve_user_email", return_value="approver@example.com"),
			patch("teams_integration.integrations.teams_notification.resolve_employee_teams_email", return_value="rahul@example.com"),
		):
			approver_payload = build_expense_claim_approver_payload(fake_claim, self.settings)
			employee_payload = build_expense_claim_employee_status_payload(fake_claim, self.settings)

		self.assertEqual(approver_payload["event"], "expense_claim_pending")
		self.assertEqual(approver_payload["expense_claim"], "HR-EXP-2026-00001")
		self.assertEqual(approver_payload["expense_approver_email"], "approver@example.com")
		self.assertEqual(approver_payload["expense_items_summary"], "Travel (1500.0)")
		self.assertEqual(len(approver_payload["expense_items"]), 1)
		self.assertEqual(approver_payload["expense_items"][0]["description"], "Client cab fare")
		self.assertEqual(
			approver_payload["expense_items"][0]["custom_attach_url"],
			"https://erp.example.com/files/cab_receipt.pdf",
		)

		approval_card = build_expense_claim_approval_card(approver_payload)
		self.assertEqual(approval_card["type"], "AdaptiveCard")
		self.assertEqual(approval_card["version"], "1.5")
		self.assertEqual(approval_card["actions"][0]["data"]["action"], "Approve")
		self.assertEqual(approval_card["actions"][0]["data"]["expense_claim"], "HR-EXP-2026-00001")
		self.assertEqual(approval_card["actions"][1]["type"], "Action.ShowCard")

		approval_table = next((b for b in approval_card["body"] if b.get("type") == "Table"), None)
		self.assertIsNotNone(approval_table)
		self.assertEqual(len(approval_table["columns"]), 6)
		self.assertEqual(len(approval_table["rows"]), 2)
		self.assertIn("https://erp.example.com/files/cab_receipt.pdf", approval_table["rows"][1]["cells"][3]["items"][0]["text"])
		self.assertEqual(approval_table["rows"][1]["cells"][4]["items"][0]["text"], "Client cab fare")

		fake_claim.approval_status = "Approved"
		resolved_card = build_expense_claim_resolved_card(fake_claim, self.settings)
		self.assertEqual(resolved_card["version"], "1.5")
		self.assertEqual(len(resolved_card["actions"]), 1)
		self.assertEqual(resolved_card["actions"][0]["type"], "Action.OpenUrl")
		self.assertTrue(any(b.get("type") == "Table" for b in resolved_card["body"]))

		employee_payload["approval_status"] = "Rejected"
		status_card = build_expense_claim_employee_status_card(employee_payload)
		self.assertEqual(status_card["type"], "AdaptiveCard")
		self.assertEqual(status_card["version"], "1.5")
		self.assertTrue(any(b.get("type") == "Table" for b in status_card["body"]))

	def test_expense_claim_bot_approval_and_rejection_lifecycle(self):
		self.settings.integration_mode = "Direct Microsoft Teams Bot"
		self.settings.require_rejection_reason = 1
		self.settings.save(ignore_permissions=True)

		approver_user = self._ensure_user("teams_exp_approver@example.com", "Exp Approver", ["Expense Approver", "Employee"])
		other_user = self._ensure_user("teams_exp_other@example.com", "Exp Other", ["Employee"])
		employee = frappe.db.get_value("Employee", {"status": "Active"}, "name")
		if not employee:
			company = self._ensure_company()
			employee = self._ensure_employee(other_user, approver_user, company)
		else:
			company = frappe.db.get_value("Employee", employee, "company") or self._ensure_company()

		expense_type, payable_account, cost_center = self._ensure_expense_claim_accounts(company)

		claim_approve = frappe.get_doc(
			{
				"doctype": "Expense Claim",
				"employee": employee,
				"company": company,
				"posting_date": nowdate(),
				"expense_approver": approver_user,
				"payable_account": payable_account,
				"cost_center": cost_center,
				"remark": "Hotel stay",
				"expenses": [
					{
						"expense_date": nowdate(),
						"expense_type": expense_type,
						"amount": 500,
						"sanctioned_amount": 0,
						"cost_center": cost_center,
					}
				],
			}
		)
		claim_approve.flags.skip_teams_notification = True
		claim_approve.insert(ignore_permissions=True)
		claim_approve.flags.skip_teams_notification = False

		with patch("frappe.enqueue") as mock_enqueue:
			on_expense_claim_update(claim_approve)
			self.assertEqual(mock_enqueue.call_count, 1)
			claim_approve.reload()
			on_expense_claim_update(claim_approve)
			self.assertEqual(mock_enqueue.call_count, 1)

		with patch(
			"teams_integration.integrations.teams_notification.send_bot_adaptive_card",
			return_value={
				"activity_id": "exp-act-1",
				"conversation_id": "exp-conv-1",
				"service_url": "https://smba.trafficmanager.net/in/",
			},
		) as mock_bot_send:
			send_expense_claim_approval_notification(claim_approve.name)
			self.assertTrue(mock_bot_send.called)
			claim_approve.reload()
			self.assertEqual(claim_approve.custom_teams_card_activity_id, "exp-act-1")
			self.assertEqual(claim_approve.custom_teams_notification_status, "Sent")

		with self.assertRaises(frappe.PermissionError):
			execute_expense_claim_decision(
				expense_claim=claim_approve.name,
				target_status="Approved",
				approver_email=other_user,
				verify_secret=False,
			)

		activity = {
			"type": "message",
			"serviceUrl": "https://smba.trafficmanager.net/in/",
			"replyToId": "exp-act-1",
			"from": {
				"id": "29:bot-exp-approver",
				"name": "Exp Approver",
				"aadObjectId": "aad-exp-approver",
				"email": approver_user,
			},
			"conversation": {
				"id": "exp-conv-1",
				"tenantId": self.settings.bot_tenant_id,
			},
			"value": {
				"action": "Approve",
				"doctype": "Expense Claim",
				"expense_claim": claim_approve.name,
				"cost_center": cost_center,
			},
		}

		with (
			patch("teams_integration.integrations.teams_bot.update_bot_adaptive_card") as mock_update_card,
			patch("teams_integration.integrations.teams_bot.send_bot_text_reply") as mock_reply,
			patch("frappe.enqueue"),
		):
			result = _handle_bot_activity(activity, self.settings)

		self.assertTrue(result["ok"])
		self.assertEqual(result["approval_status"], "Approved")
		self.assertTrue(mock_update_card.called)
		self.assertTrue(mock_reply.called)

		claim_approve.reload()
		self.assertEqual(claim_approve.docstatus, 1)
		self.assertEqual(claim_approve.approval_status, "Approved")
		self.assertEqual(claim_approve.total_sanctioned_amount, 500.0)
		self.assertEqual(claim_approve.custom_teams_action_by, approver_user)
		self.assertEqual(claim_approve.custom_teams_action_source, "Microsoft Teams")

		duplicate = execute_expense_claim_decision(
			expense_claim=claim_approve.name,
			target_status="Approved",
			approver_email=approver_user,
			verify_secret=False,
		)
		self.assertFalse(duplicate["ok"])
		self.assertTrue(duplicate["already_processed"])

		claim_reject = frappe.get_doc(
			{
				"doctype": "Expense Claim",
				"employee": employee,
				"company": company,
				"posting_date": nowdate(),
				"expense_approver": approver_user,
				"payable_account": payable_account,
				"cost_center": cost_center,
				"remark": "Lunch",
				"expenses": [
					{
						"expense_date": nowdate(),
						"expense_type": expense_type,
						"amount": 250,
						"sanctioned_amount": 250,
						"cost_center": cost_center,
					}
				],
			}
		)
		claim_reject.flags.skip_teams_notification = True
		claim_reject.insert(ignore_permissions=True)

		with self.assertRaises(frappe.ValidationError):
			execute_expense_claim_decision(
				expense_claim=claim_reject.name,
				target_status="Rejected",
				approver_email=approver_user,
				rejection_reason="",
				verify_secret=False,
			)

		with patch("frappe.enqueue"):
			reject_res = execute_expense_claim_decision(
				expense_claim=claim_reject.name,
				target_status="Rejected",
				approver_email=approver_user,
				rejection_reason="Personal meal not covered",
				verify_secret=False,
			)
		self.assertTrue(reject_res["ok"])
		self.assertEqual(reject_res["approval_status"], "Rejected")
		claim_reject.reload()
		self.assertEqual(claim_reject.docstatus, 1)
		self.assertEqual(claim_reject.status, "Rejected")
		self.assertEqual(claim_reject.total_sanctioned_amount, 0.0)
		self.assertEqual(claim_reject.custom_teams_rejection_reason, "Personal meal not covered")

		with patch("teams_integration.integrations.teams_notification.send_bot_adaptive_card") as mock_emp_card:
			send_expense_claim_employee_status_notification(claim_reject.name)
			if frappe.db.get_value("Employee", employee, "user_id") or frappe.db.get_value("Employee", employee, "company_email"):
				self.assertTrue(mock_emp_card.called)

	def test_attendance_regularization_project_manager_approval_flow(self):
		from frappe.model.workflow import get_workflow

		# doc_status of each state comes from the site's active workflow.
		state_doc_status = {
			s.state: int(s.doc_status or 0)
			for s in get_workflow("Attendance Regularization").states
		}

		self.settings.integration_mode = "Direct Microsoft Teams Bot"
		self.settings.require_rejection_reason = 1
		self.settings.save(ignore_permissions=True)

		project_manager = self._ensure_user(
			"teams_atr_pm@example.com", "Teams Project Manager", ["Projects Manager", "Employee"]
		)
		employee_user = self._ensure_user("teams_atr_employee@example.com", "Teams ATR Employee", ["Employee"])
		other_user = self._ensure_user("teams_atr_other@example.com", "Teams ATR Other", ["Employee"])
		company = self._ensure_company()
		# Same source as Leave Application: the Employee's leave_approver field.
		employee = self._ensure_employee(employee_user, project_manager, company)
		self.assertEqual(frappe.db.get_value("Employee", employee, "leave_approver"), project_manager)
		self.assertEqual(get_employee_leave_approver(employee), project_manager)

		# custom_project_manager must NOT be used as the approver source.
		frappe.db.set_value("Employee", employee, "custom_project_manager", project_manager)
		frappe.db.set_value("Employee", employee, "leave_approver", "")
		self.assertEqual(get_employee_leave_approver(employee), "")
		frappe.db.set_value("Employee", employee, "leave_approver", project_manager)
		frappe.db.set_value("Employee", employee, "custom_project_manager", "")

		atr = self._ensure_attendance_regularization(employee, add_days(nowdate(), -1))
		atr.flags.skip_teams_notification = False
		# The approver resolved from the Employee is copied onto the doc.
		self.assertEqual(atr.leave_approver, project_manager)

		payload = build_attendance_regularization_approver_payload(atr, self.settings)
		self.assertEqual(payload["event"], "attendance_regularization_pending")
		self.assertEqual(payload["attendance_regularization"], atr.name)
		self.assertEqual(payload["leave_approver"], project_manager)
		self.assertEqual(payload["in_time"], "09:30")
		self.assertEqual(payload["out_time"], "18:45")
		self.assertEqual(payload["reason"], "Forgot to clock out")
		self.assertNotIn("cost_center", payload)

		card = build_attendance_regularization_approval_card(payload)
		self.assertEqual(card["type"], "AdaptiveCard")
		self.assertEqual(card["actions"][0]["data"]["action"], "Approve")
		self.assertEqual(card["actions"][0]["data"]["attendance_regularization"], atr.name)
		self.assertEqual(card["actions"][1]["type"], "Action.ShowCard")
		self.assertNotIn("Cost Center", json.dumps(card))

		with patch("frappe.enqueue") as mock_enqueue:
			on_attendance_regularization_update(atr)
			atr.reload()
			on_attendance_regularization_update(atr)
			self.assertEqual(mock_enqueue.call_count, 1)

		with patch(
			"teams_integration.integrations.teams_notification.send_bot_adaptive_card",
			return_value={
				"activity_id": "atr-act-1",
				"conversation_id": "atr-conv-1",
				"service_url": "https://smba.trafficmanager.net/in/",
			},
		) as mock_bot_send:
			send_attendance_regularization_approval_notification(atr.name)

		self.assertTrue(mock_bot_send.called)
		atr.reload()
		self.assertEqual(atr.custom_teams_card_activity_id, "atr-act-1")
		self.assertEqual(atr.custom_teams_notification_status, "Sent")
		self.assertEqual(atr.custom_teams_notified_approver, project_manager)

		with self.assertRaises(frappe.PermissionError):
			execute_attendance_regularization_decision(
				attendance_regularization=atr.name,
				target_status="Approved",
				approver_email=other_user,
				verify_secret=False,
			)

		activity = {
			"type": "message",
			"serviceUrl": "https://smba.trafficmanager.net/in/",
			"replyToId": "atr-act-1",
			"from": {
				"id": "29:bot-atr-pm",
				"name": "Teams Project Manager",
				"aadObjectId": "aad-atr-pm",
				"email": project_manager,
			},
			"conversation": {"id": "atr-conv-1", "tenantId": self.settings.bot_tenant_id},
			"value": {"action": "Approve", "attendance_regularization": atr.name},
		}

		with (
			patch("teams_integration.integrations.teams_bot.update_bot_adaptive_card") as mock_update_card,
			patch("teams_integration.integrations.teams_bot.send_bot_text_reply") as mock_reply,
			patch("frappe.enqueue"),
		):
			result = _handle_bot_activity(activity, self.settings)

		self.assertTrue(result["ok"], result)
		self.assertEqual(result["workflow_state"], "Manager Approved")
		self.assertTrue(mock_update_card.called)
		self.assertTrue(mock_reply.called)

		atr.reload()
		self.assertEqual(atr.docstatus, state_doc_status["Manager Approved"])
		self.assertEqual(atr.workflow_state, "Manager Approved")
		self.assertEqual(atr.custom_teams_action_by, project_manager)
		self.assertEqual(atr.custom_teams_action_source, "Microsoft Teams")

		resolved_card = build_attendance_regularization_resolved_card(atr, self.settings)
		self.assertEqual(len(resolved_card["actions"]), 1)
		self.assertEqual(resolved_card["actions"][0]["type"], "Action.OpenUrl")

		duplicate = execute_attendance_regularization_decision(
			attendance_regularization=atr.name,
			target_status="Approved",
			approver_email=project_manager,
			verify_secret=False,
		)
		self.assertFalse(duplicate["ok"])
		self.assertTrue(duplicate["already_processed"])

		rejected = self._ensure_attendance_regularization(employee, add_days(nowdate(), -2))
		rejected.flags.skip_teams_notification = False
		with self.assertRaises(frappe.ValidationError):
			execute_attendance_regularization_decision(
				attendance_regularization=rejected.name,
				target_status="Rejected",
				approver_email=project_manager,
				rejection_reason="",
				verify_secret=False,
			)

		with patch("frappe.enqueue"):
			reject_result = execute_attendance_regularization_decision(
				attendance_regularization=rejected.name,
				target_status="Rejected",
				approver_email=project_manager,
				rejection_reason="Missed the clock-out punch",
				verify_secret=False,
			)

		self.assertTrue(reject_result["ok"])
		rejected.reload()
		self.assertEqual(rejected.workflow_state, "Rejected By Manager")
		self.assertEqual(rejected.docstatus, state_doc_status["Rejected By Manager"])
		self.assertEqual(rejected.custom_teams_rejection_reason, "Missed the clock-out punch")
		self.assertEqual(rejected.custom_teams_action_by, project_manager)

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

	def _ensure_cost_center(self, company: str) -> str:
		cost_center = frappe.get_cached_value("Company", company, "cost_center") or frappe.db.get_value(
			"Cost Center", {"company": company, "is_group": 0, "disabled": 0}, "name"
		)
		if cost_center:
			return cost_center
		abbr = frappe.get_cached_value("Company", company, "abbr") or company[:4].upper()
		doc = frappe.get_doc(
			{
				"doctype": "Cost Center",
				"cost_center_name": "Teams Test",
				"company": company,
				"parent_cost_center": f"{company} - {abbr}",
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

	def _ensure_attendance_regularization(self, employee: str, date: str):
		doc = frappe.get_doc(
			{
				"doctype": "Attendance Regularization",
				"employee": employee,
				"employee_name": frappe.db.get_value("Employee", employee, "employee_name"),
				"from_date": date,
				"date": date,
				"attendance_status": "Present",
				"in_time": "09:30:00",
				"out_time": "18:45:00",
				"reason": "Forgot to clock out",
			}
		)
		doc.flags.skip_teams_notification = True
		# Seed test data without the biometric app's regularization window checks.
		doc.flags.ignore_validate = True
		doc.insert(ignore_permissions=True)
		# Draft -> Pending Manager Approval, exactly like the employee's "Submit To Manager".
		doc.workflow_state = "Pending Manager Approval"
		doc.save(ignore_permissions=True)
		doc.reload()
		return doc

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

	def _ensure_expense_claim_accounts(self, company: str) -> tuple[str, str, str]:
		cost_center = frappe.get_cached_value("Company", company, "cost_center") or frappe.db.get_value(
			"Cost Center", {"company": company, "is_group": 0}, "name"
		)
		payable_account = frappe.get_cached_value(
			"Company", company, "default_expense_claim_payable_account"
		) or frappe.db.get_value(
			"Account", {"company": company, "account_type": "Payable", "is_group": 0}, "name"
		)
		expense_account = frappe.db.get_value(
			"Account", {"company": company, "root_type": "Expense", "is_group": 0}, "name"
		)

		expense_type = frappe.db.get_value(
			"Expense Claim Account", {"company": company}, "parent"
		)
		if not expense_type:
			expense_type = "Teams Test Travel"
			if not frappe.db.exists("Expense Claim Type", expense_type):
				et = frappe.get_doc(
					{
						"doctype": "Expense Claim Type",
						"name": expense_type,
						"expense_type": expense_type,
						"accounts": [{"company": company, "default_account": expense_account}],
					}
				)
				et.insert(ignore_permissions=True)
		return expense_type, payable_account, cost_center
