# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.workflow import get_workflow_name
from frappe.utils import cint

from teams_integration.integrations.dynamic_notification import invalidate_rules_cache

APPROVER_TYPES = ("User", "Role", "Document Field", "Employee Approver")


class TeamsNotificationRule(Document):
	"""One configuration per DocType holding a table of state -> approver rows."""

	def validate(self):
		self.target_doctype = (self.target_doctype or "").strip()
		self.status_field = (self.status_field or "status").strip()
		self.card_title = (self.card_title or "").strip()
		self.custom_message = (self.custom_message or "").strip()

		if not self.rules:
			frappe.throw(
				_("Add at least one rule row: a state and who should be notified for it.")
			)

		meta = frappe.get_meta(self.target_doctype)
		workflow_states = self._get_workflow_states()

		for position, row in enumerate(self.rules, start=1):
			self._validate_row(row, meta, workflow_states, position)

		if any((row.condition_type or "") == "Status" for row in self.rules):
			if not meta.has_field(self.status_field):
				frappe.throw(
					_("DocType {0} has no field '{1}' to compare the Status value against.").format(
						self.target_doctype, self.status_field
					)
				)

		self._validate_card_fields(meta)
		self._validate_approval(meta)

	# ------------------------------------------------------------------ #
	# Card fields (which fields appear on the Teams card)
	# ------------------------------------------------------------------ #
	def _validate_card_fields(self, meta) -> None:
		"""Each picked field must exist; table fields may pin their columns."""
		for position, row in enumerate(self.card_fields or [], start=1):
			row.fieldname = (row.fieldname or "").strip()
			row.label = (row.label or "").strip()
			row.table_columns = (row.table_columns or "").strip()

			where = _("Card field row {0}").format(position)
			if not row.fieldname:
				frappe.throw(_("{0}: choose a field to show on the card.").format(where))

			df = meta.get_field(row.fieldname)
			if not df:
				frappe.throw(
					_("{0}: DocType {1} has no field '{2}'.").format(
						where, self.target_doctype, row.fieldname
					)
				)

			if df.fieldtype in ("Table", "Table MultiSelect"):
				if not df.options:
					frappe.throw(_("{0}: field '{1}' has no child table.").format(where, row.fieldname))
				child_meta = frappe.get_meta(df.options)
				for column in [c.strip() for c in row.table_columns.split(",") if c.strip()]:
					if not child_meta.get_field(column):
						frappe.throw(
							_("{0}: child table {1} has no column '{2}'.").format(
								where, df.options, column
							)
						)
			elif row.table_columns:
				frappe.throw(
					_("{0}: Table Columns can only be set for Table fields (field '{1}' is not a table).").format(
						where, row.fieldname
					)
				)

	# ------------------------------------------------------------------ #
	# Approve / Reject buttons
	# ------------------------------------------------------------------ #
	def _validate_approval(self, meta) -> None:
		if not cint(self.show_approve_reject):
			return

		self.approve_status_value = (self.approve_status_value or "").strip()
		self.reject_status_value = (self.reject_status_value or "").strip()

		# With a Workflow the buttons simply fire the workflow's own transition.
		if get_workflow_name(self.target_doctype):
			return

		if not meta.has_field(self.status_field):
			frappe.throw(
				_("DocType {0} has no field '{1}' to write the decision to.").format(
					self.target_doctype, self.status_field
				)
			)

		if not self.approve_status_value or not self.reject_status_value:
			frappe.throw(
				_(
					"DocType {0} has no Workflow: set both 'Status Value on Approve' and "
					"'Status Value on Reject' - they are written to '{1}' when a card button is clicked."
				).format(self.target_doctype, self.status_field)
			)

	# ------------------------------------------------------------------ #
	# Row validation
	# ------------------------------------------------------------------ #
	def _validate_row(self, row, meta, workflow_states, position: int) -> None:
		row.condition_type = (row.condition_type or "").strip()
		row.condition_value = (row.condition_value or "").strip()
		row.approver_type = (row.approver_type or "").strip()
		row.approver_value = (row.approver_value or "").strip()

		where = _("Row {0}").format(row.idx or position)

		if row.condition_type not in ("Workflow State", "Status"):
			frappe.throw(_("{0}: Condition must be 'Workflow State' or 'Status'.").format(where))

		if not row.condition_value:
			frappe.throw(_("{0}: State / Value is required.").format(where))

		if row.condition_type == "Workflow State":
			if not meta.has_field("workflow_state"):
				frappe.throw(
					_("{0}: DocType {1} has no 'workflow_state' field - use Condition 'Status' instead.").format(
						where, self.target_doctype
					)
				)
			if workflow_states and row.condition_value not in workflow_states:
				frappe.throw(
					_("{0}: '{1}' is not a state of the {2} workflow. Valid states: {3}").format(
						where,
						row.condition_value,
						self.target_doctype,
						", ".join(sorted(workflow_states)),
					)
				)

		if row.approver_type not in APPROVER_TYPES:
			frappe.throw(
				_("{0}: Approver Type must be one of {1}.").format(
					where, ", ".join(APPROVER_TYPES)
				)
			)

		self._validate_approver_value(row, meta, where)

	def _validate_approver_value(self, row, meta, where: str) -> None:
		value = row.approver_value

		if row.approver_type == "User":
			if not value:
				frappe.throw(_("{0}: set the User to notify.").format(where))
			if "@" not in value and not frappe.db.exists("User", value):
				frappe.throw(
					_("{0}: '{1}' is not a valid User ID or email address.").format(where, value)
				)

		elif row.approver_type == "Role":
			if not value:
				frappe.throw(_("{0}: set the Role to notify.").format(where))
			if not frappe.db.exists("Role", value):
				frappe.throw(_("{0}: Role '{1}' does not exist.").format(where, value))

		elif row.approver_type == "Document Field":
			if not value:
				frappe.throw(
					_("{0}: set the field that stores the approver (e.g. leave_approver).").format(
						where
					)
				)
			if not meta.has_field(value):
				frappe.throw(
					_("{0}: DocType {1} has no field '{2}'.").format(
						where, self.target_doctype, value
					)
				)

		elif row.approver_type == "Employee Approver":
			fieldname = value or "employee"
			row.approver_value = fieldname
			if not meta.has_field(fieldname):
				frappe.throw(
					_("{0}: DocType {1} has no field '{2}' to read the Employee from.").format(
						where, self.target_doctype, fieldname
					)
				)

	# ------------------------------------------------------------------ #
	# Helpers
	# ------------------------------------------------------------------ #
	def _get_workflow_states(self) -> set[str]:
		"""States of the DocType's active Workflow (empty set when there is none)."""
		workflow_name = get_workflow_name(self.target_doctype)
		if not workflow_name:
			return set()

		states: set[str] = set()
		workflow = frappe.get_doc("Workflow", workflow_name)
		for transition in workflow.transitions or []:
			if transition.state:
				states.add(transition.state.strip())
			if transition.next_state:
				states.add(transition.next_state.strip())
		return states

	# ------------------------------------------------------------------ #
	# Cache invalidation
	# ------------------------------------------------------------------ #
	def on_update(self):
		invalidate_rules_cache()

	def on_rename(self, old, new, *args):
		invalidate_rules_cache()

	def on_trash(self):
		invalidate_rules_cache()
