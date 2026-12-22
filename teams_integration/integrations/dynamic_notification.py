# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

"""Rule driven Microsoft Teams notifications.

A **Teams Notification Rule** is one configuration per DocType. Inside it a
table of rows behaves like a workflow:

	state -> who should be notified  (User / Role / Document field / Employee approver)

Every row with its own enable switch decides when a card is sent, and the card
goes to every recipient resolved from that row. Rules are evaluated on every
document save through a wildcard ``doc_events`` hook (see ``hooks.py``), so they
work for any DocType without code changes.

Delivery reuses the same channels as the built-in approval flows: the Direct
Microsoft Teams Bot (per-user 1-1 adaptive card) or a Power Automate HTTP
webhook. Every delivery attempt is recorded in **Teams Notification Log**, which
is also used to avoid sending the same card twice.
"""

import frappe
from frappe import _
from frappe.model.workflow import (
	WorkflowStateError,
	apply_workflow,
	get_transitions,
	get_workflow_name,
)
from frappe.utils import cint, now_datetime

from teams_integration.integrations.approval_cost_center import (
	get_cost_center_context,
	get_cost_center_selection,
	validate_and_apply_cost_center,
)
from teams_integration.integrations.leave_approval import (
	ACTION_TO_STATUS,
	add_teams_decision_comment,
	apply_teams_audit_fields,
	current_workflow_state,
	defined_workflow_transitions,
	resolve_workflow_action,
	_validate_settings_and_secret,
)
from teams_integration.integrations.power_automate import (
	get_erpnext_base_url,
	get_teams_settings,
	post_to_power_automate,
)
from teams_integration.integrations.teams_bot import (
	_build_adaptive_card,
	_build_approval_card_actions,
	_cost_center_input_elements,
	_table_cell,
	build_attendance_regularization_approval_card,
	build_attendance_regularization_resolved_card,
	build_expense_claim_approval_card,
	build_expense_claim_resolved_card,
	build_leave_approval_card,
	build_leave_resolved_card,
	send_bot_adaptive_card,
	send_bot_text_reply,
	update_bot_adaptive_card,
)
from teams_integration.integrations.teams_notification import (
	_is_approver_delivery_configured,
	build_attendance_regularization_approver_payload,
	build_approver_payload,
	build_expense_claim_approver_payload,
	notify_creator_of_decision,
)
from teams_integration.integrations.printing import get_print_url
from teams_integration.integrations.teams_print import get_enabled_print_formats

RULES_DOCTYPE = "Teams Notification Rule"
RULE_ENTRY_DOCTYPE = "Teams Notification Rule Entry"
LOG_DOCTYPE = "Teams Notification Log"
RULE_DOCTYPES_CACHE_KEY = "teams_notification_rule_doctypes"

BOT_MODE = "Direct Microsoft Teams Bot"

# Documents that never carry business data worth notifying about - skip them
# before touching the cache so the wildcard hook stays cheap on busy sites.
EXCLUDED_DOCTYPES = {
	RULES_DOCTYPE,
	RULE_ENTRY_DOCTYPE,
	LOG_DOCTYPE,
	"Version",
	"Comment",
	"Activity Log",
	"Error Log",
	"Route History",
	"Notification Log",
	"Email Queue",
	"DocShare",
	"Tag",
	"Workflow",
	"Workflow State",
	"Workflow Action",
	"Custom Field",
	"Property Setter",
	"Webhook Request Log",
}

# Scalar field types that can be rendered as a FactSet row on the card.
FACT_FIELDTYPES = {
	"Data",
	"Select",
	"Link",
	"Date",
	"Datetime",
	"Time",
	"Currency",
	"Int",
	"Float",
	"Percent",
	"Check",
	"Read Only",
	"Phone",
	"Email",
	"Autocomplete",
}

MAX_FACTS = 10


# --------------------------------------------------------------------------- #
# Rule cache
# --------------------------------------------------------------------------- #
def _build_rule_doctypes() -> list[str] | None:
	"""Return the DocTypes that have at least one enabled configuration.

	Returns ``None`` on failure so the value is not cached (an empty list *is*
	a valid, cacheable answer).
	"""
	try:
		rows = frappe.get_all(RULES_DOCTYPE, filters={"enabled": 1}, pluck="target_doctype")
	except Exception:
		frappe.clear_last_message()
		return None
	return sorted({(row or "").strip() for row in rows if row})


def get_rule_doctypes() -> list[str]:
	cache = getattr(frappe, "cache", None)
	if cache is None:
		return _build_rule_doctypes() or []
	return cache.get_value(RULE_DOCTYPES_CACHE_KEY, generator=_build_rule_doctypes) or []


def invalidate_rules_cache() -> None:
	"""Drop the cached DocType list (called whenever a rule changes)."""
	cache = getattr(frappe, "cache", None)
	if cache is not None:
		cache.delete_value(RULE_DOCTYPES_CACHE_KEY)


def has_enabled_rule(doctype: str) -> bool:
	"""Quick check: does this DocType have at least one enabled rule with enabled rows?"""
	return bool(get_enabled_rules(doctype))


def get_enabled_rules(doctype: str) -> list[frappe._dict]:
	"""Return enabled configurations for a DocType, each with its enabled rows."""
	configs = frappe.get_all(
		RULES_DOCTYPE,
		filters={"enabled": 1, "target_doctype": doctype},
		fields=["*"],
		order_by="creation asc",
	)
	if not configs:
		return []

	entries = frappe.get_all(
		RULE_ENTRY_DOCTYPE,
		filters={
			"parenttype": RULES_DOCTYPE,
			"parent": ["in", [c.name for c in configs]],
			"enabled": 1,
		},
		fields=["*"],
		order_by="idx asc",
	)

	by_parent: dict[str, list] = {}
	for entry in entries:
		by_parent.setdefault(entry.parent, []).append(entry)

	for config in configs:
		config.entries = by_parent.get(config.name, [])
	return configs


