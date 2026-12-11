# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

import hmac

import frappe
from frappe import _
from frappe.model.workflow import apply_workflow, get_transitions, get_workflow_name
from frappe.utils import cint, now_datetime

from teams_integration.integrations.power_automate import get_callback_secret, get_teams_settings

ACTION_TO_STATUS = {
	"approve": "Approved",
	"approved": "Approved",
	"reject": "Rejected",
	"rejected": "Rejected",
}


@frappe.whitelist()
def approve_leave_application(
	leave_application: str,
	approver_email: str | None = None,
	comments: str | None = None,
) -> dict:
	"""Approve and submit an Open Leave Application from Microsoft Teams / Power Automate."""
	return execute_leave_decision(
		leave_application=leave_application,
		target_status="Approved",
		approver_email=approver_email,
		comments=comments,
	)


@frappe.whitelist()
def reject_leave_application(
	leave_application: str,
	approver_email: str | None = None,
	rejection_reason: str | None = None,
) -> dict:
	"""Reject and submit an Open Leave Application from Microsoft Teams / Power Automate."""
	return execute_leave_decision(
		leave_application=leave_application,
		target_status="Rejected",
		approver_email=approver_email,
		rejection_reason=rejection_reason,
	)


@frappe.whitelist()
def process_leave_decision(
	leave_application: str,
	action: str,
	approver_email: str | None = None,
	rejection_reason: str | None = None,
	comments: str | None = None,
) -> dict:
	"""Unified endpoint accepting action='Approve' or 'Reject'."""
	normalized = (action or "").strip().lower()
	target_status = ACTION_TO_STATUS.get(normalized)
	if not target_status:
		frappe.throw(_("Invalid action '{0}'. Expected 'Approve' or 'Reject'.").format(action))

	return execute_leave_decision(
		leave_application=leave_application,
		target_status=target_status,
		approver_email=approver_email,
		rejection_reason=rejection_reason,
		comments=comments,
	)


def execute_leave_decision(
	leave_application: str,
	target_status: str,
	approver_email: str | None = None,
	rejection_reason: str | None = None,
	comments: str | None = None,
	verify_secret: bool = True,
) -> dict:
	settings = _validate_settings_and_secret(verify_secret=verify_secret)

	leave_name = (leave_application or "").strip()
	if not leave_name:
		frappe.throw(_("Leave Application ID is required."))

	if not frappe.db.exists("Leave Application", leave_name):
		frappe.throw(_("Leave Application {0} not found.").format(leave_name), frappe.DoesNotExistError)

	# Lock the row for the duration of the transaction to prevent race conditions on double clicks.
	doc = frappe.get_doc("Leave Application", leave_name, for_update=True)

	if doc.docstatus != 0 or doc.status != "Open":
		return {
			"ok": False,
			"already_processed": True,
			"leave_application": doc.name,
			"status": doc.status,
			"docstatus": doc.docstatus,
			"action_by": doc.get("custom_teams_action_by") or doc.modified_by,
			"action_on": str(doc.get("custom_teams_action_on") or doc.modified),
			"message": _("Leave Application {0} has already been processed with status '{1}'.").format(
				doc.name, doc.status
			),
		}

	approver_user = verify_doc_approver_identity(
		doc,
		approver_field="leave_approver",
		approver_email=approver_email,
		approver_label="Leave Approver",
	)

	reason = (rejection_reason or "").strip()
	if target_status == "Rejected" and cint(settings.require_rejection_reason) and not reason:
		frappe.throw(_("Rejection reason is required when rejecting a Leave Application."))

	action_time = now_datetime()
	extra_comments = (comments or "").strip()

	original_user = frappe.session.user
	try:
		frappe.set_user(approver_user)
		_apply_decision_to_doc(
			doc=doc,
			target_status=target_status,
			approver_user=approver_user,
			action_time=action_time,
			reason=reason,
			comments=extra_comments,
		)
	finally:
		frappe.set_user(original_user)

	return {
		"ok": True,
		"already_processed": False,
		"leave_application": doc.name,
		"status": doc.status,
		"docstatus": doc.docstatus,
		"employee": doc.employee,
		"employee_name": doc.employee_name,
		"action_by": approver_user,
		"action_on": str(action_time),
		"rejection_reason": reason if target_status == "Rejected" else "",
		"message": _("Leave Application {0} has been {1}.").format(doc.name, doc.status),
	}


def _validate_settings_and_secret(verify_secret: bool = True):
	settings = get_teams_settings()
	if not settings:
		frappe.throw(_("Microsoft Teams Integration is disabled in Teams Integration Settings."))

	if verify_secret and cint(settings.require_callback_secret):
		expected_secret = get_callback_secret()
		if not expected_secret:
			frappe.throw(
				_("Webhook Callback Secret is required but not configured in Teams Integration Settings."),
				frappe.AuthenticationError,
			)

		provided_secret = ""
		if getattr(frappe.local, "request", None):
			provided_secret = (frappe.get_request_header("X-Teams-Webhook-Secret") or "").strip()

		if not provided_secret or not hmac.compare_digest(provided_secret, expected_secret):
			frappe.throw(_("Invalid Microsoft Teams webhook callback secret."), frappe.AuthenticationError)

	return settings


