# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

from __future__ import annotations

from typing import Any

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, format_date, get_url, nowdate

from teams_integration.integrations.teams_bot import (
	_get_user_first_name,
	send_bot_card_to_conversation,
	send_bot_text_reply,
)


def handle_quick_query(
	query: str,
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	sender: dict[str, Any] | None = None,
) -> None:
	"""Handle quick-action button clicks from the welcome card."""
	first_name = _get_user_first_name(resolved_email, sender)
	if query == "pending_approvals":
		_send_pending_approvals(resolved_email, service_url, conversation_id, settings)
	elif query == "leave_balance":
		_send_leave_balance(resolved_email, first_name, service_url, conversation_id, settings)
	elif query == "apply_leave":
		_send_apply_leave_card(resolved_email, service_url, conversation_id, settings)
	elif query == "team_availability":
		_send_team_availability(resolved_email, nowdate(), service_url, conversation_id, settings)
	else:
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Hi {first_name}! How can I help you today?",
			settings,
		)


def handle_text_message(
	text: str,
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	sender: dict[str, Any] | None = None,
) -> None:
	"""Route natural-language user messages to conversational responses or leave actions."""
	first_name = _get_user_first_name(resolved_email, sender)
	cleaned = (text or "").strip().lower()

	if cleaned in ("hi", "hello", "hey", "hii", "good morning", "good afternoon", "good evening"):
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Hi {first_name}! How can I help you today?",
			settings,
		)
		return

	if any(word in cleaned for word in ("thanks", "thank you", "thx", "ty")):
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"You're welcome, {first_name}!",
			settings,
		)
		return

	if "pending" in cleaned and "approval" in cleaned or cleaned == "approvals":
		_send_pending_approvals(resolved_email, service_url, conversation_id, settings)
		return

	if "balance" in cleaned:
		_send_leave_balance(resolved_email, first_name, service_url, conversation_id, settings)
		return

	if "on leave" in cleaned or "absent" in cleaned:
		target_date = add_days(nowdate(), 1) if "tomorrow" in cleaned else nowdate()
		_send_who_is_on_leave(resolved_email, target_date, service_url, conversation_id, settings)
		return

	if "available" in cleaned or "availability" in cleaned:
		target_date = add_days(nowdate(), 1) if "tomorrow" in cleaned else nowdate()
		_send_team_availability(resolved_email, target_date, service_url, conversation_id, settings)
		return

	if "leave" in cleaned and any(k in cleaned for k in ("need", "apply", "want", "take", "request")):
		default_date = add_days(nowdate(), 1) if "tomorrow" in cleaned else nowdate()
		_send_apply_leave_card(
			resolved_email,
			service_url,
			conversation_id,
			settings,
			default_from_date=default_date,
			default_to_date=default_date,
		)
		return

	send_bot_text_reply(
		service_url,
		conversation_id,
		(
			f"I didn't quite catch that, {first_name}. You can ask me:\n"
			"• \"Any pending approvals?\"\n"
			"• \"My leave balance\"\n"
			"• \"I need leave tomorrow\"\n"
			"• \"Who is on leave today?\"\n"
			"• \"Who is available tomorrow?\""
		),
		settings,
	)


def handle_submit_leave_request(
	value: dict[str, Any],
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	"""Create a Leave Application from the Teams Apply Leave Adaptive Card."""
	employee = _get_employee_for_user(resolved_email)
	if not employee:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Could not find an active Employee linked to your email.",
			settings,
		)
		return

	leave_type = (value.get("leave_type") or "").strip()
	from_date = (value.get("from_date") or "").strip()
	to_date = (value.get("to_date") or "").strip()
	reason = (value.get("reason") or "").strip()

	if not (leave_type and from_date and to_date):
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Please select Leave Type, From Date, and To Date.",
			settings,
		)
		return

	leave_approver = _resolve_employee_leave_approver(employee["name"])
	if not leave_approver:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"No Leave Approver is configured on your Employee or Department record. Please contact HR.",
			settings,
		)
		return

	try:
		doc = frappe.get_doc(
			{
				"doctype": "Leave Application",
				"employee": employee["name"],
				"leave_approver": leave_approver,
				"leave_type": leave_type,
				"from_date": from_date,
				"to_date": to_date,
				"description": reason or "Applied via Microsoft Teams",
			}
		)
		doc.insert(ignore_permissions=True)
		frappe.db.commit()
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Leave request **{doc.name}** ({leave_type}: {format_date(from_date)} to {format_date(to_date)}) has been created.",
			settings,
		)
	except Exception as exc:
		frappe.log_error(title="Teams Apply Leave Error", message=frappe.get_traceback())
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Could not create leave request: {exc}",
			settings,
		)