# --------------------------------------------------------------------------- #
# Condition matching
# --------------------------------------------------------------------------- #
def _parse_condition_value(condition_value: str):
	"""Try to parse condition_value as a number; fall back to string."""
	try:
		if "." in condition_value:
			return float(condition_value)
		return int(condition_value)
	except (ValueError, TypeError):
		return condition_value


def _evaluate_condition(actual, condition_type: str, condition_op: str, condition_value) -> bool:
	"""Evaluate a condition like 'amount > 500' or 'status == Open'."""
	# Convert to strings for comparison, but try numeric if both are numbers
	try:
		actual_num = float(actual)
		value_num = float(condition_value)
		is_numeric = True
	except (ValueError, TypeError):
		is_numeric = False
		actual_num = None
		value_num = None

	if condition_op == "Equals":
		if is_numeric:
			return actual_num == value_num
		return str(actual).lower() == str(condition_value).lower()

	if condition_op == "Greater Than":
		if is_numeric:
			return actual_num > value_num
		return str(actual) > str(condition_value)

	if condition_op == "Less Than":
		if is_numeric:
			return actual_num < value_num
		return str(actual) < str(condition_value)

	if condition_op == "Greater Than or Equal":
		if is_numeric:
			return actual_num >= value_num
		return str(actual) >= str(condition_value)

	if condition_op == "Less Than or Equal":
		if is_numeric:
			return actual_num <= value_num
		return str(actual) <= str(condition_value)

	if condition_op == "Not Equal":
		if is_numeric:
			return actual_num != value_num
		return str(actual).lower() != str(condition_value).lower()

	# Default: Equals
	if is_numeric:
		return actual_num == value_num
	return str(actual).lower() == str(condition_value).lower()


def entry_matches(entry, doc, status_field: str) -> bool:
	"""Return True when the document satisfies one rule row (state + doc status)."""
	docstatus_rule = (entry.get("condition_docstatus") or "Any").strip()
	if docstatus_rule == "Draft" and cint(doc.get("docstatus")) != 0:
		return False
	if docstatus_rule == "Submitted" and cint(doc.get("docstatus")) != 1:
		return False

	condition_value = (entry.get("condition_value") or "").strip()
	if not condition_value:
		return False

	condition_type = (entry.get("condition_type") or "").strip()
	condition_op = (entry.get("condition") or "Equals").strip()

	if condition_type == "Status":
		fieldname = (status_field or "status").strip()
		actual = str(doc.get(fieldname) or "").strip()
	else:
		actual = str(doc.get("workflow_state") or "").strip()

	return _evaluate_condition(actual, condition_type, condition_op, condition_value)


def _trigger_value(entry) -> str:
	"""Snapshot of the state that fired the row (stored in the log)."""
	return (entry.get("condition_value") or "").strip()


# --------------------------------------------------------------------------- #
# Recipient resolution
# --------------------------------------------------------------------------- #
def _users_with_role(role: str) -> list[str]:
	if not role:
		return []
	rows = frappe.get_all(
		"Has Role",
		filters={"role": role, "parenttype": "User"},
		pluck="parent",
	)
	if not rows:
		return []
	return frappe.get_all(
		"User",
		filters={"name": ["in", rows], "enabled": 1},
		pluck="name",
	)


def _recipient_email(user_id: str) -> str:
	"""Resolve a User to its Teams/M365 email.

	Disabled users are skipped. Values that do not match a User record but look
	like an email are used as-is, so a raw address stored on a document works.
	"""
	user_id = (user_id or "").strip()
	if not user_id:
		return ""

	if frappe.db.exists("User", user_id):
		email, enabled = frappe.db.get_value("User", user_id, ["email", "enabled"]) or (None, None)
		if not cint(enabled):
			return ""
		return (email or "").strip()

	if "@" in user_id:
		return user_id
	return ""


def resolve_rule_recipients(entry, doc=None) -> list[dict]:
	"""Resolve a rule row's approver type into de-duplicated recipients.

	Returns a list of ``{"user": <User id or email>, "email": <teams email>}``.
	"""
	approver_type = (entry.get("approver_type") or "User").strip()
	value = (entry.get("approver_value") or "").strip()
	candidates: list[str] = []

	if approver_type == "User":
		candidates = [value]
	elif approver_type == "Role":
		candidates = _users_with_role(value)
	elif approver_type == "Document Field":
		candidates = [doc.get(value)] if (doc and value) else []
	elif approver_type == "Employee Approver":
		employee_field = value or "employee"
		employee = doc.get(employee_field) if doc else None
		if employee:
			candidates = [frappe.db.get_value("Employee", employee, "leave_approver")]

	recipients: list[dict] = []
	seen: set[str] = set()
	seen_emails: set[str] = set()
	for candidate in candidates:
		user_id = (candidate or "").strip()
		if not user_id or user_id in seen:
			continue
		seen.add(user_id)
		email = _recipient_email(user_id)
		if not email or email in seen_emails:
			continue
		seen_emails.add(email)
		recipients.append({"user": user_id, "email": email})

	return recipients


# --------------------------------------------------------------------------- #
# Hook entry point
# --------------------------------------------------------------------------- #
def on_document_update(doc, method=None):
	"""Wildcard ``doc_events`` hook: evaluate Teams Notification Rules on save.

	This hook runs for every DocType on the site, so it must never break a
	document save: any unexpected error is logged instead of raised.
	"""
	try:
		_evaluate_rules(doc)
	except Exception:
		frappe.log_error(
			title=f"Teams Notification Rule Evaluation Failed ({doc.doctype})",
			message=frappe.get_traceback(),
		)


