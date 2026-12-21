# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.workflow import apply_workflow, get_workflow_name
from frappe.utils import cint, flt, now_datetime

from teams_integration.integrations.leave_approval import (
	ACTION_TO_STATUS,
	_validate_settings_and_secret,
	add_teams_decision_comment,
	apply_teams_audit_fields,
	resolve_workflow_action,
	verify_doc_approver_identity,
)


@frappe.whitelist()
def approve_expense_claim(
	expense_claim: str,
	approver_email: str | None = None,
	comments: str | None = None,
	cost_center: str | dict[str, str] | None = None,
) -> dict:
	"""Approve and submit a Draft Expense Claim from Microsoft Teams / Power Automate."""
	return execute_expense_claim_decision(
		expense_claim=expense_claim,
		target_status="Approved",
		approver_email=approver_email,
		comments=comments,
		cost_center=cost_center,
	)


@frappe.whitelist()
def reject_expense_claim(
	expense_claim: str,
	approver_email: str | None = None,
	rejection_reason: str | None = None,
) -> dict:
	"""Reject and submit a Draft Expense Claim from Microsoft Teams / Power Automate."""
	return execute_expense_claim_decision(
		expense_claim=expense_claim,
		target_status="Rejected",
		approver_email=approver_email,
		rejection_reason=rejection_reason,
	)


@frappe.whitelist()
def process_expense_claim_decision(
	expense_claim: str,
	action: str,
	approver_email: str | None = None,
	rejection_reason: str | None = None,
	comments: str | None = None,
	cost_center: str | dict[str, str] | None = None,
) -> dict:
	"""Unified endpoint accepting action='Approve' or 'Reject' for Expense Claim."""
	normalized = (action or "").strip().lower()
	target_status = ACTION_TO_STATUS.get(normalized)
	if not target_status:
		frappe.throw(_("Invalid action '{0}'. Expected 'Approve' or 'Reject'.").format(action))

	return execute_expense_claim_decision(
		expense_claim=expense_claim,
		target_status=target_status,
		approver_email=approver_email,
		rejection_reason=rejection_reason,
		comments=comments,
		cost_center=cost_center,
	)


def execute_expense_claim_decision(
	expense_claim: str,
	target_status: str,
	approver_email: str | None = None,
	rejection_reason: str | None = None,
	comments: str | None = None,
	cost_center: str | dict[str, str] | None = None,
	verify_secret: bool = True,
) -> dict:
	"""Validate approver authority and approve/reject & submit a Draft Expense Claim."""
	settings = _validate_settings_and_secret(verify_secret=verify_secret)

	claim_name = (expense_claim or "").strip()
	if not claim_name:
		frappe.throw(_("Expense Claim ID is required."))

	if not frappe.db.exists("Expense Claim", claim_name):
		frappe.throw(_("Expense Claim {0} not found.").format(claim_name), frappe.DoesNotExistError)

	doc = frappe.get_doc("Expense Claim", claim_name, for_update=True)

	if doc.docstatus != 0 or doc.approval_status != "Draft":
		current_state = doc.approval_status if doc.approval_status in ("Approved", "Rejected") else doc.status
		return {
			"ok": False,
			"already_processed": True,
			"expense_claim": doc.name,
			"status": doc.status,
			"approval_status": doc.approval_status,
			"docstatus": doc.docstatus,
			"action_by": doc.get("custom_teams_action_by") or doc.modified_by,
			"action_on": str(doc.get("custom_teams_action_on") or doc.modified),
			"message": _("Expense Claim {0} has already been processed with status '{1}'.").format(
				doc.name, current_state
			),
		}

	approver_user = verify_doc_approver_identity(
		doc,
		approver_field="expense_approver",
		approver_email=approver_email,
		approver_label="Expense Approver",
	)

	reason = (rejection_reason or "").strip()
	if target_status == "Rejected" and cint(settings.require_rejection_reason) and not reason:
		frappe.throw(_("Rejection reason is required when rejecting an Expense Claim."))

	action_time = now_datetime()
	extra_comments = (comments or "").strip()

	original_user = frappe.session.user
	try:
		frappe.set_user(approver_user)
		_apply_expense_claim_decision(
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
		notify_creator_of_decision(doc, action=target_status, action_by=approver_user, status=doc.approval_status or target_status)
	except Exception:
		frappe.log_error(title=f"Teams Creator Decision Notification Failed ({doc.doctype} {doc.name})", message=frappe.get_traceback())

	return {
		"ok": True,
		"already_processed": False,
		"expense_claim": doc.name,
		"status": doc.status,
		"approval_status": doc.approval_status,
		"docstatus": doc.docstatus,
		"employee": doc.employee,
		"employee_name": doc.employee_name,
		"action_by": approver_user,
		"action_on": str(action_time),
		"rejection_reason": reason if target_status == "Rejected" else "",
		"message": _("Expense Claim {0} has been {1}.").format(doc.name, doc.approval_status),
	}


def _apply_expense_claim_decision(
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

	if not doc.payable_account and not doc.is_paid and doc.company:
		default_payable = frappe.get_cached_value(
			"Company", doc.company, "default_expense_claim_payable_account"
		)
		if default_payable:
			doc.payable_account = default_payable

	workflow_name = get_workflow_name("Expense Claim")
	if workflow_name:
		doc.save(ignore_permissions=True)
		workflow_action = resolve_workflow_action(doc, target_status)
		apply_workflow(doc, workflow_action)
	else:
		if target_status == "Approved" and flt(doc.total_sanctioned_amount) == 0:
			for row in doc.get("expenses") or []:
				if flt(row.sanctioned_amount) == 0 and flt(row.amount) > 0:
					row.sanctioned_amount = row.amount
		doc.approval_status = target_status
		doc.submit()

	add_teams_decision_comment(doc, target_status, approver_user, reason, comments)
