# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

import io
import json
import re
import struct
import zipfile
import zlib
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import jwt
import requests

import frappe
from frappe import _
from frappe.utils import cint, flt, formatdate, get_fullname, now_datetime, strip_html_tags
from frappe.utils.password import get_decrypted_password

from teams_integration.integrations.power_automate import get_erpnext_base_url, get_teams_settings
from teams_integration.integrations.teams_print import add_print_action

BOT_OPENID_CONFIG_URL = "https://login.botframework.com/v1/.well-known/openidconfiguration"
BOT_ISSUER = "https://api.botframework.com"
DEFAULT_SERVICE_URL = "https://smba.trafficmanager.net/in/"
BOT_ENDPOINT_PATH = "/api/method/teams_integration.integrations.teams_bot.messages"


def _get_bot_secret() -> str:
	secret = get_decrypted_password(
		"Teams Integration Settings",
		"Teams Integration Settings",
		"bot_app_secret",
		raise_exception=False,
	)
	return (secret or frappe.conf.get("teams_bot_app_secret") or "").strip()


def _get_oauth_token(settings, scope: str, cache_prefix: str) -> str:
	app_id = (settings.bot_app_id or "").strip()
	tenant_id = (settings.bot_tenant_id or "").strip() or "botframework.com"
	app_secret = _get_bot_secret()

	if not app_id or not app_secret:
		frappe.throw(_("Bot App (Client) ID and Bot App Client Secret are required."))

	cache_key = f"{cache_prefix}:{tenant_id}:{app_id}"
	cached = frappe.cache.get_value(cache_key)
	if cached:
		return cached

	token_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
	resp = requests.post(
		token_url,
		data={
			"grant_type": "client_credentials",
			"client_id": app_id,
			"client_secret": app_secret,
			"scope": scope,
		},
		timeout=cint(settings.request_timeout_seconds) or 15,
	)
	if not (200 <= resp.status_code < 300):
		frappe.throw(
			_("Failed to obtain Microsoft OAuth token (HTTP {0}): {1}").format(
				resp.status_code, (resp.text or "")[:400]
			)
		)

	data = resp.json()
	access_token = data["access_token"]
	ttl = max(60, cint(data.get("expires_in", 3600)) - 120)
	frappe.cache.set_value(cache_key, access_token, expires_in_sec=ttl)
	return access_token


def get_bot_access_token(settings) -> str:
	return _get_oauth_token(settings, "https://api.botframework.com/.default", "teams_bot_token")


def get_graph_access_token(settings) -> str:
	return _get_oauth_token(settings, "https://graph.microsoft.com/.default", "teams_graph_token")


def lookup_aad_user(identifier: str, settings) -> dict[str, str] | None:
	"""Look up a Microsoft Entra user by email, UPN, or object ID using Microsoft Graph."""
	target = (identifier or "").strip()
	if not target:
		return None

	try:
		token = get_graph_access_token(settings)
	except Exception:
		return None

	headers = {"Authorization": f"Bearer {token}"}
	timeout = cint(settings.request_timeout_seconds) or 15
	select = "id,mail,userPrincipalName,displayName"

	resp = requests.get(
		f"https://graph.microsoft.com/v1.0/users/{quote(target)}?$select={select}",
		headers=headers,
		timeout=timeout,
	)
	if resp.status_code == 200:
		return resp.json()

	if "@" in target:
		safe_email = target.replace("'", "''")
		filter_expr = f"mail eq '{safe_email}' or userPrincipalName eq '{safe_email}'"
		search_resp = requests.get(
			f"https://graph.microsoft.com/v1.0/users?$filter={quote(filter_expr)}&$select={select}&$top=1",
			headers=headers,
			timeout=timeout,
		)
		if search_resp.status_code == 200:
			values = search_resp.json().get("value") or []
			if values:
				return values[0]

	return None


def install_teams_app_for_user(aad_object_id: str, settings) -> None:
	"""Proactively install the Teams Bot app for a user via Microsoft Graph if Catalog ID is configured."""
	catalog_id = (settings.teams_app_catalog_id or "").strip()
	if not catalog_id or not aad_object_id:
		return

	token = get_graph_access_token(settings)
	resp = requests.post(
		f"https://graph.microsoft.com/v1.0/users/{quote(aad_object_id)}/teamwork/installedApps",
		headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
		json={"teamsApp@odata.bind": f"https://graph.microsoft.com/v1.0/appCatalogs/teamsApps/{catalog_id}"},
		timeout=cint(settings.request_timeout_seconds) or 15,
	)
	# 409 Conflict means the app is already installed for this user.
	if resp.status_code not in (200, 201, 204, 409):
		frappe.log_error(
			title="Teams App Proactive Install Warning",
			message=f"User {aad_object_id}: HTTP {resp.status_code} - {resp.text[:500]}",
		)


def _find_mapping_by_email(email: str):
	normalized = (email or "").strip().lower()
	if not normalized:
		return None
	name = frappe.db.get_value("Teams User Mapping", {"email": normalized}, "name")
	if not name:
		user_name = frappe.db.get_value("User", {"email": normalized}, "name") or normalized
		name = frappe.db.get_value("Teams User Mapping", {"user": user_name}, "name")
	return frappe.get_doc("Teams User Mapping", name) if name else None


def _upsert_mapping(
	*,
	email: str | None = None,
	aad_object_id: str | None = None,
	teams_user_id: str | None = None,
	display_name: str | None = None,
	conversation_id: str | None = None,
	service_url: str | None = None,
	tenant_id: str | None = None,
):
	normalized_email = (email or "").strip().lower()
	existing_name = None
	if aad_object_id:
		existing_name = frappe.db.get_value("Teams User Mapping", {"aad_object_id": aad_object_id}, "name")
	if not existing_name and teams_user_id:
		existing_name = frappe.db.get_value("Teams User Mapping", {"teams_user_id": teams_user_id}, "name")
	if not existing_name and normalized_email:
		existing_name = frappe.db.get_value("Teams User Mapping", {"email": normalized_email}, "name")

	if existing_name:
		doc = frappe.get_doc("Teams User Mapping", existing_name)
	else:
		doc = frappe.new_doc("Teams User Mapping")

	if normalized_email:
		doc.email = normalized_email
	if aad_object_id:
		doc.aad_object_id = aad_object_id
	if teams_user_id:
		doc.teams_user_id = teams_user_id
	if display_name:
		doc.display_name = display_name
	if conversation_id:
		doc.conversation_id = conversation_id
	if service_url:
		doc.service_url = service_url.rstrip("/") + "/"
	if tenant_id:
		doc.tenant_id = tenant_id
	doc.last_seen_on = now_datetime()

	doc.save(ignore_permissions=True)
	return doc