def _evaluate_rules(doc) -> None:
	if frappe.flags.in_patch or frappe.flags.in_install or frappe.flags.in_migrate:
		return
	if getattr(doc.flags, "skip_teams_notification", False):
		return
	if doc.doctype in EXCLUDED_DOCTYPES:
		return
	if doc.doctype not in get_rule_doctypes():
		return
	if not get_teams_settings():
		return

	for config in get_enabled_rules(doc.doctype):
		status_field = config.get("status_field") or "status"
		for entry in config.entries:
			if entry_matches(entry, doc, status_field):
				_enqueue_rule_notification(config, doc)
				break  # one queued job re-checks every row itself


def _enqueue_rule_notification(config, doc) -> None:
	request_key = f"teams_rule:{config.get('name')}:{doc.doctype}:{doc.name}"
	if getattr(frappe.local, request_key, False):
		return
	setattr(frappe.local, request_key, True)

	frappe.enqueue(
		"teams_integration.integrations.dynamic_notification.send_rule_notification",
		queue="short",
		enqueue_after_commit=True,
		rule=config.get("name"),
		doctype=doc.doctype,
		docname=doc.name,
	)


# --------------------------------------------------------------------------- #
# Delivery
# --------------------------------------------------------------------------- #
def send_rule_notification(rule: str, doctype: str, docname: str) -> None:
	"""Background job: deliver Adaptive Cards for every matched row of a rule."""
	settings = get_teams_settings()
	if not settings or not _is_approver_delivery_configured(settings):
		return

	try:
		config = frappe.get_doc(RULES_DOCTYPE, rule)
	except frappe.DoesNotExistError:
		return
	if not cint(config.enabled):
		return

	try:
		doc = frappe.get_doc(doctype, docname)
	except frappe.DoesNotExistError:
		return

	status_field = (config.status_field or "status").strip()
	allow_repeat = cint(config.allow_repeat)

	for entry in config.get("rules") or []:
		if not cint(entry.enabled):
			continue
		# The document may have moved on since the save that queued this job.
		if not entry_matches(entry, doc, status_field):
			continue

		recipients = resolve_rule_recipients(entry, doc)
		if not recipients:
			_log_delivery(
				config,
				doc,
				recipient={"user": "", "email": ""},
				status="Failed",
				error=_(
					"Row {0}: no recipient could be resolved for approver type '{1}'."
				).format(entry.idx, entry.approver_type),
				trigger_value=_trigger_value(entry),
			)
			continue

		trigger_value = _trigger_value(entry)
		pending = [
			r
			for r in recipients
			if allow_repeat or not _already_notified(config, doc, r["email"], trigger_value)
		]
		if not pending:
			continue

		payload = build_rule_payload(config, entry, doc, settings, pending)
		summary_text = f"{config.name}: {doc.doctype} {doc.name} ({trigger_value})"

		if (settings.integration_mode or BOT_MODE) == BOT_MODE:
			card = _build_builtin_rule_card(config, doc, settings) if _use_builtin_card(config) else build_rule_card(payload)
			for recipient in pending:
				_send_and_log(
					config=config,
					doc=doc,
					settings=settings,
					recipient=recipient,
					payload=payload,
					card=card,
					summary_text=summary_text,
					trigger_value=trigger_value,
				)
		else:
			# Power Automate: one webhook call carries every recipient of the row.
			_send_and_log(
				config=config,
				doc=doc,
				settings=settings,
				recipient={"user": "", "email": ", ".join(r["email"] for r in pending)},
				payload=payload,
				card=None,
				summary_text=summary_text,
				trigger_value=trigger_value,
			)


def _already_notified(config, doc, email: str, trigger_value: str) -> bool:
	return bool(
		frappe.db.exists(
			LOG_DOCTYPE,
			{
				"rule": config.name,
				"target_doctype": doc.doctype,
				"document_name": doc.name,
				"recipient_email": email,
				"trigger_value": trigger_value,
				"status": "Sent",
			},
		)
	)


def _send_and_log(*, config, doc, settings, recipient, payload, card, summary_text, trigger_value) -> None:
	activity_id = ""
	conversation_id = ""
	service_url = ""
	error = ""
	status = "Sent"

	try:
		if card is not None:
			delivery = send_bot_adaptive_card(
				recipient["email"], card, settings, summary_text=summary_text
			)
			activity_id = delivery.get("activity_id", "")
			conversation_id = delivery.get("conversation_id", "")
			service_url = delivery.get("service_url", "")
		else:
			webhook_url = (
				(config.get("webhook_url") or "").strip()
				or (settings.approver_webhook_url or "").strip()
			)
			post_to_power_automate(
				webhook_url,
				payload,
				timeout=cint(settings.request_timeout_seconds) or 15,
			)
	except Exception:
		status = "Failed"
		error = frappe.get_traceback()
		frappe.log_error(
			title=f"Teams Notification Rule Failed ({config.name} -> {doc.name})",
			message=error,
		)

	_log_delivery(
		config,
		doc,
		recipient=recipient,
		status=status,
		error=error,
		trigger_value=trigger_value,
		activity_id=activity_id,
		conversation_id=conversation_id,
		service_url=service_url,
	)

	if status == "Sent":
		frappe.db.set_value(
			RULES_DOCTYPE,
			config.name,
			{"last_notified_on": now_datetime()},
			update_modified=False,
		)


