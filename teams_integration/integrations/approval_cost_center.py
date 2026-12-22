# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

"""Cost Center capture on the final Teams approval step.

When the approval taken from a Teams card is the one that submits the document,
the approver must pick a Cost Center. The choices follow the same filter the
ERPNext Cost Center link uses (non-group, active, same company, plus any
Accounting Dimension Filter for the account on the document) and the document's
current Cost Center (or the Company's default) is pre-selected.
"""

import frappe
from frappe import _
from frappe.utils import cint

from teams_integration.integrations.leave_approval import (
	_workflow_of,
	current_workflow_state,
	defined_workflow_transitions,
	resolve_workflow_action,
)

COST_CENTER_FIELD = "cost_center"
COST_CENTER_EXCLUDED_DOCTYPES = {"Leave Application", "Attendance Regularization"}


def _doc_doctype(doc) -> str:
	doctype = getattr(doc, "doctype", None)
	if not doctype:
		meta = getattr(doc, "meta", None)
		doctype = getattr(meta, "name", None) or getattr(meta, "dt", None)
	return (doctype or "").strip()


def has_cost_center_field(doc) -> bool:
	if _doc_doctype(doc) in COST_CENTER_EXCLUDED_DOCTYPES:
		return False
	meta = getattr(doc, "meta", None)
	if meta is None:
		doctype = getattr(doc, "doctype", None)
		if not doctype:
			return False
		try:
			meta = frappe.get_meta(doctype)
		except Exception:
			return False
	return bool(meta and meta.has_field(COST_CENTER_FIELD))


def get_doc_company(doc) -> str:
	company = (doc.get("company") or "").strip()
	if company:
		return company

	employee = doc.get("employee")
	if employee:
		company = (frappe.db.get_value("Employee", employee, "company") or "").strip()
		if company:
			return company

	return (
		(frappe.defaults.get_user_default("Company") or "").strip()
		or (frappe.db.get_default("company") or "").strip()
	)


def _account_for_dimension_filter(doc) -> str:
	"""First filled Account link on the document (or its child tables)."""
	meta = frappe.get_meta(doc.doctype)
	for df in meta.fields:
		if df.fieldtype == "Link" and df.options == "Account":
			value = (doc.get(df.fieldname) or "").strip()
			if value:
				return value

	for df in meta.fields:
		if df.fieldtype != "Table" or not df.options:
			continue
		child_meta = frappe.get_meta(df.options)
		account_fields = [
			c.fieldname
			for c in child_meta.fields
			if c.fieldtype == "Link" and c.options == "Account"
		]
		if not account_fields:
			continue
		for row in doc.get(df.fieldname) or []:
			for fieldname in account_fields:
				value = (row.get(fieldname) or "").strip()
				if value:
					return value

	return ""


def _get_dimension_restriction(doc) -> tuple[bool, set[str]] | None:
	"""Accounting Dimension Filter rule for Cost Center on the document's account.

	Returns ``(is_restrict, allowed_dimensions)`` or ``None`` when no rule applies.
	"""
	account = _account_for_dimension_filter(doc)
	if not account:
		return None

	try:
		from erpnext.accounts.doctype.accounting_dimension_filter.accounting_dimension_filter import (
			get_dimension_filter_map,
		)
	except Exception:
		return None

	try:
		dimension_map = get_dimension_filter_map() or {}
	except Exception:
		return None

	dimension_field = (
		frappe.db.get_value("Accounting Dimension", {"document_type": "Cost Center"}, "fieldname")
		or "cost_center"
	)
	rule = (
		dimension_map.get((dimension_field, account))
		or dimension_map.get(("cost_center", account))
		or dimension_map.get(("Cost Center", account))
	)
	if not rule:
		return None

	allowed = {value for value in rule.get("allowed_dimensions") or [] if value}
	if not allowed:
		return None

	return (rule.get("allow_or_restrict") == "Restrict", allowed)


def get_cost_center_options(doc, company: str | None = None) -> list[dict]:
	"""Cost Centers matching the ERPNext Cost Center link query for this document."""
	company = company if company is not None else get_doc_company(doc)

	filters: dict = {"is_group": 0}
	if company:
		filters["company"] = company
	if frappe.get_meta("Cost Center").has_field("disabled"):
		filters["disabled"] = 0

	rows = frappe.get_all(
		"Cost Center",
		filters=filters,
		fields=["name", "cost_center_name"],
		order_by="lft asc, name asc",
		limit_page_length=0,
	)

	restriction = _get_dimension_restriction(doc)
	if restriction:
		is_restrict, allowed = restriction
		if is_restrict:
			rows = [row for row in rows if row.name not in allowed]
		else:
			rows = [row for row in rows if row.name in allowed]

	return [
		{"title": (row.get("cost_center_name") or row.name).strip(), "value": row.name}
		for row in rows
	]