def ensure_user_conversation(email: str, settings) -> tuple[str, str]:
	"""Resolve or create a 1-on-1 Teams Bot conversation for the given user email."""
	normalized_email = (email or "").strip().lower()
	if not normalized_email:
		frappe.throw(_("Recipient Microsoft Teams email is empty."))

	mapping = _find_mapping_by_email(normalized_email)
	if mapping and mapping.conversation_id and mapping.service_url:
		return mapping.service_url.rstrip("/") + "/", mapping.conversation_id

	aad_user = lookup_aad_user(normalized_email, settings)
	aad_id = (aad_user or {}).get("id") or (mapping.aad_object_id if mapping else "")
	teams_user_id = mapping.teams_user_id if mapping else ""
	display_name = (aad_user or {}).get("displayName") or (mapping.display_name if mapping else "")

	if aad_id and (settings.teams_app_catalog_id or "").strip():
		install_teams_app_for_user(aad_id, settings)

	member_id = teams_user_id or aad_id
	if not member_id:
		frappe.throw(
			_(
				"No Microsoft Teams chat mapping found for {0}. Have the user send 'hi' to the ERPNext Teams Bot once, or configure Microsoft Graph User.Read.All + Teams App Catalog ID."
			).format(email)
		)

	service_url = (
		(mapping.service_url if mapping else None)
		or (settings.bot_service_url or "").strip()
		or DEFAULT_SERVICE_URL
	)
	service_url = service_url.rstrip("/") + "/"
	tenant_id = (mapping.tenant_id if mapping else None) or (settings.bot_tenant_id or "").strip()
	app_id = (settings.bot_app_id or "").strip()

	token = get_bot_access_token(settings)
	body: dict[str, Any] = {
		"bot": {"id": f"28:{app_id}"},
		"isGroup": False,
		"members": [{"id": member_id}],
		"channelData": {"tenant": {"id": tenant_id}} if tenant_id else {},
	}
	if tenant_id:
		body["tenantId"] = tenant_id

	resp = requests.post(
		f"{service_url}v3/conversations",
		headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
		json=body,
		timeout=cint(settings.request_timeout_seconds) or 15,
	)
	if not (200 <= resp.status_code < 300):
		frappe.throw(
			_("Failed to open Microsoft Teams chat for {0} (HTTP {1}): {2}").format(
				email, resp.status_code, (resp.text or "")[:500]
			)
		)

	conversation_id = resp.json()["id"]
	_upsert_mapping(
		email=normalized_email,
		aad_object_id=aad_id,
		teams_user_id=teams_user_id,
		display_name=display_name,
		conversation_id=conversation_id,
		service_url=service_url,
		tenant_id=tenant_id,
	)
	return service_url, conversation_id


def send_bot_adaptive_card(email: str, card: dict, settings, summary_text: str = "") -> dict[str, str]:
	"""Send an Adaptive Card directly to a Microsoft Teams user's 1-on-1 bot chat."""
	service_url, conversation_id = ensure_user_conversation(email, settings)
	token = get_bot_access_token(settings)

	activity = {
		"type": "message",
		"summary": summary_text or "ERPNext Leave Notification",
		"attachments": [
			{
				"contentType": "application/vnd.microsoft.card.adaptive",
				"content": card,
			}
		],
	}

	resp = requests.post(
		f"{service_url}v3/conversations/{quote(conversation_id, safe='')}/activities",
		headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
		json=activity,
		timeout=cint(settings.request_timeout_seconds) or 15,
	)
	if not (200 <= resp.status_code < 300):
		frappe.throw(
			_("Teams Bot failed to send card to {0} (HTTP {1}): {2}").format(
				email, resp.status_code, (resp.text or "")[:500]
			)
		)

	return {
		"activity_id": resp.json().get("id", ""),
		"conversation_id": conversation_id,
		"service_url": service_url,
	}


def update_bot_adaptive_card(
	service_url: str,
	conversation_id: str,
	activity_id: str,
	card: dict,
	settings,
) -> None:
	"""Update an existing Teams Adaptive Card in-place so buttons are replaced with the final status."""
	if not (service_url and conversation_id and activity_id):
		return

	normalized_url = service_url.rstrip("/") + "/"
	token = get_bot_access_token(settings)
	activity = {
		"type": "message",
		"id": activity_id,
		"attachments": [
			{
				"contentType": "application/vnd.microsoft.card.adaptive",
				"content": card,
			}
		],
	}

	resp = requests.put(
		f"{normalized_url}v3/conversations/{quote(conversation_id, safe='')}/activities/{quote(activity_id, safe='')}",
		headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
		json=activity,
		timeout=cint(settings.request_timeout_seconds) or 15,
	)
	if not (200 <= resp.status_code < 300):
		frappe.log_error(
			title="Teams Card In-Place Update Warning",
			message=f"Activity {activity_id}: HTTP {resp.status_code} - {resp.text[:500]}",
		)


def send_bot_text_reply(service_url: str, conversation_id: str, text: str, settings) -> None:
	"""Send a plain text message in the Teams Bot conversation."""
	if not (service_url and conversation_id and text):
		return

	normalized_url = service_url.rstrip("/") + "/"
	token = get_bot_access_token(settings)
	url = f"{normalized_url}v3/conversations/{quote(conversation_id, safe='')}/activities"
	headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
	timeout = cint(settings.request_timeout_seconds) or 15

	resp = None
	for attempt in range(2):
		try:
			resp = requests.post(url, headers=headers, json={"type": "message", "text": text}, timeout=timeout)
			break
		except requests.exceptions.RequestException as exc:
			if attempt == 0:
				continue
			frappe.log_error(
				title="Teams Bot Text Reply Warning",
				message=f"Conversation {conversation_id}: {exc}",
			)
			return

	if resp is not None and not (200 <= resp.status_code < 300):
		frappe.log_error(
			title="Teams Bot Text Reply Warning",
			message=f"Conversation {conversation_id}: HTTP {resp.status_code} - {resp.text[:500]}",
		)


def send_bot_card_to_conversation(
	service_url: str, conversation_id: str, card: dict, settings, summary_text: str = ""
) -> None:
	"""Post an Adaptive Card into an existing 1-1 bot conversation (a reply)."""
	if not (service_url and conversation_id and card):
		return

	normalized_url = service_url.rstrip("/") + "/"
	token = get_bot_access_token(settings)
	activity = {
		"type": "message",
		"summary": summary_text or "ERPNext Notification",
		"attachments": [
			{
				"contentType": "application/vnd.microsoft.card.adaptive",
				"content": card,
			}
		],
	}

	resp = requests.post(
		f"{normalized_url}v3/conversations/{quote(conversation_id, safe='')}/activities",
		headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
		json=activity,
		timeout=cint(settings.request_timeout_seconds) or 15,
	)
	if not (200 <= resp.status_code < 300):
		frappe.throw(
			_("Teams Bot failed to post the card (HTTP {0}): {1}").format(
				resp.status_code, (resp.text or "")[:500]
			)
		)


def _build_kpi_strip(kpi_items: list[tuple[str, str]]) -> dict[str, Any]:
	kpi_styles = [("accent", "Accent"), ("good", "Good"), ("warning", "Warning")]
	return {
		"type": "ColumnSet",
		"spacing": "Medium",
		"columns": [
			{
				"type": "Column",
				"width": "stretch",
				"items": [
					{
						"type": "Container",
						"style": kpi_styles[idx % len(kpi_styles)][0],
						"items": [
							{
								"type": "TextBlock",
								"text": label,
								"size": "Small",
								"isSubtle": True,
								"wrap": True,
							},
							{
								"type": "TextBlock",
								"text": value,
								"weight": "Bolder",
								"size": "Medium",
								"color": kpi_styles[idx % len(kpi_styles)][1],
								"spacing": "None",
								"wrap": True,
							},
						],
					}
				],
			}
			for idx, (label, value) in enumerate(kpi_items)
		],
	}


def _build_adaptive_card(
	*,
	title: str,
	subtitle: str,
	color: str,
	facts: list[dict[str, str]],
	actions: list[dict[str, Any]],
	header_style: str = "accent",
	badge_text: str = "",
	kpi_items: list[tuple[str, str]] | None = None,
	extra_body: list[dict[str, Any]] | None = None,
	version: str = "1.4",
	print_document: tuple[str, str] | None = None,
) -> dict[str, Any]:
	# Cards that belong to a document get a Print action (enabled print formats).
	if print_document:
		actions = add_print_action(actions, print_document[0], print_document[1])

	header_columns: list[dict[str, Any]] = [
		{
			"type": "Column",
			"width": "stretch",
			"items": [
				{
					"type": "TextBlock",
					"text": title,
					"weight": "Bolder",
					"size": "Medium",
					"color": color,
					"wrap": True,
				},
				{
					"type": "TextBlock",
					"text": subtitle,
					"isSubtle": True,
					"spacing": "None",
					"wrap": True,
				},
			],
		}
	]
	if badge_text:
		header_columns.append(
			{
				"type": "Column",
				"width": "auto",
				"verticalContentAlignment": "Center",
				"items": [
					{
						"type": "TextBlock",
						"text": badge_text,
						"weight": "Bolder",
						"size": "Medium",
						"color": color,
						"horizontalAlignment": "Right",
					}
				],
			}
		)

	body: list[dict[str, Any]] = [
		{
			"type": "Container",
			"style": header_style,
			"bleed": True,
			"items": [{"type": "ColumnSet", "columns": header_columns}],
		}
	]
	if kpi_items:
		body.append(_build_kpi_strip(kpi_items))
	if facts:
		body.append({"type": "FactSet", "separator": True, "spacing": "Medium", "facts": facts})
	if extra_body:
		body.extend(extra_body)

	return {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": version,
		"msteams": {"width": "Full"},
		"body": body,
		"actions": actions,
	}