def _log_delivery(
	config,
	doc,
	*,
	recipient: dict,
	status: str,
	error: str = "",
	trigger_value: str = "",
	activity_id: str = "",
	conversation_id: str = "",
	service_url: str = "",
) -> None:
	"""Append a Teams Notification Log row (never raises into the caller)."""
	try:
		log = frappe.get_doc(
			{
				"doctype": LOG_DOCTYPE,
				"rule": config.name,
				"target_doctype": doc.doctype,
				"document_name": doc.name,
				"recipient_user": recipient.get("user") or "",
				"recipient_email": recipient.get("email") or "",
				"trigger_value": trigger_value or "",
				"status": status,
				"error": (error or "")[:1400],
				"activity_id": activity_id or "",
				"conversation_id": conversation_id or "",
				"service_url": service_url or "",
				"sent_on": now_datetime(),
			}
		)
		log.flags.ignore_permissions = True
		log.insert(ignore_permissions=True)
	except Exception:
		frappe.log_error(title="Teams Notification Log Write Failed", message=frappe.get_traceback())


# --------------------------------------------------------------------------- #
# Payload / card
# --------------------------------------------------------------------------- #
def _document_url(doc, settings) -> str:
	base_url = get_erpnext_base_url(settings).rstrip("/")
	route = doc.doctype.lower().replace(" ", "-")
	return f"{base_url}/app/{route}/{doc.name}"


def _format_fact(value, df) -> str:
	if df.fieldtype == "Check":
		return _("Yes") if cint(value) else _("No")
	try:
		return str(frappe.format(value, df))
	except Exception:
		return str(value)


def collect_facts(doc, limit: int = MAX_FACTS) -> list[dict]:
	"""Pick the first non-empty scalar fields of the document for the card."""
	meta = frappe.get_meta(doc.doctype)
	facts: list[dict] = []
	for df in meta.fields:
		if df.fieldtype not in FACT_FIELDTYPES or df.hidden:
			continue
		if df.fieldname in ("name", "owner", "creation", "modified", "modified_by", "docstatus", "idx"):
			continue
		value = doc.get(df.fieldname)
		if value in (None, "", []):
			continue
		facts.append({"title": df.label or df.fieldname, "value": _format_fact(value, df)})
		if len(facts) >= limit:
			break
	return facts


def _child_table_payload(doc, df, row) -> dict | None:
	"""Render one child table field of the document as card table rows."""
	child_meta = frappe.get_meta(df.options)

	picked = [c.strip() for c in (row.get("table_columns") or "").split(",") if c.strip()]
	col_dfs = [child_meta.get_field(name) for name in picked]
	col_dfs = [cdf for cdf in col_dfs if cdf]

	if not col_dfs:
		# No columns pinned: use the first few visible scalar columns of the child table.
		col_dfs = [
			cdf
			for cdf in child_meta.fields
			if cdf.fieldtype in FACT_FIELDTYPES
			and not cdf.hidden
			and cdf.fieldname not in ("idx", "parent", "parenttype", "parentfield", "name")
		][:5]

	if not col_dfs:
		return None

	children = doc.get(df.fieldname) or []
	rows = [
		[_format_fact(child.get(cdf.fieldname), cdf) for cdf in col_dfs]
		for child in children[:MAX_FACTS]
	]
	return {
		"title": (row.get("label") or "").strip() or df.label or df.fieldname,
		"columns": [cdf.label or cdf.fieldname for cdf in col_dfs],
		"rows": rows,
		"total": len(children),
	}


def collect_card_body(doc, config) -> tuple[list[dict], list[dict]]:
	"""Resolve the config's Card Fields into (facts, tables) for the card.

	When no fields are picked the card falls back to the first 10 filled
	scalar fields, so an empty picker behaves exactly like before.
	"""
	card_fields = config.get("card_fields") or []
	if not card_fields:
		return collect_facts(doc), []

	meta = frappe.get_meta(doc.doctype)
	facts: list[dict] = []
	tables: list[dict] = []

	for row in card_fields:
		fieldname = (row.get("fieldname") or "").strip()
		df = meta.get_field(fieldname) if fieldname else None
		if not df:
			continue

		if df.fieldtype in ("Table", "Table MultiSelect"):
			table = _child_table_payload(doc, df, row)
			if table:
				tables.append(table)
			continue

		value = doc.get(fieldname)
		if value in (None, "", []):
			value = "-"
		facts.append(
			{
				"title": (row.get("label") or "").strip() or df.label or fieldname,
				"value": _format_fact(value, df),
			}
		)

	return facts, tables


def _decision_payload(config, doc, settings) -> dict:
	"""Button metadata so Teams (bot) / Power Automate can post a decision back."""
	base_url = get_erpnext_base_url(settings).rstrip("/")
	return {
		"event": "teams_rule_decision",
		"rule": config.name,
		"doctype": doc.doctype,
		"document": doc.name,
		"action_url": base_url
		+ "/api/method/teams_integration.integrations.dynamic_notification.process_document_decision",
	}


def build_rule_payload(config, entry, doc, settings, recipients: list[dict]) -> dict:
	"""Build the JSON payload sent to Teams / Power Automate for one rule row."""
	facts, tables = collect_card_body(doc, config)

	payload = {
		"event": "teams_notification_rule",
		"rule": config.name,
		"doctype": doc.doctype,
		"document": doc.name,
		"document_url": _document_url(doc, settings),
		"title": (config.get("card_title") or "").strip()
		or _("{0} Notification").format(doc.doctype),
		"workflow_state": str(doc.get("workflow_state") or "").strip(),
		"status": str(doc.get((config.get("status_field") or "status").strip()) or "").strip(),
		"trigger_value": _trigger_value(entry),
		"condition_type": entry.condition_type,
		"approver_type": entry.approver_type,
		"docstatus": cint(doc.get("docstatus")),
		"custom_message": (config.get("custom_message") or "").strip(),
		"facts": facts,
		"tables": tables,
		"recipients": [r["email"] for r in recipients],
		"print_formats": get_enabled_print_formats(doc.doctype),
		"print_url": get_print_url(doc.doctype, doc.name, settings) or None,
		"sent_on": str(now_datetime()),
	}
	if cint(config.get("show_approve_reject")):
		payload["decision"] = _decision_payload(config, doc, settings)
		cost_center_context = get_cost_center_context(
			doc,
			target_status="Approved",
			submits_without_workflow=bool(cint(config.get("submit_on_approve"))),
		)
		if cost_center_context:
			payload["cost_center"] = cost_center_context
	return payload