def _get_employee_for_user(email: str) -> dict[str, Any] | None:
	return frappe.db.get_value(
		"Employee",
		{"user_id": email, "status": "Active"},
		["name", "employee_name", "department", "company"],
		as_dict=True,
	)


def _resolve_employee_leave_approver(employee_id: str) -> str | None:
	"""Resolve the employee's Leave Approver via HRMS helper, Employee.leave_approver, or reports_to."""
	try:
		from hrms.hr.doctype.leave_application.leave_application import get_leave_approver

		approver = (get_leave_approver(employee_id) or "").strip()
		if approver:
			return approver
	except Exception:
		pass

	approver = (frappe.db.get_value("Employee", employee_id, "leave_approver") or "").strip()
	if approver:
		return approver

	reports_to = frappe.db.get_value("Employee", employee_id, "reports_to")
	if reports_to:
		mgr_user = (frappe.db.get_value("Employee", reports_to, "user_id") or "").strip()
		if mgr_user:
			return mgr_user

	return None


def _send_card(service_url: str, conversation_id: str, card: dict[str, Any], summary: str, settings) -> None:
	send_bot_card_to_conversation(
		service_url,
		conversation_id,
		card,
		settings,
		summary_text=summary,
	)


def _send_pending_approvals(resolved_email: str, service_url: str, conversation_id: str, settings) -> None:
	pending = frappe.get_all(
		"Leave Application",
		filters={"leave_approver": resolved_email, "status": "Open", "docstatus": 0},
		fields=["name", "employee_name", "leave_type", "from_date", "to_date", "total_leave_days"],
		order_by="creation desc",
		limit=10,
	)
	if not pending:
		send_bot_text_reply(service_url, conversation_id, "You have no pending leave approvals.", settings)
		return

	base_url = (settings.erpnext_base_url or get_url()).rstrip("/")
	facts = [
		{
			"title": f"{row.employee_name} ({row.leave_type})",
			"value": f"{format_date(row.from_date)} – {format_date(row.to_date)} ({flt(row.total_leave_days):g}d) • {row.name}",
		}
		for row in pending
	]
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{
				"type": "TextBlock",
				"text": f"Pending Leave Approvals ({len(pending)})",
				"weight": "Bolder",
				"size": "Medium",
			},
			{"type": "FactSet", "facts": facts},
		],
		"actions": [
			{
				"type": "Action.OpenUrl",
				"title": "Open Leave Approvals in ERPNext",
				"url": f"{base_url}/app/leave-application?status=Open",
			}
		],
	}
	_send_card(service_url, conversation_id, card, f"Pending Leave Approvals ({len(pending)})", settings)


def _send_leave_balance(
	resolved_email: str,
	first_name: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	employee = _get_employee_for_user(resolved_email)
	if not employee:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Could not find an active Employee record linked to your email.",
			settings,
		)
		return

	today = nowdate()
	allocations = frappe.get_all(
		"Leave Allocation",
		filters={
			"employee": employee["name"],
			"docstatus": 1,
			"from_date": ["<=", today],
			"to_date": [">=", today],
		},
		fields=["leave_type", "total_leaves_allocated"],
	)
	if not allocations:
		send_bot_text_reply(service_url, conversation_id, f"No active leave allocations found for {first_name}.", settings)
		return

	from hrms.hr.doctype.leave_application.leave_application import get_leave_balance_on

	facts = []
	for alloc in allocations:
		balance = get_leave_balance_on(employee["name"], alloc.leave_type, today)
		facts.append({"title": alloc.leave_type, "value": f"{flt(balance):g} Days"})

	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{
				"type": "TextBlock",
				"text": f"Leave Balance for {employee['employee_name']}",
				"weight": "Bolder",
				"size": "Medium",
			},
			{"type": "FactSet", "facts": facts},
		],
	}
	_send_card(service_url, conversation_id, card, "Your Leave Balance", settings)