def _cost_center_input_elements(context: dict[str, Any] | None) -> list[dict[str, Any]]:
	"""Adaptive Card input(s) asking the final approver for Cost Center(s).

	Documents with child rows (e.g. Expense Claim) get one required picker per
	row; other documents get a single document-level picker.
	"""
	context = context or {}
	options = context.get("options") or []
	if not options:
		return []

	choices = [
		{"title": option.get("title") or option.get("value"), "value": option.get("value")}
		for option in options
	]
	base = {
		"type": "Input.ChoiceSet",
		"isRequired": bool(context.get("required", True)),
		"style": "compact",
		"placeholder": "Select Cost Center",
		"errorMessage": "Cost Center is required.",
		"choices": choices,
	}
	rows = context.get("rows") or []
	if rows:
		return [
			{
				**base,
				"id": row.get("fieldname") or f"cost_center_row_{idx}",
				"label": row.get("label") or context.get("title") or "Cost Center",
				"value": (row.get("default") or "").strip(),
			}
			for idx, row in enumerate(rows, start=1)
		]

	return [
		{
			**base,
			"id": context.get("fieldname") or "cost_center",
			"label": context.get("title") or "Cost Center",
			"value": (context.get("default") or "").strip(),
		}
	]


def _build_approval_card_actions(
	*,
	approve_data: dict[str, Any],
	reject_data: dict[str, Any],
	reject_placeholder: str,
	open_url: str,
) -> list[dict[str, Any]]:
	return [
		{
			"type": "Action.Submit",
			"title": "Approve",
			"style": "positive",
			"data": approve_data,
		},
		{
			"type": "Action.ShowCard",
			"title": "Reject",
			"style": "destructive",
			"card": {
				"type": "AdaptiveCard",
				"body": [
					{
						"type": "Input.Text",
						"id": "rejection_reason",
						"label": "Rejection Reason",
						"placeholder": reject_placeholder,
						"isMultiline": True,
					}
				],
				"actions": [
					{
						"type": "Action.Submit",
						"title": "Confirm Reject",
						"style": "destructive",
						"data": reject_data,
					}
				],
			},
		},
		{
			"type": "Action.OpenUrl",
			"title": "Open in ERPNext",
			"url": open_url,
		},
	]


def _get_leave_team_impact(payload: dict[str, Any]) -> tuple[str, str]:
	"""Compute designation/department subtitle and Team Impact summary for a Leave Application."""
	employee_id = payload.get("employee")
	dept = payload.get("department") or "-"
	designation = payload.get("designation") or ""
	if employee_id and not designation:
		emp_info = frappe.db.get_value("Employee", employee_id, ["designation", "department"], as_dict=True)
		if emp_info:
			designation = emp_info.get("designation") or ""
			dept = emp_info.get("department") or dept

	role_line = f"{designation} | {dept}" if designation else dept

	impact_text = "No other team members on leave."
	from_dt = payload.get("from_date")
	to_dt = payload.get("to_date")
	if dept and dept != "-" and from_dt and to_dt:
		total_team = frappe.db.count("Employee", {"department": dept, "status": "Active"}) or 0
		overlapping = frappe.db.count(
			"Leave Application",
			{
				"department": dept,
				"name": ["!=", payload.get("leave_application")],
				"status": ["in", ["Approved", "Open"]],
				"docstatus": ["<", 2],
				"from_date": ["<=", to_dt],
				"to_date": [">=", from_dt],
			},
		) or 0
		if total_team > 0:
			expected_avail = max(round(((total_team - overlapping - 1) / total_team) * 100), 0)
			impact_text = f"{overlapping} other team member(s) on leave • Expected availability: {expected_avail}%"
		elif overlapping:
			impact_text = f"{overlapping} other team member(s) on leave."

	return role_line, impact_text


def build_leave_approval_card(payload: dict[str, Any], *, decision: dict[str, Any] | None = None) -> dict[str, Any]:
	"""Build an Adaptive Card v1.4 for Leave Approval with Approve, Reject Reason, and Team Impact."""
	leave_name = payload["leave_application"]
	role_line, impact_text = _get_leave_team_impact(payload)
	approver_name = payload.get("leave_approver_name") or payload.get("leave_approver") or "-"
	facts = [
		{"title": "Employee:", "value": f"{payload['employee_name']} ({payload['employee']})"},
		{"title": "Leave Type:", "value": payload["leave_type"]},
		{"title": "Duration:", "value": f"{payload['from_date_formatted']} – {payload['to_date_formatted']}"},
		{"title": "Reason:", "value": payload["reason"]},
		{"title": "Reporting Manager:", "value": approver_name},
		{"title": "Team Impact:", "value": impact_text},
	]
	approve_data = {**(decision or {}), "action": "Approve"} if decision else {"action": "Approve", "leave_application": leave_name}
	reject_data = {**(decision or {}), "action": "Reject"} if decision else {"action": "Reject", "leave_application": leave_name}
	actions = _build_approval_card_actions(
		approve_data=approve_data,
		reject_data=reject_data,
		reject_placeholder="Enter reason for rejecting this leave request...",
		open_url=payload["leave_application_url"],
	)
	leave_balance = flt(payload.get("leave_balance"))
	if not leave_balance and payload.get("employee") and payload.get("leave_type"):
		try:
			from hrms.hr.doctype.leave_application.leave_application import get_leave_balance_on

			as_of = payload.get("from_date") or frappe.utils.nowdate()
			leave_balance = flt(get_leave_balance_on(payload["employee"], payload["leave_type"], as_of))
		except Exception:
			pass

	return _build_adaptive_card(
		title="Leave Approval Request",
		subtitle=f"{payload['employee_name']} • {role_line}",
		color="Accent",
		header_style="accent",
		badge_text=f"{payload['total_leave_days']} Days",
		kpi_items=[
			("From Date", payload["from_date_formatted"]),
			("To Date", payload["to_date_formatted"]),
			("Available Balance", f"{leave_balance:g}"),
		],
		facts=facts,
		actions=actions,
		print_document=("Leave Application", leave_name),
	)


def build_leave_resolved_card(doc, settings) -> dict[str, Any]:
	"""Build an Adaptive Card replacing Approve/Reject buttons with the recorded decision."""
	base_url = get_erpnext_base_url(settings)
	status = doc.status
	color = "Good" if status == "Approved" else "Attention"
	header_style = "good" if status == "Approved" else "attention"
	action_by = doc.get("custom_teams_action_by") or doc.modified_by or ""
	action_by_name = get_fullname(action_by) if action_by else "-"
	reason = (doc.get("custom_teams_rejection_reason") or "").strip()

	facts = [
		{"title": "Employee:", "value": f"{doc.employee_name or doc.employee} ({doc.employee})"},
		{"title": "Leave Type:", "value": doc.leave_type},
		{"title": "Reviewed By:", "value": action_by_name},
	]
	if reason:
		facts.append({"title": "Rejection Reason:", "value": reason})

	return _build_adaptive_card(
		title=f"Leave Application {status}",
		subtitle=f"Leave Application: {doc.name}",
		color=color,
		header_style=header_style,
		badge_text=status,
		kpi_items=[
			("From Date", formatdate(doc.from_date, "dd-MMM-yyyy")),
			("To Date", formatdate(doc.to_date, "dd-MMM-yyyy")),
			("Total Days", str(flt(doc.total_leave_days))),
		],
		facts=facts,
		actions=[
			{
				"type": "Action.OpenUrl",
				"title": "Open in ERPNext",
				"url": f"{base_url}/app/leave-application/{doc.name}",
			}
		],
		print_document=("Leave Application", doc.name),
	)