BUILTIN_CARD_DOCTYPES = {"Leave Application", "Expense Claim", "Attendance Regularization"}


def _use_builtin_card(config) -> bool:
	dt = (config.get("target_doctype") or config.get("name") or "").strip()
	# Rule name is the doctype (autoname field:target_doctype)
	return dt in BUILTIN_CARD_DOCTYPES


def _build_builtin_rule_card(config, doc, settings, *, decided=None) -> dict:
	"""Use the same modern card design as the built-in approval flows."""
	doctype = doc.doctype
	decision = None if decided else _decision_payload(config, doc, settings)

	if doctype == "Leave Application":
		payload = build_approver_payload(doc, settings)
		card = build_leave_approval_card(payload, decision=decision)
		if decided:
			card = build_leave_resolved_card(doc, settings)
		return card

	if doctype == "Expense Claim":
		payload = build_expense_claim_approver_payload(doc, settings)
		card = build_expense_claim_approval_card(payload, decision=decision)
		if decided:
			card = build_expense_claim_resolved_card(doc, settings)
		return card

	if doctype == "Attendance Regularization":
		# pick the approver from the document
		approver = (doc.get("leave_approver") or "").strip() or None
		payload = build_attendance_regularization_approver_payload(doc, settings, approver=approver)
		card = build_attendance_regularization_approval_card(payload, decision=decision)
		if decided:
			card = build_attendance_regularization_resolved_card(doc, settings)
		return card

	return None


def build_rule_card(payload: dict) -> dict:
	"""Build the generic Adaptive Card used by Teams Notification Rules.

	Renders the picked fields (facts + child tables) and, when the payload
	carries ``decision`` metadata, the Approve / Reject buttons. A payload
	with ``decided`` shows the final status instead of the buttons.
	"""
	subtitle_parts = [f"{payload['doctype']} {payload['document']}"]
	if payload.get("trigger_value"):
		subtitle_parts.append(payload["trigger_value"])

	body_extra: list[dict] = []
	if payload.get("custom_message"):
		body_extra.append(
			{
				"type": "TextBlock",
				"text": payload["custom_message"],
				"wrap": True,
				"spacing": "Medium",
			}
		)

	body_extra.extend(_table_elements(payload.get("tables") or []))
	if payload.get("decision") and payload.get("cost_center"):
		body_extra.extend(_cost_center_input_elements(payload["cost_center"]))

	decided = payload.get("decided") or {}
	if decided:
		raw_status = str(decided.get("status") or "")
		raw_lower = raw_status.lower()
		decision_verb = "Approved" if "approv" in raw_lower else ("Rejected" if "reject" in raw_lower else raw_status)
		line = _("✅ {0} by {1}").format(
			decision_verb, decided.get("action_by") or ""
		)
		if decided.get("action_on"):
			line = f"{line} • {decided['action_on']}"
		body_extra.append(
			{
				"type": "TextBlock",
				"text": line,
				"weight": "Bolder",
				"spacing": "Medium",
				"wrap": True,
				"color": "good",
			}
		)
		actions = [
			{
				"type": "Action.OpenUrl",
				"title": _("Open in ERPNext"),
				"url": payload["document_url"],
			}
		]
	elif payload.get("decision"):
		decision = payload["decision"]
		actions = _build_approval_card_actions(
			approve_data={**decision, "action": "Approve"},
			reject_data={**decision, "action": "Reject"},
			reject_placeholder=_("Optional reason for rejecting this document"),
			open_url=payload["document_url"],
		)
	else:
		actions = [
			{
				"type": "Action.OpenUrl",
				"title": _("Open in ERPNext"),
				"url": payload["document_url"],
			}
		]

	# Real notifications (not test sends) offer a Print action for the document.
	print_document = None
	if (
		payload.get("event") == "teams_notification_rule"
		and payload.get("doctype")
		and payload.get("document")
	):
		print_document = (payload["doctype"], payload["document"])

	return _build_adaptive_card(
		title=payload["title"],
		subtitle=" • ".join(subtitle_parts),
		color="Accent",
		header_style="accent",
		badge_text=decided.get("status") or payload.get("trigger_value") or "",
		facts=payload.get("facts") or [],
		actions=actions,
		extra_body=body_extra,
		print_document=print_document,
	)


def _table_elements(tables: list[dict]) -> list[dict]:
	"""Adaptive Card elements (heading + Table) for every picked child table."""
	elements: list[dict] = []
	for table in tables:
		columns = table.get("columns") or []
		rows = table.get("rows") or []
		if not columns:
			continue

		elements.append(
			{
				"type": "TextBlock",
				"text": table.get("title") or "",
				"weight": "Bolder",
				"size": "Small",
				"separator": True,
				"spacing": "Medium",
				"wrap": True,
			}
		)
		elements.append(
			{
				"type": "Table",
				"firstRowAsHeader": True,
				"showGridLines": True,
				"gridStyle": "accent",
				"columns": [{"width": max(1, round(8 / len(columns)))} for _ in columns],
				"rows": [
					{"type": "TableRow", "cells": [_table_cell(h, bold=True) for h in columns]},
					*[
						{"type": "TableRow", "cells": [_table_cell(v) for v in row]}
						for row in rows
					],
				],
			}
		)
		total = cint(table.get("total"))
		if total and total > len(rows):
			elements.append(
				{
					"type": "TextBlock",
					"text": _("Showing first {0} of {1} rows. Open in ERPNext to view all.").format(
						len(rows), total
					),
					"isSubtle": True,
					"size": "Small",
					"wrap": True,
				}
			)
	return elements


