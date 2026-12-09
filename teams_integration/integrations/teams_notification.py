# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

import frappe
from frappe.utils import cint, flt, formatdate, get_fullname, now_datetime

from teams_integration.integrations.power_automate import (
	get_erpnext_base_url,
	get_teams_settings,
	post_to_power_automate,
)
from teams_integration.integrations.teams_bot import (
	build_employee_status_card,
	build_leave_approval_card,
	build_leave_resolved_card,
	send_bot_adaptive_card,
	update_bot_adaptive_card,
)


def resolve_user_email(user_id: str | None) -> str:
	"""Resolve a Frappe User's email address (falling back to the User ID itself)."""
	if not user_id:
		return ""
	email = frappe.db.get_value("User", user_id, "email")
	return (email or user_id).strip()


def resolve_employee_teams_email(employee_id: str | None) -> str:
	"""Resolve the Employee's Microsoft 365 / Teams email, preferring User ID / company email."""
	if not employee_id:
		return ""

	emp = frappe.db.get_value(
		"Employee",
		employee_id,
		["user_id", "company_email", "prefered_email", "personal_email"],
		as_dict=True,
	)
	if not emp:
		return ""

	if emp.user_id:
		user_email = resolve_user_email(emp.user_id)
		if user_email:
			return user_email

	return (emp.company_email or emp.prefered_email or emp.personal_email or "").strip()


def _is_approver_delivery_configured(settings) -> bool:
	if not settings:
		return False
	if (settings.integration_mode or "Direct Microsoft Teams Bot") == "Direct Microsoft Teams Bot":
		return bool((settings.bot_app_id or "").strip() and (settings.bot_tenant_id or "").strip())
	return bool((settings.approver_webhook_url or "").strip())


def _is_employee_delivery_configured(settings) -> bool:
	if not settings or not cint(settings.send_employee_status_notification):
		return False
	if (settings.integration_mode or "Direct Microsoft Teams Bot") == "Direct Microsoft Teams Bot":
		return bool((settings.bot_app_id or "").strip() and (settings.bot_tenant_id or "").strip())
	return bool((settings.employee_webhook_url or "").strip())


def on_leave_application_update(doc, method=None):
	"""Enqueue a Teams approval card when an Open Leave Application needs approver notification."""
	if frappe.flags.in_patch or frappe.flags.in_install or frappe.flags.in_migrate:
		return
	if getattr(doc.flags, "skip_teams_notification", False):
		return
	if doc.docstatus != 0 or doc.status != "Open" or not doc.leave_approver:
		return

	settings = get_teams_settings()
	if not _is_approver_delivery_configured(settings):
		return

	already_sent = cint(doc.get("custom_teams_notification_sent"))
	notified_approver = (doc.get("custom_teams_notified_approver") or "").strip()
	if already_sent and notified_approver == doc.leave_approver:
		return

	request_key = f"teams_notified:{doc.name}:{doc.leave_approver}"
	if getattr(frappe.local, request_key, False):
		return
	setattr(frappe.local, request_key, True)

	_set_leave_fields(
		doc.name,
		{
			"custom_teams_notification_sent": 1,
			"custom_teams_notification_status": "Queued",
			"custom_teams_notified_approver": doc.leave_approver,
		},
	)

	frappe.enqueue(
		"teams_integration.integrations.teams_notification.send_leave_approval_notification",
		queue="short",
		enqueue_after_commit=True,
		leave_application=doc.name,
	)


