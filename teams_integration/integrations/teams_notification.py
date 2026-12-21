# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

import frappe
from frappe.utils import cint, flt, formatdate, get_fullname, now_datetime

from teams_integration.integrations.approval_cost_center import get_cost_center_context
from teams_integration.integrations.attendance_regularization_approval import (
	PENDING_STATE,
	resolve_leave_approver,
)
from teams_integration.integrations.power_automate import (
	get_erpnext_base_url,
	get_teams_settings,
	post_to_power_automate,
)
from teams_integration.integrations.teams_bot import (
	build_attendance_regularization_approval_card,
	build_attendance_regularization_resolved_card,
	build_employee_status_card,
	build_expense_claim_approval_card,
	build_expense_claim_employee_status_card,
	build_expense_claim_resolved_card,
	build_leave_approval_card,
	build_leave_resolved_card,
	extract_expense_items,
	send_bot_adaptive_card,
	update_bot_adaptive_card,
)
from teams_integration.integrations.printing import get_print_url
from teams_integration.integrations.teams_print import get_enabled_print_formats


def _has_enabled_rule(doctype: str) -> bool:
	"""Return True if an enabled Teams Notification Rule exists for the DocType."""
	return frappe.db.exists(
		"Teams Notification Rule",
		{"enabled": 1, "target_doctype": doctype},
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


def _enqueue_approver_notification(doc, approver: str, job_method: str, doc_kwarg: str) -> None:
	settings = get_teams_settings()
	if not _is_approver_delivery_configured(settings):
		return

	already_sent = cint(doc.get("custom_teams_notification_sent"))
	notified_approver = (doc.get("custom_teams_notified_approver") or "").strip()
	if already_sent and notified_approver == approver:
		return

	request_key = f"teams_notified:{doc.doctype}:{doc.name}:{approver}"
	if getattr(frappe.local, request_key, False):
		return
	setattr(frappe.local, request_key, True)

	_set_doc_fields(
		doc.doctype,
		doc.name,
		{
			"custom_teams_notification_sent": 1,
			"custom_teams_notification_status": "Queued",
			"custom_teams_notified_approver": approver,
		},
	)

	frappe.enqueue(
		job_method,
		queue="short",
		enqueue_after_commit=True,
		**{doc_kwarg: doc.name},
	)


def _enqueue_submit_notifications(doc, sync_method: str, employee_method: str, doc_kwarg: str) -> None:
	settings = get_teams_settings()
	if not settings:
		return

	if (
		(settings.integration_mode or "Direct Microsoft Teams Bot") == "Direct Microsoft Teams Bot"
		and doc.get("custom_teams_card_activity_id")
		and doc.get("custom_teams_action_source") != "Microsoft Teams"
	):
		frappe.enqueue(
			sync_method,
			queue="short",
			enqueue_after_commit=True,
			**{doc_kwarg: doc.name},
		)

	if cint(doc.get("custom_teams_employee_notified")):
		return

	if _is_employee_delivery_configured(settings):
		frappe.enqueue(
			employee_method,
			queue="short",
			enqueue_after_commit=True,
			**{doc_kwarg: doc.name},
		)


def on_leave_application_update(doc, method=None):
	"""Enqueue a Teams approval card when an Open Leave Application needs approver notification."""
	if frappe.flags.in_patch or frappe.flags.in_install or frappe.flags.in_migrate:
		return
	if getattr(doc.flags, "skip_teams_notification", False):
		return
	if _has_enabled_rule("Leave Application"):
		return
	if doc.docstatus != 0 or doc.status != "Open" or not doc.leave_approver:
		return

	_enqueue_approver_notification(
		doc,
		doc.leave_approver,
		"teams_integration.integrations.teams_notification.send_leave_approval_notification",
		"leave_application",
	)


def on_leave_application_submit(doc, method=None):
	"""Notify employee and resolve any open Teams Bot card when Leave Application is Approved or Rejected."""
	if frappe.flags.in_patch or frappe.flags.in_install or frappe.flags.in_migrate:
		return
	if getattr(doc.flags, "skip_teams_notification", False):
		return
	if _has_enabled_rule("Leave Application"):
		return
	if doc.docstatus != 1 or doc.status not in ("Approved", "Rejected"):
		return

	_enqueue_submit_notifications(
		doc,
		"teams_integration.integrations.teams_notification.sync_resolved_bot_card",
		"teams_integration.integrations.teams_notification.send_employee_status_notification",
		"leave_application",
	)


def on_expense_claim_update(doc, method=None):
	"""Enqueue a Teams approval card when a Draft Expense Claim needs approver notification."""
	if frappe.flags.in_patch or frappe.flags.in_install or frappe.flags.in_migrate:
		return
	if getattr(doc.flags, "skip_teams_notification", False):
		return
	if _has_enabled_rule("Expense Claim"):
		return
	if doc.docstatus != 0 or doc.approval_status != "Draft" or not doc.expense_approver:
		return

	_enqueue_approver_notification(
		doc,
		doc.expense_approver,
		"teams_integration.integrations.teams_notification.send_expense_claim_approval_notification",
		"expense_claim",
	)


def on_expense_claim_submit(doc, method=None):
	"""Notify employee and resolve any open Teams Bot card when Expense Claim is Approved or Rejected."""
	if frappe.flags.in_patch or frappe.flags.in_install or frappe.flags.in_migrate:
		return
	if getattr(doc.flags, "skip_teams_notification", False):
		return
	if _has_enabled_rule("Expense Claim"):
		return
	if doc.docstatus != 1 or doc.approval_status not in ("Approved", "Rejected"):
		return

	_enqueue_submit_notifications(
		doc,
		"teams_integration.integrations.teams_notification.sync_resolved_expense_claim_bot_card",
		"teams_integration.integrations.teams_notification.send_expense_claim_employee_status_notification",
		"expense_claim",
	)


def on_attendance_regularization_update(doc, method=None):
	"""Enqueue a Teams approval card when an Attendance Regularization waits for the Project Manager."""
	if frappe.flags.in_patch or frappe.flags.in_install or frappe.flags.in_migrate:
		return

	# Keep the document's leave_approver in sync with the Employee's approver.
	resolve_leave_approver(doc)

	if getattr(doc.flags, "skip_teams_notification", False):
		return
	if _has_enabled_rule("Attendance Regularization"):
		return

	state = (doc.get("workflow_state") or "").strip()
	approver = (doc.get("leave_approver") or "").strip()
	if doc.docstatus == 0 and state == PENDING_STATE and approver:
		_enqueue_approver_notification(
			doc,
			approver,
			"teams_integration.integrations.teams_notification.send_attendance_regularization_approval_notification",
			"attendance_regularization",
		)
		return

	# Decision taken directly in ERPNext: refresh the card that is still showing buttons.
	if (
		doc.get("custom_teams_card_activity_id")
		and doc.get("custom_teams_action_source") != "Microsoft Teams"
	):
		frappe.enqueue(
			"teams_integration.integrations.teams_notification.sync_resolved_attendance_regularization_bot_card",
			queue="short",
			enqueue_after_commit=True,
			attendance_regularization=doc.name,
		)


def on_attendance_regularization_submit(doc, method=None):
	"""Refresh the Teams Bot card when the Attendance Regularization is finally submitted."""
	if frappe.flags.in_patch or frappe.flags.in_install or frappe.flags.in_migrate:
		return
	if getattr(doc.flags, "skip_teams_notification", False):
		return
	if _has_enabled_rule("Attendance Regularization"):
		return
	if doc.docstatus != 1:
		return
	if doc.get("custom_teams_action_source") == "Microsoft Teams":
		return
	if not doc.get("custom_teams_card_activity_id"):
		return

	frappe.enqueue(
		"teams_integration.integrations.teams_notification.sync_resolved_attendance_regularization_bot_card",
		queue="short",
		enqueue_after_commit=True,
		attendance_regularization=doc.name,
	)


def _sync_resolved_doc_bot_card(doctype: str, name: str, card_builder) -> None:
	settings = get_teams_settings()
	if not settings or (settings.integration_mode or "") != "Direct Microsoft Teams Bot":
		return

	doc = frappe.get_doc(doctype, name)
	activity_id = doc.get("custom_teams_card_activity_id")
	conversation_id = doc.get("custom_teams_card_conversation_id")
	service_url = doc.get("custom_teams_card_service_url")
	if not (activity_id and conversation_id and service_url):
		return

	card = card_builder(doc, settings)
	update_bot_adaptive_card(service_url, conversation_id, activity_id, card, settings)


def sync_resolved_bot_card(leave_application: str):
	"""Background job: update the original Teams Bot card when approved/rejected directly in ERPNext."""
	_sync_resolved_doc_bot_card("Leave Application", leave_application, build_leave_resolved_card)


def sync_resolved_expense_claim_bot_card(expense_claim: str):
	"""Background job: update the original Expense Claim Teams Bot card when resolved directly in ERPNext."""
	_sync_resolved_doc_bot_card("Expense Claim", expense_claim, build_expense_claim_resolved_card)


def sync_resolved_attendance_regularization_bot_card(attendance_regularization: str):
	"""Background job: update the original Attendance Regularization Teams Bot card when the state changes in ERPNext."""
	_sync_resolved_doc_bot_card(
		"Attendance Regularization",
		attendance_regularization,
		build_attendance_regularization_resolved_card,
	)


def _send_approver_notification(
	*,
	doc,
	approver_user: str,
	approver_email: str,
	payload: dict,
	card_builder,
	summary_text: str,
	error_title: str,
) -> None:
	settings = get_teams_settings()
	extra_fields: dict = {}

	try:
		if (settings.integration_mode or "Direct Microsoft Teams Bot") == "Direct Microsoft Teams Bot":
			card = card_builder(payload)
			delivery = send_bot_adaptive_card(
				approver_email,
				card,
				settings,
				summary_text=summary_text,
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
		_set_doc_fields(
			doc.doctype,
			doc.name,
			{
				"custom_teams_notification_sent": 0,
				"custom_teams_notification_status": "Failed",
			},
		)
		frappe.log_error(title=error_title, message=frappe.get_traceback())
		return

	_set_doc_fields(
		doc.doctype,
		doc.name,
		{
			"custom_teams_notification_sent": 1,
			"custom_teams_notification_status": "Sent",
			"custom_teams_notified_approver": approver_user,
			"custom_teams_notified_on": now_datetime(),
			**extra_fields,
		},
	)


def send_leave_approval_notification(leave_application: str):
	"""Background job: send pending Leave Application card to Teams Bot or Power Automate."""
	settings = get_teams_settings()
	if not _is_approver_delivery_configured(settings):
		return

	doc = frappe.get_doc("Leave Application", leave_application)
	if doc.docstatus != 0 or doc.status != "Open" or not doc.leave_approver:
		return

	payload = build_approver_payload(doc, settings)
	_send_approver_notification(
		doc=doc,
		approver_user=doc.leave_approver,
		approver_email=payload["leave_approver_email"],
		payload=payload,
		card_builder=build_leave_approval_card,
		summary_text=f"Leave Approval Request: {doc.employee_name} ({doc.name})",
		error_title=f"Teams Leave Approval Notification Failed ({doc.name})",
	)


def send_expense_claim_approval_notification(expense_claim: str):
	"""Background job: send pending Expense Claim card to Teams Bot or Power Automate."""
	settings = get_teams_settings()
	if not _is_approver_delivery_configured(settings):
		return

	doc = frappe.get_doc("Expense Claim", expense_claim)
	if doc.docstatus != 0 or doc.approval_status != "Draft" or not doc.expense_approver:
		return

	payload = build_expense_claim_approver_payload(doc, settings)
	_send_approver_notification(
		doc=doc,
		approver_user=doc.expense_approver,
		approver_email=payload["expense_approver_email"],
		payload=payload,
		card_builder=build_expense_claim_approval_card,
		summary_text=f"Expense Claim Approval Request: {doc.employee_name} ({doc.name})",
		error_title=f"Teams Expense Claim Approval Notification Failed ({doc.name})",
	)


def send_attendance_regularization_approval_notification(attendance_regularization: str):
	"""Background job: send the pending Attendance Regularization card to the Employee's Project Manager."""
	settings = get_teams_settings()
	if not _is_approver_delivery_configured(settings):
		return

	doc = frappe.get_doc("Attendance Regularization", attendance_regularization)
	approver = resolve_leave_approver(doc)
	if doc.docstatus != 0 or (doc.get("workflow_state") or "").strip() != PENDING_STATE or not approver:
		return

	payload = build_attendance_regularization_approver_payload(doc, settings, approver=approver)
	_send_approver_notification(
		doc=doc,
		approver_user=approver,
		approver_email=payload["leave_approver_email"],
		payload=payload,
		card_builder=build_attendance_regularization_approval_card,
		summary_text=f"Attendance Regularization Approval Request: {doc.employee_name} ({doc.name})",
		error_title=f"Teams Attendance Regularization Notification Failed ({doc.name})",
	)


def _send_employee_notification(
	*,
	doc,
	employee_email: str,
	payload: dict,
	card_builder,
	summary_text: str,
	error_title: str,
) -> None:
	settings = get_teams_settings()
	try:
		if (settings.integration_mode or "Direct Microsoft Teams Bot") == "Direct Microsoft Teams Bot":
			card = card_builder(payload)
			send_bot_adaptive_card(
				employee_email,
				card,
				settings,
				summary_text=summary_text,
			)
		else:
			post_to_power_automate(
				settings.employee_webhook_url,
				payload,
				timeout=cint(settings.request_timeout_seconds) or 15,
			)
	except Exception:
		frappe.log_error(title=error_title, message=frappe.get_traceback())
		return

	_set_doc_fields(doc.doctype, doc.name, {"custom_teams_employee_notified": 1})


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
	_send_employee_notification(
		doc=doc,
		employee_email=employee_email,
		payload=payload,
		card_builder=build_employee_status_card,
		summary_text=f"Leave Application {doc.status}: {doc.name}",
		error_title=f"Teams Employee Leave Status Notification Failed ({doc.name})",
	)


def send_expense_claim_employee_status_notification(expense_claim: str):
	"""Background job: notify the employee via Teams Bot or Power Automate when Expense Claim is Approved/Rejected."""
	settings = get_teams_settings()
	if not _is_employee_delivery_configured(settings):
		return

	doc = frappe.get_doc("Expense Claim", expense_claim)
	if doc.docstatus != 1 or doc.approval_status not in ("Approved", "Rejected"):
		return

	employee_email = resolve_employee_teams_email(doc.employee)
	if not employee_email:
		return

	payload = build_expense_claim_employee_status_payload(doc, settings, employee_email=employee_email)
	_send_employee_notification(
		doc=doc,
		employee_email=employee_email,
		payload=payload,
		card_builder=build_expense_claim_employee_status_card,
		summary_text=f"Expense Claim {doc.approval_status}: {doc.name}",
		error_title=f"Teams Employee Expense Claim Status Notification Failed ({doc.name})",
	)


def _get_live_leave_balance(doc) -> float:
	"""Return the live available leave balance for a Leave Application."""
	balance = flt(getattr(doc, "leave_balance", 0))
	if balance:
		return balance
	if not (getattr(doc, "employee", None) and getattr(doc, "leave_type", None)):
		return 0.0
	try:
		from hrms.hr.doctype.leave_application.leave_application import get_leave_balance_on

		as_of = doc.from_date or frappe.utils.nowdate()
		return flt(get_leave_balance_on(doc.employee, doc.leave_type, as_of))
	except Exception:
		return balance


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
		"leave_balance": _get_live_leave_balance(doc),
		"reason": (doc.description or "").strip() or "No reason provided",
		"status": doc.status,
		"posting_date": str(doc.posting_date) if doc.posting_date else "",
		"leave_approver": doc.leave_approver,
		"leave_approver_email": approver_email,
		"leave_approver_name": doc.leave_approver_name or get_fullname(doc.leave_approver),
		"require_rejection_reason": cint(settings.require_rejection_reason),
		"cost_center": get_cost_center_context(
			doc, target_status="Approved", submits_without_workflow=True
		),
		"print_formats": get_enabled_print_formats("Leave Application"),
		"print_url": get_print_url("Leave Application", doc.name, settings) or None,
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
		"print_formats": get_enabled_print_formats("Leave Application"),
		"print_url": get_print_url("Leave Application", doc.name, settings) or None,
	}


def _format_expense_items_summary(doc, limit: int = 5) -> str:
	rows = doc.get("expenses") or []
	if not rows:
		return "-"
	parts = [f"{r.expense_type} ({flt(r.amount)})" for r in rows[:limit] if r.expense_type]
	if len(rows) > limit:
		parts.append(f"+{len(rows) - limit} more")
	return ", ".join(parts) or "-"


def build_expense_claim_approver_payload(doc, settings) -> dict:
	"""Build JSON payload for the Expense Claim Approver Adaptive Card."""
	base_url = get_erpnext_base_url(settings)
	approver_email = resolve_user_email(doc.expense_approver)
	employee_email = resolve_employee_teams_email(doc.employee)
	currency = (
		frappe.get_cached_value("Company", doc.company, "default_currency") if doc.company else ""
	) or ""

	return {
		"event": "expense_claim_pending",
		"doctype": "Expense Claim",
		"expense_claim": doc.name,
		"expense_claim_url": f"{base_url}/app/expense-claim/{doc.name}",
		"employee": doc.employee,
		"employee_name": doc.employee_name or doc.employee,
		"employee_email": employee_email,
		"department": doc.department or "",
		"company": doc.company or "",
		"currency": currency,
		"posting_date": str(doc.posting_date) if doc.posting_date else "",
		"posting_date_formatted": formatdate(doc.posting_date, "dd-MMM-yyyy") if doc.posting_date else "-",
		"total_claimed_amount": flt(doc.total_claimed_amount),
		"total_sanctioned_amount": flt(doc.total_sanctioned_amount),
		"total_taxes_and_charges": flt(doc.total_taxes_and_charges),
		"total_advance_amount": flt(doc.total_advance_amount),
		"grand_total": flt(doc.grand_total),
		"expense_items_summary": _format_expense_items_summary(doc),
		"expense_items": extract_expense_items(doc, base_url),
		"expense_items_total_count": len(doc.get("expenses") or []),
		"remark": (doc.remark or "").strip() or "No remarks provided",
		"status": doc.status,
		"approval_status": doc.approval_status,
		"expense_approver": doc.expense_approver,
		"expense_approver_email": approver_email,
		"expense_approver_name": get_fullname(doc.expense_approver),
		"require_rejection_reason": cint(settings.require_rejection_reason),
		"cost_center": get_cost_center_context(
			doc, target_status="Approved", submits_without_workflow=True
		),
		"print_formats": get_enabled_print_formats("Expense Claim"),
		"print_url": get_print_url("Expense Claim", doc.name, settings) or None,
	}


def build_expense_claim_employee_status_payload(doc, settings, employee_email: str | None = None) -> dict:
	"""Build JSON payload to notify the employee of Expense Claim approval/rejection."""
	base_url = get_erpnext_base_url(settings)
	resolved_employee_email = employee_email or resolve_employee_teams_email(doc.employee)
	currency = (
		frappe.get_cached_value("Company", doc.company, "default_currency") if doc.company else ""
	) or ""

	return {
		"event": "expense_claim_status_updated",
		"doctype": "Expense Claim",
		"expense_claim": doc.name,
		"expense_claim_url": f"{base_url}/app/expense-claim/{doc.name}",
		"employee": doc.employee,
		"employee_name": doc.employee_name or doc.employee,
		"employee_email": resolved_employee_email,
		"currency": currency,
		"posting_date": str(doc.posting_date) if doc.posting_date else "",
		"posting_date_formatted": formatdate(doc.posting_date, "dd-MMM-yyyy") if doc.posting_date else "-",
		"total_claimed_amount": flt(doc.total_claimed_amount),
		"total_sanctioned_amount": flt(doc.total_sanctioned_amount),
		"grand_total": flt(doc.grand_total),
		"expense_items_summary": _format_expense_items_summary(doc),
		"expense_items": extract_expense_items(doc, base_url),
		"expense_items_total_count": len(doc.get("expenses") or []),
		"status": doc.status,
		"approval_status": doc.approval_status,
		"expense_approver": doc.expense_approver or "",
		"expense_approver_email": resolve_user_email(doc.expense_approver),
		"expense_approver_name": get_fullname(doc.expense_approver) if doc.expense_approver else "",
		"action_by": doc.get("custom_teams_action_by") or doc.modified_by or "",
		"action_source": doc.get("custom_teams_action_source") or "ERPNext",
		"rejection_reason": (doc.get("custom_teams_rejection_reason") or "").strip(),
		"print_formats": get_enabled_print_formats("Expense Claim"),
		"print_url": get_print_url("Expense Claim", doc.name, settings) or None,
	}


def _format_time_value(value) -> str:
	"""Render a Time field value (time, timedelta or string) as HH:MM for cards and webhook payloads."""
	if not value:
		return "-"
	if hasattr(value, "total_seconds"):  # MariaDB returns TIME as timedelta
		seconds = int(value.total_seconds()) % 86400
		return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}"
	if hasattr(value, "strftime"):
		return value.strftime("%H:%M")
	return str(value)[:5] or "-"