# --------------------------------------------------------------------------- #
# Approve / Reject decisions from the card
# --------------------------------------------------------------------------- #
@frappe.whitelist()
def process_document_decision(
	doctype: str,
	document: str,
	action: str,
	approver_email: str | None = None,
	rejection_reason: str | None = None,
	comments: str | None = None,
	rule: str | None = None,
	cost_center: str | dict[str, str] | None = None,
	verify_secret: bool = True,
) -> dict:
	"""Approve or Reject a document from a Teams Notification Rule card.

	Works for any DocType: when it has a Workflow the matching transition is
	applied, otherwise the configured status values are written to the
	Status Field (optionally submitting the document on approve).
	"""
	settings = _validate_settings_and_secret(verify_secret=verify_secret)

	doctype = (doctype or "").strip()
	document = (document or "").strip()
	target_status = ACTION_TO_STATUS.get((action or "").strip().lower())
	if not target_status:
		frappe.throw(_("Invalid action '{0}'. Expected 'Approve' or 'Reject'.").format(action))
	if not doctype or not document:
		frappe.throw(_("DocType and document name are required."))

	config = _load_rule_config(rule, doctype)
	if not cint(config.get("show_approve_reject")):
		frappe.throw(
			_("Approve / Reject buttons are disabled for the {0} notification rule.").format(doctype)
		)

	doc = frappe.get_doc(doctype, document, for_update=True)
	approver_user = _verify_decision_identity(config, doc, approver_email)

	reason = (rejection_reason or "").strip()
	if (
		target_status == "Rejected"
		and cint(getattr(settings, "require_rejection_reason", 0))
		and not reason
	):
		frappe.throw(_("Rejection reason is required."))

	action_time = now_datetime()
	extra_comments = (comments or "").strip()

	original_user = frappe.session.user
	try:
		frappe.set_user(approver_user)
		outcome = _apply_rule_decision(
			config,
			doc,
			target_status,
			approver_user,
			action_time,
			reason,
			extra_comments,
			cost_center=cost_center,
		)
	finally:
		frappe.set_user(original_user)

	if outcome["already_processed"]:
		return {
			"ok": True,
			"already_processed": True,
			"rule": config.name,
			"doctype": doctype,
			"document": document,
			"status": outcome["status"],
			"docstatus": outcome["docstatus"],
			"action_by": doc.get("custom_teams_action_by") or doc.modified_by,
			"action_on": str(doc.get("custom_teams_action_on") or doc.modified),
			"message": _("{0} {1} has already been processed with status '{2}'.").format(
				doctype, document, outcome["status"]
			),
		}

	return {
		"ok": True,
		"already_processed": False,
		"rule": config.name,
		"doctype": doctype,
		"document": document,
		"action": target_status,
		"status": outcome["status"],
		"docstatus": outcome["docstatus"],
		"action_by": approver_user,
		"action_on": str(action_time),
		"message": _("{0} {1} has been {2} via Microsoft Teams by {3}.").format(
			doctype, document, target_status.lower(), approver_user
		),
	}


def _load_rule_config(rule, doctype: str):
	rule = (rule or "").strip()
	if rule:
		return frappe.get_doc(RULES_DOCTYPE, rule)

	names = frappe.get_all(
		RULES_DOCTYPE,
		filters={"enabled": 1, "target_doctype": doctype},
		pluck="name",
		order_by="creation asc",
	)
	if not names:
		frappe.throw(
			_("No enabled Teams Notification Rule found for {0}.").format(doctype)
		)
	return frappe.get_doc(RULES_DOCTYPE, names[0])


def _verify_decision_identity(config, doc, approver_email: str | None) -> str:
	"""Only someone the rule actually notified (or would notify) may decide."""
	email = (approver_email or "").strip().lower()
	if not email:
		frappe.throw(
			_("Approver email is required to verify approval authority."),
			frappe.PermissionError,
		)

	logs = frappe.get_all(
		LOG_DOCTYPE,
		filters={
			"rule": config.name,
			"target_doctype": doc.doctype,
			"document_name": doc.name,
			"status": "Sent",
		},
		fields=["recipient_email", "recipient_user"],
	)
	notified = next(
		(row for row in logs if (row.recipient_email or "").strip().lower() == email), None
	)
	if notified:
		return _decision_user(notified.recipient_user, email)

	# Not notified yet (e.g. allow_repeat off / card already consumed): fall back
	# to the rows that currently match the document.
	status_field = (config.get("status_field") or "status").strip()
	for entry in config.get("rules") or []:
		if not cint(entry.enabled) or not entry_matches(entry, doc, status_field):
			continue
		for recipient in resolve_rule_recipients(entry, doc):
			if (recipient.get("email") or "").strip().lower() == email:
				return _decision_user(recipient.get("user"), email)

	frappe.throw(
		_("You are not an approver notified for {0} {1}.").format(doc.doctype, doc.name),
		frappe.PermissionError,
	)


def _decision_user(user: str | None, email: str) -> str:
	"""Map the Teams identity onto an enabled ERPNext User for the audit trail."""
	for candidate in (user, email):
		candidate = (candidate or "").strip()
		if candidate and frappe.db.exists("User", {"name": candidate, "enabled": 1}):
			return candidate

	matched = frappe.db.get_value("User", {"email": email, "enabled": 1}, "name")
	if matched:
		return matched

	frappe.throw(
		_("No active ERPNext User matches {0}; the decision cannot be recorded.").format(email),
		frappe.PermissionError,
	)