def get_default_cost_center(doc, company: str | None = None) -> str:
	"""Cost Center already on the document, else the Company's default."""
	current = (doc.get(COST_CENTER_FIELD) or "").strip()
	if current:
		return current

	company = company if company is not None else get_doc_company(doc)
	if company:
		return (frappe.get_cached_value("Company", company, "cost_center") or "").strip()

	return ""


def _workflow_state_doc_status(workflow_name: str, state: str) -> int:
	if not state:
		return 0
	doc_status = frappe.db.get_value(
		"Workflow Document State",
		{"parent": workflow_name, "state": state},
		"doc_status",
	)
	return cint(doc_status)


def is_final_submit_approval(
	doc,
	*,
	target_status: str = "Approved",
	submits_without_workflow: bool = False,
) -> bool:
	"""True when approving ``doc`` now is the step that submits it."""
	if (target_status or "").strip().lower() not in ("approved", "approve"):
		return False
	if cint(doc.get("docstatus")) != 0:
		return False

	workflow = _workflow_of(doc)
	if not workflow:
		return bool(submits_without_workflow)

	transitions = defined_workflow_transitions(doc)
	if not transitions:
		return False

	try:
		action = resolve_workflow_action(doc, "Approved", transitions)
	except Exception:
		return False

	transition = next(
		(t for t in transitions if (t.get("action") or "").strip() == (action or "").strip()),
		None,
	)
	if not transition:
		return False

	next_state = (transition.get("next_state") or "").strip()
	if not next_state:
		return False
	if next_state == current_workflow_state(doc):
		return False

	return _workflow_state_doc_status(workflow.name, next_state) == 1


def _get_cost_center_rows(doc, default: str) -> list[dict]:
	"""Rows in child tables that carry a Cost Center, with per-row picker metadata."""
	doctype = getattr(doc, "doctype", None)
	if not doctype:
		return []

	rows_meta: list[dict] = []
	seq = 0
	for df in frappe.get_meta(doctype).fields:
		if df.fieldtype != "Table" or not df.options:
			continue
		child_meta = frappe.get_meta(df.options)
		if not child_meta.has_field(COST_CENTER_FIELD):
			continue
		for row_idx, row in enumerate(doc.get(df.fieldname) or [], start=1):
			seq += 1
			row_cc = (row.get(COST_CENTER_FIELD) or "").strip()
			label = _("Cost Center (Row {0}").format(row_idx)
			expense_type = (row.get("expense_type") or "").strip() if hasattr(row, "get") else ""
			if expense_type:
				label += f" - {expense_type}"
			label += ")"
			rows_meta.append(
				{
					"fieldname": f"{COST_CENTER_FIELD}_row_{seq}",
					"table_field": df.fieldname,
					"row_index": row_idx - 1,
					"row_idx": row_idx,
					"label": label,
					"default": row_cc or default,
				}
			)
	return rows_meta


def get_cost_center_context(
	doc,
	*,
	target_status: str = "Approved",
	submits_without_workflow: bool = False,
) -> dict:
	"""Card picker metadata; ``{}`` when the picker must not be shown.

	The picker only appears on the final approval (the one that submits the
	document) and only for DocTypes that carry a ``cost_center`` field. When the
	document has child rows with Cost Center fields (e.g. Expense Claim), one
	picker is returned per row so each row can have its own Cost Center.
	"""
	if not has_cost_center_field(doc):
		return {}
	if not is_final_submit_approval(
		doc,
		target_status=target_status,
		submits_without_workflow=submits_without_workflow,
	):
		return {}

	company = get_doc_company(doc)
	default = get_default_cost_center(doc, company)
	options = get_cost_center_options(doc, company)

	values = {option["value"] for option in options}
	if default and default not in values:
		options.insert(0, {"title": default, "value": default})

	if not options:
		return {}

	return {
		"fieldname": COST_CENTER_FIELD,
		"title": _("Cost Center"),
		"required": True,
		"default": default,
		"company": company,
		"options": options,
		"rows": _get_cost_center_rows(doc, default),
	}