def on_leave_application_submit(doc, method=None):
	"""Notify employee and resolve any open Teams Bot card when Leave Application is Approved or Rejected."""
	if frappe.flags.in_patch or frappe.flags.in_install or frappe.flags.in_migrate:
		return
	if getattr(doc.flags, "skip_teams_notification", False):
		return
	if doc.docstatus != 1 or doc.status not in ("Approved", "Rejected"):
		return

	settings = get_teams_settings()
	if not settings:
		return

	if (
		(settings.integration_mode or "Direct Microsoft Teams Bot") == "Direct Microsoft Teams Bot"
		and doc.get("custom_teams_card_activity_id")
		and doc.get("custom_teams_action_source") != "Microsoft Teams"
	):
		frappe.enqueue(
			"teams_integration.integrations.teams_notification.sync_resolved_bot_card",
			queue="short",
			enqueue_after_commit=True,
			leave_application=doc.name,
		)

	if cint(doc.get("custom_teams_employee_notified")):
		return

	if _is_employee_delivery_configured(settings):
		frappe.enqueue(
			"teams_integration.integrations.teams_notification.send_employee_status_notification",
			queue="short",
			enqueue_after_commit=True,
			leave_application=doc.name,
		)


def sync_resolved_bot_card(leave_application: str):
	"""Background job: update the original Teams Bot card when approved/rejected directly in ERPNext."""
	settings = get_teams_settings()
	if not settings or (settings.integration_mode or "") != "Direct Microsoft Teams Bot":
		return

	doc = frappe.get_doc("Leave Application", leave_application)
	activity_id = doc.get("custom_teams_card_activity_id")
	conversation_id = doc.get("custom_teams_card_conversation_id")
	service_url = doc.get("custom_teams_card_service_url")
	if not (activity_id and conversation_id and service_url):
		return

	card = build_leave_resolved_card(doc, settings)
	update_bot_adaptive_card(service_url, conversation_id, activity_id, card, settings)


def send_leave_approval_notification(leave_application: str):
	"""Background job: send pending Leave Application card to Teams Bot or Power Automate."""
	settings = get_teams_settings()
	if not _is_approver_delivery_configured(settings):
		return

	doc = frappe.get_doc("Leave Application", leave_application)
	if doc.docstatus != 0 or doc.status != "Open" or not doc.leave_approver:
		return

	payload = build_approver_payload(doc, settings)
	extra_fields: dict = {}

	try:
		if (settings.integration_mode or "Direct Microsoft Teams Bot") == "Direct Microsoft Teams Bot":
			card = build_leave_approval_card(payload)
			delivery = send_bot_adaptive_card(
				payload["leave_approver_email"],
				card,
				settings,
				summary_text=f"Leave Approval Request: {doc.employee_name} ({doc.name})",
			)
			extra_fields = {
				"custom_teams_card_activity_id": delivery.get("activity_id", ""),
				"custom_teams_card_conversation_id": delivery.get("conversation_id", ""),
				"custom_teams_card_service_url": delivery.get("service_url", ""),
			}
		else:
			post_to_power_automate(
				settings.approver_webhook_url,
				payload,
				timeout=cint(settings.request_timeout_seconds) or 15,
			)
	except Exception:
		_set_leave_fields(
			doc.name,
			{
				"custom_teams_notification_sent": 0,
				"custom_teams_notification_status": "Failed",
			},
		)
		frappe.log_error(
			title=f"Teams Leave Approval Notification Failed ({doc.name})",
			message=frappe.get_traceback(),
		)
		return

	_set_leave_fields(
		doc.name,
		{
			"custom_teams_notification_sent": 1,
			"custom_teams_notification_status": "Sent",
			"custom_teams_notified_approver": doc.leave_approver,
			"custom_teams_notified_on": now_datetime(),
			**extra_fields,
		},
	)


def send_employee_status_notification(leave_application: str):
	"""Background job: notify the employee via Teams Bot or Power Automate when leave is Approved/Rejected."""
	settings = get_teams_settings()
	if not _is_employee_delivery_configured(settings):
		return

	doc = frappe.get_doc("Leave Application", leave_application)
	if doc.docstatus != 1 or doc.status not in ("Approved", "Rejected"):
		return

	employee_email = resolve_employee_teams_email(doc.employee)
	if not employee_email:
		return

	payload = build_employee_status_payload(doc, settings, employee_email=employee_email)
	try:
		if (settings.integration_mode or "Direct Microsoft Teams Bot") == "Direct Microsoft Teams Bot":
			card = build_employee_status_card(payload)
			send_bot_adaptive_card(
				employee_email,
				card,
				settings,
				summary_text=f"Leave Application {doc.status}: {doc.name}",
			)
		else:
			post_to_power_automate(
				settings.employee_webhook_url,
				payload,
				timeout=cint(settings.request_timeout_seconds) or 15,
			)
	except Exception:
		frappe.log_error(
			title=f"Teams Employee Leave Status Notification Failed ({doc.name})",
			message=frappe.get_traceback(),
		)
		return

	_set_leave_fields(doc.name, {"custom_teams_employee_notified": 1})


