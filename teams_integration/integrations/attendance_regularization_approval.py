# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.workflow import apply_workflow, get_transitions, get_workflow, get_workflow_name
from frappe.utils import cint, now_datetime

from teams_integration.integrations.leave_approval import (
	ACTION_TO_STATUS,
	_validate_settings_and_secret,
	add_teams_decision_comment,
	apply_teams_audit_fields,
	verify_assigned_approver_identity,
)

APPROVER_LABEL = "Project Manager"
PENDING_STATE = "Pending Manager Approval"
APPROVED_STATE = "Manager Approved"
REJECTED_STATE = "Rejected By Manager"


def get_employee_leave_approver(employee: str | None) -> str:
	"""Resolve the approver from the Employee master's ``leave_approver`` field.

	Same source the Leave Application flow uses (``Employee.leave_approver``).
	"""
	if not employee:
		return ""
	return (frappe.db.get_value("Employee", employee, "leave_approver") or "").strip()


def resolve_leave_approver(doc) -> str:
	"""Return the Attendance Regularization's ``leave_approver``.

	Falls back to ``Employee.leave_approver`` and copies it onto the document so the
	approver recorded on the document is the one the Teams card was sent to.
	"""
	approver = (doc.get("leave_approver") or "").strip()
	if approver:
		return approver

	approver = get_employee_leave_approver(doc.get("employee"))
	if approver and doc.get("name"):
		doc.db_set("leave_approver", approver, update_modified=False)
	return approver


@frappe.whitelist()
def approve_attendance_regularization(
	attendance_regularization: str,
	approver_email: str | None = None,
	comments: str | None = None,
	cost_center: str | dict[str, str] | None = None,
) -> dict:
	"""Approve a pending Attendance Regularization from Microsoft Teams / Power Automate."""
	return execute_attendance_regularization_decision(
		attendance_regularization=attendance_regularization,
		target_status="Approved",
		approver_email=approver_email,
		comments=comments,
		cost_center=cost_center,
	)


@frappe.whitelist()
def reject_attendance_regularization(
	attendance_regularization: str,
	approver_email: str | None = None,
	rejection_reason: str | None = None,
) -> dict:
	"""Reject a pending Attendance Regularization from Microsoft Teams / Power Automate."""
	return execute_attendance_regularization_decision(
		attendance_regularization=attendance_regularization,
		target_status="Rejected",
		approver_email=approver_email,
		rejection_reason=rejection_reason,
	)


@frappe.whitelist()
def process_attendance_regularization_decision(
	attendance_regularization: str,
	action: str,
	approver_email: str | None = None,
	rejection_reason: str | None = None,
	comments: str | None = None,
	cost_center: str | dict[str, str] | None = None,
) -> dict:
	"""Unified endpoint accepting action='Approve' or 'Reject' for Attendance Regularization."""
	normalized = (action or "").strip().lower()
	target_status = ACTION_TO_STATUS.get(normalized)
	if not target_status:
		frappe.throw(_("Invalid action '{0}'. Expected 'Approve' or 'Reject'.").format(action))

	return execute_attendance_regularization_decision(
		attendance_regularization=attendance_regularization,
		target_status=target_status,
		approver_email=approver_email,
		rejection_reason=rejection_reason,
		comments=comments,
		cost_center=cost_center,
	)