def build_attendance_regularization_approver_payload(doc, settings, approver: str | None = None) -> dict:
	"""Build JSON payload for the Attendance Regularization Approver Adaptive Card."""
	base_url = get_erpnext_base_url(settings)
	approver_user = approver or resolve_leave_approver(doc)
	approver_email = resolve_user_email(approver_user) if approver_user else ""
	employee_email = resolve_employee_teams_email(doc.employee)
	department = (frappe.db.get_value("Employee", doc.employee, "department") or "") if doc.employee else ""

	return {
		"event": "attendance_regularization_pending",
		"doctype": "Attendance Regularization",
		"attendance_regularization": doc.name,
		"attendance_regularization_url": f"{base_url}/app/attendance-regularization/{doc.name}",
		"employee": doc.employee,
		"employee_name": doc.employee_name or doc.employee,
		"employee_email": employee_email,
		"department": department,
		"from_date": str(doc.from_date) if doc.from_date else "",
		"date": str(doc.date) if doc.date else "",
		"from_date_formatted": formatdate(doc.from_date, "dd-MMM-yyyy") if doc.from_date else "-",
		"date_formatted": formatdate(doc.date, "dd-MMM-yyyy") if doc.date else "-",
		"attendance_status": doc.attendance_status or "",
		"attendance_type": doc.attendance_type or "",
		"is_work_from_home": cint(doc.is_work_from_home),
		"in_time": _format_time_value(doc.in_time),
		"out_time": _format_time_value(doc.out_time),
		"reason": (doc.reason or "").strip() or "No reason provided",
		"workflow_state": doc.get("workflow_state") or "",
		"leave_approver": approver_user,
		"leave_approver_email": approver_email,
		"leave_approver_name": get_fullname(approver_user) if approver_user else "",
		"require_rejection_reason": cint(settings.require_rejection_reason),
		"cost_center": get_cost_center_context(
			doc, target_status="Approved", submits_without_workflow=True
		),
		"print_formats": get_enabled_print_formats("Attendance Regularization"),
		"print_url": get_print_url("Attendance Regularization", doc.name, settings) or None,
	}