def _send_apply_leave_card(
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	default_from_date: str | None = None,
	default_to_date: str | None = None,
) -> None:
	leave_types = frappe.get_all("Leave Type", pluck="name", order_by="name asc", limit=20)
	choices = [{"title": lt, "value": lt} for lt in leave_types] or [{"title": "Casual Leave", "value": "Casual Leave"}]
	from_dt = default_from_date or nowdate()
	to_dt = default_to_date or from_dt

	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{
				"type": "TextBlock",
				"text": "Apply for Leave",
				"weight": "Bolder",
				"size": "Medium",
			},
			{
				"type": "Input.ChoiceSet",
				"id": "leave_type",
				"label": "Leave Type",
				"style": "compact",
				"value": choices[0]["value"],
				"choices": choices,
			},
			{
				"type": "Input.Date",
				"id": "from_date",
				"label": "From Date",
				"value": from_dt,
			},
			{
				"type": "Input.Date",
				"id": "to_date",
				"label": "To Date",
				"value": to_dt,
			},
			{
				"type": "Input.Text",
				"id": "reason",
				"label": "Reason",
				"isMultiline": True,
				"placeholder": "Enter reason for leave",
			},
		],
		"actions": [
			{
				"type": "Action.Submit",
				"title": "Submit Leave Request",
				"data": {"action": "submit_leave_request"},
			}
		],
	}
	_send_card(service_url, conversation_id, card, "Apply for Leave", settings)


def _get_subordinate_employee_ids(root_employee_ids: list[str]) -> list[str]:
	"""Return all active Employee IDs in the reports_to hierarchy under root_employee_ids (inclusive)."""
	visited: set[str] = set()
	queue: list[str] = [emp_id for emp_id in root_employee_ids if emp_id]
	while queue:
		current = queue.pop(0)
		if current in visited:
			continue
		visited.add(current)
		direct_reports = frappe.get_all(
			"Employee",
			filters={"status": "Active", "reports_to": current},
			pluck="name",
		)
		for child in direct_reports:
			if child not in visited:
				queue.append(child)
	return list(visited)


def _get_authorized_employee_ids(resolved_email: str) -> list[str] | None:
	"""Return authorized Employee IDs via reports_to hierarchy, or None for full access.

	If the user has no User Permission for 'User' or 'Employee', they are treated as
	an administrator with visibility across all active employees.
	"""
	if resolved_email == "Administrator":
		return None

	user_perms = frappe.get_all(
		"User Permission",
		filters={"user": resolved_email, "allow": ["in", ["Employee", "User"]]},
		fields=["allow", "for_value"],
	)
	if not user_perms:
		return None

	root_ids: list[str] = []
	emp = _get_employee_for_user(resolved_email)
	if emp:
		root_ids.append(emp["name"])

	for perm in user_perms:
		if perm.allow == "Employee" and perm.for_value:
			root_ids.append(perm.for_value)
		elif perm.allow == "User" and perm.for_value:
			mapped_emp = frappe.db.get_value(
				"Employee", {"user_id": perm.for_value, "status": "Active"}, "name"
			)
			if mapped_emp:
				root_ids.append(mapped_emp)

	if not root_ids:
		return []

	return _get_subordinate_employee_ids(root_ids)


def _send_who_is_on_leave(
	resolved_email: str,
	target_date: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	authorized_ids = _get_authorized_employee_ids(resolved_email)
	date_label = format_date(target_date)

	if authorized_ids is not None and not authorized_ids:
		send_bot_text_reply(service_url, conversation_id, f"No one in your team is on leave on {date_label}.", settings)
		return

	filters: dict[str, Any] = {
		"status": "Approved",
		"docstatus": 1,
		"from_date": ["<=", target_date],
		"to_date": [">=", target_date],
	}
	if authorized_ids is not None:
		filters["employee"] = ["in", authorized_ids]

	leaves = frappe.get_all(
		"Leave Application",
		filters=filters,
		fields=["employee_name", "leave_type"],
		order_by="employee_name asc",
		limit=50,
	)
	if not leaves:
		send_bot_text_reply(service_url, conversation_id, f"No one in your team is on leave on {date_label}.", settings)
		return

	lines = "\n".join(f"• {row.employee_name} ({row.leave_type})" for row in leaves)
	send_bot_text_reply(
		service_url,
		conversation_id,
		f"**On Leave ({date_label}):**\n{lines}",
		settings,
	)


def _send_team_availability(
	resolved_email: str,
	target_date: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	authorized_ids = _get_authorized_employee_ids(resolved_email)
	date_label = format_date(target_date)

	emp_filters: dict[str, Any] = {"status": "Active"}
	leave_filters: dict[str, Any] = {
		"status": "Approved",
		"docstatus": 1,
		"from_date": ["<=", target_date],
		"to_date": [">=", target_date],
	}
	if authorized_ids is not None:
		if not authorized_ids:
			send_bot_text_reply(service_url, conversation_id, "No team members found under your hierarchy.", settings)
			return
		emp_filters["name"] = ["in", authorized_ids]
		leave_filters["employee"] = ["in", authorized_ids]

	total = frappe.db.count("Employee", emp_filters)
	on_leave = frappe.db.count("Leave Application", leave_filters)
	available = max(cint(total) - cint(on_leave), 0)

	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{
				"type": "TextBlock",
				"text": f"Team Availability ({date_label})",
				"weight": "Bolder",
				"size": "Medium",
			},
			{
				"type": "FactSet",
				"facts": [
					{"title": "Total Team Members", "value": str(total)},
					{"title": "Available", "value": str(available)},
					{"title": "On Leave", "value": str(on_leave)},
				],
			},
		],
	}
	_send_card(service_url, conversation_id, card, f"Team Availability ({date_label})", settings)