def build_employee_status_card(payload: dict[str, Any]) -> dict[str, Any]:
	"""Build an Adaptive Card notifying an employee that their Leave Application was Approved or Rejected."""
	status = payload["status"]
	color = "Good" if status == "Approved" else "Attention"
	header_style = "good" if status == "Approved" else "attention"
	facts = [
		{"title": "Employee:", "value": f"{payload['employee_name']} ({payload['employee']})"},
		{"title": "Leave Type:", "value": payload["leave_type"]},
		{"title": "Reviewed By:", "value": payload.get("leave_approver_name") or payload.get("action_by") or "-"},
	]
	if payload.get("rejection_reason"):
		facts.append({"title": "Rejection Reason:", "value": payload["rejection_reason"]})

	return _build_adaptive_card(
		title=f"Your Leave Application is {status}",
		subtitle=f"Leave Application: {payload['leave_application']}",
		color=color,
		header_style=header_style,
		badge_text=status,
		kpi_items=[
			("From Date", payload["from_date_formatted"]),
			("To Date", payload["to_date_formatted"]),
			("Total Days", str(payload["total_leave_days"])),
		],
		facts=facts,
		actions=[
			{
				"type": "Action.OpenUrl",
				"title": "View in ERPNext",
				"url": payload["leave_application_url"],
			}
		],
		print_document=("Leave Application", payload["leave_application"]),
	)


def _clean_expense_description(raw: str | None, max_len: int = 120) -> str:
	text = re.sub(r"\s+", " ", strip_html_tags(raw or "")).strip()
	if not text:
		return "-"
	return (text[: max_len - 3] + "...") if len(text) > max_len else text


def extract_expense_items(doc, base_url: str = "", limit: int = 15) -> list[dict[str, Any]]:
	"""Extract Expenses child-table rows for Adaptive Card tables and webhook payloads."""
	clean_base = (base_url or "").strip().rstrip("/")
	items: list[dict[str, Any]] = []
	for row in (doc.get("expenses") or [])[:limit]:
		exp_date = getattr(row, "expense_date", None)
		attach = (getattr(row, "custom_attach", None) or "").strip()
		if attach.startswith(("http://", "https://")):
			attach_url = attach
		elif attach.startswith("/"):
			attach_url = f"{clean_base}{attach}" if clean_base else attach
		elif attach:
			attach_url = f"{clean_base}/{attach}" if clean_base else attach
		else:
			attach_url = ""
		if attach_url:
			attach_url = attach_url.replace(" ", "%20")

		items.append(
			{
				"expense_date": str(exp_date) if exp_date else "",
				"expense_date_formatted": formatdate(exp_date, "dd-MMM-yyyy") if exp_date else "-",
				"expense_type": (getattr(row, "expense_type", None) or "").strip() or "-",
				"cost_center": (
					getattr(row, "cost_center", None) or getattr(doc, "cost_center", None) or ""
				).strip(),
				"custom_attach": attach,
				"custom_attach_url": attach_url,
				"description": _clean_expense_description(getattr(row, "description", None)),
				"amount": flt(getattr(row, "amount", 0)),
				"sanctioned_amount": flt(getattr(row, "sanctioned_amount", 0)),
			}
		)
	return items


def _table_cell(text: str, *, bold: bool = False, align: str = "Left") -> dict[str, Any]:
	block: dict[str, Any] = {
		"type": "TextBlock",
		"text": text,
		"size": "Small",
		"wrap": True,
	}
	if bold:
		block["weight"] = "Bolder"
	if align != "Left":
		block["horizontalAlignment"] = align
	return {"type": "TableCell", "items": [block]}


def _build_expense_items_table(
	items: list[dict[str, Any]],
	*,
	currency: str = "",
	total_count: int | None = None,
) -> list[dict[str, Any]]:
	if not items:
		return []

	headers = ["Date", "Type", "Cost Center", "Attach", "Description", "Amount"]
	rows: list[dict[str, Any]] = [
		{
			"type": "TableRow",
			"style": "accent",
			"cells": [
				_table_cell(h, bold=True, align="Right" if h == "Amount" else "Left")
				for h in headers
			],
		}
	]

	prefix = f"{currency} " if currency else ""
	for item in items:
		attach_url = (item.get("custom_attach_url") or "").strip()
		attach_text = f"[View]({attach_url})" if attach_url else "-"
		rows.append(
			{
				"type": "TableRow",
				"cells": [
					_table_cell(item.get("expense_date_formatted") or "-"),
					_table_cell(item.get("expense_type") or "-"),
					_table_cell(item.get("cost_center") or "-"),
					_table_cell(attach_text),
					_table_cell(item.get("description") or "-"),
					_table_cell(f"{prefix}{flt(item.get('amount'))}", align="Right"),
				],
			}
		)

	elements: list[dict[str, Any]] = [
		{
			"type": "TextBlock",
			"text": "Expenses",
			"weight": "Bolder",
			"size": "Small",
			"separator": True,
			"spacing": "Medium",
		},
		{
			"type": "Table",
			"firstRowAsHeader": True,
			"showGridLines": True,
			"gridStyle": "accent",
			"columns": [
				{"width": 2},
				{"width": 2},
				{"width": 2},
				{"width": 1},
				{"width": 3},
				{"width": 2},
			],
			"rows": rows,
		},
	]
	if total_count and total_count > len(items):
		elements.append(
			{
				"type": "TextBlock",
				"text": f"Showing first {len(items)} of {total_count} expense items. Open in ERPNext to view all.",
				"isSubtle": True,
				"size": "Small",
				"wrap": True,
			}
		)
	return elements


def build_expense_claim_approval_card(payload: dict[str, Any], *, decision: dict[str, Any] | None = None) -> dict[str, Any]:
	"""Build an Adaptive Card v1.5 for Expense Claim approval with Expenses Table and Approve/Reject actions."""
	claim_name = payload["expense_claim"]
	currency = payload.get("currency") or ""
	prefix = f"{currency} " if currency else ""
	dept = payload.get("department") or "-"
	facts = [
		{"title": "Employee:", "value": f"{payload['employee_name']} ({payload['employee']})"},
		{"title": "Posting Date:", "value": payload["posting_date_formatted"]},
	]
	expense_table = _build_expense_items_table(
		payload.get("expense_items") or [],
		currency=currency,
		total_count=payload.get("expense_items_total_count"),
	)
	if not expense_table:
		facts.append({"title": "Expenses:", "value": payload.get("expense_items_summary") or "-"})

	approve_data = {**(decision or {}), "action": "Approve"} if decision else {"action": "Approve", "doctype": "Expense Claim", "expense_claim": claim_name}
	reject_data = {**(decision or {}), "action": "Reject"} if decision else {"action": "Reject", "doctype": "Expense Claim", "expense_claim": claim_name}
	actions = _build_approval_card_actions(
		approve_data=approve_data,
		reject_data=reject_data,
		reject_placeholder="Enter reason for rejecting this expense claim...",
		open_url=payload["expense_claim_url"],
	)
	cost_center_elements = (
		_cost_center_input_elements(payload.get("cost_center")) if decision else []
	)
	extra_body = [*(expense_table or []), *cost_center_elements]
	return _build_adaptive_card(
		title="New Expense Claim Approval Request",
		subtitle=f"{claim_name} • {dept}",
		color="Accent",
		header_style="accent",
		badge_text=f"{prefix}{payload['grand_total']}",
		kpi_items=[
			("Claimed", f"{prefix}{payload['total_claimed_amount']}"),
			("Sanctioned", f"{prefix}{payload['total_sanctioned_amount']}"),
			("Grand Total", f"{prefix}{payload['grand_total']}"),
		],
		facts=facts,
		extra_body=extra_body or None,
		actions=actions,
		version="1.5" if expense_table else "1.4",
		print_document=("Expense Claim", claim_name),
	)