def get_cost_center_selection(value: dict | None) -> str | dict[str, str] | None:
	"""Extract the Cost Center field(s) submitted in an Adaptive Card action value."""
	if not isinstance(value, dict):
		return None

	selection = {
		key: str(val or "").strip()
		for key, val in value.items()
		if key == COST_CENTER_FIELD or key.startswith(f"{COST_CENTER_FIELD}_row_")
	}
	if not selection:
		return None
	if set(selection) == {COST_CENTER_FIELD}:
		return selection[COST_CENTER_FIELD]
	return selection


def apply_cost_center_to_doc(doc, cost_center: str) -> None:
	"""Store the picked Cost Center on the document and its empty child rows."""
	doc.set(COST_CENTER_FIELD, cost_center)

	meta = frappe.get_meta(doc.doctype)
	for df in meta.fields:
		if df.fieldtype != "Table" or not df.options:
			continue
		child_meta = frappe.get_meta(df.options)
		if not child_meta.has_field(COST_CENTER_FIELD):
			continue
		for row in doc.get(df.fieldname) or []:
			if not (row.get(COST_CENTER_FIELD) or "").strip():
				row.set(COST_CENTER_FIELD, cost_center)


def _validate_cost_center_value(
	doc,
	value: str,
	allowed: set[str],
	*,
	row_label: str = "",
) -> None:
	if not value:
		if row_label:
			frappe.throw(
				_("Cost Center is required for {0} to approve and submit {1} {2}.").format(
					row_label, doc.doctype, doc.name
				)
			)
		frappe.throw(
			_("Cost Center is required to approve and submit {0} {1}.").format(
				doc.doctype, doc.name
			)
		)

	if allowed and value not in allowed:
		if row_label:
			frappe.throw(
				_("Cost Center '{0}' is not allowed for {1} of {2} {3}.").format(
					value, row_label, doc.doctype, doc.name
				)
			)
		frappe.throw(
			_("Cost Center '{0}' is not allowed for {1} {2}.").format(
				value, doc.doctype, doc.name
			)
		)

	if not frappe.db.exists("Cost Center", value):
		frappe.throw(_("Cost Center '{0}' does not exist.").format(value))


def validate_and_apply_cost_center(
	doc,
	cost_center: str | dict[str, str] | None,
	*,
	target_status: str = "Approved",
	submits_without_workflow: bool = False,
) -> str:
	"""Enforce + write the Cost Center when this decision submits the document.

	Accepts either a single Cost Center (legacy cards / documents without child
	rows) or a mapping with ``cost_center_row_*`` keys for per-row selections.
	Returns the Cost Center written to the document (or ``""`` when this is not
	the final approval step / the DocType has no Cost Center field).
	"""
	context = get_cost_center_context(
		doc,
		target_status=target_status,
		submits_without_workflow=submits_without_workflow,
	)
	if not context:
		return ""

	allowed = {option["value"] for option in context.get("options") or []}
	rows_meta = context.get("rows") or []
	selection = cost_center if isinstance(cost_center, dict) else {}
	doc_value = (
		str(selection.get(COST_CENTER_FIELD) or "").strip()
		if isinstance(cost_center, dict)
		else str(cost_center or "").strip()
	)

	if rows_meta:
		resolved: list[tuple[dict, str]] = []
		for row_meta in rows_meta:
			fieldname = row_meta["fieldname"]
			row_value = (
				str(selection.get(fieldname) or "").strip()
				if fieldname in selection
				else doc_value
			)
			label = row_meta.get("label") or _("Row {0}").format(row_meta.get("row_idx"))
			_validate_cost_center_value(doc, row_value, allowed, row_label=label)
			resolved.append((row_meta, row_value))

		parent_value = resolved[0][1] if resolved else doc_value
		doc.set(COST_CENTER_FIELD, parent_value)
		for row_meta, row_value in resolved:
			table_rows = doc.get(row_meta["table_field"]) or []
			pos = int(row_meta.get("row_index") or 0)
			if 0 <= pos < len(table_rows):
				table_rows[pos].set(COST_CENTER_FIELD, row_value)
		return parent_value

	_validate_cost_center_value(doc, doc_value, allowed)
	apply_cost_center_to_doc(doc, doc_value)
	return doc_value