def execute_attendance_regularization_decision(
	attendance_regularization: str,
	target_status: str,
	approver_email: str | None = None,
	rejection_reason: str | None = None,
	comments: str | None = None,
	cost_center: str | dict[str, str] | None = None,
	verify_secret: bool = True,
) -> dict:
	"""Validate the Employee's Project Manager and apply the Teams approve/reject decision."""
	settings = _validate_settings_and_secret(verify_secret=verify_secret)

	reg_name = (attendance_regularization or "").strip()
	if not reg_name:
		frappe.throw(_("Attendance Regularization ID is required."))

	if not frappe.db.exists("Attendance Regularization", reg_name):
		frappe.throw(
			_("Attendance Regularization {0} not found.").format(reg_name), frappe.DoesNotExistError
		)

	# Lock the row so double clicks on the Teams card cannot apply the decision twice.
	doc = frappe.get_doc("Attendance Regularization", reg_name, for_update=True)
	current_state = (doc.get("workflow_state") or "").strip()

	if doc.docstatus != 0 or current_state != PENDING_STATE:
		return {
			"ok": False,
			"already_processed": True,
			"attendance_regularization": doc.name,
			"workflow_state": current_state,
			"docstatus": doc.docstatus,
			"action_by": doc.get("custom_teams_action_by") or doc.modified_by,
			"action_on": str(doc.get("custom_teams_action_on") or doc.modified),
			"message": _("Attendance Regularization {0} has already been processed with state '{1}'.").format(
				doc.name, current_state or "-"
			),
		}

	approver_user = verify_assigned_approver_identity(
		resolve_leave_approver(doc),
		approver_email=approver_email,
		approver_label=APPROVER_LABEL,
		doc=doc,
	)

	reason = (rejection_reason or "").strip()
	if target_status == "Rejected" and cint(settings.require_rejection_reason) and not reason:
		frappe.throw(_("Rejection reason is required when rejecting an Attendance Regularization."))

	action_time = now_datetime()
	extra_comments = (comments or "").strip()

	original_user = frappe.session.user
	try:
		frappe.set_user(approver_user)
		_apply_attendance_regularization_decision(
			doc=doc,
			target_status=target_status,
			approver_user=approver_user,
			action_time=action_time,
			reason=reason,
			comments=extra_comments,
			cost_center=cost_center,
		)
	finally:
		frappe.set_user(original_user)

	try:
		from teams_integration.integrations.teams_notification import notify_creator_of_decision
		notify_creator_of_decision(doc, action=target_status, action_by=approver_user, status=(doc.get("workflow_state") or target_status))
	except Exception:
		frappe.log_error(title=f"Teams Creator Decision Notification Failed ({doc.doctype} {doc.name})", message=frappe.get_traceback())

	return {
		"ok": True,
		"already_processed": False,
		"attendance_regularization": doc.name,
		"workflow_state": doc.get("workflow_state") or "",
		"docstatus": doc.docstatus,
		"employee": doc.employee,
		"employee_name": doc.employee_name,
		"action_by": approver_user,
		"action_on": str(action_time),
		"rejection_reason": reason if target_status == "Rejected" else "",
		"message": _("Attendance Regularization {0} has been {1}.").format(
			doc.name, doc.get("workflow_state") or target_status
		),
	}


def resolve_attendance_regularization_action(doc, target_status: str) -> str:
	"""Resolve the Workflow action that moves the document to the manager's approve/reject state."""
	current_state = (doc.get("workflow_state") or "").strip()
	workflow = get_workflow(doc.doctype)
	allowed_roles = {
		t.allowed for t in workflow.transitions if t.state == current_state and t.allowed
	}
	user_roles = set(frappe.get_roles())
	if allowed_roles and not (allowed_roles & user_roles):
		frappe.throw(
			_("Assigned {0} '{1}' must have the {2} role to act on {3} from Microsoft Teams.").format(
				APPROVER_LABEL,
				frappe.session.user,
				", ".join(sorted(allowed_roles)),
				doc.name,
			),
			frappe.PermissionError,
		)

	transitions = get_transitions(doc) or []
	if target_status == "Approved":
		preferred_actions = ("approve", "approved")
		preferred_states = (APPROVED_STATE.lower(),)
	else:
		preferred_actions = ("reject", "rejected", "decline", "declined")
		preferred_states = (REJECTED_STATE.lower(),)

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


def _apply_attendance_regularization_decision(
	doc,
	target_status: str,
	approver_user: str,
	action_time,
	reason: str,
	comments: str,
	cost_center: str | dict[str, str] | None = None,
) -> None:
	from teams_integration.integrations.approval_cost_center import (
		validate_and_apply_cost_center,
	)

	validate_and_apply_cost_center(
		doc,
		cost_center,
		target_status=target_status,
		submits_without_workflow=True,
	)
	apply_teams_audit_fields(doc, target_status, approver_user, action_time, reason)
	doc.flags.ignore_permissions = True
	# A Teams card can be acted on after the biometric app's regularization window
	# closed, so skip validate/before_save - the document data itself is unchanged.
	doc.flags.ignore_validate = True

	workflow_name = get_workflow_name("Attendance Regularization")
	if workflow_name:
		doc.save(ignore_permissions=True)
		workflow_action = resolve_attendance_regularization_action(doc, target_status)
		_apply_workflow_transition(doc, workflow_action, approver_user)
	else:
		doc.set("workflow_state", APPROVED_STATE if target_status == "Approved" else REJECTED_STATE)
		doc.submit()

	add_teams_decision_comment(doc, target_status, approver_user, reason, comments)


def _apply_workflow_transition(doc, workflow_action: str, approver_user: str) -> None:
	"""Apply the Workflow action on behalf of the verified approver.

	``apply_workflow`` re-reads the document as a fresh copy that does not carry our
	``ignore_permissions`` flag. On sites where the Attendance Regularization permissions
	were narrowed - the biometric app's Custom DocPerm rows *replace* the DocType's own
	permissions - that re-read raises an empty ``PermissionError`` even though the
	approver's identity and role were already verified, and the Teams card replies with
	"Could not approve/reject ...:". Fall back to elevated rights only when the approver
	cannot read the DocType, so the Teams decision always lands.
	"""
	if frappe.has_permission(doc.doctype, "read", user=approver_user):
		apply_workflow(doc, workflow_action)
		return

	original_user = frappe.session.user
	try:
		frappe.set_user("Administrator")
		apply_workflow(doc, workflow_action)
	finally:
		frappe.set_user(original_user)