def _format_doc_expense_summary(doc, limit: int = 5) -> str:
	rows = doc.get("expenses") or []
	if not rows:
		return "-"
	parts = [f"{r.expense_type} ({flt(r.amount)})" for r in rows[:limit] if getattr(r, "expense_type", None)]
	if len(rows) > limit:
		parts.append(f"+{len(rows) - limit} more")
	return ", ".join(parts) or "-"


def build_expense_claim_resolved_card(doc, settings) -> dict[str, Any]:
	"""Build an Adaptive Card replacing Approve/Reject buttons with the recorded Expense Claim decision."""
	base_url = get_erpnext_base_url(settings)
	decision = doc.approval_status or doc.status
	color = "Good" if decision == "Approved" else "Attention"
	header_style = "good" if decision == "Approved" else "attention"
	action_by = doc.get("custom_teams_action_by") or doc.modified_by or ""
	action_by_name = get_fullname(action_by) if action_by else "-"
	reason = (doc.get("custom_teams_rejection_reason") or "").strip()
	currency = (
		frappe.get_cached_value("Company", doc.company, "default_currency") if getattr(doc, "company", None) else ""
	) or ""
	prefix = f"{currency} " if currency else ""

	facts = [
		{"title": "Employee:", "value": f"{doc.employee_name or doc.employee} ({doc.employee})"},
		{"title": "Posting Date:", "value": formatdate(doc.posting_date, "dd-MMM-yyyy")},
		{"title": "Reviewed By:", "value": action_by_name},
	]
	if reason:
		facts.append({"title": "Rejection Reason:", "value": reason})
	if (doc.get("cost_center") or "").strip():
		facts.append({"title": "Cost Center:", "value": doc.cost_center})

	all_rows = doc.get("expenses") or []
	expense_table = _build_expense_items_table(
		extract_expense_items(doc, base_url),
		currency=currency,
		total_count=len(all_rows),
	)
	if not expense_table:
		facts.append({"title": "Expenses:", "value": _format_doc_expense_summary(doc)})

	return _build_adaptive_card(
		title=f"Expense Claim {decision}",
		subtitle=f"Expense Claim: {doc.name}",
		color=color,
		header_style=header_style,
		badge_text=decision,
		kpi_items=[
			("Claimed", f"{prefix}{flt(doc.total_claimed_amount)}"),
			("Sanctioned", f"{prefix}{flt(doc.total_sanctioned_amount)}"),
			("Grand Total", f"{prefix}{flt(doc.grand_total)}"),
		],
		facts=facts,
		extra_body=expense_table,
		actions=[
			{
				"type": "Action.OpenUrl",
				"title": "Open in ERPNext",
				"url": f"{base_url}/app/expense-claim/{doc.name}",
			}
		],
		version="1.5" if expense_table else "1.4",
		print_document=("Expense Claim", doc.name),
	)


def build_expense_claim_employee_status_card(payload: dict[str, Any]) -> dict[str, Any]:
	"""Build an Adaptive Card notifying an employee that their Expense Claim was Approved or Rejected."""
	decision = payload["approval_status"]
	color = "Good" if decision == "Approved" else "Attention"
	header_style = "good" if decision == "Approved" else "attention"
	currency = payload.get("currency") or ""
	prefix = f"{currency} " if currency else ""
	facts = [
		{"title": "Employee:", "value": f"{payload['employee_name']} ({payload['employee']})"},
		{"title": "Posting Date:", "value": payload["posting_date_formatted"]},
		{"title": "Reviewed By:", "value": payload.get("expense_approver_name") or payload.get("action_by") or "-"},
	]
	if payload.get("rejection_reason"):
		facts.append({"title": "Rejection Reason:", "value": payload["rejection_reason"]})

	expense_table = _build_expense_items_table(
		payload.get("expense_items") or [],
		currency=currency,
		total_count=payload.get("expense_items_total_count"),
	)
	if not expense_table:
		facts.append({"title": "Expenses:", "value": payload.get("expense_items_summary") or "-"})

	return _build_adaptive_card(
		title=f"Your Expense Claim is {decision}",
		subtitle=f"Expense Claim: {payload['expense_claim']}",
		color=color,
		header_style=header_style,
		badge_text=decision,
		kpi_items=[
			("Claimed", f"{prefix}{payload['total_claimed_amount']}"),
			("Sanctioned", f"{prefix}{payload['total_sanctioned_amount']}"),
			("Grand Total", f"{prefix}{payload['grand_total']}"),
		],
		facts=facts,
		extra_body=expense_table,
		actions=[
			{
				"type": "Action.OpenUrl",
				"title": "View in ERPNext",
				"url": payload["expense_claim_url"],
			}
		],
		version="1.5" if expense_table else "1.4",
		print_document=("Expense Claim", payload["expense_claim"]),
	)


def _format_card_time(value) -> str:
	"""Render a Time field value (time, timedelta or string) as HH:MM for Adaptive Cards."""
	if not value:
		return "-"
	if hasattr(value, "total_seconds"):  # MariaDB returns TIME as timedelta
		seconds = int(value.total_seconds()) % 86400
		return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}"
	if hasattr(value, "strftime"):
		return value.strftime("%H:%M")
	return str(value)[:5] or "-"


def build_attendance_regularization_approval_card(payload: dict[str, Any], *, decision: dict[str, Any] | None = None) -> dict[str, Any]:
	"""Build an Adaptive Card for Attendance Regularization approval by the Employee's Project Manager."""
	reg_name = payload["attendance_regularization"]
	attendance_status = payload.get("attendance_status") or "-"
	reason = payload.get("reason") or "No reason provided"
	facts = [
		{"title": "Employee:", "value": f"{payload['employee_name']} ({payload['employee']})"},
		{"title": "In Time:", "value": payload.get("in_time") or "-"},
		{"title": "Out Time:", "value": payload.get("out_time") or "-"},
		{"title": "Reason:", "value": reason},
	]
	approve_data = {**(decision or {}), "action": "Approve"} if decision else {"action": "Approve", "attendance_regularization": reg_name}
	reject_data = {**(decision or {}), "action": "Reject"} if decision else {"action": "Reject", "attendance_regularization": reg_name}
	actions = _build_approval_card_actions(
		approve_data=approve_data,
		reject_data=reject_data,
		reject_placeholder="Enter reason for rejecting this regularization...",
		open_url=payload["attendance_regularization_url"],
	)
	return _build_adaptive_card(
		title="New Attendance Regularization Request",
		subtitle=f"{reg_name} • {payload.get('department') or payload.get('attendance_type') or 'Attendance'}",
		color="Accent",
		header_style="accent",
		badge_text=attendance_status,
		kpi_items=[
			("From Date", payload.get("from_date_formatted") or "-"),
			("Date", payload.get("date_formatted") or "-"),
			("Attendance Status", attendance_status),
		],
		facts=facts,
		actions=actions,
		print_document=("Attendance Regularization", reg_name),
	)


