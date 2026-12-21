# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def after_install():
	ensure_custom_fields()


def after_migrate():
	ensure_custom_fields()


def before_uninstall():
	delete_custom_fields()


def ensure_custom_fields():
	"""Create idempotent Teams audit and tracking custom fields on supported DocTypes."""
	create_custom_fields(get_custom_fields(), ignore_validate=True)


def delete_custom_fields():
	"""Remove custom fields created by teams_integration."""
	for doctype, fields in get_custom_fields().items():
		for df in fields:
			name = f"{doctype}-{df['fieldname']}"
			if frappe.db.exists("Custom Field", name):
				frappe.delete_doc("Custom Field", name, ignore_permissions=True, force=True)


def _build_teams_custom_fields(insert_after: str, *, include_cost_center: bool = False) -> list[dict]:
	first_field = "cost_center" if include_cost_center else "custom_teams_integration_section"
	return [
		{
			"fieldname": "custom_teams_integration_section",
			"fieldtype": "Section Break",
			"label": _("Microsoft Teams Integration"),
			"insert_after": insert_after,
			"collapsible": 1,
		},
		*(
			[
				{
					"fieldname": "cost_center",
					"fieldtype": "Link",
					"label": _("Cost Center"),
					"options": "Cost Center",
					"insert_after": "custom_teams_integration_section",
				}
			]
			if include_cost_center
			else []
		),
		{
			"fieldname": "custom_teams_notification_sent",
			"fieldtype": "Check",
			"label": _("Teams Notification Sent"),
			"insert_after": first_field,
			"read_only": 1,
			"no_copy": 1,
			"default": "0",
		},
		{
			"fieldname": "custom_teams_notification_status",
			"fieldtype": "Select",
			"label": _("Teams Notification Status"),
			"options": "\nQueued\nSent\nFailed",
			"insert_after": "custom_teams_notification_sent",
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": "custom_teams_notified_approver",
			"fieldtype": "Data",
			"label": _("Teams Notified Approver"),
			"insert_after": "custom_teams_notification_status",
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": "custom_teams_notified_on",
			"fieldtype": "Datetime",
			"label": _("Teams Notified On"),
			"insert_after": "custom_teams_notified_approver",
			"read_only": 1,
			"no_copy": 1,
		},
		{
			"fieldname": "custom_teams_col_break",
			"fieldtype": "Column Break",
			"insert_after": "custom_teams_notified_on",
		},
		{
			"fieldname": "custom_teams_action_by",
			"fieldtype": "Link",
			"options": "User",
			"label": _("Teams Action By"),
			"insert_after": "custom_teams_col_break",
			"read_only": 1,
			"no_copy": 1,
			"allow_on_submit": 1,
		},
		{
			"fieldname": "custom_teams_action_on",
			"fieldtype": "Datetime",
			"label": _("Teams Action On"),
			"insert_after": "custom_teams_action_by",
			"read_only": 1,
			"no_copy": 1,
			"allow_on_submit": 1,
		},
		{
			"fieldname": "custom_teams_action_source",
			"fieldtype": "Data",
			"label": _("Action Source"),
			"insert_after": "custom_teams_action_on",
			"read_only": 1,
			"no_copy": 1,
			"allow_on_submit": 1,
		},
		{
			"fieldname": "custom_teams_rejection_reason",
			"fieldtype": "Small Text",
			"label": _("Teams Rejection Reason"),
			"insert_after": "custom_teams_action_source",
			"read_only": 1,
			"no_copy": 1,
			"allow_on_submit": 1,
		},
		{
			"fieldname": "custom_teams_employee_notified",
			"fieldtype": "Check",
			"label": _("Employee Notified on Teams"),
			"insert_after": "custom_teams_rejection_reason",
			"read_only": 1,
			"no_copy": 1,
			"allow_on_submit": 1,
			"default": "0",
		},
		{
			"fieldname": "custom_teams_card_activity_id",
			"fieldtype": "Data",
			"label": _("Teams Card Activity ID"),
			"insert_after": "custom_teams_employee_notified",
			"read_only": 1,
			"no_copy": 1,
			"allow_on_submit": 1,
			"hidden": 1,
		},
		{
			"fieldname": "custom_teams_card_conversation_id",
			"fieldtype": "Data",
			"label": _("Teams Card Conversation ID"),
			"insert_after": "custom_teams_card_activity_id",
			"read_only": 1,
			"no_copy": 1,
			"allow_on_submit": 1,
			"hidden": 1,
		},
		{
			"fieldname": "custom_teams_card_service_url",
			"fieldtype": "Data",
			"label": _("Teams Card Service URL"),
			"insert_after": "custom_teams_card_conversation_id",
			"read_only": 1,
			"no_copy": 1,
			"allow_on_submit": 1,
			"hidden": 1,
		},
	]


def _build_attendance_regularization_fields(
	insert_after: str, *, include_cost_center: bool = False
) -> list[dict]:
	"""Teams fields plus the approver field copied from the Employee's approver."""
	return [
		{
			"fieldname": "leave_approver",
			"fieldtype": "Link",
			"options": "User",
			"label": _("Leave Approver"),
			"insert_after": insert_after,
		},
		*_build_teams_custom_fields(
			insert_after=insert_after, include_cost_center=include_cost_center
		),
	]


def get_custom_fields() -> dict:
	return {
		"Leave Application": _build_teams_custom_fields(
			insert_after="amended_from", include_cost_center=True
		),
		"Expense Claim": _build_teams_custom_fields(insert_after="amended_from"),
		"Attendance Regularization": _build_attendance_regularization_fields(
			insert_after="amended_from", include_cost_center=True
		),
		"Interview Type": [
			{
				"fieldname": "generate_interview_link",
				"fieldtype": "Check",
				"label": _("Generate Interview Link"),
				"insert_after": "description",
				"default": "0",
			},
		],
		"Interview": [
			{
				"fieldname": "generate_interview_link",
				"fieldtype": "Check",
				"label": _("Generate Interview Link"),
				"insert_after": "interview_type",
				"fetch_from": "interview_type.generate_interview_link",
				"fetch_if_empty": 0,
				"default": "0",
			},
		],
	}