def notify_creator_of_decision(doc, *, action: str, action_by: str, status: str = "", settings=None) -> None:
	"""Notify the document creator on Teams when a card is Approved/Rejected."""
	try:
		settings = settings or get_teams_settings()
		if not settings:
			return
		# Only bot mode can DM a specific user by email reliably here.
		if (settings.integration_mode or "Direct Microsoft Teams Bot") != "Direct Microsoft Teams Bot":
			return
		if not _is_approver_delivery_configured(settings):
			return

		recipient_user = (getattr(doc, "owner", None) or "").strip()
		if getattr(doc, "employee", None):
			emp_user = (frappe.db.get_value("Employee", doc.employee, "user_id") or "").strip()
			if emp_user:
				recipient_user = emp_user

		if not recipient_user or recipient_user in ("Administrator", "Guest"):
			return

		creator_email = resolve_user_email(recipient_user)
		actor_email = resolve_user_email(action_by)
		if not creator_email:
			return
		# Don't notify the person who just took the action.
		if actor_email and creator_email.lower() == actor_email.lower():
			return

		doctype = doc.doctype
		name = doc.name
		status_label = status or action
		base_url = get_erpnext_base_url(settings)
		slug = frappe.scrub(doctype).replace("_", "-")
		doc_url = f"{base_url}/app/{slug}/{frappe.utils.quote(name)}"
		actor_name = get_fullname(action_by) if action_by else action_by
		facts = [
			{"title": "Request ID:", "value": f"{doctype} / {name}"},
			{"title": "Status:", "value": str(status_label)},
			{"title": "Action By:", "value": actor_name or "-"},
		]
		if getattr(doc, "employee_name", None) or getattr(doc, "employee", None):
			emp_label = (
				f"{doc.employee_name} ({doc.employee})"
				if getattr(doc, "employee_name", None) and getattr(doc, "employee", None)
				else (getattr(doc, "employee_name", None) or getattr(doc, "employee", None))
			)
			facts.append({"title": "Employee:", "value": emp_label})

		if doctype == "Leave Application":
			if getattr(doc, "leave_type", None):
				facts.append({"title": "Leave Type:", "value": doc.leave_type})
			if getattr(doc, "from_date", None):
				facts.append({"title": "From Date:", "value": frappe.utils.format_date(doc.from_date)})
			if getattr(doc, "to_date", None):
				facts.append({"title": "To Date:", "value": frappe.utils.format_date(doc.to_date)})
			if getattr(doc, "total_leave_days", None) is not None:
				facts.append({"title": "Total Days:", "value": f"{frappe.utils.flt(doc.total_leave_days):g}"})
			if getattr(doc, "description", None):
				facts.append({"title": "Reason:", "value": doc.description})
		elif doctype == "Attendance Regularization":
			if getattr(doc, "from_date", None):
				facts.append({"title": "From Date:", "value": frappe.utils.format_date(doc.from_date)})
			reg_to_date = getattr(doc, "to_date", None) or getattr(doc, "date", None)
			if reg_to_date:
				facts.append({"title": "To Date:", "value": frappe.utils.format_date(reg_to_date)})
			if getattr(doc, "shift", None):
				facts.append({"title": "Shift:", "value": doc.shift})
			reason_val = getattr(doc, "reason", None) or getattr(doc, "description", None)
			if reason_val:
				facts.append({"title": "Reason:", "value": reason_val})
		elif doctype == "Expense Claim":
			if getattr(doc, "posting_date", None):
				facts.append({"title": "Posting Date:", "value": frappe.utils.format_date(doc.posting_date)})
			if getattr(doc, "total_claimed_amount", None) is not None:
				facts.append({"title": "Claimed Amount:", "value": f"{frappe.utils.flt(doc.total_claimed_amount):,.2f}"})
			if getattr(doc, "total_sanctioned_amount", None):
				facts.append({"title": "Sanctioned Amount:", "value": f"{frappe.utils.flt(doc.total_sanctioned_amount):,.2f}"})
			if getattr(doc, "remark", None):
				facts.append({"title": "Remark:", "value": doc.remark})

		rejection_reason = (getattr(doc, "custom_teams_rejection_reason", None) or "").strip()
		if rejection_reason:
			facts.append({"title": "Rejection Reason:", "value": rejection_reason})

		status_lower = f"{action} {status_label}".lower()
		decision_verb = "Approved" if "approv" in status_lower else ("Rejected" if "reject" in status_lower else str(status_label))

		card = {
			"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
			"type": "AdaptiveCard",
			"version": "1.4",
			"msteams": {"width": "Full"},
			"body": [
				{
					"type": "Container",
					"style": "good" if "approv" in status_lower else "attention",
					"bleed": True,
					"items": [
						{
							"type": "TextBlock",
							"text": f"{doctype} {decision_verb}",
							"weight": "Bolder",
							"size": "Medium",
							"wrap": True,
						},
						{
							"type": "TextBlock",
							"text": f"{name} • {decision_verb} by {actor_name}",
							"isSubtle": True,
							"spacing": "None",
							"wrap": True,
						},
					],
				},
				{
					"type": "FactSet",
					"separator": True,
					"spacing": "Medium",
					"facts": facts,
				},
			],
			"actions": [
				{"type": "Action.OpenUrl", "title": "Open in ERPNext", "url": doc_url}
			],
		}

		send_bot_adaptive_card(
			creator_email,
			card,
			settings,
			summary_text=f"{doctype} {name}: {status_label}",
		)
	except Exception:
		frappe.log_error(
			title=f"Teams Creator Decision Notification Failed ({getattr(doc, 'doctype', '')} {getattr(doc, 'name', '')})",
			message=frappe.get_traceback(),
		)


def _set_doc_fields(doctype: str, name: str, values: dict):
	"""Update tracking custom fields safely if they exist on the target DocType."""
	meta = frappe.get_meta(doctype)
	filtered = {k: v for k, v in values.items() if meta.has_field(k)}
	if filtered:
		frappe.db.set_value(doctype, name, filtered, update_modified=False)


def _set_leave_fields(name: str, values: dict):
	_set_doc_fields("Leave Application", name, values)