def build_attendance_regularization_resolved_card(doc, settings) -> dict[str, Any]:
	"""Build an Adaptive Card replacing Approve/Reject with the recorded Attendance Regularization state."""
	base_url = get_erpnext_base_url(settings)
	state = (doc.get("workflow_state") or "").strip() or "-"
	approved = state in ("Manager Approved", "Approved By HR")
	pending = state in ("Pending Manager Approval", "Pending For HR Approval")
	color = "Good" if approved else ("Accent" if pending else "Attention")
	header_style = "good" if approved else ("accent" if pending else "attention")
	action_by = doc.get("custom_teams_action_by") or doc.modified_by or ""
	action_by_name = get_fullname(action_by) if action_by else "-"
	reason = (doc.get("custom_teams_rejection_reason") or "").strip()

	facts = [
		{"title": "Employee:", "value": f"{doc.employee_name or doc.employee} ({doc.employee})"},
		{"title": "In Time:", "value": _format_card_time(doc.in_time)},
		{"title": "Out Time:", "value": _format_card_time(doc.out_time)},
		{"title": "Reviewed By:", "value": action_by_name},
	]
	if reason:
		facts.append({"title": "Rejection Reason:", "value": reason})

	return _build_adaptive_card(
		title=f"Attendance Regularization {state}",
		subtitle=f"Attendance Regularization: {doc.name}",
		color=color,
		header_style=header_style,
		badge_text=state,
		kpi_items=[
			("From Date", formatdate(doc.from_date, "dd-MMM-yyyy") if doc.from_date else "-"),
			("Date", formatdate(doc.date, "dd-MMM-yyyy") if doc.date else "-"),
			("Attendance Status", doc.attendance_status or "-"),
		],
		facts=facts,
		actions=[
			{
				"type": "Action.OpenUrl",
				"title": "Open in ERPNext",
				"url": f"{base_url}/app/attendance-regularization/{doc.name}",
			}
		],
		print_document=("Attendance Regularization", doc.name),
	)


def _get_botframework_jwks() -> dict[str, Any]:
	cache_key = "teams_botframework_jwks"
	cached = frappe.cache.get_value(cache_key)
	if cached:
		return cached

	openid = requests.get(BOT_OPENID_CONFIG_URL, timeout=10).json()
	jwks = requests.get(openid["jwks_uri"], timeout=10).json()
	frappe.cache.set_value(cache_key, jwks, expires_in_sec=43200)
	return jwks


def verify_bot_jwt_token(auth_header: str, settings, activity_service_url: str = "") -> dict[str, Any]:
	"""Verify an incoming Microsoft Bot Framework Bearer JWT against Microsoft's JWKS keys."""
	if not auth_header or not auth_header.lower().startswith("bearer "):
		frappe.throw(_("Missing Microsoft Bot Framework Bearer token."), frappe.AuthenticationError)

	token = auth_header.split(" ", 1)[1].strip()
	unverified_header = jwt.get_unverified_header(token)
	kid = unverified_header.get("kid")
	jwks = _get_botframework_jwks()

	matching_key = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
	if not matching_key:
		frappe.cache.delete_value("teams_botframework_jwks")
		jwks = _get_botframework_jwks()
		matching_key = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)

	if not matching_key:
		frappe.throw(_("Unable to match Microsoft Bot Framework signing key."), frappe.AuthenticationError)

	public_key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(matching_key))
	claims = jwt.decode(
		token,
		key=public_key,
		algorithms=["RS256"],
		audience=(settings.bot_app_id or "").strip(),
		issuer=BOT_ISSUER,
	)

	claim_service_url = (claims.get("serviceurl") or "").strip().rstrip("/")
	if claim_service_url and activity_service_url:
		if claim_service_url.lower() != activity_service_url.strip().rstrip("/").lower():
			frappe.throw(_("Bot JWT serviceurl mismatch."), frappe.AuthenticationError)

	return claims


def validate_bot_auth_hook() -> None:
	"""Validate Microsoft Bot Framework Bearer JWT before Frappe's OAuth check rejects it."""
	req = getattr(frappe.local, "request", None)
	if not req or (req.path or "").rstrip("/") != BOT_ENDPOINT_PATH:
		return
	if (req.method or "").upper() != "POST":
		return

	auth_header = frappe.get_request_header("Authorization") or ""
	if not auth_header.lower().startswith("bearer "):
		return

	settings = get_teams_settings()
	if not settings or settings.integration_mode != "Direct Microsoft Teams Bot":
		return

	if cint(settings.verify_bot_jwt):
		raw_body = req.get_data(as_text=True) or "{}"
		try:
			activity = json.loads(raw_body)
		except Exception:
			activity = {}
		service_url = (activity.get("serviceUrl") or "").strip()
		try:
			claims = verify_bot_jwt_token(auth_header, settings, activity_service_url=service_url)
		except Exception as exc:
			frappe.log_error(
				title="Teams Bot JWT Auth Failed",
				message=f"{exc}\n\n{frappe.get_traceback()}",
			)
			raise frappe.AuthenticationError(_("Invalid Microsoft Bot Framework token: {0}").format(exc))
		frappe.local.teams_bot_jwt_claims = claims
		frappe.local.teams_bot_jwt_verified = True
	else:
		frappe.local.teams_bot_jwt_verified = True

	form_dict = frappe.local.form_dict
	frappe.set_user("Administrator")
	frappe.local.form_dict = form_dict


@frappe.whitelist(allow_guest=True, methods=["POST"])
def messages():
	"""Microsoft Teams Bot Framework messaging endpoint (receives chats, installs, and card clicks)."""
	settings = get_teams_settings()
	if not settings or settings.integration_mode != "Direct Microsoft Teams Bot":
		frappe.throw(_("Direct Microsoft Teams Bot mode is not enabled."), frappe.ValidationError)

	raw_body = frappe.request.get_data(as_text=True) if getattr(frappe.local, "request", None) else "{}"
	activity = json.loads(raw_body or "{}")
	service_url = (activity.get("serviceUrl") or "").strip()

	if cint(settings.verify_bot_jwt) and not getattr(frappe.local, "teams_bot_jwt_verified", False):
		auth_header = frappe.get_request_header("Authorization") or ""
		try:
			verify_bot_jwt_token(auth_header, settings, activity_service_url=service_url)
		except frappe.AuthenticationError:
			raise
		except Exception as exc:
			frappe.throw(_("Invalid Microsoft Bot Framework token: {0}").format(exc), frappe.AuthenticationError)

	configured_tenant = (settings.bot_tenant_id or "").strip().lower()
	activity_tenant = ((activity.get("conversation") or {}).get("tenantId") or "").strip().lower()
	if configured_tenant and configured_tenant != "botframework.com" and activity_tenant:
		if activity_tenant != configured_tenant:
			frappe.throw(_("Unauthorized Microsoft tenant."), frappe.PermissionError)

	return _handle_bot_activity(activity, settings)