def _allowed_workflow_transitions(doc) -> list[dict]:
	"""Transitions the session user may take from the doc's current state.

	``get_transitions`` filters by role, so an empty result is ambiguous: either
	the workflow is finished, or this approver's roles are not allowed to act
	here. The role-independent list settles it.
	"""
	try:
		allowed = get_transitions(doc) or []
	except WorkflowStateError:
		frappe.throw(
			_("{0} has no Workflow State set, so the decision cannot be applied.").format(doc.name)
		)

	if not allowed and defined_workflow_transitions(doc):
		frappe.throw(
			_("{0} is in state '{1}', which your roles are not allowed to act on.").format(
				doc.name, current_workflow_state(doc)
			),
			frappe.PermissionError,
		)

	return allowed


def _apply_rule_decision(
	config,
	doc,
	target_status,
	approver_user,
	action_time,
	reason,
	comments,
	cost_center: str | dict[str, str] | None = None,
):
	"""Apply the decision: advance the DocType's Workflow one layer, or write the configured status.

	When the DocType has an active Workflow the card never decides on its own
	whether the document is finished: the transition out of the *current* state
	does. So **Approve** moves to whatever the workflow says comes next - a
	second layer of approver, or the final state (which is where the workflow
	itself says the document gets submitted). **Reject** takes the workflow's
	reject branch.
	"""
	workflow_name = get_workflow_name(doc.doctype)
	status_field = (config.get("status_field") or "status").strip()

	if not workflow_name:
		target_value = (
			config.get("approve_status_value")
			if target_status == "Approved"
			else config.get("reject_status_value")
		)
		target_value = (target_value or "").strip()
		current = str(doc.get(status_field) or "").strip()
		if current.lower() == target_value.lower():
			return {
				"already_processed": True,
				"status": current,
				"docstatus": cint(doc.get("docstatus")),
			}

		transitions = None
	else:
		transitions = _allowed_workflow_transitions(doc)
		if not transitions:
			# Terminal state: the workflow has nothing left to apply, so a
			# second click is a no-op instead of an error.
			return {
				"already_processed": True,
				"status": str(doc.get(status_field) or current_workflow_state(doc) or ""),
				"docstatus": cint(doc.get("docstatus")),
			}

	validate_and_apply_cost_center(
		doc,
		cost_center,
		target_status=target_status,
		submits_without_workflow=bool(cint(config.get("submit_on_approve"))),
	)
	apply_teams_audit_fields(doc, target_status, approver_user, action_time, reason)
	doc.flags.ignore_permissions = True

	if workflow_name:
		doc.save(ignore_permissions=True)
		apply_workflow(doc, resolve_workflow_action(doc, target_status, transitions))
		new_status = str(current_workflow_state(doc) or doc.get(status_field) or "")
	else:
		doc.set(status_field, target_value)
		if cint(config.get("submit_on_approve")) and target_status == "Approved" and cint(doc.docstatus) == 0:
			doc.submit()
		else:
			doc.save(ignore_permissions=True)
		new_status = target_value

	add_teams_decision_comment(doc, target_status, approver_user, reason, comments)
	return {
		"already_processed": False,
		"status": new_status,
		"docstatus": cint(doc.get("docstatus")),
	}