def build_approver_payload(doc, settings) -> dict:
	"""Build JSON payload for the Leave Approver Adaptive Card."""
	base_url = get_erpnext_base_url(settings)
	approver_email = resolve_user_email(doc.leave_approver)
	employee_email = resolve_employee_teams_email(doc.employee)

	return {
		"event": "leave_application_pending",
		"leave_application": doc.name,
		"leave_application_url": f"{base_url}/app/leave-application/{doc.name}",
		"employee": doc.employee,
		"employee_name": doc.employee_name or doc.employee,
		"employee_email": employee_email,
		"department": doc.department or "",
		"company": doc.company or "",
		"leave_type": doc.leave_type,
		"from_date": str(doc.from_date),
		"to_date": str(doc.to_date),
		"from_date_formatted": formatdate(doc.from_date, "dd-MMM-yyyy"),
		"to_date_formatted": formatdate(doc.to_date, "dd-MMM-yyyy"),
		"half_day": cint(doc.half_day),
		"half_day_date": str(doc.half_day_date) if doc.half_day_date else "",
		"total_leave_days": flt(doc.total_leave_days),
		"leave_balance": flt(doc.leave_balance),
		"reason": (doc.description or "").strip() or "No reason provided",
		"status": doc.status,
		"posting_date": str(doc.posting_date) if doc.posting_date else "",
		"leave_approver": doc.leave_approver,
		"leave_approver_email": approver_email,
		"leave_approver_name": doc.leave_approver_name or get_fullname(doc.leave_approver),
		"require_rejection_reason": cint(settings.require_rejection_reason),
	}


def build_employee_status_payload(doc, settings, employee_email: str | None = None) -> dict:
	"""Build JSON payload to notify the employee of approval/rejection."""
	base_url = get_erpnext_base_url(settings)
	resolved_employee_email = employee_email or resolve_employee_teams_email(doc.employee)

	return {
		"event": "leave_application_status_updated",
		"leave_application": doc.name,
		"leave_application_url": f"{base_url}/app/leave-application/{doc.name}",
		"employee": doc.employee,
		"employee_name": doc.employee_name or doc.employee,
		"employee_email": resolved_employee_email,
		"leave_type": doc.leave_type,
		"from_date": str(doc.from_date),
		"to_date": str(doc.to_date),
		"from_date_formatted": formatdate(doc.from_date, "dd-MMM-yyyy"),
		"to_date_formatted": formatdate(doc.to_date, "dd-MMM-yyyy"),
		"total_leave_days": flt(doc.total_leave_days),
		"status": doc.status,
		"leave_approver": doc.leave_approver or "",
		"leave_approver_email": resolve_user_email(doc.leave_approver),
		"leave_approver_name": doc.leave_approver_name
		or (get_fullname(doc.leave_approver) if doc.leave_approver else ""),
		"action_by": doc.get("custom_teams_action_by") or doc.modified_by or "",
		"action_source": doc.get("custom_teams_action_source") or "ERPNext",
		"rejection_reason": (doc.get("custom_teams_rejection_reason") or "").strip(),
	}


def _set_leave_fields(name: str, values: dict):
	"""Update tracking custom fields safely if they exist on Leave Application."""
	meta = frappe.get_meta("Leave Application")
	filtered = {k: v for k, v in values.items() if meta.has_field(k)}
	if filtered:
		frappe.db.set_value("Leave Application", name, filtered, update_modified=False)