def _handle_bot_activity(activity: dict[str, Any], settings) -> dict[str, Any]:
	sender = activity.get("from") or {}
	conversation = activity.get("conversation") or {}
	service_url = (activity.get("serviceUrl") or "").strip()
	conversation_id = (conversation.get("id") or "").strip()
	tenant_id = (conversation.get("tenantId") or "").strip()
	aad_object_id = (sender.get("aadObjectId") or "").strip()
	teams_user_id = (sender.get("id") or "").strip()
	display_name = (sender.get("name") or "").strip()

	resolved_email = _resolve_sender_email(sender, settings)

	text = (activity.get("text") or "").strip()
	if not resolved_email and text.lower().startswith("link ") and "@" in text:
		resolved_email = text.split(" ", 1)[1].strip().lower()

	if teams_user_id or aad_object_id:
		_upsert_mapping(
			email=resolved_email,
			aad_object_id=aad_object_id,
			teams_user_id=teams_user_id,
			display_name=display_name,
			conversation_id=conversation_id,
			service_url=service_url,
			tenant_id=tenant_id,
		)

	value = activity.get("value")
	if isinstance(value, dict) and value.get("action"):
		if value.get("event") == "teams_print_format":
			from teams_integration.integrations.teams_print import handle_print_card_action

			return handle_print_card_action(
				value=value,
				responder_email=resolved_email,
				service_url=service_url,
				conversation_id=conversation_id,
				settings=settings,
			)
		if value.get("event") == "teams_rule_decision":
			from teams_integration.integrations.dynamic_notification import handle_rule_card_action

			return handle_rule_card_action(
				value=value,
				responder_email=resolved_email,
				service_url=service_url,
				conversation_id=conversation_id,
				settings=settings,
			)
		if (value.get("attendance_regularization") or value.get("doctype") == "Attendance Regularization") and value.get("action") != "open_pending_approval":
			return _handle_card_action(
				activity=activity,
				value=value,
				responder_email=resolved_email,
				service_url=service_url,
				conversation_id=conversation_id,
				settings=settings,
				doctype="Attendance Regularization",
			)
		if (value.get("expense_claim") or value.get("doctype") == "Expense Claim") and value.get("action") != "open_pending_approval":
			return _handle_card_action(
				activity=activity,
				value=value,
				responder_email=resolved_email,
				service_url=service_url,
				conversation_id=conversation_id,
				settings=settings,
				doctype="Expense Claim",
			)
		if value.get("leave_application"):
			return _handle_card_action(
				activity=activity,
				value=value,
				responder_email=resolved_email,
				service_url=service_url,
				conversation_id=conversation_id,
				settings=settings,
				doctype="Leave Application",
			)

	if isinstance(value, dict) and value.get("action") in (
		"quick_query",
		"open_pending_approval",
		"submit_leave_request",
		"submit_attendance_regularization",
		"submit_expense_claim",
		"daily_summary_present",
		"daily_summary_birthdays",
		"daily_summary_birthday_wish",
	):
		if not resolved_email:
			send_bot_text_reply(
				service_url,
				conversation_id,
				"Could not identify your email. Reply with: link your.email@company.com",
				settings,
			)
			return {"ok": True}
		from teams_integration.integrations.teams_assistant import (
			handle_daily_summary_action,
			handle_open_pending_approval,
			handle_quick_query,
			handle_submit_attendance_regularization,
			handle_submit_expense_claim,
			handle_submit_leave_request,
		)

		if value.get("action") == "quick_query":
			handle_quick_query(
				query=value.get("query") or "",
				resolved_email=resolved_email,
				service_url=service_url,
				conversation_id=conversation_id,
				settings=settings,
				sender=sender,
			)
		elif value.get("action") == "open_pending_approval":
			handle_open_pending_approval(
				value=value,
				resolved_email=resolved_email,
				service_url=service_url,
				conversation_id=conversation_id,
				settings=settings,
			)
		elif value.get("action") in (
			"daily_summary_present",
			"daily_summary_birthdays",
			"daily_summary_birthday_wish",
		):
			handle_daily_summary_action(
				value=value,
				resolved_email=resolved_email,
				service_url=service_url,
				conversation_id=conversation_id,
				settings=settings,
				sender=sender,
			)
		elif value.get("action") == "submit_attendance_regularization":
			handle_submit_attendance_regularization(
				value=value,
				resolved_email=resolved_email,
				service_url=service_url,
				conversation_id=conversation_id,
				settings=settings,
				reply_to_id=(activity.get("replyToId") or "").strip() or None,
			)
		elif value.get("action") == "submit_expense_claim":
			handle_submit_expense_claim(
				value=value,
				resolved_email=resolved_email,
				service_url=service_url,
				conversation_id=conversation_id,
				settings=settings,
				reply_to_id=(activity.get("replyToId") or "").strip() or None,
			)
		else:
			handle_submit_leave_request(
				value=value,
				resolved_email=resolved_email,
				service_url=service_url,
				conversation_id=conversation_id,
				settings=settings,
				reply_to_id=(activity.get("replyToId") or "").strip() or None,
			)
		return {"ok": True}

	activity_type = (activity.get("type") or "").lower()
	if activity_type == "invoke" and (activity.get("name") or "").lower() == "task/fetch":
		invoke_val = activity.get("value") or {}
		data = invoke_val.get("data") if isinstance(invoke_val.get("data"), dict) else invoke_val
		if isinstance(data, dict) and (data.get("action") or "").strip() == "daily_summary_metric_popup":
			from werkzeug.wrappers import Response

			from frappe.utils import nowdate
			from teams_integration.integrations.teams_assistant import build_daily_summary_metric_task

			task_value = build_daily_summary_metric_task(
				metric=(data.get("metric") or "").strip(),
				action_date=(data.get("date") or "").strip() or nowdate(),
				resolved_email=resolved_email,
			)
			return Response(
				json.dumps({"task": {"type": "continue", "value": task_value}}),
				status=200,
				mimetype="application/json",
			)

		raw_upload_url = (data.get("upload_url") or "").strip() if isinstance(data, dict) else ""

		# Always rebuild the upload URL from the Teams Integration Settings of the
		# bot that received this request, so old cards / old domains do not stay pinned.
		upload_token = (
			(data.get("upload_token") or "").strip() if isinstance(data, dict) else ""
		)
		if not upload_token and raw_upload_url:
			upload_token = (parse_qs(urlparse(raw_upload_url).query).get("token") or [""])[0].strip()

		if upload_token:
			base_url = get_erpnext_base_url(settings).rstrip("/")
			upload_url = f"{base_url}/teams-expense-upload?token={quote(upload_token, safe='')}"
		else:
			upload_url = raw_upload_url

		if upload_url:
			from werkzeug.wrappers import Response

			parsed_url = urlparse(upload_url)
			is_blocked_url = (
				parsed_url.scheme != "https"
				or (parsed_url.hostname or "").lower() in ("localhost", "127.0.0.1", "0.0.0.0", "::1")
			)
			if is_blocked_url:
				task_value = {
					"title": "Attach Expense Receipt",
					"height": 320,
					"width": 520,
					"card": {
						"contentType": "application/vnd.microsoft.card.adaptive",
						"content": {
							"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
							"type": "AdaptiveCard",
							"version": "1.4",
							"body": [
								{
									"type": "TextBlock",
									"text": "Receipt upload link is not publicly reachable",
									"weight": "Bolder",
									"size": "Medium",
									"wrap": True,
								},
								{
									"type": "TextBlock",
									"text": (
										"Set a public HTTPS URL in Teams Integration Settings > "
										"ERPNext Base URL (no port/localhost), then re-download and "
										"re-upload the Teams app manifest."
									),
									"wrap": True,
								},
							],
						},
					},
				}
			else:
				task_value = {
					"title": "Attach Expense Receipt",
					"height": 420,
					"width": 520,
					"url": upload_url,
					"fallbackUrl": upload_url,
				}
			return Response(
				json.dumps(
					{
						"task": {
							"type": "continue",
							"value": task_value,
						}
					}
				),
				status=200,
				mimetype="application/json",
			)

	file_attachments = [
		att for att in (activity.get("attachments") or [])
		if isinstance(att, dict)
		and att.get("contentType") not in ("text/html", "application/vnd.microsoft.card.adaptive")
		and (att.get("contentUrl") or (att.get("content") or {}).get("downloadUrl"))
	]
	if activity_type == "message" and file_attachments and resolved_email:
		from teams_integration.integrations.teams_assistant import handle_chat_attachments

		handle_chat_attachments(
			attachments=file_attachments,
			resolved_email=resolved_email,
			service_url=service_url,
			conversation_id=conversation_id,
			settings=settings,
		)
		if not text:
			return {"ok": True}

	if activity_type == "message" and text:
		if resolved_email:
			from teams_integration.integrations.teams_assistant import handle_text_message

			handle_text_message(
				text=text,
				resolved_email=resolved_email,
				service_url=service_url,
				conversation_id=conversation_id,
				settings=settings,
				sender=sender,
			)
		else:
			send_bot_text_reply(
				service_url,
				conversation_id,
				"Hello! Could not read your email from Microsoft Graph yet. Reply with: link your.email@company.com",
				settings,
			)
	elif activity_type in ("installationupdate", "conversationupdate") and activity.get("action") != "remove":
		if resolved_email and conversation_id and service_url:
			cache_key = f"teams_welcome_sent:{conversation_id}"
			if not frappe.cache().get_value(cache_key):
				frappe.cache().set_value(cache_key, 1, expires_in_sec=60)
				first_name = _get_user_first_name(resolved_email, sender)
				bot_name = ((activity.get("recipient") or {}).get("name") or "").strip() or "TeamKlick"
				welcome_card = _build_welcome_card(first_name, bot_name=bot_name)
				send_bot_card_to_conversation(
					service_url,
					conversation_id,
					welcome_card,
					settings,
					summary_text=f"Hi {first_name}, welcome to {bot_name}!",
				)

	return {"ok": True}