def handle_rule_card_action(
	*,
	value: dict,
	responder_email: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> dict:
	"""Bot callback for an Approve / Reject click on a rule card."""
	doctype = (value.get("doctype") or "").strip()
	document = (value.get("document") or "").strip()
	action = (value.get("action") or "").strip()

	try:
		result = process_document_decision(
			doctype=doctype,
			document=document,
			action=action,
			approver_email=responder_email,
			rejection_reason=value.get("rejection_reason"),
			comments=value.get("comments"),
			rule=value.get("rule"),
			cost_center=get_cost_center_selection(value),
			verify_secret=False,
		)
	except Exception as exc:
		reason = str(exc).strip() or _("Unexpected {0}").format(exc.__class__.__name__)
		frappe.log_error(
			title=f"Teams Rule {action} failed for {doctype} {document}",
			message=frappe.get_traceback(),
		)
		send_bot_text_reply(
			service_url,
			conversation_id,
			_("Could not {0} {1}: {2}").format(action.lower() or "process", document, reason),
			settings,
		)
		return {"ok": False, "error": reason}

	send_bot_text_reply(service_url, conversation_id, result.get("message", ""), settings)

	try:
		config = frappe.get_doc(RULES_DOCTYPE, result.get("rule") or "")
		doc = frappe.get_doc(doctype, document)
		_sync_rule_cards(
			config,
			doc,
			result,
			settings,
			fallback_service_url=service_url,
			fallback_conversation_id=conversation_id,
		)
		notify_creator_of_decision(
			doc,
			action=result.get("action") or result.get("status") or "",
			action_by=result.get("action_by") or "",
			status=result.get("status") or "",
			settings=settings,
		)
	except Exception:
		frappe.log_error(
			title=f"Teams Rule Card Update Failed ({doctype} {document})",
			message=frappe.get_traceback(),
		)

	return result


def build_resolved_payload(config, doc, result: dict, settings) -> dict:
	"""Payload of the card *after* a decision (status + who decided)."""
	facts, tables = collect_card_body(doc, config)
	return {
		"event": "teams_notification_rule",
		"rule": config.name,
		"doctype": doc.doctype,
		"document": doc.name,
		"document_url": _document_url(doc, settings),
		"title": (config.get("card_title") or "").strip()
		or _("{0} Notification").format(doc.doctype),
		"workflow_state": str(doc.get("workflow_state") or "").strip(),
		"status": str(doc.get((config.get("status_field") or "status").strip()) or "").strip(),
		"trigger_value": result.get("status") or "",
		"condition_type": "",
		"approver_type": "",
		"docstatus": cint(doc.get("docstatus")),
		"custom_message": (config.get("custom_message") or "").strip(),
		"facts": facts,
		"tables": tables,
		"recipients": [],
		"print_formats": get_enabled_print_formats(doc.doctype),
		"print_url": get_print_url(doc.doctype, doc.name, settings) or None,
		"sent_on": str(now_datetime()),
		"decided": {
			"status": result.get("status") or "",
			"action_by": result.get("action_by") or "",
			"action_on": result.get("action_on") or "",
		},
	}


def _sync_rule_cards(
	config,
	doc,
	result: dict,
	settings,
	fallback_service_url: str = "",
	fallback_conversation_id: str = "",
) -> None:
	"""Replace every delivered card of this document with the resolved card."""
	try:
		if _use_builtin_card(config):
			# Always keep the tailored "powercard" design for built-in doctypes.
			# The decision may land in a workflow state that is not literally
			# "Approved"/"Rejected" (e.g. multi-level workflows), so do not gate
			# this on the status string.
			card = _build_builtin_rule_card(config, doc, settings, decided=result)
		else:
			card = build_rule_card(build_resolved_payload(config, doc, result, settings))
		logs = frappe.get_all(
			LOG_DOCTYPE,
			filters={
				"rule": config.name,
				"target_doctype": doc.doctype,
				"document_name": doc.name,
				"status": "Sent",
				"activity_id": ["!=", ""],
			},
			fields=["activity_id", "conversation_id", "service_url"],
		)
	except Exception:
		frappe.log_error(title="Teams Rule Card Sync Failed", message=frappe.get_traceback())
		return

	for log in logs:
		try:
			update_bot_adaptive_card(
				log.service_url or fallback_service_url,
				log.conversation_id or fallback_conversation_id,
				log.activity_id,
				card,
				settings,
			)
		except Exception:
			frappe.log_error(
				title=f"Teams Rule Card Update Failed ({doc.name})",
				message=frappe.get_traceback(),
			)


# --------------------------------------------------------------------------- #
# Manual test send
# --------------------------------------------------------------------------- #
@frappe.whitelist()
def send_test_notification(rule: str) -> dict:
	"""Send a test card per rule row for the given configuration."""
	config = frappe.get_doc(RULES_DOCTYPE, rule)
	if not frappe.has_permission(RULES_DOCTYPE, "write", config):
		frappe.throw(_("Not permitted to send test notifications."), frappe.PermissionError)

	settings = get_teams_settings()
	if not settings:
		frappe.throw(_("Enable Teams Integration in Teams Integration Settings first."))
	if not _is_approver_delivery_configured(settings):
		frappe.throw(_("Teams delivery is not configured (Bot App ID / Tenant ID or webhook)."))

	rows = config.get("rules") or []
	if not rows:
		frappe.throw(_("Add at least one rule row before sending a test."))

	sent: list[str] = []
	failed: list[str] = []

	for entry in rows:
		recipients = resolve_rule_recipients(entry)
		if not recipients:
			failed.append(f"Row {entry.idx}: no recipient resolved")
			continue

		payload = {
			"event": "teams_notification_rule_test",
			"rule": config.name,
			"doctype": config.target_doctype,
			"document": _("Test Notification"),
			"document_url": get_erpnext_base_url(settings).rstrip("/")
			+ "/app/"
			+ config.target_doctype.lower().replace(" ", "-"),
			"title": _("{0} (Test)").format(config.card_title or config.name),
			"workflow_state": entry.condition_value
			if entry.condition_type == "Workflow State"
			else "",
			"status": entry.condition_value if entry.condition_type == "Status" else "",
			"trigger_value": _trigger_value(entry),
			"condition_type": entry.condition_type,
			"approver_type": entry.approver_type,
			"docstatus": 0,
			"custom_message": (config.custom_message or "").strip(),
			"facts": [
				{"title": _("DocType"), "value": config.target_doctype},
				{"title": _("Condition"), "value": entry.condition_type},
				{"title": _("State / Value"), "value": entry.condition_value},
				{"title": _("Approver Type"), "value": entry.approver_type},
				{"title": _("Approver"), "value": entry.approver_value or "-"},
			],
			"recipients": [r["email"] for r in recipients],
			"sent_on": str(now_datetime()),
		}
		card = build_rule_card(payload)
		summary_text = f"Test: {config.name} (row {entry.idx})"

		if (settings.integration_mode or BOT_MODE) == BOT_MODE:
			for recipient in recipients:
				try:
					send_bot_adaptive_card(
						recipient["email"], card, settings, summary_text=summary_text
					)
					sent.append(recipient["email"])
				except Exception:
					failed.append(recipient["email"])
					frappe.log_error(
						title=f"Teams Rule Test Failed ({config.name})",
						message=frappe.get_traceback(),
					)
		else:
			webhook_url = (
				(config.get("webhook_url") or "").strip()
				or (settings.approver_webhook_url or "").strip()
			)
			try:
				post_to_power_automate(
					webhook_url,
					payload,
					timeout=cint(settings.request_timeout_seconds) or 15,
				)
				sent.extend(r["email"] for r in recipients)
			except Exception:
				failed.extend(r["email"] for r in recipients)
				frappe.log_error(
					title=f"Teams Rule Test Failed ({config.name})",
					message=frappe.get_traceback(),
				)

	return {"sent": sent, "failed": failed}