def verify_doc_approver_identity(
	doc,
	*,
	approver_field: str,
	approver_email: str | None,
	approver_label: str,
) -> str:
	"""Verify that the acting Microsoft Teams / API user matches the document's assigned approver."""
	return verify_assigned_approver_identity(
		doc.get(approver_field),
		approver_email=approver_email,
		approver_label=approver_label,
		doc=doc,
	)


def verify_assigned_approver_identity(
	assigned_approver: str | None,
	*,
	approver_email: str | None,
	approver_label: str,
	doc=None,
) -> str:
	"""Verify that the acting Microsoft Teams / API user matches the assigned approver User."""
	if not assigned_approver:
		context = f"{doc.doctype} {doc.name}" if doc else _("Document")
		frappe.throw(
			_("{0} does not have an assigned {1}.").format(context, approver_label),
			frappe.ValidationError,
		)

	approver_info = frappe.db.get_value(
		"User",
		assigned_approver,
		["name", "email", "enabled"],
		as_dict=True,
	)
	if not approver_info or not cint(approver_info.enabled):
		frappe.throw(
			_("Assigned {0} {1} is missing or disabled.").format(approver_label, assigned_approver),
			frappe.PermissionError,
		)

	valid_identifiers = {
		approver_info.name.strip().lower(),
		(approver_info.email or "").strip().lower(),
	} - {""}

	candidate = (approver_email or "").strip().lower()
	if not candidate:
		session_user = (frappe.session.user or "").strip().lower()
		session_email = (frappe.db.get_value("User", frappe.session.user, "email") or "").strip().lower()
		if session_user in valid_identifiers or (session_email and session_email in valid_identifiers):
			return approver_info.name
		frappe.throw(_("Approver email is required to verify approval authority."), frappe.PermissionError)

	if candidate not in valid_identifiers:
		frappe.throw(
			_("User {0} is not the assigned {1} for {2}.").format(
				approver_email, approver_label, doc.name if doc else assigned_approver
			),
			frappe.PermissionError,
		)

	return approver_info.name


def _verify_approver_identity(doc, approver_email: str | None) -> str:
	return verify_doc_approver_identity(
		doc,
		approver_field="leave_approver",
		approver_email=approver_email,
		approver_label="Leave Approver",
	)


def apply_teams_audit_fields(doc, target_status: str, approver_user: str, action_time, reason: str) -> None:
	"""Populate Teams integration audit fields on a document if present."""
	audit_updates = {
		"custom_teams_action_by": approver_user,
		"custom_teams_action_on": action_time,
		"custom_teams_action_source": "Microsoft Teams",
	}
	if target_status == "Rejected" and reason:
		audit_updates["custom_teams_rejection_reason"] = reason

	for fieldname, value in audit_updates.items():
		if doc.meta.has_field(fieldname):
			doc.set(fieldname, value)


def add_teams_decision_comment(doc, target_status: str, approver_user: str, reason: str, comments: str) -> None:
	"""Add an Info comment recording the Teams approval or rejection."""
	note_parts = [_("{0} via Microsoft Teams by {1}.").format(target_status, approver_user)]
	if target_status == "Rejected" and reason:
		note_parts.append(_("Rejection Reason: {0}").format(reason))
	if comments:
		note_parts.append(_("Comments: {0}").format(comments))

	doc.add_comment("Info", " ".join(note_parts))


def resolve_workflow_action(doc, target_status: str) -> str:
	"""Resolve the matching Frappe Workflow action for Approved/Rejected from the doc's current state."""
	transitions = get_transitions(doc) or []
	if target_status == "Approved":
		preferred_actions = ("approve", "approved")
		preferred_states = ("approved",)
	else:
		preferred_actions = ("reject", "rejected", "decline", "declined")
		preferred_states = ("rejected",)

	for t in transitions:
		if (t.get("action") or "").strip().lower() in preferred_actions:
			return t["action"]

	for t in transitions:
		if (t.get("next_state") or "").strip().lower() in preferred_states:
			return t["action"]

	available = ", ".join(sorted({t.get("action") for t in transitions if t.get("action")})) or "None"
	frappe.throw(
		_("No valid Workflow Action found to mark {0} as {1}. Available actions: {2}").format(
			doc.name, target_status, available
		)
	)


def _apply_decision_to_doc(
	doc,
	target_status: str,
	approver_user: str,
	action_time,
	reason: str,
	comments: str,
):
	apply_teams_audit_fields(doc, target_status, approver_user, action_time, reason)
	doc.flags.ignore_permissions = True

	workflow_name = get_workflow_name("Leave Application")
	if workflow_name:
		doc.save(ignore_permissions=True)
		workflow_action = resolve_workflow_action(doc, target_status)
		apply_workflow(doc, workflow_action)
	else:
		doc.status = target_status
		doc.submit()

	add_teams_decision_comment(doc, target_status, approver_user, reason, comments)