def _get_user_first_name(resolved_email: str, sender: dict[str, Any] | None = None) -> str:
	"""Return the user's first name from Frappe User or Teams sender payload."""
	if resolved_email:
		first_name = frappe.db.get_value("User", resolved_email, "first_name")
		if first_name:
			return first_name.strip()
		full_name = frappe.db.get_value("User", resolved_email, "full_name")
		if full_name:
			return full_name.strip().split()[0]
	sender_name = ((sender or {}).get("name") or "").strip()
	if sender_name:
		return sender_name.split()[0]
	return "there"


def _build_welcome_card(first_name: str, bot_name: str = "TeamKlick") -> dict[str, Any]:
	"""Build the personalized welcome Adaptive Card."""
	return {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{
				"type": "TextBlock",
				"text": f"Hi {first_name}, welcome to {bot_name}!",
				"weight": "Bolder",
				"size": "Medium",
				"wrap": True,
			},
			{
				"type": "TextBlock",
				"text": (
					"Your workplace assistant is ready. You can now manage your leave requests, "
					"approvals and team availability directly from Microsoft Teams."
				),
				"wrap": True,
				"spacing": "Small",
			},
			{
				"type": "TextBlock",
				"text": "Here's what I can help you with.",
				"weight": "Bolder",
				"wrap": True,
				"spacing": "Medium",
			},
		],
		"actions": [
			{
				"type": "Action.Submit",
				"title": "Pending Approvals",
				"data": {"action": "quick_query", "query": "pending_approvals"},
			},
			{
				"type": "Action.Submit",
				"title": "My Leave Balance",
				"data": {"action": "quick_query", "query": "leave_balance"},
			},
			{
				"type": "Action.Submit",
				"title": "Apply Leave",
				"data": {"action": "quick_query", "query": "apply_leave"},
			},
			{
				"type": "Action.Submit",
				"title": "Attendance Regularization",
				"data": {"action": "quick_query", "query": "apply_regularization"},
			},
			{
				"type": "Action.Submit",
				"title": "Apply Expense Claim",
				"data": {"action": "quick_query", "query": "apply_expense"},
			},
			{
				"type": "Action.Submit",
				"title": "Team Availability",
				"data": {"action": "quick_query", "query": "team_availability"},
			},
		],
	}


def _resolve_sender_email(sender: dict[str, Any], settings) -> str:
	aad_object_id = (sender.get("aadObjectId") or "").strip()
	teams_user_id = (sender.get("id") or "").strip()

	if aad_object_id:
		existing = frappe.db.get_value("Teams User Mapping", {"aad_object_id": aad_object_id}, "email")
		if existing:
			return existing.strip().lower()
	if teams_user_id:
		existing = frappe.db.get_value("Teams User Mapping", {"teams_user_id": teams_user_id}, "email")
		if existing:
			return existing.strip().lower()

	if aad_object_id:
		aad_user = lookup_aad_user(aad_object_id, settings)
		if aad_user:
			email = (aad_user.get("mail") or aad_user.get("userPrincipalName") or "").strip().lower()
			if email:
				return email

	return (sender.get("email") or "").strip().lower()


def _handle_card_action(
	*,
	activity: dict[str, Any],
	value: dict[str, Any],
	responder_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	doctype: str = "Leave Application",
) -> dict[str, Any]:
	from teams_integration.integrations.attendance_regularization_approval import (
		execute_attendance_regularization_decision,
	)
	from teams_integration.integrations.expense_claim_approval import execute_expense_claim_decision
	from teams_integration.integrations.leave_approval import ACTION_TO_STATUS, execute_leave_decision

	from teams_integration.integrations.approval_cost_center import get_cost_center_selection

	if doctype == "Attendance Regularization":
		docname = (value.get("attendance_regularization") or "").strip()
		executor = execute_attendance_regularization_decision
		executor_kwarg = "attendance_regularization"
		resolved_card_builder = build_attendance_regularization_resolved_card
	elif doctype == "Expense Claim":
		docname = (value.get("expense_claim") or "").strip()
		executor = execute_expense_claim_decision
		executor_kwarg = "expense_claim"
		resolved_card_builder = build_expense_claim_resolved_card
	else:
		docname = (value.get("leave_application") or "").strip()
		executor = execute_leave_decision
		executor_kwarg = "leave_application"
		resolved_card_builder = build_leave_resolved_card

	action = (value.get("action") or "").strip()
	target_status = ACTION_TO_STATUS.get(action.lower())
	if not target_status:
		send_bot_text_reply(service_url, conversation_id, f"Unsupported action: {action}", settings)
		return {"ok": False}

	executor_kwargs = {
		executor_kwarg: docname,
		"target_status": target_status,
		"approver_email": responder_email,
		"rejection_reason": value.get("rejection_reason"),
		"verify_secret": False,
	}
	if doctype == "Expense Claim":
		executor_kwargs["cost_center"] = get_cost_center_selection(value)

	try:
		result = executor(**executor_kwargs)
	except Exception as exc:
		reason = str(exc).strip() or _("Unexpected {0}").format(exc.__class__.__name__)
		frappe.log_error(
			title=f"Teams {action} failed for {doctype} {docname}",
			message=frappe.get_traceback(),
		)
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Could not {action.lower()} {docname}: {reason}",
			settings,
		)
		return {"ok": False, "error": reason}

	doc = frappe.get_doc(doctype, docname)
	reply_to_id = (activity.get("replyToId") or doc.get("custom_teams_card_activity_id") or "").strip()
	if reply_to_id:
		resolved_card = resolved_card_builder(doc, settings)
		update_bot_adaptive_card(service_url, conversation_id, reply_to_id, resolved_card, settings)

	send_bot_text_reply(service_url, conversation_id, result["message"], settings)
	return result


def _make_png(width: int, height: int, rgba: tuple[int, int, int, int]) -> bytes:
	"""Create a minimal valid RGBA PNG without requiring Pillow."""
	r, g, b, a = rgba
	row = b"\x00" + bytes([r, g, b, a]) * width
	raw = row * height

	def chunk(tag: bytes, data: bytes) -> bytes:
		return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

	ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
	return (
		b"\x89PNG\r\n\x1a\n"
		+ chunk(b"IHDR", ihdr)
		+ chunk(b"IDAT", zlib.compress(raw))
		+ chunk(b"IEND", b"")
	)


@frappe.whitelist()
def download_teams_manifest_zip():
	"""Download a ready-to-upload Microsoft Teams app package (.zip) for Teams Admin Center."""
	from teams_integration.team_integration.doctype.teams_integration_settings.teams_integration_settings import (
		download_teams_app_manifest,
	)

	manifest = download_teams_app_manifest()
	buf = io.BytesIO()
	with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
		zf.writestr("manifest.json", json.dumps(manifest, indent=2))
		zf.writestr("color.png", _make_png(192, 192, (36, 144, 239, 255)))
		zf.writestr("outline.png", _make_png(32, 32, (255, 255, 255, 255)))

	frappe.response["filename"] = "erpnext-teams-leave-bot.zip"
	frappe.response["filecontent"] = buf.getvalue()
	frappe.response["type"] = "download"