def send_daily_management_summary() -> None:
	"""Send a 9 AM daily team overview Adaptive Card to each manager."""
	try:
		settings = frappe.get_single("Teams Integration Settings")
	except Exception:
		return

	if not cint(settings.enabled) or settings.integration_mode != "Direct Microsoft Teams Bot":
		return

	from teams_integration.integrations.teams_bot import send_bot_adaptive_card

	today = nowdate()
	base_url = (settings.erpnext_base_url or get_url()).rstrip("/")

	manager_ids = frappe.get_all(
		"Employee",
		filters={"status": "Active", "reports_to": ["is", "set"]},
		distinct=True,
		pluck="reports_to",
	)
	for mgr_emp_id in manager_ids:
		mgr = frappe.db.get_value(
			"Employee",
			mgr_emp_id,
			["user_id", "first_name", "employee_name"],
			as_dict=True,
		)
		if not mgr or not mgr.get("user_id"):
			continue

		mgr_email = mgr["user_id"].strip().lower()
		first_name = (mgr.get("first_name") or mgr.get("employee_name") or "there").split()[0]

		subordinate_ids = [
			emp_id for emp_id in _get_subordinate_employee_ids([mgr_emp_id]) if emp_id != mgr_emp_id
		]
		team_members = (
			frappe.get_all(
				"Employee",
				filters={"name": ["in", subordinate_ids], "status": "Active"},
				fields=["name", "date_of_birth"],
			)
			if subordinate_ids
			else []
		)
		team_ids = [m["name"] for m in team_members]
		total_employees = len(team_ids)
		if not total_employees:
			continue

		present = frappe.db.count(
			"Attendance",
			{"employee": ["in", team_ids], "attendance_date": today, "status": "Present", "docstatus": 1},
		)
		on_leave = frappe.db.count(
			"Leave Application",
			{
				"employee": ["in", team_ids],
				"status": "Approved",
				"docstatus": 1,
				"from_date": ["<=", today],
				"to_date": [">=", today],
			},
		)
		attendance_pending = max(total_employees - cint(present) - cint(on_leave), 0)
		pending_approvals = frappe.db.count(
			"Leave Application",
			{"leave_approver": mgr_email, "status": "Open", "docstatus": 0},
		)

		upcoming_birthdays = 0
		today_md = today[5:]
		week_md = add_days(today, 7)[5:]
		for m in team_members:
			dob = m.get("date_of_birth")
			if dob:
				dob_md = str(dob)[5:]
				if today_md <= dob_md <= week_md:
					upcoming_birthdays += 1

		card = {
			"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
			"type": "AdaptiveCard",
			"version": "1.4",
			"body": [
				{
					"type": "TextBlock",
					"text": f"Good morning, {first_name}!",
					"weight": "Bolder",
					"size": "Medium",
				},
				{
					"type": "TextBlock",
					"text": "Here's your team overview for today.",
					"isSubtle": True,
					"spacing": "Small",
				},
				{
					"type": "FactSet",
					"facts": [
						{"title": "Total Employees", "value": str(total_employees)},
						{"title": "Present", "value": str(present)},
						{"title": "On Leave", "value": str(on_leave)},
						{"title": "Attendance Pending", "value": str(attendance_pending)},
						{"title": "Pending Approvals", "value": str(pending_approvals)},
						{"title": "Upcoming Birthdays", "value": str(upcoming_birthdays)},
					],
				},
			],
			"actions": [
				{
					"type": "Action.OpenUrl",
					"title": "Review Approvals",
					"url": f"{base_url}/app/leave-application?status=Open",
				},
				{
					"type": "Action.OpenUrl",
					"title": "View Team",
					"url": f"{base_url}/app/employee",
				},
			],
		}
		try:
			send_bot_adaptive_card(
				mgr_email,
				card,
				settings,
				summary_text=f"Good morning, {first_name}! Here's your team overview for today.",
			)
		except Exception:
			frappe.log_error(
				title=f"Teams Daily Summary Error ({mgr_email})",
				message=frappe.get_traceback(),
			)
