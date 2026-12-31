# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

from __future__ import annotations

import re
import secrets
from datetime import datetime
from typing import Any
from urllib.parse import quote

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, format_date, getdate, get_url, nowdate, strip_html_tags

from teams_integration.integrations.power_automate import get_erpnext_base_url
from teams_integration.integrations.teams_bot import (
	_get_user_first_name,
	send_bot_card_to_conversation,
	send_bot_text_reply,
	update_bot_adaptive_card,
)

_STOP_WORDS = {
	"a", "an", "and", "any", "apply", "are", "as", "at", "avail", "availability", "available",
	"balance", "balances", "birthday", "birthdays", "by", "can", "check", "contact", "count",
	"current", "date", "day", "days", "department", "designation", "detail", "details", "do",
	"email", "employee", "employees", "for", "from", "get", "give", "have", "hello", "help",
	"hey", "hi", "his", "her", "holiday", "holidays", "how", "i", "id", "in", "info",
	"information", "is", "know", "leave", "leaves", "list", "manager", "many", "me", "member",
	"members", "mobile", "month", "my", "name", "need", "next", "number", "of", "on", "or",
	"pending", "people", "phone", "please", "present", "absent", "remaining", "report",
	"reporting", "reports", "request", "requests", "schedule", "show", "status", "summary",
	"take", "team", "tell", "the", "their", "this", "to", "today", "tomorrow", "total", "type",
	"upcoming", "user", "want", "what", "when", "where", "which", "who", "whose", "will", "with",
	"work", "yesterday", "you", "your", "approval", "approvals", "attendance",
}

_LEAVE_TYPE_ALIASES = {
	"cl": "casual leave",
	"sl": "sick leave",
	"el": "earned leave",
	"pl": "privilege leave",
	"lwp": "leave without pay",
	"lop": "leave without pay",
	"ml": "maternity leave",
	"comp off": "compensatory off",
	"compoff": "compensatory off",
}


def handle_quick_query(
	query: str,
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	sender: dict[str, Any] | None = None,
) -> None:
	"""Handle quick-action button clicks from the welcome card."""
	first_name = _get_user_first_name(resolved_email, sender)
	if query == "pending_approvals":
		_send_pending_approvals(resolved_email, service_url, conversation_id, settings)
	elif query == "leave_balance":
		_send_leave_balance(resolved_email, first_name, service_url, conversation_id, settings)
	elif query == "apply_leave":
		_send_apply_leave_card(resolved_email, service_url, conversation_id, settings)
	elif query == "apply_regularization":
		_send_apply_regularization_card(resolved_email, service_url, conversation_id, settings)
	elif query == "apply_expense":
		_send_apply_expense_card(resolved_email, service_url, conversation_id, settings)
	elif query == "summary_on_leave":
		_send_attendance_on_leave_list(resolved_email, nowdate(), service_url, conversation_id, settings)
	elif query == "summary_total":
		_send_team_roster(resolved_email, service_url, conversation_id, settings)
	elif query == "summary_present":
		_send_summary_present_list(resolved_email, nowdate(), service_url, conversation_id, settings)
	elif query == "summary_absent":
		_send_summary_absent_list(resolved_email, nowdate(), service_url, conversation_id, settings)
	elif query == "summary_pending_approvals":
		_send_pending_approvals(resolved_email, service_url, conversation_id, settings)
	elif query in ("summary_todays_birthday", "summary_upcoming_birthdays"):
		manager = _get_employee_for_user(resolved_email)
		if not manager:
			send_bot_text_reply(
				service_url,
				conversation_id,
				"Could not find an active Employee linked to your email.",
				settings,
			)
			return
		team_ids = [
			emp_id for emp_id in _get_subordinate_employee_ids([manager["name"]]) if emp_id != manager["name"]
		]
		_send_daily_summary_birthday_popup(
			team_ids,
			manager,
			resolved_email,
			nowdate(),
			service_url,
			conversation_id,
			settings,
			sender=sender,
			upcoming=(query == "summary_upcoming_birthdays"),
		)
	elif query == "team_availability":
		_send_team_availability(resolved_email, nowdate(), service_url, conversation_id, settings)
	else:
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Hi {first_name}! How can I help you today?",
			settings,
		)


def handle_text_message(
	text: str,
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	sender: dict[str, Any] | None = None,
) -> None:
	"""Route natural-language user messages to dynamic ERPNext HRMS queries and actions."""
	first_name = _get_user_first_name(resolved_email, sender)
	raw_text = (text or "").strip()
	cleaned = raw_text.lower()

	if cleaned in ("hi", "hello", "hey", "hii", "good morning", "good afternoon", "good evening"):
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Hi {first_name}! How can I help you today?",
			settings,
		)
		return

	if any(word in cleaned.split() for word in ("thanks", "thx", "ty")) or "thank you" in cleaned:
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"You're welcome, {first_name}!",
			settings,
		)
		return

	if cleaned in ("help", "what can you do", "menu", "options", "?"):
		_send_help_reply(first_name, service_url, conversation_id, settings)
		return

	if _try_lookup_document_id(raw_text, resolved_email, service_url, conversation_id, settings):
		return

	if ("pending" in cleaned and "approval" in cleaned) or cleaned in ("approvals", "pending"):
		_send_pending_approvals(resolved_email, service_url, conversation_id, settings)
		return

	target_date, explicit_date = _parse_target_date(raw_text)
	leave_type = _match_leave_type(raw_text)

	if "balance" in cleaned or (leave_type and any(w in cleaned for w in ("remaining", "left", "available", "how many"))):
		_handle_leave_balance_query(
			raw_text=raw_text,
			resolved_email=resolved_email,
			first_name=first_name,
			leave_type=leave_type,
			service_url=service_url,
			conversation_id=conversation_id,
			settings=settings,
		)
		return

	if "holiday" in cleaned:
		_send_holidays_query(
			raw_text=raw_text,
			resolved_email=resolved_email,
			target_date=target_date,
			explicit_date=explicit_date,
			service_url=service_url,
			conversation_id=conversation_id,
			settings=settings,
		)
		return

	if "birthday" in cleaned:
		if any(w in cleaned for w in ("wish", "wishes", "greet", "congratulate", "send")):
			_handle_birthday_wish(raw_text, resolved_email, service_url, conversation_id, settings, sender)
			return
		_send_birthdays_query(
			raw_text=raw_text,
			resolved_email=resolved_email,
			target_date=target_date,
			explicit_date=explicit_date,
			service_url=service_url,
			conversation_id=conversation_id,
			settings=settings,
		)
		return

	if ("leave" in cleaned or any(h in cleaned for h in ("half day", "halfday", "half-day"))) and any(
		k in cleaned for k in ("need", "apply", "want", "take", "request", "submit", "create")
	):
		if not _mentions_self(cleaned):
			caller = _get_employee_for_user(resolved_email)
			target_emp, err = _find_target_employee(raw_text, resolved_email, leave_type=leave_type)
			if err or (target_emp and (not caller or target_emp["name"] != caller["name"])):
				send_bot_text_reply(
					service_url,
					conversation_id,
					"You can only apply for leave under your own employee record. Applying leave for another employee is not allowed.",
					settings,
				)
				return
		_send_apply_leave_card(
			resolved_email,
			service_url,
			conversation_id,
			settings,
			default_from_date=target_date,
			default_to_date=target_date,
			default_leave_type=leave_type,
		)
		return

	if any(k in cleaned for k in ("checkin", "check-in", "check in")):
		_handle_checkin_query(
			raw_text=raw_text,
			resolved_email=resolved_email,
			target_date=target_date,
			service_url=service_url,
			conversation_id=conversation_id,
			settings=settings,
		)
		return

	if "on leave" in cleaned or ("who" in cleaned and "leave" in cleaned):
		_send_who_is_on_leave(resolved_email, target_date, service_url, conversation_id, settings)
		return

	if "available" in cleaned or "availability" in cleaned:
		_send_team_availability(
			resolved_email,
			target_date,
			service_url,
			conversation_id,
			settings,
			include_names=("who" in cleaned or "list" in cleaned or "members" in cleaned),
		)
		return

	if any(k in cleaned for k in ("regularization", "regularize", "regularise", "work from home", "wfh")):
		if any(k in cleaned for k in ("need", "apply", "want", "take", "request", "submit", "create", "correct", "regularize", "regularise", "work from home", "wfh")):
			if not _mentions_self(cleaned):
				caller = _get_employee_for_user(resolved_email)
				target_emp, err = _find_target_employee(raw_text, resolved_email)
				if err or (target_emp and (not caller or target_emp["name"] != caller["name"])):
					send_bot_text_reply(
						service_url,
						conversation_id,
						"You can only apply for attendance regularization under your own employee record.",
						settings,
					)
					return
			_send_apply_regularization_card(
				resolved_email,
				service_url,
				conversation_id,
				settings,
				default_from_date=target_date,
				default_to_date=target_date,
			)
			return
		_handle_regularization_query(raw_text, resolved_email, service_url, conversation_id, settings)
		return

	if "attendance" in cleaned or "present" in cleaned or "absent" in cleaned or "checked in" in cleaned:
		_handle_attendance_query(
			raw_text=raw_text,
			resolved_email=resolved_email,
			target_date=target_date,
			service_url=service_url,
			conversation_id=conversation_id,
			settings=settings,
		)
		return

	if any(k in cleaned for k in ("my team", "who reports", "reportees", "subordinates", "team members")):
		_send_team_roster(resolved_email, service_url, conversation_id, settings)
		return

	if any(k in cleaned for k in ("manager", "reports to", "email", "phone", "mobile", "department", "designation", "details", "info")):
		_handle_employee_info_query(
			raw_text=raw_text,
			resolved_email=resolved_email,
			service_url=service_url,
			conversation_id=conversation_id,
			settings=settings,
		)
		return

	if any(k in cleaned for k in ("expense", "expenses", "claim", "claims")):
		if any(k in cleaned for k in ("need", "apply", "want", "submit", "create", "add", "request")):
			if not _mentions_self(cleaned):
				caller = _get_employee_for_user(resolved_email)
				target_emp, err = _find_target_employee(raw_text, resolved_email)
				if err or (target_emp and (not caller or target_emp["name"] != caller["name"])):
					send_bot_text_reply(
						service_url,
						conversation_id,
						"You can only apply for an expense claim under your own employee record.",
						settings,
					)
					return
			_send_apply_expense_card(
				resolved_email,
				service_url,
				conversation_id,
				settings,
				default_date=target_date,
			)
			return
		_handle_expense_query(raw_text, resolved_email, service_url, conversation_id, settings)
		return

	if "shift" in cleaned:
		_handle_shift_query(raw_text, resolved_email, service_url, conversation_id, settings)
		return

	if "interview" in cleaned:
		_handle_interview_query(raw_text, resolved_email, target_date if explicit_date else None, service_url, conversation_id, settings)
		return

	if any(k in cleaned for k in ("salary", "payslip", "pay slip")):
		_handle_salary_slip_query(raw_text, resolved_email, service_url, conversation_id, settings)
		return

	if "leave" in cleaned:
		_handle_leave_status_query(
			raw_text=raw_text,
			resolved_email=resolved_email,
			target_date=target_date if explicit_date else None,
			service_url=service_url,
			conversation_id=conversation_id,
			settings=settings,
		)
		return

	# Check if the user typed an employee's name
	target_emp, err = _find_target_employee(raw_text, resolved_email)
	if err:
		send_bot_text_reply(service_url, conversation_id, err, settings)
		return
	if target_emp and not _mentions_self(cleaned):
		_send_employee_profile_card(target_emp, service_url, conversation_id, settings)
		return

	# Check if the user asked for a specific Designation or Department (e.g. "show me Functional Consultant")
	if _try_handle_designation_or_department_query(raw_text, resolved_email, service_url, conversation_id, settings):
		return

	# Universal ERPNext search across words, alphabets, and numbers
	if _universal_erpnext_search(raw_text, resolved_email, service_url, conversation_id, settings):
		return

	_send_help_reply(first_name, service_url, conversation_id, settings)


def _send_help_reply(first_name: str, service_url: str, conversation_id: str, settings) -> None:
	send_bot_text_reply(
		service_url,
		conversation_id,
		(
			f"Hi {first_name}, I couldn't find an answer for that. "
			"You can ask about leave balance, leave requests, approvals, attendance, team availability, holidays, or birthdays."
		),
		settings,
	)


def _mentions_self(cleaned_text: str) -> bool:
	tokens = set(re.findall(r"[a-z0-9]+", cleaned_text))
	return bool(tokens & {"my", "me", "i", "myself"})


def _parse_target_date(raw_text: str) -> tuple[str, bool]:
	"""Extract a target date from text; returns (YYYY-MM-DD, was_explicit)."""
	cleaned = raw_text.lower()
	today = nowdate()

	if "tomorrow" in cleaned or "tmrw" in cleaned:
		return add_days(today, 1), True
	if "yesterday" in cleaned:
		return add_days(today, -1), True
	if "today" in cleaned:
		return today, True

	# ISO YYYY-MM-DD
	iso_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", raw_text)
	if iso_match:
		try:
			return str(getdate(iso_match.group(1))), True
		except Exception:
			pass

	# DD-MM-YYYY or DD/MM/YYYY
	dmy_match = re.search(r"\b(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})\b", raw_text)
	if dmy_match:
		day, month, year = dmy_match.groups()
		if len(year) == 2:
			year = f"20{year}"
		try:
			dt = datetime(int(year), int(month), int(day))
			return dt.strftime("%Y-%m-%d"), True
		except Exception:
			pass

	# Month name formats: "18 Dec", "21st December 2026", "Dec 18", "December 21st"
	month_names = (
		"jan|january|feb|february|mar|march|apr|april|may|jun|june|"
		"jul|july|aug|august|sep|sept|september|oct|october|nov|november|dec|december"
	)
	m1 = re.search(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({month_names})(?:,?\s+(\d{{4}}))?\b", cleaned)
	m2 = re.search(rf"\b({month_names})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?\b", cleaned)
	day_str, mon_str, yr_str = None, None, None
	if m1:
		day_str, mon_str, yr_str = m1.groups()
	elif m2:
		mon_str, day_str, yr_str = m2.groups()

	if day_str and mon_str:
		year_val = int(yr_str) if yr_str else getdate(today).year
		mon_abbr = mon_str[:3].title()
		try:
			dt = datetime.strptime(f"{int(day_str)} {mon_abbr} {year_val}", "%d %b %Y")
			return dt.strftime("%Y-%m-%d"), True
		except Exception:
			pass

	return today, False


def _match_leave_type(raw_text: str) -> str | None:
	"""Match an ERPNext Leave Type name (or short code like CL/EL/SL) from user text."""
	cleaned = raw_text.lower()
	leave_types = frappe.get_all("Leave Type", pluck="name") or []
	if not leave_types:
		return None

	# 1. Exact substring match (longest first)
	for lt in sorted(leave_types, key=len, reverse=True):
		if lt.lower() in cleaned:
			return lt

	# 2. Match abbreviation inside parentheses e.g. "Earned Leave (EL)" -> "el"
	tokens = set(re.findall(r"[a-z0-9]+", cleaned))
	for lt in leave_types:
		paren_codes = re.findall(r"\(([^)]+)\)", lt.lower())
		for code in paren_codes:
			if code.strip() in tokens:
				return lt

	# 3. Match common alias keywords ("cl" -> "Casual Leave", etc.)
	for alias, canonical in _LEAVE_TYPE_ALIASES.items():
		if re.search(rf"\b{re.escape(alias)}\b", cleaned):
			for lt in leave_types:
				if canonical in lt.lower():
					return lt

	# 4. Match significant words of a Leave Type (e.g., "casual" -> "Casual Leave")
	for lt in leave_types:
		lt_words = [w for w in re.findall(r"[a-z0-9]+", lt.lower()) if w not in ("leave", "leaves", "of", "the")]
		if lt_words and any(w in tokens for w in lt_words):
			return lt

	return None


def _find_target_employee(
	raw_text: str,
	resolved_email: str,
	leave_type: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
	"""Resolve a mentioned employee from text, enforcing hierarchy & User Permissions.

	Returns (employee_dict, error_message).
	If no other person is mentioned, returns (None, None) so callers know to use self.
	"""
	cleaned = raw_text.lower()

	# Remove leave type words so e.g. "Earned Leave" isn't confused with an employee name
	search_text = cleaned
	if leave_type:
		search_text = search_text.replace(leave_type.lower(), " ")

	# Check explicit email in text
	email_match = re.search(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", search_text)
	authorized_ids = _get_authorized_employee_ids(resolved_email)

	all_emps = frappe.get_all(
		"Employee",
		filters={"status": "Active"},
		fields=["name", "employee_name", "first_name", "user_id", "department", "designation", "cell_number", "company_email", "reports_to"],
	)

	if email_match:
		target_email = email_match.group(0).lower()
		matched = [
			e for e in all_emps
			if (e.get("user_id") or "").strip().lower() == target_email
			or (e.get("company_email") or "").strip().lower() == target_email
		]
		if not matched:
			return None, f"No active employee found with email `{target_email}`."
		emp = matched[0]
		if authorized_ids is not None and emp["name"] not in authorized_ids:
			return None, f"You don't have permission to view {emp['employee_name']}'s information."
		return emp, None

	# Check explicit Employee ID (e.g. HR-EMP-00001)
	for emp in all_emps:
		if emp["name"].lower() in search_text:
			if authorized_ids is not None and emp["name"] not in authorized_ids:
				return None, f"You don't have permission to view {emp['employee_name']}'s information."
			return emp, None

	# Tokenize text excluding common stop words and possessive "'s"
	normalized = re.sub(r"'s\b", "", search_text)
	raw_tokens = [t for t in re.findall(r"[a-z0-9]+", normalized) if t not in _STOP_WORDS and len(t) >= 2]
	if not raw_tokens:
		return None, None

	# Score employees against query tokens
	full_matches: list[dict[str, Any]] = []
	partial_matches: list[tuple[int, dict[str, Any]]] = []
	token_set = set(raw_tokens)

	for emp in all_emps:
		emp_name = (emp.get("employee_name") or "").strip()
		if not emp_name:
			continue
		emp_lower = emp_name.lower()
		if emp_lower in normalized:
			full_matches.append(emp)
			continue

		name_parts = [p for p in re.findall(r"[a-z0-9]+", emp_lower) if len(p) >= 2]
		overlap = sum(1 for p in name_parts if p in token_set)
		if overlap > 0:
			partial_matches.append((overlap, emp))

	candidates: list[dict[str, Any]] = []
	if full_matches:
		candidates = full_matches
	elif partial_matches:
		max_score = max(score for score, _ in partial_matches)
		candidates = [emp for score, emp in partial_matches if score == max_score]

	if not candidates:
		return None, None

	# Filter by authorization
	if authorized_ids is not None:
		authorized_candidates = [e for e in candidates if e["name"] in authorized_ids]
		if not authorized_candidates:
			names = ", ".join(e["employee_name"] for e in candidates[:3])
			return None, f"You don't have permission to view {names}'s information."
		candidates = authorized_candidates

	if len(candidates) == 1:
		return candidates[0], None

	# Prefer exact first_name match if unique among candidates
	first_name_exact = [
		e for e in candidates
		if (e.get("first_name") or "").strip().lower() in token_set
	]
	if len(first_name_exact) == 1:
		return first_name_exact[0], None

	# Exclude the requester themselves if they accidentally matched a common word and another reportee matched
	caller = _get_employee_for_user(resolved_email)
	if caller and len(candidates) > 1 and not _mentions_self(cleaned):
		others = [e for e in candidates if e["name"] != caller["name"]]
		if len(others) == 1:
			return others[0], None

	names_list = ", ".join(f"{e['employee_name']} ({e['name']})" for e in candidates[:6])
	return None, f"Multiple employees matched in your team: {names_list}. Please specify the full name."


def handle_submit_leave_request(
	value: dict[str, Any],
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	reply_to_id: str | None = None,
) -> None:
	"""Create a Leave Application from the Teams Apply Leave Adaptive Card."""
	employee = _get_employee_for_user(resolved_email)
	if not employee:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Could not find an active Employee linked to your email.",
			settings,
		)
		return

	requested_employee = (value.get("employee") or "").strip()
	if requested_employee and requested_employee != employee["name"]:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"You can only apply for leave under your own employee record. Applying leave for another employee is not allowed.",
			settings,
		)
		return

	leave_type = (value.get("leave_type") or "").strip()
	from_date = (value.get("from_date") or "").strip()
	to_date = (value.get("to_date") or "").strip()
	reason = (value.get("reason") or "").strip()
	half_day = cint(value.get("half_day"))
	half_day_date = (value.get("half_day_date") or "").strip()

	if not (leave_type and from_date and to_date and reason):
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Please fill in all mandatory fields: Leave Type, From Date, To Date, and Reason.",
			settings,
		)
		return

	if getdate(to_date) < getdate(from_date):
		send_bot_text_reply(service_url, conversation_id, "To Date cannot be before From Date.", settings)
		return

	policy_assignments = frappe.get_all(
		"Leave Policy Assignment",
		filters={"employee": employee["name"], "docstatus": 1},
		fields=["effective_from", "effective_to"],
		order_by="effective_from desc",
	)
	if policy_assignments:
		req_start = getdate(from_date)
		req_end = getdate(to_date)
		within_policy = any(
			p.effective_from
			and p.effective_to
			and getdate(p.effective_from) <= req_start
			and req_end <= getdate(p.effective_to)
			for p in policy_assignments
		)
		if not within_policy:
			latest = policy_assignments[0]
			send_bot_text_reply(
				service_url,
				conversation_id,
				f"Leave dates must be within your Leave Policy Assignment period ({format_date(latest.effective_from)} to {format_date(latest.effective_to)}).",
				settings,
			)
			return

	include_holiday = cint(frappe.db.get_value("Leave Type", leave_type, "include_holiday"))
	if not include_holiday:
		non_working, total_days = _get_non_working_dates_in_range(employee, from_date, to_date)
		if len(non_working) >= total_days:
			send_bot_text_reply(
				service_url,
				conversation_id,
				f"Selected date(s) ({', '.join(non_working[:5])}) fall on a Saturday, Sunday, or Holiday. Leave cannot be applied.",
				settings,
			)
			return

	if half_day:
		if getdate(from_date) == getdate(to_date):
			half_day_date = from_date
		else:
			if not half_day_date:
				send_bot_text_reply(
					service_url,
					conversation_id,
					"Please select a Half Day Date between From Date and To Date for a multi-day half-day leave.",
					settings,
				)
				return
			if getdate(half_day_date) < getdate(from_date) or getdate(half_day_date) > getdate(to_date):
				send_bot_text_reply(
					service_url,
					conversation_id,
					"Half Day Date should be between From Date and To Date.",
					settings,
				)
				return
	else:
		half_day = 0
		half_day_date = None

	leave_approver = _resolve_employee_leave_approver(employee["name"])
	if not leave_approver:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"No Leave Approver is configured on your Employee or Department record. Please contact HR.",
			settings,
		)
		return

	original_user = frappe.session.user
	created_name = None
	workflow_state = None
	try:
		if resolved_email and frappe.db.exists("User", resolved_email):
			frappe.set_user(resolved_email)
		doc = frappe.get_doc(
			{
				"doctype": "Leave Application",
				"employee": employee["name"],
				"leave_approver": leave_approver,
				"leave_type": leave_type,
				"from_date": from_date,
				"to_date": to_date,
				"half_day": half_day,
				"half_day_date": half_day_date,
				"description": reason or "Applied via Microsoft Teams",
			}
		)
		doc.insert(ignore_permissions=True)
		created_name = doc.name

		upload_token = (value.get("upload_token") or "").strip()
		if upload_token:
			cache_key = f"teams_expense_upload:{upload_token}"
			cached = frappe.cache().get_value(cache_key) or {}
			for file_info in cached.get("files") or []:
				file_name_id = file_info.get("name")
				if file_name_id and frappe.db.exists("File", file_name_id):
					frappe.db.set_value(
						"File",
						file_name_id,
						{"attached_to_doctype": "Expense Claim", "attached_to_name": created_name},
					)
			frappe.cache().delete_value(cache_key)

		workflow_state = _auto_submit_leave_workflow(doc)
		frappe.db.commit()
	except Exception as exc:
		frappe.log_error(title="Teams Apply Leave Error", message=frappe.get_traceback())
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Could not create leave request: {exc}",
			settings,
		)
		return
	finally:
		frappe.set_user(original_user)

	state_suffix = f" (Status: **{workflow_state or 'Open'}**)"
	if reply_to_id:
		_lock_submitted_leave_card(
			employee=employee,
			leave_name=created_name,
			leave_type=leave_type,
			from_date=from_date,
			to_date=to_date,
			half_day=half_day,
			half_day_date=half_day_date,
			reason=reason or "Applied via Microsoft Teams",
			status_label=workflow_state or "Open",
			service_url=service_url,
			conversation_id=conversation_id,
			reply_to_id=reply_to_id,
			settings=settings,
		)
	send_bot_text_reply(
		service_url,
		conversation_id,
		(
			f"Leave Application **{created_name}** ({leave_type}, "
			f"{flt(doc.total_leave_days):g} day(s): {format_date(from_date)} to {format_date(to_date)}) "
			f"has been submitted{state_suffix}."
		),
		settings,
	)


def _lock_submitted_leave_card(
	*,
	employee: dict[str, Any],
	leave_name: str,
	leave_type: str,
	from_date: str,
	to_date: str,
	half_day: int = 0,
	half_day_date: str | None = None,
	reason: str,
	status_label: str,
	service_url: str,
	conversation_id: str,
	reply_to_id: str,
	settings,
) -> None:
	"""Replace the Apply for Leave card with a read-only summary so it cannot be re-submitted."""
	dept_line = f"{employee.get('designation') or ''} | {employee.get('department') or ''}".strip(" |")
	subtitle_text = f"{employee['employee_name']} ({dept_line})" if dept_line else employee["employee_name"]
	facts = [
		{"title": "Request ID:", "value": leave_name},
		{"title": "Status:", "value": status_label},
		{"title": "Leave Type:", "value": leave_type},
		{"title": "From Date:", "value": format_date(from_date)},
		{"title": "To Date:", "value": format_date(to_date)},
	]
	if cint(half_day):
		facts.append({"title": "Half Day:", "value": "Yes"})
		if half_day_date:
			facts.append({"title": "Half Day Date:", "value": format_date(half_day_date)})
	facts.append({"title": "Reason:", "value": reason})
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.5",
		"body": [
			{
				"type": "Container",
				"style": "good",
				"bleed": True,
				"items": [
					{
						"type": "TextBlock",
						"text": "Leave Request Submitted",
						"weight": "Bolder",
						"size": "Large",
						"color": "Good",
					},
					{
						"type": "TextBlock",
						"text": subtitle_text,
						"isSubtle": True,
						"spacing": "None",
						"size": "Small",
						"wrap": True,
					},
				],
			},
			{
				"type": "FactSet",
				"spacing": "Medium",
				"separator": True,
				"facts": facts,
			},
		],
	}
	try:
		update_bot_adaptive_card(service_url, conversation_id, reply_to_id, card, settings)
	except Exception:
		frappe.log_error(title="Teams Lock Apply Leave Card Warning", message=frappe.get_traceback())


def _parse_time_input(raw_time: str) -> str | None:
	"""Parse flexible time strings (e.g. '09:34', '9:34 AM', '18:45') into 'HH:MM:SS'."""
	cleaned = re.sub(r"\s+", " ", (raw_time or "").strip()).upper()
	if not cleaned:
		return None
	for fmt in ("%H:%M:%S", "%H:%M", "%I:%M %p", "%I:%M%p", "%I %p"):
		try:
			return datetime.strptime(cleaned, fmt).strftime("%H:%M:%S")
		except ValueError:
			continue
	return None


def _get_select_choices(meta, fieldname: str, fallback: list[str]) -> list[dict[str, str]]:
	"""Return Adaptive Card ChoiceSet options from a DocType Select field."""
	field = meta.get_field(fieldname) if meta else None
	raw_opts = [opt.strip() for opt in ((getattr(field, "options", None) or "").splitlines()) if opt.strip()]
	opts = raw_opts or fallback
	return [{"title": o, "value": o} for o in opts]


def _send_apply_regularization_card(
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	default_from_date: str | None = None,
	default_to_date: str | None = None,
) -> None:
	if not frappe.db.exists("DocType", "Attendance Regularization"):
		send_bot_text_reply(service_url, conversation_id, "Attendance Regularization is not enabled on this site.", settings)
		return

	employee = _get_employee_for_user(resolved_email)
	if not employee:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Could not find an active Employee record linked to your email.",
			settings,
		)
		return

	from_dt = default_from_date or nowdate()
	to_dt = default_to_date or from_dt
	dept_line = f"{employee.get('designation') or ''} | {employee.get('department') or ''}".strip(" |")
	subtitle_text = f"{employee['employee_name']} ({dept_line})" if dept_line else employee["employee_name"]

	inputs: list[dict[str, Any]] = [
		{
			"type": "Input.Date",
			"id": "from_date",
			"label": "From Date",
			"isRequired": True,
			"errorMessage": "From Date is required.",
			"value": from_dt,
		},
		{
			"type": "Input.Date",
			"id": "date",
			"label": "To Date",
			"isRequired": True,
			"errorMessage": "To Date is required.",
			"value": to_dt,
		},
		{
			"type": "ColumnSet",
			"columns": [
				{
					"type": "Column",
					"width": "stretch",
					"items": [
						{
							"type": "Input.Text",
							"id": "in_time",
							"label": "In Time * (optional if WFH)",
							"placeholder": "e.g. 09:34 or 9:34 AM",
						}
					],
				},
				{
					"type": "Column",
					"width": "stretch",
					"items": [
						{
							"type": "Input.Text",
							"id": "out_time",
							"label": "Out Time * (optional if WFH)",
							"placeholder": "e.g. 18:45 or 6:45 PM",
						}
					],
				},
			],
		},
		{
			"type": "Input.Toggle",
			"id": "is_work_from_home",
			"title": "Work From Home",
			"value": "0",
			"valueOn": "1",
			"valueOff": "0",
		},
		{
			"type": "Input.Text",
			"id": "reason",
			"label": "Reason",
			"isRequired": True,
			"errorMessage": "Reason is required.",
			"isMultiline": True,
			"placeholder": "Enter reason for attendance regularization",
		},
	]

	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.5",
		"body": [
			{
				"type": "Container",
				"style": "accent",
				"bleed": True,
				"items": [
					{
						"type": "TextBlock",
						"text": "Apply Attendance Regularization",
						"weight": "Bolder",
						"size": "Large",
						"color": "Accent",
					},
					{
						"type": "TextBlock",
						"text": subtitle_text,
						"isSubtle": True,
						"spacing": "None",
						"size": "Small",
						"wrap": True,
					},
				],
			},
			{
				"type": "Container",
				"spacing": "Medium",
				"separator": True,
				"items": inputs,
			},
		],
		"actions": [
			{
				"type": "Action.Submit",
				"title": "Submit Regularization",
				"style": "positive",
				"data": {"action": "submit_attendance_regularization"},
			}
		],
	}
	_send_card(service_url, conversation_id, card, "Apply Attendance Regularization", settings)


def handle_submit_attendance_regularization(
	value: dict[str, Any],
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	reply_to_id: str | None = None,
) -> None:
	"""Create an Attendance Regularization from the Teams Adaptive Card."""
	if not frappe.db.exists("DocType", "Attendance Regularization"):
		send_bot_text_reply(service_url, conversation_id, "Attendance Regularization is not enabled on this site.", settings)
		return

	employee = _get_employee_for_user(resolved_email)
	if not employee:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Could not find an active Employee linked to your email.",
			settings,
		)
		return

	requested_employee = (value.get("employee") or "").strip()
	if requested_employee and requested_employee != employee["name"]:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"You can only apply for attendance regularization under your own employee record.",
			settings,
		)
		return

	from_date = (value.get("from_date") or "").strip()
	to_date = (value.get("date") or value.get("to_date") or "").strip()
	in_time = (value.get("in_time") or "").strip()
	out_time = (value.get("out_time") or "").strip()
	is_wfh = cint(value.get("is_work_from_home"))
	reason = (value.get("reason") or "").strip()

	if not (from_date and to_date and reason):
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Please fill in all mandatory fields: From Date, To Date, and Reason.",
			settings,
		)
		return

	if not is_wfh and not (in_time and out_time):
		send_bot_text_reply(
			service_url,
			conversation_id,
			"In Time and Out Time are required unless Work From Home is checked.",
			settings,
		)
		return

	in_time_full = _parse_time_input(in_time) if in_time else ""
	out_time_full = _parse_time_input(out_time) if out_time else ""
	if not is_wfh and (not in_time_full or not out_time_full):
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Invalid time format. Please enter In Time and Out Time like `09:34` or `9:34 AM`.",
			settings,
		)
		return

	non_working, total_days = _get_non_working_dates_in_range(employee, from_date, to_date)
	if len(non_working) >= total_days:
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Attendance Regularization cannot be applied for Saturday, Sunday, or Holiday ({', '.join(non_working[:5])}).",
			settings,
		)
		return

	if non_working:
		working_dates = _get_working_dates_in_range(employee, from_date, to_date)
		from_date = working_dates[0]
		to_date = working_dates[-1]

	meta = frappe.get_meta("Attendance Regularization")
	status_opts = [o["value"] for o in _get_select_choices(meta, "attendance_status", ["Present", "Work From Home"])]
	if is_wfh and "Work From Home" in status_opts:
		attendance_status = "Work From Home"
	elif "Present" in status_opts:
		attendance_status = "Present"
	else:
		attendance_status = status_opts[0]

	attendance_type = (value.get("attendance_type") or "").strip()
	if not attendance_type and meta.has_field("attendance_type"):
		type_opts = [o["value"] for o in _get_select_choices(meta, "attendance_type", ["Regular"])]
		attendance_type = type_opts[0] if type_opts else ""

	leave_approver = _resolve_employee_leave_approver(employee["name"])
	if not leave_approver:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"No Approver is configured on your Employee record. Please contact HR.",
			settings,
		)
		return

	original_user = frappe.session.user
	created_name = None
	workflow_state = None
	try:
		if resolved_email and frappe.db.exists("User", resolved_email):
			frappe.set_user(resolved_email)
		payload: dict[str, Any] = {
			"doctype": "Attendance Regularization",
			"employee": employee["name"],
			"leave_approver": leave_approver,
			"from_date": from_date,
			"date": to_date,
			"attendance_status": attendance_status,
			"is_work_from_home": is_wfh,
			"reason": reason,
		}
		if not is_wfh and in_time_full:
			payload["in_time"] = in_time_full
		if not is_wfh and out_time_full:
			payload["out_time"] = out_time_full
		if attendance_type:
			payload["attendance_type"] = attendance_type
		doc = frappe.get_doc(payload)
		doc.insert(ignore_permissions=True)
		created_name = doc.name

		upload_token = (value.get("upload_token") or "").strip()
		if upload_token:
			cache_key = f"teams_expense_upload:{upload_token}"
			cached = frappe.cache().get_value(cache_key) or {}
			for file_info in cached.get("files") or []:
				file_name_id = file_info.get("name")
				if file_name_id and frappe.db.exists("File", file_name_id):
					frappe.db.set_value(
						"File",
						file_name_id,
						{"attached_to_doctype": "Expense Claim", "attached_to_name": created_name},
					)
			frappe.cache().delete_value(cache_key)

		workflow_state = _auto_submit_leave_workflow(doc)
		frappe.db.commit()
	except Exception as exc:
		frappe.log_error(title="Teams Apply Attendance Regularization Error", message=frappe.get_traceback())
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Could not create attendance regularization: {exc}",
			settings,
		)
		return
	finally:
		frappe.set_user(original_user)

	state_suffix = f" (Status: **{workflow_state or 'Open'}**)"
	if reply_to_id:
		_lock_submitted_regularization_card(
			employee=employee,
			reg_name=created_name,
			from_date=from_date,
			to_date=to_date,
			attendance_status=attendance_status,
			in_time="" if is_wfh else in_time,
			out_time="" if is_wfh else out_time,
			reason=reason,
			status_label=workflow_state or "Open",
			service_url=service_url,
			conversation_id=conversation_id,
			reply_to_id=reply_to_id,
			settings=settings,
		)
	send_bot_text_reply(
		service_url,
		conversation_id,
		(
			f"Attendance Regularization **{created_name}** "
			f"({format_date(from_date)} to {format_date(to_date)}, {attendance_status}) "
			f"has been submitted{state_suffix}."
		),
		settings,
	)


def _lock_submitted_regularization_card(
	*,
	employee: dict[str, Any],
	reg_name: str,
	from_date: str,
	to_date: str,
	attendance_status: str,
	in_time: str,
	out_time: str,
	reason: str,
	status_label: str,
	service_url: str,
	conversation_id: str,
	reply_to_id: str,
	settings,
) -> None:
	"""Replace the Apply Attendance Regularization card with a read-only summary."""
	dept_line = f"{employee.get('designation') or ''} | {employee.get('department') or ''}".strip(" |")
	subtitle_text = f"{employee['employee_name']} ({dept_line})" if dept_line else employee["employee_name"]
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.5",
		"body": [
			{
				"type": "Container",
				"style": "good",
				"bleed": True,
				"items": [
					{
						"type": "TextBlock",
						"text": "Attendance Regularization Submitted",
						"weight": "Bolder",
						"size": "Large",
						"color": "Good",
					},
					{
						"type": "TextBlock",
						"text": subtitle_text,
						"isSubtle": True,
						"spacing": "None",
						"size": "Small",
						"wrap": True,
					},
				],
			},
			{
				"type": "FactSet",
				"spacing": "Medium",
				"separator": True,
				"facts": [
					{"title": "Request ID:", "value": reg_name},
					{"title": "Status:", "value": status_label},
					{"title": "Attendance Status:", "value": attendance_status},
					{"title": "From Date:", "value": format_date(from_date)},
					{"title": "To Date:", "value": format_date(to_date)},
					{"title": "In / Out Time:", "value": f"{in_time} – {out_time}" if (in_time or out_time) else "Work From Home"},
					{"title": "Reason:", "value": reason},
				],
			},
		],
	}
	try:
		update_bot_adaptive_card(service_url, conversation_id, reply_to_id, card, settings)
	except Exception:
		frappe.log_error(title="Teams Lock Regularization Card Warning", message=frappe.get_traceback())


def _build_expense_row_container(
	idx: int,
	exp_date: str,
	choices: list[dict[str, str]],
	upload_url: str = "",
	upload_token: str = "",
	visible: bool = True,
) -> dict[str, Any]:
	"""Build one horizontal expense row (table-style) for the Apply Expense Claim Adaptive Card."""
	is_first = idx == 1
	return {
		"type": "Container",
		"id": f"expense_row_{idx}",
		"isVisible": visible,
		"separator": True,
		"spacing": "Small",
		"items": [
			{
				"type": "ColumnSet",
				"columns": [
					{
						"type": "Column",
						"width": 2,
						"verticalContentAlignment": "Center",
						"items": [
							{
								"type": "Input.Date",
								"id": f"expense_date_{idx}",
								"isRequired": is_first,
								"errorMessage": "Required",
								"value": exp_date if is_first else "",
							}
						],
					},
					{
						"type": "Column",
						"width": 2,
						"verticalContentAlignment": "Center",
						"items": [
							{
								"type": "Input.ChoiceSet",
								"id": f"expense_type_{idx}",
								"style": "compact",
								"isRequired": is_first,
								"errorMessage": "Required",
								"value": choices[0]["value"] if is_first else "",
								"choices": choices,
							}
						],
					},
					{
						"type": "Column",
						"width": 2,
						"verticalContentAlignment": "Center",
						"items": [
							{
								"type": "ActionSet",
								"actions": [
									{
										"type": "Action.Submit",
										"title": "📎 Attach",
										"associatedInputs": "none",
										"data": {
											"msteams": {"type": "task/fetch"},
											"action": "open_expense_upload",
											"upload_url": upload_url,
											"upload_token": upload_token,
										},
									}
								],
							}
						],
					},
					{
						"type": "Column",
						"width": 3,
						"verticalContentAlignment": "Center",
						"items": [
							{
								"type": "Input.Text",
								"id": f"description_{idx}",
								"isRequired": is_first,
								"errorMessage": "Required",
								"placeholder": "Description",
							}
						],
					},
					{
						"type": "Column",
						"width": 2,
						"verticalContentAlignment": "Center",
						"items": [
							{
								"type": "Input.Number",
								"id": f"amount_{idx}",
								"isRequired": is_first,
								"errorMessage": "Required",
								"min": 1,
								"placeholder": "0.00",
							}
						],
					},
				],
			},
		],
	}


def _send_apply_expense_card(
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	default_date: str | None = None,
) -> None:
	employee = _get_employee_for_user(resolved_email)
	if not employee:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Could not find an active Employee record linked to your email.",
			settings,
		)
		return

	expense_types = frappe.get_all("Expense Claim Type", pluck="name", order_by="name asc", limit=30)
	if not expense_types:
		send_bot_text_reply(service_url, conversation_id, "No Expense Claim Types are configured in ERPNext.", settings)
		return

	choices = [{"title": et, "value": et} for et in expense_types]
	exp_date = default_date or nowdate()
	dept_line = f"{employee.get('designation') or ''} | {employee.get('department') or ''}".strip(" |")
	subtitle_text = f"{employee['employee_name']} ({dept_line})" if dept_line else employee["employee_name"]

	upload_token = secrets.token_urlsafe(24)
	frappe.cache().set_value(
		f"teams_expense_upload:{upload_token}",
		{
			"email": resolved_email,
			"service_url": service_url,
			"conversation_id": conversation_id,
			"files": [],
		},
		expires_in_sec=3600,
	)
	base_url = get_erpnext_base_url(settings).rstrip("/")
	upload_url = f"{base_url}/teams-expense-upload?token={upload_token}"

	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.5",
		"msteams": {"width": "Full"},
		"body": [
			{
				"type": "Container",
				"style": "accent",
				"bleed": True,
				"items": [
					{
						"type": "TextBlock",
						"text": "Apply Expense Claim",
						"weight": "Bolder",
						"size": "Large",
						"color": "Accent",
					},
					{
						"type": "TextBlock",
						"text": subtitle_text,
						"isSubtle": True,
						"spacing": "None",
						"size": "Small",
						"wrap": True,
					},
				],
			},
			{
				"type": "Container",
				"style": "emphasis",
				"spacing": "Medium",
				"items": [
					{
						"type": "ColumnSet",
						"columns": [
							{"type": "Column", "width": 2, "items": [{"type": "TextBlock", "text": "Expense Date *", "weight": "Bolder", "size": "Small", "color": "Accent"}]},
							{"type": "Column", "width": 2, "items": [{"type": "TextBlock", "text": "Expense Claim Type *", "weight": "Bolder", "size": "Small", "color": "Accent"}]},
							{"type": "Column", "width": 2, "items": [{"type": "TextBlock", "text": "Attach", "weight": "Bolder", "size": "Small", "color": "Accent"}]},
							{"type": "Column", "width": 3, "items": [{"type": "TextBlock", "text": "Description *", "weight": "Bolder", "size": "Small", "color": "Accent"}]},
							{"type": "Column", "width": 2, "items": [{"type": "TextBlock", "text": "Amount (INR) *", "weight": "Bolder", "size": "Small", "color": "Accent"}]},
						],
					}
				],
			},
			_build_expense_row_container(
				1, exp_date, choices, upload_url=upload_url, upload_token=upload_token, visible=True
			),
			{
				"type": "ActionSet",
				"id": "add_row_btn_1",
				"spacing": "Small",
				"actions": [
					{
						"type": "Action.ToggleVisibility",
						"title": "+ Add Row",
						"targetElements": [
							{"elementId": "expense_row_2", "isVisible": True},
							{"elementId": "add_row_btn_2", "isVisible": True},
							{"elementId": "add_row_btn_1", "isVisible": False},
						],
					}
				],
			},
			_build_expense_row_container(
				2, exp_date, choices, upload_url=upload_url, upload_token=upload_token, visible=False
			),
			{
				"type": "ActionSet",
				"id": "add_row_btn_2",
				"isVisible": False,
				"spacing": "Small",
				"actions": [
					{
						"type": "Action.ToggleVisibility",
						"title": "+ Add Row",
						"targetElements": [
							{"elementId": "expense_row_3", "isVisible": True},
							{"elementId": "add_row_btn_2", "isVisible": False},
						],
					}
				],
			},
			_build_expense_row_container(
				3, exp_date, choices, upload_url=upload_url, upload_token=upload_token, visible=False
			),
		],
		"actions": [
			{
				"type": "Action.Submit",
				"title": "Submit Expense Claim",
				"style": "positive",
				"data": {"action": "submit_expense_claim", "upload_token": upload_token},
			},
		],
	}
	_send_card(service_url, conversation_id, card, "Apply Expense Claim", settings)


def handle_submit_expense_claim(
	value: dict[str, Any],
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	reply_to_id: str | None = None,
) -> None:
	"""Create an Expense Claim (with 1–3 expense rows) from the Teams Adaptive Card."""
	employee = _get_employee_for_user(resolved_email)
	if not employee:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Could not find an active Employee record linked to your email.",
			settings,
		)
		return

	expense_rows: list[dict[str, Any]] = []
	for idx in (1, 2, 3):
		exp_date = (value.get(f"expense_date_{idx}") or "").strip()
		exp_type = (value.get(f"expense_type_{idx}") or "").strip()
		amount = flt(value.get(f"amount_{idx}"))
		desc = (value.get(f"description_{idx}") or "").strip()
		attach = (value.get(f"attach_{idx}") or "").strip()

		if idx == 1 or any([exp_date, exp_type, amount > 0, desc, attach]):
			if not (exp_date and exp_type and amount > 0 and desc):
				send_bot_text_reply(
					service_url,
					conversation_id,
					f"Please fill in all mandatory fields for Expense Row {idx}: Expense Date, Expense Claim Type, Amount (> 0), and Description.",
					settings,
				)
				return
			row_data: dict[str, Any] = {
				"expense_date": exp_date,
				"expense_type": exp_type,
				"amount": amount,
				"sanctioned_amount": amount,
				"description": f"{desc} ({attach})" if attach else desc,
			}
			expense_rows.append(row_data)

	expense_approver = (
		(frappe.db.get_value("Employee", employee["name"], "expense_approver") or "").strip()
		or _resolve_employee_leave_approver(employee["name"])
	)
	if not expense_approver:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"No Expense Approver is configured on your Employee record. Please contact HR.",
			settings,
		)
		return

	original_user = frappe.session.user
	created_name = None
	workflow_state = None
	try:
		if resolved_email and frappe.db.exists("User", resolved_email):
			frappe.set_user(resolved_email)
		upload_token = (value.get("upload_token") or "").strip()
		cached_files: list[dict[str, Any]] = []
		cache_key = ""
		if upload_token:
			cache_key = f"teams_expense_upload:{upload_token}"
			cached = frappe.cache().get_value(cache_key) or {}
			cached_files = list(cached.get("files") or [])

		detail_meta = frappe.get_meta("Expense Claim Detail")
		attach_field = (
			"custom_attach"
			if detail_meta.has_field("custom_attach")
			else ("attach" if detail_meta.has_field("attach") else None)
		)
		if attach_field and cached_files:
			for idx, row_data in enumerate(expense_rows):
				file_info = cached_files[idx] if idx < len(cached_files) else cached_files[0]
				if file_info.get("file_url"):
					row_data[attach_field] = file_info["file_url"]

		doc = frappe.get_doc(
			{
				"doctype": "Expense Claim",
				"employee": employee["name"],
				"expense_approver": expense_approver,
				"posting_date": nowdate(),
				"expenses": expense_rows,
				"remark": expense_rows[0]["description"],
			}
		)
		doc.insert(ignore_permissions=True)
		created_name = doc.name

		if cache_key and cached_files:
			for file_info in cached_files:
				file_name_id = file_info.get("name")
				if file_name_id and frappe.db.exists("File", file_name_id):
					frappe.db.set_value(
						"File",
						file_name_id,
						{"attached_to_doctype": "Expense Claim", "attached_to_name": created_name},
					)
			frappe.cache().delete_value(cache_key)

		workflow_state = _auto_submit_leave_workflow(doc)
		frappe.db.commit()
	except Exception as exc:
		frappe.log_error(title="Teams Apply Expense Claim Error", message=frappe.get_traceback())
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Could not create expense claim: {exc}",
			settings,
		)
		return
	finally:
		frappe.set_user(original_user)

	total_amount = sum(flt(r["amount"]) for r in expense_rows)
	state_suffix = f" (Status: **{workflow_state or 'Draft'}**)"
	if reply_to_id:
		_lock_submitted_expense_card(
			employee=employee,
			claim_name=created_name,
			expense_rows=expense_rows,
			total_amount=total_amount,
			status_label=workflow_state or "Draft",
			service_url=service_url,
			conversation_id=conversation_id,
			reply_to_id=reply_to_id,
			settings=settings,
		)
	send_bot_text_reply(
		service_url,
		conversation_id,
		f"Expense Claim **{created_name}** ({len(expense_rows)} item(s), Total: INR {total_amount:,.2f}) has been submitted{state_suffix}.",
		settings,
	)


def _lock_submitted_expense_card(
	*,
	employee: dict[str, Any],
	claim_name: str,
	expense_rows: list[dict[str, Any]],
	total_amount: float,
	status_label: str,
	service_url: str,
	conversation_id: str,
	reply_to_id: str,
	settings,
) -> None:
	"""Replace the Apply Expense Claim card with a read-only table summary."""
	dept_line = f"{employee.get('designation') or ''} | {employee.get('department') or ''}".strip(" |")
	subtitle_text = f"{employee['employee_name']} ({dept_line})" if dept_line else employee["employee_name"]

	table_rows: list[dict[str, Any]] = [
		{
			"type": "TableRow",
			"style": "accent",
			"cells": [
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Date", "weight": "Bolder", "size": "Small", "color": "Accent"}]},
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Type", "weight": "Bolder", "size": "Small", "color": "Accent"}]},
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Description", "weight": "Bolder", "size": "Small", "color": "Accent"}]},
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Amount", "weight": "Bolder", "size": "Small", "color": "Accent", "horizontalAlignment": "Right"}]},
			],
		}
	]
	for idx, row in enumerate(expense_rows):
		table_rows.append(
			{
				"type": "TableRow",
				"style": "emphasis" if idx % 2 == 1 else "default",
				"cells": [
					{"type": "TableCell", "items": [{"type": "TextBlock", "text": format_date(row["expense_date"]), "size": "Small"}]},
					{"type": "TableCell", "items": [{"type": "TextBlock", "text": row["expense_type"], "size": "Small", "wrap": True}]},
					{"type": "TableCell", "items": [{"type": "TextBlock", "text": row["description"], "size": "Small", "wrap": True}]},
					{"type": "TableCell", "items": [{"type": "TextBlock", "text": f"{flt(row['amount']):,.2f}", "size": "Small", "weight": "Bolder", "horizontalAlignment": "Right"}]},
				],
			}
		)

	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.5",
		"body": [
			{
				"type": "Container",
				"style": "good",
				"bleed": True,
				"items": [
					{
						"type": "TextBlock",
						"text": "Expense Claim Submitted",
						"weight": "Bolder",
						"size": "Large",
						"color": "Good",
					},
					{
						"type": "TextBlock",
						"text": subtitle_text,
						"isSubtle": True,
						"spacing": "None",
						"size": "Small",
						"wrap": True,
					},
				],
			},
			{
				"type": "FactSet",
				"spacing": "Medium",
				"separator": True,
				"facts": [
					{"title": "Claim ID:", "value": claim_name},
					{"title": "Status:", "value": status_label},
					{"title": "Total (INR):", "value": f"{total_amount:,.2f}"},
				],
			},
			{
				"type": "Table",
				"spacing": "Medium",
				"firstRowAsHeader": True,
				"showGridLines": True,
				"gridStyle": "accent",
				"columns": [{"width": 2}, {"width": 2}, {"width": 3}, {"width": 2}],
				"rows": table_rows,
			},
		],
	}
	try:
		update_bot_adaptive_card(service_url, conversation_id, reply_to_id, card, settings)
	except Exception:
		frappe.log_error(title="Teams Lock Expense Card Warning", message=frappe.get_traceback())


def handle_chat_attachments(
	attachments: list[dict[str, Any]],
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	"""Download file/image attachments sent in Teams chat and attach them to the user's latest Expense Claim."""
	import requests

	employee = _get_employee_for_user(resolved_email)
	if not employee:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Could not find an active Employee record linked to your email.",
			settings,
		)
		return

	latest_claim = frappe.db.get_value(
		"Expense Claim",
		{"employee": employee["name"], "docstatus": ["<", 2]},
		"name",
		order_by="creation desc",
	)
	if not latest_claim:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Please submit an Expense Claim first, then upload your receipt file/image here to attach it.",
			settings,
		)
		return

	from teams_integration.integrations.teams_bot import get_bot_access_token

	token = get_bot_access_token(settings)
	timeout = cint(settings.request_timeout_seconds) or 15
	attached_names: list[str] = []

	for att in attachments:
		download_url = (att.get("content") or {}).get("downloadUrl") or att.get("contentUrl")
		if not download_url:
			continue
		filename = (att.get("name") or "").strip() or "teams_receipt"
		try:
			headers = {"Authorization": f"Bearer {token}"} if "smba.trafficmanager.net" in download_url or "botframework.com" in download_url else {}
			resp = requests.get(download_url, headers=headers, timeout=timeout)
			if not resp.ok:
				continue
			file_doc = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": filename,
					"attached_to_doctype": "Expense Claim",
					"attached_to_name": latest_claim,
					"content": resp.content,
					"is_private": 1,
				}
			)
			file_doc.insert(ignore_permissions=True)
			attached_names.append(filename)
		except Exception:
			frappe.log_error(title="Teams Chat File Attach Error", message=frappe.get_traceback())

	if attached_names:
		frappe.db.commit()
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Attached **{', '.join(attached_names)}** to Expense Claim **{latest_claim}**.",
			settings,
		)
	else:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Could not download the attached file from Teams. Please try uploading it again.",
			settings,
		)


def allow_teams_task_module_embedding(response=None, request=None):
	"""Allow Microsoft Teams to host the receipt uploader page in its task-module iframe.

	Frappe/nginx send ``X-Frame-Options: SAMEORIGIN`` by default which makes the
	Teams popup open blank because the iframe is from a different origin.
	``Content-Security-Policy: frame-ancestors`` overrides X-Frame-Options in
	modern Teams clients, so scope the relaxed policy to this one tokenised page.
	"""
	if response is None or request is None:
		return
	path = (getattr(request, "path", "") or "").rstrip("/")
	if path != "/teams-expense-upload":
		return
	frame_ancestors = (
		"'self' "
		"https://teams.microsoft.com https://*.teams.microsoft.com "
		"https://teams.cloud.microsoft https://*.teams.cloud.microsoft "
		"https://*.cloud.microsoft "
		"https://teams.live.com https://*.teams.live.com "
		"https://local.teams.office.com https://*.office.com "
		"https://*.skype.com https://*.microsoft.com https://*.microsoft.us"
	)
	response.headers.pop("X-Frame-Options", None)
	existing = (response.headers.get("Content-Security-Policy") or "").strip()
	if existing and "frame-ancestors" not in existing.lower():
		response.headers["Content-Security-Policy"] = f"{existing}; frame-ancestors {frame_ancestors}"
	else:
		response.headers["Content-Security-Policy"] = f"frame-ancestors {frame_ancestors}"


@frappe.whitelist(allow_guest=True, methods=["POST"])
def upload_expense_receipt():
	"""Upload a receipt file from /teams-expense-upload using a valid upload token."""
	token = (frappe.form_dict.get("token") or "").strip()
	if not token:
		frappe.throw(_("Missing upload token."), frappe.PermissionError)

	cache_key = f"teams_expense_upload:{token}"
	cached = frappe.cache().get_value(cache_key)
	if not isinstance(cached, dict):
		frappe.throw(_("This upload link has expired. Please request a new Expense Claim card in Teams."), frappe.PermissionError)

	uploaded = frappe.request.files.get("file") if getattr(frappe.local, "request", None) else None
	if not uploaded:
		frappe.throw(_("Please select a file to upload."))

	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": uploaded.filename or "receipt",
			"content": uploaded.read(),
			"is_private": 0,
		}
	)
	file_doc.insert(ignore_permissions=True)

	files = list(cached.get("files") or [])
	files.append({"name": file_doc.name, "file_name": file_doc.file_name, "file_url": file_doc.file_url})
	cached["files"] = files
	frappe.cache().set_value(cache_key, cached, expires_in_sec=3600)
	frappe.db.commit()

	return {"ok": True, "file_name": file_doc.file_name, "files": files}


def _auto_submit_leave_workflow(doc) -> str | None:
	"""Automatically advance a newly created Leave Application out of Draft via its active Workflow."""
	from frappe.model.workflow import apply_workflow, get_transitions, get_workflow_name

	workflow_name = get_workflow_name(doc.doctype)
	if not workflow_name:
		return None

	transitions = get_transitions(doc) or []
	if not transitions:
		return doc.get("workflow_state")

	forward = [
		t for t in transitions
		if not any(bad in (t.get("action") or "").lower() for bad in ("cancel", "reject", "withdraw"))
		and not any(bad in (t.get("next_state") or "").lower() for bad in ("cancel", "reject", "draft"))
	]
	if not forward:
		return doc.get("workflow_state")

	preferred = next(
		(
			t for t in forward
			if any(kw in (t.get("action") or "").lower() or kw in (t.get("next_state") or "").lower()
			       for kw in ("submit", "approval", "pending", "open"))
		),
		forward[0],
	)

	updated = apply_workflow(doc, preferred["action"])
	return (updated.get("workflow_state") if updated else None) or doc.get("workflow_state")


def _get_non_working_dates_in_range(employee: dict[str, Any], from_date: str, to_date: str) -> tuple[list[str], int]:
	"""Return (formatted_non_working_dates, total_days) for Saturday, Sunday, or Holiday List dates."""
	start_dt = getdate(from_date)
	end_dt = getdate(to_date)
	if end_dt < start_dt:
		return [], 0

	holiday_list = (employee or {}).get("holiday_list")
	if not holiday_list:
		company = (employee or {}).get("company") or frappe.defaults.get_global_default("company")
		if company:
			holiday_list = frappe.db.get_value("Company", company, "default_holiday_list")

	holiday_dates: set[str] = set()
	if holiday_list:
		rows = frappe.get_all(
			"Holiday",
			filters={"parent": holiday_list, "holiday_date": ["between", [str(start_dt), str(end_dt)]]},
			pluck="holiday_date",
		)
		holiday_dates = {str(d) for d in rows}

	non_working: list[str] = []
	total_days = (end_dt - start_dt).days + 1
	for i in range(total_days):
		cur = add_days(str(start_dt), i)
		cur_dt = getdate(cur)
		if cur_dt.weekday() in (5, 6) or str(cur_dt) in holiday_dates:
			non_working.append(format_date(cur_dt))

	return non_working, total_days


def _get_working_dates_in_range(employee: dict[str, Any], from_date: str, to_date: str) -> list[str]:
	"""Return list of YYYY-MM-DD working dates excluding Saturday, Sunday, and Holiday List dates."""
	start_dt = getdate(from_date)
	end_dt = getdate(to_date)
	if end_dt < start_dt:
		return []

	holiday_list = (employee or {}).get("holiday_list")
	if not holiday_list:
		company = (employee or {}).get("company") or frappe.defaults.get_global_default("company")
		if company:
			holiday_list = frappe.db.get_value("Company", company, "default_holiday_list")

	holiday_dates: set[str] = set()
	if holiday_list:
		rows = frappe.get_all(
			"Holiday",
			filters={"parent": holiday_list, "holiday_date": ["between", [str(start_dt), str(end_dt)]]},
			pluck="holiday_date",
		)
		holiday_dates = {str(d) for d in rows}

	working: list[str] = []
	total_days = (end_dt - start_dt).days + 1
	for i in range(total_days):
		cur = add_days(str(start_dt), i)
		cur_dt = getdate(cur)
		if cur_dt.weekday() not in (5, 6) and str(cur_dt) not in holiday_dates:
			working.append(str(cur_dt))

	return working


def _get_employee_for_user(email: str) -> dict[str, Any] | None:
	return frappe.db.get_value(
		"Employee",
		{"user_id": email, "status": "Active"},
		["name", "employee_name", "first_name", "user_id", "department", "designation", "company", "holiday_list", "reports_to"],
		as_dict=True,
	)


def _resolve_employee_leave_approver(employee_id: str) -> str | None:
	"""Resolve the employee's Leave Approver via HRMS helper, Employee.leave_approver, or reports_to."""
	try:
		from hrms.hr.doctype.leave_application.leave_application import get_leave_approver

		approver = (get_leave_approver(employee_id) or "").strip()
		if approver:
			return approver
	except Exception:
		pass

	approver = (frappe.db.get_value("Employee", employee_id, "leave_approver") or "").strip()
	if approver:
		return approver

	reports_to = frappe.db.get_value("Employee", employee_id, "reports_to")
	if reports_to:
		mgr_user = (frappe.db.get_value("Employee", reports_to, "user_id") or "").strip()
		if mgr_user:
			return mgr_user

	return None


def _send_card(service_url: str, conversation_id: str, card: dict[str, Any], summary: str, settings) -> None:
	send_bot_card_to_conversation(
		service_url,
		conversation_id,
		card,
		settings,
		summary_text=summary,
	)


def _get_card_reference_fields(doctype: str) -> list[str]:
	meta = frappe.get_meta(doctype)
	return [
		field
		for field in ("custom_teams_card_activity_id", "custom_teams_card_conversation_id")
		if meta.has_field(field)
	]


def _get_pending_approval_rows(resolved_email: str, limit: int | None = 10) -> list[dict[str, Any]]:
	"""Return pending approvals handled by ``resolved_email`` across Leave, Expense and Regularization."""
	rows: list[dict[str, Any]] = []
	max_rows = limit if limit is not None else 1000

	try:
		pending_leaves = frappe.get_all(
			"Leave Application",
			filters={"leave_approver": resolved_email, "status": "Open", "docstatus": 0},
			fields=[
				"name",
				"employee_name",
				"leave_type",
				"from_date",
				"to_date",
				"total_leave_days",
				*_get_card_reference_fields("Leave Application"),
			],
			order_by="creation desc",
			limit=max_rows,
		)
		for row in pending_leaves:
			rows.append(
				{
					"doctype": "Leave Application",
					"docname": row.name,
					"kind": "Leave",
					"employee": row.employee_name or row.name,
					"detail": (
						f"{row.leave_type or '-'}: {format_date(row.from_date)} – "
						f"{format_date(row.to_date)} ({flt(row.total_leave_days):g}d)"
					),
					"card_activity_id": (row.get("custom_teams_card_activity_id") or "").strip(),
					"card_conversation_id": (row.get("custom_teams_card_conversation_id") or "").strip(),
				}
			)
	except Exception:
		frappe.log_error(title="Teams Pending Approvals: Leave Query Error", message=frappe.get_traceback())

	if frappe.db.exists("DocType", "Expense Claim"):
		meta = frappe.get_meta("Expense Claim")
		if meta.has_field("expense_approver") and meta.has_field("approval_status"):
			try:
				pending_expenses = frappe.get_all(
					"Expense Claim",
					filters={"expense_approver": resolved_email, "approval_status": "Draft", "docstatus": 0},
					fields=[
						"name",
						"employee_name",
						"total_claimed_amount",
						*_get_card_reference_fields("Expense Claim"),
					],
					order_by="creation desc",
					limit=max_rows,
				)
				for row in pending_expenses:
					rows.append(
						{
							"doctype": "Expense Claim",
							"docname": row.name,
							"kind": "Expense",
							"employee": row.employee_name or row.name,
							"detail": f"Claim amount: {flt(row.total_claimed_amount):,.2f}",
							"card_activity_id": (row.get("custom_teams_card_activity_id") or "").strip(),
							"card_conversation_id": (row.get("custom_teams_card_conversation_id") or "").strip(),
						}
					)
			except Exception:
				frappe.log_error(title="Teams Pending Approvals: Expense Query Error", message=frappe.get_traceback())

	if frappe.db.exists("DocType", "Attendance Regularization"):
		meta = frappe.get_meta("Attendance Regularization")
		if meta.has_field("leave_approver"):
			to_field = "to_date" if meta.has_field("to_date") else ("date" if meta.has_field("date") else None)
			fields = ["name", "employee_name", "from_date"]
			if to_field:
				fields.append(to_field)
			if meta.has_field("attendance_status"):
				fields.append("attendance_status")
			fields.extend(_get_card_reference_fields("Attendance Regularization"))
			try:
				pending_regs = frappe.get_all(
					"Attendance Regularization",
					filters={"leave_approver": resolved_email, "docstatus": 0},
					fields=fields,
					order_by="creation desc",
					limit=max_rows,
				)
				for row in pending_regs:
					from_date = row.get("from_date")
					to_date = row.get(to_field) if to_field else None
					if from_date and to_date and str(getdate(from_date)) != str(getdate(to_date)):
						detail = f"{format_date(from_date)} – {format_date(to_date)}"
					elif from_date:
						detail = format_date(from_date)
					else:
						detail = "-"
					if row.get("attendance_status"):
						detail += f" • {row.attendance_status}"
					rows.append(
						{
							"doctype": "Attendance Regularization",
							"docname": row.name,
							"kind": "Regularization",
							"employee": row.employee_name or row.name,
							"detail": detail,
							"card_activity_id": (row.get("custom_teams_card_activity_id") or "").strip(),
							"card_conversation_id": (row.get("custom_teams_card_conversation_id") or "").strip(),
						}
					)
			except Exception:
				frappe.log_error(
					title="Teams Pending Approvals: Regularization Query Error",
					message=frappe.get_traceback(),
				)

	return rows


def _get_teams_message_url(conversation_id: str, activity_id: str) -> str:
	"""Return a Microsoft Teams deep link to a specific bot message, or an empty string."""
	chat_id = (conversation_id or "").strip()
	message_id = (activity_id or "").strip()
	if not (chat_id and message_id):
		return ""
	context = quote('{"contextType":"chat"}', safe="")
	return (
		f"https://teams.microsoft.com/l/message/{quote(chat_id, safe=':@')}/"
		f"{quote(message_id, safe=':@')}?context={context}"
	)


def _get_pending_approval_url(base_url: str, doctype: str, docname: str) -> str:
	slug = {
		"Leave Application": "leave-application",
		"Expense Claim": "expense-claim",
		"Attendance Regularization": "attendance-regularization",
	}.get(doctype, doctype.lower().replace(" ", "-"))
	return f"{base_url}/app/{slug}/{frappe.utils.quote(str(docname))}"


def _send_pending_approvals(resolved_email: str, service_url: str, conversation_id: str, settings) -> None:
	rows = _get_pending_approval_rows(resolved_email, limit=10)
	if not rows:
		send_bot_text_reply(service_url, conversation_id, "You have no pending approvals.", settings)
		return

	base_url = (settings.erpnext_base_url or get_url()).rstrip("/")
	for row in rows:
		row["url"] = _get_pending_approval_url(base_url, row["doctype"], row["docname"])
		row["link_url"] = (
			_get_teams_message_url(row.get("card_conversation_id"), row.get("card_activity_id"))
			or row["url"]
		)
	total_count = len(rows)

	table_rows: list[dict[str, Any]] = [
		{
			"type": "TableRow",
			"style": "accent",
			"cells": [
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Type", "weight": "Bolder", "size": "Small", "color": "Accent", "wrap": True}]},
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Employee", "weight": "Bolder", "size": "Small", "color": "Accent", "wrap": True}]},
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Details", "weight": "Bolder", "size": "Small", "color": "Accent", "wrap": True}]},
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Link", "weight": "Bolder", "size": "Small", "color": "Accent", "wrap": True}]},
			],
		}
	]
	for idx, row in enumerate(rows):
		table_rows.append(
			{
				"type": "TableRow",
				"style": "emphasis" if idx % 2 == 1 else "default",
				"cells": [
					{
						"type": "TableCell",
						"verticalContentAlignment": "Center",
						"items": [{"type": "TextBlock", "text": row["kind"], "size": "Small", "weight": "Bolder", "wrap": True}],
					},
					{
						"type": "TableCell",
						"verticalContentAlignment": "Center",
						"items": [
							{
								"type": "TextBlock",
								"text": row["employee"],
								"size": "Small",
								"weight": "Bolder",
								"wrap": True,
							}
						],
					},
					{
						"type": "TableCell",
						"verticalContentAlignment": "Center",
						"items": [{"type": "TextBlock", "text": row["detail"], "size": "Small", "wrap": True}],
					},
					{
						"type": "TableCell",
						"verticalContentAlignment": "Center",
						"items": [
							{
								"type": "ActionSet",
								"actions": [
									{
										"type": "Action.Submit",
										"title": "Open",
										"data": {
											"action": "open_pending_approval",
											"doctype": row["doctype"],
											"docname": row["docname"],
										},
									}
								],
							}
						],
					},
				],
			}
		)

	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.5",
		"msteams": {"width": "Full"},
		"body": [
			{
				"type": "TextBlock",
				"text": f"Pending Approvals ({total_count})",
				"weight": "Bolder",
				"size": "Medium",
				"wrap": True,
			},
			{
				"type": "Table",
				"spacing": "Medium",
				"firstRowAsHeader": True,
				"showGridLines": True,
				"gridStyle": "accent",
				"columns": [{"width": 2}, {"width": 2}, {"width": 4}, {"width": 2}],
				"rows": table_rows,
			},
		],
		"actions": [
			{
				"type": "Action.OpenUrl",
				"title": "Open Approvals in ERPNext",
				"url": f"{base_url}/app/leave-application?status=Open",
			}
		],
	}
	_send_card(service_url, conversation_id, card, f"Pending Approvals ({total_count})", settings)


def handle_open_pending_approval(
	value: dict[str, Any],
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	"""Send the interactive approval card for a clicked pending approval item in Teams."""
	doctype = (value.get("doctype") or "").strip()
	docname = (value.get("docname") or "").strip()
	if not doctype or not docname:
		send_bot_text_reply(service_url, conversation_id, "Invalid approval item.", settings)
		return

	try:
		doc = frappe.get_doc(doctype, docname)
	except Exception:
		send_bot_text_reply(service_url, conversation_id, f"Could not find {doctype} {docname}.", settings)
		return

	from teams_integration.integrations.teams_bot import (
		build_attendance_regularization_approval_card,
		build_expense_claim_approval_card,
		build_leave_approval_card,
	)
	from teams_integration.integrations.teams_notification import (
		build_approver_payload,
		build_attendance_regularization_approver_payload,
		build_expense_claim_approver_payload,
		resolve_leave_approver,
	)

	if doctype == "Leave Application":
		payload = build_approver_payload(doc, settings)
		card = build_leave_approval_card(payload)
		summary = f"Leave Approval Request: {doc.employee_name} ({doc.name})"
	elif doctype == "Expense Claim":
		payload = build_expense_claim_approver_payload(doc, settings)
		card = build_expense_claim_approval_card(payload)
		summary = f"Expense Claim Approval Request: {doc.employee_name} ({doc.name})"
	elif doctype == "Attendance Regularization":
		approver = resolve_leave_approver(doc)
		payload = build_attendance_regularization_approver_payload(doc, settings, approver=approver)
		card = build_attendance_regularization_approval_card(payload)
		summary = f"Attendance Regularization Approval Request: {doc.employee_name} ({doc.name})"
	else:
		send_bot_text_reply(service_url, conversation_id, f"Unsupported approval type: {doctype}", settings)
		return

	_send_card(service_url, conversation_id, card, summary, settings)


def _handle_leave_balance_query(
	raw_text: str,
	resolved_email: str,
	first_name: str,
	leave_type: str | None,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	if _mentions_self(raw_text.lower()):
		target_emp, err = None, None
	else:
		target_emp, err = _find_target_employee(raw_text, resolved_email, leave_type=leave_type)

	if err:
		send_bot_text_reply(service_url, conversation_id, err, settings)
		return

	_send_leave_balance(
		resolved_email=resolved_email,
		first_name=first_name,
		service_url=service_url,
		conversation_id=conversation_id,
		settings=settings,
		target_employee=target_emp,
		leave_type=leave_type,
	)


def _get_employee_leave_balances(
	employee_id: str,
	as_of_date: str,
	leave_type: str | None = None,
) -> list[dict[str, Any]]:
	"""Return assigned leave types and balances for an employee as of ``as_of_date``."""
	alloc_filters: dict[str, Any] = {
		"employee": employee_id,
		"docstatus": 1,
		"from_date": ["<=", as_of_date],
		"to_date": [">=", as_of_date],
	}
	if leave_type:
		alloc_filters["leave_type"] = leave_type

	allocations = frappe.get_all(
		"Leave Allocation",
		filters=alloc_filters,
		fields=["leave_type", "total_leaves_allocated"],
		order_by="leave_type asc",
	)

	from hrms.hr.doctype.leave_application.leave_application import (
		get_leave_balance_on,
		get_leave_details,
	)

	try:
		details = get_leave_details(employee_id, as_of_date)
		allocation_map = details.get("leave_allocation") or {}
	except Exception:
		allocation_map = {}

	rows: list[dict[str, Any]] = []
	if allocation_map:
		for lt_name, info in allocation_map.items():
			if leave_type and lt_name != leave_type:
				continue
			rows.append(
				{
					"leave_type": lt_name,
					"allocated": flt(info.get("total_leaves")),
					"taken": flt(info.get("leaves_taken")),
					"remaining": flt(info.get("remaining_leaves")),
				}
			)
	elif allocations:
		seen_types: set[str] = set()
		for alloc in allocations:
			if alloc.leave_type in seen_types:
				continue
			seen_types.add(alloc.leave_type)
			balance = flt(get_leave_balance_on(employee_id, alloc.leave_type, as_of_date))
			allocated = flt(alloc.total_leaves_allocated)
			rows.append(
				{
					"leave_type": alloc.leave_type,
					"allocated": allocated,
					"taken": max(allocated - balance, 0),
					"remaining": balance,
				}
			)

	return rows


def _send_leave_balance(
	resolved_email: str,
	first_name: str,
	service_url: str,
	conversation_id: str,
	settings,
	target_employee: dict[str, Any] | None = None,
	leave_type: str | None = None,
) -> None:
	employee = target_employee or _get_employee_for_user(resolved_email)
	if not employee:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Could not find an active Employee record linked to your email.",
			settings,
		)
		return

	balances = _get_employee_leave_balances(employee["name"], nowdate(), leave_type=leave_type)
	if not balances:
		lt_label = f" for **{leave_type}**" if leave_type else ""
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"No active leave allocations{lt_label} found for **{employee['employee_name']}**.",
			settings,
		)
		return

	facts = [
		{
			"title": row["leave_type"],
			"value": f"{row['remaining']:g} Days remaining (Allocated: {row['allocated']:g}, Used: {row['taken']:g})",
		}
		for row in balances
	]
	title = (
		f"{leave_type} Balance • {employee['employee_name']}"
		if leave_type
		else f"Leave Balance • {employee['employee_name']}"
	)
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{
				"type": "TextBlock",
				"text": title,
				"weight": "Bolder",
				"size": "Medium",
				"wrap": True,
			},
			{"type": "FactSet", "facts": facts},
		],
	}
	_send_card(service_url, conversation_id, card, title, settings)


def _send_apply_leave_card(
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	default_from_date: str | None = None,
	default_to_date: str | None = None,
	default_leave_type: str | None = None,
) -> None:
	employee = _get_employee_for_user(resolved_email)
	if not employee:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Could not find an active Employee record linked to your email.",
			settings,
		)
		return

	from_dt = default_from_date or nowdate()
	to_dt = default_to_date or from_dt

	policy_assignments = frappe.get_all(
		"Leave Policy Assignment",
		filters={"employee": employee["name"], "docstatus": 1},
		fields=["effective_from", "effective_to"],
		order_by="effective_from desc",
	)
	if policy_assignments:
		req_start = getdate(from_dt)
		req_end = getdate(to_dt)
		within_policy = any(
			p.effective_from
			and p.effective_to
			and getdate(p.effective_from) <= req_start
			and req_end <= getdate(p.effective_to)
			for p in policy_assignments
		)
		if not within_policy:
			latest = policy_assignments[0]
			send_bot_text_reply(
				service_url,
				conversation_id,
				f"No Leave Policy Assignment is active for {format_date(from_dt)}. Your current policy period is {format_date(latest.effective_from)} to {format_date(latest.effective_to)}.",
				settings,
			)
			return

	balances = _get_employee_leave_balances(employee["name"], from_dt)
	if not balances:
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"No active leave allocations are assigned to **{employee['employee_name']}**. Please contact HR.",
			settings,
		)
		return

	assigned_types = [row["leave_type"] for row in balances]
	choices = [
		{"title": f"{row['leave_type']} (Bal: {row['remaining']:g}d)", "value": row["leave_type"]}
		for row in balances
	]
	selected_lt = default_leave_type if default_leave_type in assigned_types else choices[0]["value"]

	table_rows: list[dict[str, Any]] = [
		{
			"type": "TableRow",
			"style": "accent",
			"cells": [
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Leave Type", "weight": "Bolder", "size": "Small", "color": "Accent"}]},
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Alloc", "weight": "Bolder", "size": "Small", "color": "Accent", "horizontalAlignment": "Right"}]},
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Used", "weight": "Bolder", "size": "Small", "color": "Accent", "horizontalAlignment": "Right"}]},
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Bal", "weight": "Bolder", "size": "Small", "color": "Accent", "horizontalAlignment": "Right"}]},
			],
		}
	]
	for idx, row in enumerate(balances):
		bal_color = "Good" if row["remaining"] > 0 else "Attention"
		used_color = "Warning" if row["taken"] > 0 else "Default"
		table_rows.append(
			{
				"type": "TableRow",
				"style": "emphasis" if idx % 2 == 1 else "default",
				"cells": [
					{"type": "TableCell", "verticalContentAlignment": "Center", "items": [{"type": "TextBlock", "text": row["leave_type"], "size": "Small", "weight": "Bolder", "wrap": True}]},
					{"type": "TableCell", "verticalContentAlignment": "Center", "items": [{"type": "TextBlock", "text": f"{row['allocated']:g}", "size": "Small", "color": "Accent", "horizontalAlignment": "Right"}]},
					{"type": "TableCell", "verticalContentAlignment": "Center", "items": [{"type": "TextBlock", "text": f"{row['taken']:g}", "size": "Small", "color": used_color, "isSubtle": row["taken"] <= 0, "horizontalAlignment": "Right"}]},
					{"type": "TableCell", "verticalContentAlignment": "Center", "items": [{"type": "TextBlock", "text": f"{row['remaining']:g}", "weight": "Bolder", "size": "Small", "color": bal_color, "horizontalAlignment": "Right"}]},
				],
			}
		)

	dept_line = f"{employee.get('designation') or ''} | {employee.get('department') or ''}".strip(" |")
	subtitle_text = f"{employee['employee_name']} ({dept_line})" if dept_line else employee["employee_name"]

	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.5",
		"body": [
			{
				"type": "Container",
				"style": "accent",
				"bleed": True,
				"items": [
					{
						"type": "TextBlock",
						"text": "Apply for Leave",
						"weight": "Bolder",
						"size": "Large",
						"color": "Accent",
					},
					{
						"type": "TextBlock",
						"text": subtitle_text,
						"isSubtle": True,
						"spacing": "None",
						"size": "Small",
						"wrap": True,
					},
				],
			},
			{
				"type": "Table",
				"spacing": "Medium",
				"firstRowAsHeader": True,
				"showGridLines": True,
				"gridStyle": "accent",
				"columns": [
					{"width": 3},
					{"width": 1},
					{"width": 1},
					{"width": 1},
				],
				"rows": table_rows,
			},
			{
				"type": "Container",
				"spacing": "Medium",
				"separator": True,
				"items": [
					{
						"type": "Input.ChoiceSet",
						"id": "leave_type",
						"label": "Leave Type",
						"style": "compact",
						"isRequired": True,
						"errorMessage": "Leave Type is required.",
						"value": selected_lt,
						"choices": choices,
					},
					{
						"type": "Input.Date",
						"id": "from_date",
						"label": "From Date",
						"isRequired": True,
						"errorMessage": "From Date is required.",
						"value": from_dt,
					},
					{
						"type": "Input.Date",
						"id": "to_date",
						"label": "To Date",
						"isRequired": True,
						"errorMessage": "To Date is required.",
						"value": to_dt,
					},
					{
						"type": "Input.Toggle",
						"id": "half_day",
						"title": "Half Day",
						"value": "0",
						"valueOn": "1",
						"valueOff": "0",
					},
					{
						"type": "Input.Date",
						"id": "half_day_date",
						"label": "Half Day Date (required if Half Day is checked for multi-day leave)",
						"isRequired": False,
					},
					{
						"type": "Input.Text",
						"id": "reason",
						"label": "Reason",
						"isRequired": True,
						"errorMessage": "Reason is required.",
						"isMultiline": True,
						"placeholder": "Enter reason for leave",
					},
				],
			},
		],
		"actions": [
			{
				"type": "Action.Submit",
				"title": "Submit Leave Request",
				"style": "positive",
				"data": {"action": "submit_leave_request"},
			}
		],
	}
	_send_card(service_url, conversation_id, card, "Apply for Leave", settings)


def _get_subordinate_employee_ids(root_employee_ids: list[str]) -> list[str]:
	"""Return all active Employee IDs in the reports_to hierarchy under root_employee_ids (inclusive)."""
	visited: set[str] = set()
	queue: list[str] = [emp_id for emp_id in root_employee_ids if emp_id]
	while queue:
		current = queue.pop(0)
		if current in visited:
			continue
		visited.add(current)
		direct_reports = frappe.get_all(
			"Employee",
			filters={"status": "Active", "reports_to": current},
			pluck="name",
		)
		for child in direct_reports:
			if child not in visited:
				queue.append(child)
	return list(visited)


def _get_authorized_employee_ids(resolved_email: str) -> list[str] | None:
	"""Return authorized Employee IDs via reports_to hierarchy, or None for full access.

	If the user has no User Permission for 'User' or 'Employee', they are treated as
	an administrator with visibility across all active employees.
	"""
	if resolved_email == "Administrator":
		return None

	user_perms = frappe.get_all(
		"User Permission",
		filters={"user": resolved_email, "allow": ["in", ["Employee", "User"]]},
		fields=["allow", "for_value"],
	)
	if not user_perms:
		return None

	root_ids: list[str] = []
	emp = _get_employee_for_user(resolved_email)
	if emp:
		root_ids.append(emp["name"])

	for perm in user_perms:
		if perm.allow == "Employee" and perm.for_value:
			root_ids.append(perm.for_value)
		elif perm.allow == "User" and perm.for_value:
			mapped_emp = frappe.db.get_value(
				"Employee", {"user_id": perm.for_value, "status": "Active"}, "name"
			)
			if mapped_emp:
				root_ids.append(mapped_emp)

	if not root_ids:
		return []

	return _get_subordinate_employee_ids(root_ids)


def _get_summary_team_ids(resolved_email: str) -> list[str] | None:
	"""Return active subordinate employee IDs for a manager, matching send_daily_management_summary."""
	manager = _get_employee_for_user(resolved_email)
	if not manager:
		return None
	subordinate_ids = [
		emp_id for emp_id in _get_subordinate_employee_ids([manager["name"]]) if emp_id != manager["name"]
	]
	if not subordinate_ids:
		return []
	return frappe.get_all("Employee", filters={"name": ["in", subordinate_ids], "status": "Active"}, pluck="name")


def _send_attendance_on_leave_list(
	resolved_email: str,
	target_date: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	"""Show employees On Leave for target_date matching the daily summary count."""
	team_ids = _get_summary_team_ids(resolved_email)
	date_label = format_date(target_date)
	if not team_ids:
		send_bot_text_reply(service_url, conversation_id, "No team members found under your hierarchy.", settings)
		return

	on_leave_ids = _get_team_on_leave_ids(team_ids, target_date)
	if not on_leave_ids:
		send_bot_text_reply(service_url, conversation_id, f"No employees are **On Leave** on {date_label}.", settings)
		return

	names = frappe.get_all(
		"Employee",
		filters={"name": ["in", list(on_leave_ids)], "status": "Active"},
		pluck="employee_name",
		order_by="employee_name asc",
	)
	lines = "\n".join(f"• **{n}**" for n in names)
	send_bot_text_reply(
		service_url,
		conversation_id,
		f"**On Leave ({date_label} — {len(names)}):**\n{lines}",
		settings,
	)


def _send_summary_present_list(
	resolved_email: str,
	target_date: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	"""Show employees Present on target_date matching the daily summary count."""
	team_ids = _get_summary_team_ids(resolved_email)
	date_label = format_date(target_date)
	if not team_ids:
		send_bot_text_reply(service_url, conversation_id, "No team members found under your hierarchy.", settings)
		return

	present_ids = _get_team_present_ids(team_ids, target_date)
	if not present_ids:
		send_bot_text_reply(service_url, conversation_id, f"No employees marked **Present** on {date_label}.", settings)
		return

	names = frappe.get_all(
		"Employee",
		filters={"name": ["in", list(present_ids)], "status": "Active"},
		pluck="employee_name",
		order_by="employee_name asc",
	)
	lines = "\n".join(f"• **{n}**" for n in names)
	send_bot_text_reply(service_url, conversation_id, f"**Present ({date_label} — {len(names)}):**\n{lines}", settings)


def _send_summary_absent_list(
	resolved_email: str,
	target_date: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	"""Show team members Absent on target_date matching the daily summary count."""
	team_ids = _get_summary_team_ids(resolved_email)
	date_label = format_date(target_date)
	if not team_ids:
		send_bot_text_reply(service_url, conversation_id, "No team members found under your hierarchy.", settings)
		return

	present_ids = _get_team_present_ids(team_ids, target_date)
	on_leave_ids = _get_team_on_leave_ids(team_ids, target_date)
	absent_ids = [eid for eid in team_ids if eid not in present_ids and eid not in on_leave_ids]
	if not absent_ids:
		send_bot_text_reply(service_url, conversation_id, f"No employees are **Absent** on {date_label}.", settings)
		return

	names = frappe.get_all(
		"Employee",
		filters={"name": ["in", absent_ids], "status": "Active"},
		pluck="employee_name",
		order_by="employee_name asc",
	)
	lines = "\n".join(f"• **{n}**" for n in names)
	send_bot_text_reply(service_url, conversation_id, f"**Absent ({date_label} — {len(names)}):**\n{lines}", settings)


def _send_who_is_on_leave(
	resolved_email: str,
	target_date: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	authorized_ids = _get_authorized_employee_ids(resolved_email)
	date_label = format_date(target_date)

	if authorized_ids is not None and not authorized_ids:
		send_bot_text_reply(service_url, conversation_id, f"No one in your team is on leave on {date_label}.", settings)
		return

	filters: dict[str, Any] = {
		"status": "Approved",
		"docstatus": 1,
		"from_date": ["<=", target_date],
		"to_date": [">=", target_date],
	}
	if authorized_ids is not None:
		filters["employee"] = ["in", authorized_ids]

	leaves = frappe.get_all(
		"Leave Application",
		filters=filters,
		fields=["employee_name", "leave_type"],
		order_by="employee_name asc",
		limit=50,
	)
	if not leaves:
		send_bot_text_reply(service_url, conversation_id, f"No one in your team is on leave on {date_label}.", settings)
		return

	lines = "\n".join(f"• {row.employee_name} ({row.leave_type})" for row in leaves)
	send_bot_text_reply(
		service_url,
		conversation_id,
		f"**On Leave ({date_label}):**\n{lines}",
		settings,
	)


def _send_team_availability(
	resolved_email: str,
	target_date: str,
	service_url: str,
	conversation_id: str,
	settings,
	include_names: bool = False,
) -> None:
	authorized_ids = _get_authorized_employee_ids(resolved_email)
	date_label = format_date(target_date)

	emp_filters: dict[str, Any] = {"status": "Active"}
	leave_filters: dict[str, Any] = {
		"status": "Approved",
		"docstatus": 1,
		"from_date": ["<=", target_date],
		"to_date": [">=", target_date],
	}
	if authorized_ids is not None:
		if not authorized_ids:
			send_bot_text_reply(service_url, conversation_id, "No team members found under your hierarchy.", settings)
			return
		emp_filters["name"] = ["in", authorized_ids]
		leave_filters["employee"] = ["in", authorized_ids]

	all_team = frappe.get_all("Employee", filters=emp_filters, fields=["name", "employee_name"], order_by="employee_name asc")
	on_leave_rows = frappe.get_all("Leave Application", filters=leave_filters, fields=["employee", "employee_name"])
	on_leave_ids = {r.employee for r in on_leave_rows}

	total = len(all_team)
	on_leave = len(on_leave_ids)
	available_members = [e for e in all_team if e["name"] not in on_leave_ids]
	available = len(available_members)

	body: list[dict[str, Any]] = [
		{
			"type": "TextBlock",
			"text": f"Team Availability ({date_label})",
			"weight": "Bolder",
			"size": "Medium",
		},
		{
			"type": "FactSet",
			"facts": [
				{"title": "Total Team Members", "value": str(total)},
				{"title": "Available", "value": str(available)},
				{"title": "On Leave", "value": str(on_leave)},
			],
		},
	]
	if include_names and available_members:
		names_preview = ", ".join(m["employee_name"] for m in available_members[:25])
		if len(available_members) > 25:
			names_preview += f" (+{len(available_members) - 25} more)"
		body.append(
			{
				"type": "TextBlock",
				"text": f"**Available:** {names_preview}",
				"wrap": True,
				"spacing": "Medium",
			}
		)

	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": body,
	}
	_send_card(service_url, conversation_id, card, f"Team Availability ({date_label})", settings)


def _handle_attendance_query(
	raw_text: str,
	resolved_email: str,
	target_date: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	cleaned = raw_text.lower()
	date_label = format_date(target_date)

	target_emp = None
	is_team_query = any(w in cleaned for w in ("who", "team", "all", "summary", "everyone"))
	if not is_team_query:
		if _mentions_self(cleaned):
			target_emp = _get_employee_for_user(resolved_email)
		else:
			target_emp, err = _find_target_employee(raw_text, resolved_email)
			if err:
				send_bot_text_reply(service_url, conversation_id, err, settings)
				return

	if target_emp:
		att = frappe.db.get_value(
			"Attendance",
			{"employee": target_emp["name"], "attendance_date": target_date, "docstatus": ["<", 2]},
			["status", "in_time", "out_time", "working_hours"],
			as_dict=True,
		)
		if not att:
			send_bot_text_reply(
				service_url,
				conversation_id,
				f"No attendance record found for **{target_emp['employee_name']}** on {date_label}.",
				settings,
			)
			return
		hrs_val = flt(att.get("working_hours"))
		if not hrs_val and att.get("in_time") and att.get("out_time"):
			try:
				hrs_val = flt(frappe.utils.time_diff_in_hours(att.out_time, att.in_time))
			except Exception:
				hrs_val = 0.0
		total_mins = max(int(round(hrs_val * 60)), 0)
		hh, mm = divmod(total_mins, 60)
		working_hrs = f"{hh:02d}:{mm:02d} hrs"
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"**{target_emp['employee_name']}** on {date_label}:\n• **Status:** {att.status}\n• **Working Hours:** {working_hrs}",
			settings,
		)
		return

	authorized_ids = _get_authorized_employee_ids(resolved_email)
	att_filters: dict[str, Any] = {"attendance_date": target_date, "docstatus": ["<", 2]}
	if authorized_ids is not None:
		if not authorized_ids:
			send_bot_text_reply(service_url, conversation_id, "No team members found under your hierarchy.", settings)
			return
		att_filters["employee"] = ["in", authorized_ids]

	records = frappe.get_all(
		"Attendance",
		filters=att_filters,
		fields=["employee_name", "status", "in_time"],
		order_by="employee_name asc",
		limit=100,
	)
	if not records:
		send_bot_text_reply(service_url, conversation_id, f"No attendance records found for {date_label}.", settings)
		return

	present_list = [r.employee_name for r in records if r.get("in_time")]
	wfh_list = [r.employee_name for r in records if r.status == "Work From Home"]
	absent_list = [r.employee_name for r in records if r.status in ("Absent", "On Leave") and not r.get("in_time")]

	if "who" in cleaned and "present" in cleaned or cleaned.strip() in ("present", "present today"):
		names = "\n".join(f"• {name}" for name in present_list[:30]) or "No one marked Present yet."
		send_bot_text_reply(service_url, conversation_id, f"**Present ({date_label} — {len(present_list)}):**\n{names}", settings)
		return

	if "absent" in cleaned:
		only_absent = [r.employee_name for r in records if r.status == "Absent"]
		names = "\n".join(f"• {name}" for name in only_absent[:30]) or "No one marked Absent."
		send_bot_text_reply(service_url, conversation_id, f"**Absent ({date_label} — {len(only_absent)}):**\n{names}", settings)
		return

	facts = [
		{"title": "Present", "value": str(len(present_list))},
		{"title": "Work From Home", "value": str(len(wfh_list))},
		{"title": "Absent / On Leave", "value": str(len(absent_list))},
	]
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{"type": "TextBlock", "text": f"Attendance Summary ({date_label})", "weight": "Bolder", "size": "Medium"},
			{"type": "FactSet", "facts": facts},
		],
	}
	_send_card(service_url, conversation_id, card, f"Attendance Summary ({date_label})", settings)


def _handle_leave_status_query(
	raw_text: str,
	resolved_email: str,
	target_date: str | None,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	cleaned = raw_text.lower()
	target_emp = None
	if _mentions_self(cleaned):
		target_emp = _get_employee_for_user(resolved_email)
	else:
		target_emp, err = _find_target_employee(raw_text, resolved_email)
		if err:
			send_bot_text_reply(service_url, conversation_id, err, settings)
			return
		if not target_emp:
			target_emp = _get_employee_for_user(resolved_email)

	if not target_emp:
		send_bot_text_reply(service_url, conversation_id, "Could not find an active Employee record.", settings)
		return

	filters: dict[str, Any] = {"employee": target_emp["name"], "docstatus": ["<", 2]}
	if target_date:
		filters["from_date"] = ["<=", target_date]
		filters["to_date"] = [">=", target_date]

	apps = frappe.get_all(
		"Leave Application",
		filters=filters,
		fields=["name", "leave_type", "from_date", "to_date", "total_leave_days", "status"],
		order_by="from_date desc",
		limit=8,
	)
	if not apps:
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"No leave applications found for **{target_emp['employee_name']}**.",
			settings,
		)
		return

	facts = [
		{
			"title": f"{a.leave_type} ({a.status})",
			"value": f"{format_date(a.from_date)} – {format_date(a.to_date)} ({flt(a.total_leave_days):g}d) • {a.name}",
		}
		for a in apps
	]
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{"type": "TextBlock", "text": f"Leave Requests • {target_emp['employee_name']}", "weight": "Bolder", "size": "Medium"},
			{"type": "FactSet", "facts": facts},
		],
	}
	_send_card(service_url, conversation_id, card, f"Leave Requests for {target_emp['employee_name']}", settings)


def _send_team_roster(resolved_email: str, service_url: str, conversation_id: str, settings) -> None:
	authorized_ids = _get_authorized_employee_ids(resolved_email)
	caller = _get_employee_for_user(resolved_email)

	emp_filters: dict[str, Any] = {"status": "Active"}
	if authorized_ids is not None:
		reportee_ids = [eid for eid in authorized_ids if not caller or eid != caller["name"]]
		if not reportee_ids:
			send_bot_text_reply(service_url, conversation_id, "No active employees currently report to you.", settings)
			return
		emp_filters["name"] = ["in", reportee_ids]

	members = frappe.get_all(
		"Employee",
		filters=emp_filters,
		fields=["name", "employee_name", "designation", "department"],
		order_by="employee_name asc",
		limit=30,
	)
	if not members:
		send_bot_text_reply(service_url, conversation_id, "No active employees found.", settings)
		return

	# Build Adaptive Card with Table for team roster
	rows = [
		{
			"type": "TableRow",
			"cells": [
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Name", "weight": "Bolder", "wrap": True}]},
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Designation", "weight": "Bolder", "wrap": True}]},
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Department", "weight": "Bolder", "wrap": True}]},
			],
		}
	]

	for m in members:
		rows.append(
			{
				"type": "TableRow",
				"cells": [
					{"type": "TableCell", "items": [{"type": "TextBlock", "text": m.employee_name, "wrap": True}]},
					{"type": "TableCell", "items": [{"type": "TextBlock", "text": m.designation or "-", "wrap": True}]},
					{"type": "TableCell", "items": [{"type": "TextBlock", "text": m.department or "-", "wrap": True}]},
				],
			}
		)

	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"msteams": {"width": "Full"},
		"body": [
			{
				"type": "TextBlock",
				"text": f"Team Members ({len(members)})",
				"weight": "Bolder",
				"size": "Medium",
			},
			{
				"type": "Table",
				"columns": [
					{"width": "stretch"},
					{"width": "stretch"},
					{"width": "stretch"},
				],
				"rows": rows,
			},
		],
	}

	_send_card(service_url, conversation_id, card, f"Team Members ({len(members)})", settings)


def _handle_employee_info_query(
	raw_text: str,
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	if _mentions_self(raw_text.lower()):
		target_emp = _get_employee_for_user(resolved_email)
	else:
		target_emp, err = _find_target_employee(raw_text, resolved_email)
		if err:
			send_bot_text_reply(service_url, conversation_id, err, settings)
			return
		if not target_emp:
			target_emp = _get_employee_for_user(resolved_email)

	if not target_emp:
		send_bot_text_reply(service_url, conversation_id, "Could not find the requested employee.", settings)
		return

	_send_employee_profile_card(target_emp, service_url, conversation_id, settings)


def _send_employee_profile_card(emp: dict[str, Any], service_url: str, conversation_id: str, settings) -> None:
	mgr_name = "-"
	if emp.get("reports_to"):
		mgr_name = frappe.db.get_value("Employee", emp["reports_to"], "employee_name") or emp["reports_to"]

	facts = [
		{"title": "Employee ID", "value": emp["name"]},
		{"title": "Department", "value": emp.get("department") or "-"},
		{"title": "Designation", "value": emp.get("designation") or "-"},
		{"title": "Email", "value": emp.get("user_id") or emp.get("company_email") or "-"},
		{"title": "Phone", "value": emp.get("cell_number") or "-"},
		{"title": "Reporting Manager", "value": mgr_name},
	]
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{"type": "TextBlock", "text": emp["employee_name"], "weight": "Bolder", "size": "Medium"},
			{"type": "FactSet", "facts": facts},
		],
	}
	_send_card(service_url, conversation_id, card, emp["employee_name"], settings)


_MONTH_MAP = {
	"jan": 1, "january": 1,
	"feb": 2, "february": 2,
	"mar": 3, "march": 3,
	"apr": 4, "april": 4,
	"may": 5,
	"jun": 6, "june": 6,
	"jul": 7, "july": 7,
	"aug": 8, "august": 8,
	"sep": 9, "sept": 9, "september": 9,
	"oct": 10, "october": 10,
	"nov": 11, "november": 11,
	"dec": 12, "december": 12,
}


def _parse_target_month(raw_text: str) -> tuple[int, int, str] | None:
	"""Return (month_num, year_num, month_label) if a month name appears in raw_text."""
	cleaned = raw_text.lower()
	month_names = "|".join(_MONTH_MAP.keys())
	match = re.search(rf"\b({month_names})(?:\s+(\d{{4}}))?\b", cleaned)
	if not match:
		return None
	mon_key, yr_str = match.groups()
	month_num = _MONTH_MAP[mon_key]
	year_num = int(yr_str) if yr_str else getdate(nowdate()).year
	month_label = datetime(year_num, month_num, 1).strftime("%B")
	return month_num, year_num, month_label


def _send_holidays_query(
	raw_text: str,
	resolved_email: str,
	target_date: str,
	explicit_date: bool,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	emp = _get_employee_for_user(resolved_email)
	holiday_list = (emp or {}).get("holiday_list")
	if not holiday_list:
		company = (emp or {}).get("company") or frappe.defaults.get_global_default("company")
		if company:
			holiday_list = frappe.db.get_value("Company", company, "default_holiday_list")

	if not holiday_list:
		send_bot_text_reply(service_url, conversation_id, "No Holiday List is configured.", settings)
		return

	cleaned = raw_text.lower()
	today = nowdate()
	is_past = any(w in cleaned for w in ("previous", "last", "past", "earlier"))
	month_info = _parse_target_month(raw_text)

	filters: dict[str, Any] = {"parent": holiday_list, "weekly_off": 0}
	order_by = "holiday_date asc"
	limit = 15

	if explicit_date:
		filters["holiday_date"] = target_date
		title = f"Holiday on {format_date(target_date)}"
		empty_msg = f"No holiday found on {format_date(target_date)} in **{holiday_list}**."
	elif month_info:
		month_num, year_num, month_label = month_info
		start_dt = f"{year_num}-{month_num:02d}-01"
		if month_num == 12:
			end_dt = f"{year_num}-12-31"
		else:
			end_dt = add_days(f"{year_num}-{month_num + 1:02d}-01", -1)
		filters["holiday_date"] = ["between", [start_dt, end_dt]]
		title = f"Holidays in {month_label} {year_num}"
		empty_msg = f"No holidays found in {month_label} {year_num} in **{holiday_list}**."
	elif is_past:
		filters["holiday_date"] = ["<", today]
		order_by = "holiday_date desc"
		limit = 5
		title = f"Previous Holidays ({holiday_list})"
		empty_msg = f"No previous holidays found in **{holiday_list}**."
	else:
		filters["holiday_date"] = [">=", today]
		limit = 8
		title = f"Upcoming Holidays ({holiday_list})"
		empty_msg = f"No upcoming holidays found in **{holiday_list}**."

	holidays = frappe.get_all(
		"Holiday",
		filters=filters,
		fields=["holiday_date", "description"],
		order_by=order_by,
		limit=limit,
	)
	if not holidays:
		send_bot_text_reply(service_url, conversation_id, empty_msg, settings)
		return

	facts = [
		{"title": format_date(h.holiday_date), "value": strip_html_tags(h.description or "Holiday").strip() or "Holiday"}
		for h in holidays
	]
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium"},
			{"type": "FactSet", "facts": facts},
		],
	}
	_send_card(service_url, conversation_id, card, title, settings)


def _send_birthdays_query(
	raw_text: str,
	resolved_email: str,
	target_date: str,
	explicit_date: bool,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	cleaned = raw_text.lower()
	emp_filters: dict[str, Any] = {"status": "Active", "date_of_birth": ["is", "set"]}
	if "team" in cleaned:
		authorized_ids = _get_authorized_employee_ids(resolved_email)
		if authorized_ids is not None:
			if not authorized_ids:
				send_bot_text_reply(service_url, conversation_id, "No team members found under your hierarchy.", settings)
				return
			emp_filters["name"] = ["in", authorized_ids]

	members = frappe.get_all(
		"Employee",
		filters=emp_filters,
		fields=["employee_name", "date_of_birth", "department"],
	)
	today = nowdate()
	is_past = any(w in cleaned for w in ("previous", "last", "past", "earlier"))
	month_info = _parse_target_month(raw_text)

	matched = []
	if explicit_date:
		target_md = target_date[5:]
		header = f"Birthdays on {format_date(target_date)}"
		empty_msg = f"No birthdays found on {format_date(target_date)}."
		for m in members:
			dob_md = str(m.date_of_birth)[5:]
			if dob_md == target_md:
				matched.append((dob_md, m))
	elif month_info:
		month_num, _, month_label = month_info
		mon_prefix = f"{month_num:02d}-"
		header = f"Birthdays in {month_label}"
		empty_msg = f"No birthdays found in {month_label}."
		for m in members:
			dob_md = str(m.date_of_birth)[5:]
			if dob_md.startswith(mon_prefix):
				matched.append((dob_md, m))
	elif is_past:
		start_md = add_days(today, -30)[5:]
		today_md = today[5:]
		header = "Recent Birthdays (Last 30 Days)"
		empty_msg = "No birthdays in the last 30 days."
		for m in members:
			dob_md = str(m.date_of_birth)[5:]
			in_window = (
				start_md <= dob_md < today_md
				if start_md <= today_md
				else (dob_md >= start_md or dob_md < today_md)
			)
			if in_window:
				matched.append((dob_md, m))
	else:
		today_md = today[5:]
		end_md = add_days(today, 30)[5:]
		header = "Upcoming Birthdays (Next 30 Days)"
		empty_msg = "No upcoming birthdays in the next 30 days."
		for m in members:
			dob_md = str(m.date_of_birth)[5:]
			in_window = (
				today_md <= dob_md <= end_md
				if today_md <= end_md
				else (dob_md >= today_md or dob_md <= end_md)
			)
			if in_window:
				matched.append((dob_md, m))

	if not matched:
		send_bot_text_reply(service_url, conversation_id, empty_msg, settings)
		return

	matched.sort(key=lambda item: item[0], reverse=is_past)
	lines = "\n".join(
		f"• **{m.employee_name}** — {format_date(m.date_of_birth)[:6]} ({m.department or '-'})"
		for _, m in matched[:25]
	)
	send_bot_text_reply(service_url, conversation_id, f"**{header}:**\n{lines}", settings)


def _handle_checkin_query(
	raw_text: str,
	resolved_email: str,
	target_date: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	"""Show Employee Checkin records for target_date (for a specific employee or authorized team)."""
	cleaned = raw_text.lower()
	date_label = format_date(target_date)
	day_start = f"{target_date} 00:00:00"
	day_end = f"{target_date} 23:59:59"

	target_emp = None
	if _mentions_self(cleaned):
		target_emp = _get_employee_for_user(resolved_email)
	elif not any(w in cleaned for w in ("who", "team", "all", "today", "todays", "today's", "list")):
		target_emp, err = _find_target_employee(raw_text, resolved_email)
		if err:
			send_bot_text_reply(service_url, conversation_id, err, settings)
			return

	filters: dict[str, Any] = {"time": ["between", [day_start, day_end]]}
	if target_emp:
		filters["employee"] = target_emp["name"]
		title = f"Check-ins • {target_emp['employee_name']} ({date_label})"
	else:
		authorized_ids = _get_authorized_employee_ids(resolved_email)
		if authorized_ids is not None:
			if not authorized_ids:
				send_bot_text_reply(service_url, conversation_id, "No team members found under your hierarchy.", settings)
				return
			filters["employee"] = ["in", authorized_ids]
		title = f"Employee Check-ins ({date_label})"

	checkins = frappe.get_all(
		"Employee Checkin",
		filters=filters,
		fields=["employee_name", "log_type", "time"],
		order_by="time desc",
		limit=25,
	)
	if not checkins:
		send_bot_text_reply(service_url, conversation_id, f"No check-in records found for {date_label}.", settings)
		return

	facts = [
		{
			"title": f"{c.employee_name} ({c.log_type or 'IN'})",
			"value": str(c.time)[11:16] if c.time else "-",
		}
		for c in checkins
	]
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium"},
			{"type": "FactSet", "facts": facts},
		],
	}
	_send_card(service_url, conversation_id, card, title, settings)


def _resolve_sender_display_name(
	resolved_email: str,
	manager: dict[str, Any] | None = None,
	sender: dict[str, Any] | None = None,
) -> str:
	return (
		frappe.db.get_value("User", resolved_email, "full_name")
		or ((sender or {}).get("name") or "").strip()
		or ((manager or {}).get("employee_name") or "").strip()
		or "Your Team"
	)


def _build_birthday_wish_card(target: dict[str, Any], sender_name: str) -> dict[str, Any]:
	first_name = (target.get("employee_name") or "there").split()[0]
	return {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.5",
		"body": [
			{
				"type": "Container",
				"style": "accent",
				"bleed": True,
				"items": [
					{
						"type": "ColumnSet",
						"columns": [
							{
								"type": "Column",
								"width": "stretch",
								"items": [
									{
										"type": "TextBlock",
										"text": f"🎂 Happy Birthday, {first_name}!",
										"weight": "Bolder",
										"size": "ExtraLarge",
										"color": "Accent",
										"wrap": True,
									},
									{
										"type": "TextBlock",
										"text": f"Warmest wishes from {sender_name}",
										"isSubtle": True,
										"spacing": "None",
										"size": "Small",
										"wrap": True,
									},
								],
							},
							{
								"type": "Column",
								"width": "auto",
								"verticalContentAlignment": "Center",
								"items": [
									{
										"type": "TextBlock",
										"text": "🎉🥳",
										"size": "ExtraLarge",
									}
								],
							},
						],
					}
				],
			},
			{
				"type": "Container",
				"style": "emphasis",
				"spacing": "Medium",
				"items": [
					{
						"type": "TextBlock",
						"text": "Wishing you a fantastic birthday and a wonderful year ahead filled with good health, happiness, and success!",
						"wrap": True,
						"size": "Medium",
					}
				],
			},
			{
				"type": "FactSet",
				"spacing": "Medium",
				"separator": True,
				"facts": [
					{"title": "From:", "value": sender_name},
					{"title": "Department:", "value": target.get("department") or "-"},
					{"title": "Date:", "value": format_date(nowdate())},
				],
			},
		],
	}


def _handle_birthday_wish(
	raw_text: str,
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	sender: dict[str, Any] | None = None,
) -> None:
	"""Send a festive birthday wish Adaptive Card to a colleague in Microsoft Teams."""
	cleaned = re.sub(r"\b(birthday|wish|wishes|happy|send|to|for|greet|congratulate)\b", " ", raw_text.lower())
	tokens = [t for t in re.findall(r"[a-z0-9]+", cleaned) if t not in _STOP_WORDS and len(t) >= 2]
	if not tokens:
		send_bot_text_reply(service_url, conversation_id, "Please mention the employee's name to send a birthday wish.", settings)
		return

	all_emps = frappe.get_all(
		"Employee",
		filters={"status": "Active"},
		fields=["name", "employee_name", "user_id", "department"],
	)
	token_set = set(tokens)
	matches = []
	for emp in all_emps:
		parts = [p for p in re.findall(r"[a-z0-9]+", (emp.employee_name or "").lower()) if len(p) >= 2]
		if any(p in token_set for p in parts):
			matches.append(emp)

	if not matches:
		send_bot_text_reply(service_url, conversation_id, "Could not find an active employee matching that name.", settings)
		return

	target = matches[0]
	target_email = (target.get("user_id") or "").strip().lower()
	if not target_email:
		send_bot_text_reply(service_url, conversation_id, f"**{target.employee_name}** does not have a linked Teams user email.", settings)
		return

	sender_name = _resolve_sender_display_name(resolved_email, sender=sender)
	first_name = (target.employee_name or "there").split()[0]

	from teams_integration.integrations.teams_bot import send_bot_adaptive_card

	wish_card = _build_birthday_wish_card(target, sender_name)
	try:
		send_bot_adaptive_card(
			target_email,
			wish_card,
			settings,
			summary_text=f"🎂 Happy Birthday, {first_name}!",
		)
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"🎂 Birthday wish card sent to **{target.employee_name}** on Microsoft Teams!",
			settings,
		)
	except Exception as exc:
		frappe.log_error(title="Teams Birthday Wish Error", message=frappe.get_traceback())
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Could not send birthday wish to {target.employee_name}: {exc}",
			settings,
		)


def _try_lookup_document_id(
	raw_text: str,
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> bool:
	"""Detect an ERPNext document ID (e.g. HR-LAP-2026-00151) and show its authorized summary."""
	doc_ids = re.findall(r"\b[A-Z]{2,}(?:-[A-Z0-9]+){1,4}\b", raw_text.upper())
	if not doc_ids:
		return False

	authorized_ids = _get_authorized_employee_ids(resolved_email)
	base_url = (settings.erpnext_base_url or get_url()).rstrip("/")

	searchable_doctypes = [
		"Leave Application",
		"Attendance Regularization",
		"Expense Claim",
		"Employee",
		"Interview",
		"Attendance",
		"Salary Slip",
	]

	for doc_id in doc_ids:
		for doctype in searchable_doctypes:
			if not frappe.db.exists("DocType", doctype):
				continue
			if not frappe.db.exists(doctype, doc_id):
				continue

			doc = frappe.get_doc(doctype, doc_id)
			emp_id = getattr(doc, "employee", None) or (doc.name if doctype == "Employee" else None)
			if authorized_ids is not None and emp_id and emp_id not in authorized_ids:
				send_bot_text_reply(
					service_url,
					conversation_id,
					f"You don't have permission to view **{doc_id}**.",
					settings,
				)
				return True

			facts = [{"title": "Document", "value": f"{doctype} / {doc.name}"}]
			if getattr(doc, "employee_name", None):
				facts.append({"title": "Employee", "value": doc.employee_name})
			if getattr(doc, "workflow_state", None) or getattr(doc, "status", None):
				facts.append({"title": "Status", "value": str(getattr(doc, "workflow_state", None) or getattr(doc, "status", None))})
			if getattr(doc, "leave_type", None):
				facts.append({"title": "Leave Type", "value": doc.leave_type})
			if getattr(doc, "from_date", None) and getattr(doc, "to_date", None):
				facts.append({"title": "Dates", "value": f"{format_date(doc.from_date)} – {format_date(doc.to_date)}"})
			elif getattr(doc, "attendance_date", None):
				facts.append({"title": "Date", "value": format_date(doc.attendance_date)})
			elif getattr(doc, "scheduled_on", None):
				facts.append({"title": "Scheduled On", "value": format_date(doc.scheduled_on)})
			if getattr(doc, "total_claimed_amount", None) is not None:
				facts.append({"title": "Claimed Amount", "value": f"{flt(doc.total_claimed_amount):,.2f}"})
			if getattr(doc, "department", None):
				facts.append({"title": "Department", "value": doc.department})
			if getattr(doc, "designation", None):
				facts.append({"title": "Designation", "value": doc.designation})

			slug = frappe.scrub(doctype).replace("_", "-")
			card = {
				"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
				"type": "AdaptiveCard",
				"version": "1.4",
				"body": [
					{"type": "TextBlock", "text": f"{doctype}: {doc.name}", "weight": "Bolder", "size": "Medium"},
					{"type": "FactSet", "facts": facts},
				],
				"actions": [
					{
						"type": "Action.OpenUrl",
						"title": "Open in ERPNext",
						"url": f"{base_url}/app/{slug}/{frappe.utils.quote(doc.name)}",
					}
				],
			}
			_send_card(service_url, conversation_id, card, f"{doctype}: {doc.name}", settings)
			return True

	return False


def _resolve_query_employee(raw_text: str, resolved_email: str) -> tuple[dict[str, Any] | None, str | None]:
	"""Resolve target employee from text, defaulting to the caller if none is mentioned."""
	if _mentions_self(raw_text.lower()):
		return _get_employee_for_user(resolved_email), None
	target_emp, err = _find_target_employee(raw_text, resolved_email)
	if err:
		return None, err
	return target_emp or _get_employee_for_user(resolved_email), None


def _handle_expense_query(raw_text: str, resolved_email: str, service_url: str, conversation_id: str, settings) -> None:
	target_emp, err = _resolve_query_employee(raw_text, resolved_email)
	if err:
		send_bot_text_reply(service_url, conversation_id, err, settings)
		return
	if not target_emp:
		send_bot_text_reply(service_url, conversation_id, "Could not find an active Employee record.", settings)
		return

	claims = frappe.get_all(
		"Expense Claim",
		filters={"employee": target_emp["name"], "docstatus": ["<", 2]},
		fields=["name", "posting_date", "total_claimed_amount", "approval_status", "status"],
		order_by="posting_date desc",
		limit=8,
	)
	if not claims:
		send_bot_text_reply(service_url, conversation_id, f"No expense claims found for **{target_emp['employee_name']}**.", settings)
		return

	facts = [
		{
			"title": f"{c.name} ({c.status or c.approval_status})",
			"value": f"{flt(c.total_claimed_amount):,.2f} • {format_date(c.posting_date)}",
		}
		for c in claims
	]
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{"type": "TextBlock", "text": f"Expense Claims • {target_emp['employee_name']}", "weight": "Bolder", "size": "Medium"},
			{"type": "FactSet", "facts": facts},
		],
	}
	_send_card(service_url, conversation_id, card, f"Expense Claims for {target_emp['employee_name']}", settings)


def _handle_regularization_query(raw_text: str, resolved_email: str, service_url: str, conversation_id: str, settings) -> None:
	if not frappe.db.exists("DocType", "Attendance Regularization"):
		send_bot_text_reply(service_url, conversation_id, "Attendance Regularization is not enabled on this site.", settings)
		return

	cleaned = raw_text.lower()
	meta = frappe.get_meta("Attendance Regularization")
	to_field = "to_date" if meta.has_field("to_date") else ("date" if meta.has_field("date") else "from_date")
	fields = ["name", "employee_name", "from_date", to_field, "workflow_state", "docstatus"]
	for opt_field in ("attendance_status", "in_time", "out_time", "reason"):
		if meta.has_field(opt_field):
			fields.append(opt_field)

	# Team / pending regularization query
	if any(w in cleaned for w in ("who", "team", "pending", "all")):
		authorized_ids = _get_authorized_employee_ids(resolved_email)
		filters: dict[str, Any] = {"docstatus": ["<", 2]}
		if "pending" in cleaned:
			filters["docstatus"] = 0
		if authorized_ids is not None:
			if not authorized_ids:
				send_bot_text_reply(service_url, conversation_id, "No team members found under your hierarchy.", settings)
				return
			filters["employee"] = ["in", authorized_ids]

		regs = frappe.get_all(
			"Attendance Regularization",
			filters=filters,
			fields=fields,
			order_by="creation desc",
			limit=10,
		)
		if not regs:
			send_bot_text_reply(service_url, conversation_id, "No attendance regularizations found for your team.", settings)
			return

		facts = []
		for r in regs:
			state = r.get("workflow_state") or ("Submitted" if r.docstatus == 1 else "Draft")
			to_val = r.get(to_field) or r.get("from_date")
			date_str = f"{format_date(r.from_date)} – {format_date(to_val)}" if r.get("from_date") else "-"
			status_extra = f" • {r.get('attendance_status')}" if r.get("attendance_status") else ""
			facts.append(
				{
					"title": f"{r.employee_name} ({state})",
					"value": f"{date_str}{status_extra} • {r.name}",
				}
			)
		card = {
			"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
			"type": "AdaptiveCard",
			"version": "1.4",
			"body": [
				{"type": "TextBlock", "text": "Team Attendance Regularizations", "weight": "Bolder", "size": "Medium"},
				{"type": "FactSet", "facts": facts},
			],
		}
		_send_card(service_url, conversation_id, card, "Team Attendance Regularizations", settings)
		return

	target_emp, err = _resolve_query_employee(raw_text, resolved_email)
	if err:
		send_bot_text_reply(service_url, conversation_id, err, settings)
		return
	if not target_emp:
		send_bot_text_reply(service_url, conversation_id, "Could not find an active Employee record.", settings)
		return

	regs = frappe.get_all(
		"Attendance Regularization",
		filters={"employee": target_emp["name"], "docstatus": ["<", 2]},
		fields=fields,
		order_by="creation desc",
		limit=8,
	)
	if not regs:
		send_bot_text_reply(service_url, conversation_id, f"No attendance regularizations found for **{target_emp['employee_name']}**.", settings)
		return

	facts = []
	for r in regs:
		state = r.get("workflow_state") or ("Submitted" if r.docstatus == 1 else "Draft")
		to_val = r.get(to_field) or r.get("from_date")
		date_str = f"{format_date(r.from_date)} – {format_date(to_val)}" if r.get("from_date") else "-"
		extra = f" • {r.get('attendance_status')}" if r.get("attendance_status") else ""
		facts.append(
			{
				"title": f"{r.name} ({state})",
				"value": f"{date_str}{extra}",
			}
		)
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{"type": "TextBlock", "text": f"Attendance Regularization • {target_emp['employee_name']}", "weight": "Bolder", "size": "Medium"},
			{"type": "FactSet", "facts": facts},
		],
	}
	_send_card(service_url, conversation_id, card, f"Attendance Regularization for {target_emp['employee_name']}", settings)


def _handle_shift_query(raw_text: str, resolved_email: str, service_url: str, conversation_id: str, settings) -> None:
	target_emp, err = _resolve_query_employee(raw_text, resolved_email)
	if err:
		send_bot_text_reply(service_url, conversation_id, err, settings)
		return
	if not target_emp:
		send_bot_text_reply(service_url, conversation_id, "Could not find an active Employee record.", settings)
		return

	today = nowdate()
	shift_type = frappe.db.get_value(
		"Shift Assignment",
		{"employee": target_emp["name"], "docstatus": 1, "start_date": ["<=", today]},
		"shift_type",
		order_by="start_date desc",
	) or frappe.db.get_value("Employee", target_emp["name"], "default_shift")

	if not shift_type:
		send_bot_text_reply(service_url, conversation_id, f"No shift assigned for **{target_emp['employee_name']}**.", settings)
		return

	shift_info = frappe.db.get_value("Shift Type", shift_type, ["start_time", "end_time"], as_dict=True)
	timing = f" ({shift_info.start_time} – {shift_info.end_time})" if shift_info else ""
	send_bot_text_reply(
		service_url,
		conversation_id,
		f"**{target_emp['employee_name']}** shift: **{shift_type}**{timing}",
		settings,
	)


def _handle_interview_query(
	raw_text: str,
	resolved_email: str,
	target_date: str | None,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	if not frappe.db.exists("DocType", "Interview"):
		return
	filters: dict[str, Any] = {"docstatus": ["<", 2]}
	if target_date:
		filters["scheduled_on"] = target_date
	else:
		filters["scheduled_on"] = [">=", nowdate()]

	interviews = frappe.get_all(
		"Interview",
		filters=filters,
		fields=["name", "job_applicant", "interview_round", "scheduled_on", "from_time", "status"],
		order_by="scheduled_on asc",
		limit=10,
	)
	if not interviews:
		send_bot_text_reply(service_url, conversation_id, "No scheduled interviews found.", settings)
		return

	facts = [
		{
			"title": f"{i.job_applicant} ({i.interview_round or i.status})",
			"value": f"{format_date(i.scheduled_on)} {str(i.from_time or '')[:5]} • {i.name}",
		}
		for i in interviews
	]
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{"type": "TextBlock", "text": "Scheduled Interviews", "weight": "Bolder", "size": "Medium"},
			{"type": "FactSet", "facts": facts},
		],
	}
	_send_card(service_url, conversation_id, card, "Scheduled Interviews", settings)


def _handle_salary_slip_query(raw_text: str, resolved_email: str, service_url: str, conversation_id: str, settings) -> None:
	if not frappe.db.exists("DocType", "Salary Slip"):
		return
	emp = _get_employee_for_user(resolved_email)
	if not emp:
		send_bot_text_reply(service_url, conversation_id, "Could not find an active Employee record linked to your email.", settings)
		return

	slips = frappe.get_all(
		"Salary Slip",
		filters={"employee": emp["name"], "docstatus": 1},
		fields=["name", "start_date", "end_date", "net_pay", "gross_pay"],
		order_by="end_date desc",
		limit=3,
	)
	if not slips:
		send_bot_text_reply(service_url, conversation_id, f"No submitted salary slips found for **{emp['employee_name']}**.", settings)
		return

	facts = [
		{
			"title": f"{format_date(s.start_date)} – {format_date(s.end_date)}",
			"value": f"Net Pay: {flt(s.net_pay):,.2f} (Gross: {flt(s.gross_pay):,.2f}) • {s.name}",
		}
		for s in slips
	]
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{"type": "TextBlock", "text": f"Salary Slips • {emp['employee_name']}", "weight": "Bolder", "size": "Medium"},
			{"type": "FactSet", "facts": facts},
		],
	}
	_send_card(service_url, conversation_id, card, "Salary Slips", settings)


def _try_handle_designation_or_department_query(
	raw_text: str,
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> bool:
	"""Match a Designation or Department name in raw_text and list matching authorized employees."""
	cleaned = raw_text.lower()
	authorized_ids = _get_authorized_employee_ids(resolved_email)

	designations = frappe.get_all("Designation", pluck="name") or []
	matched_designation = next(
		(d for d in sorted(designations, key=len, reverse=True) if d.lower() in cleaned),
		None,
	)

	departments = frappe.get_all("Department", pluck="name") or []
	matched_department = None
	if not matched_designation:
		matched_department = next(
			(d for d in sorted(departments, key=len, reverse=True) if d.lower() in cleaned),
			None,
		)

	if not (matched_designation or matched_department):
		return False

	emp_filters: dict[str, Any] = {"status": "Active"}
	if matched_designation:
		emp_filters["designation"] = matched_designation
		title = f"{matched_designation}s"
	else:
		emp_filters["department"] = matched_department
		title = f"Department • {matched_department}"

	if authorized_ids is not None:
		if not authorized_ids:
			send_bot_text_reply(service_url, conversation_id, "No team members found under your hierarchy.", settings)
			return True
		emp_filters["name"] = ["in", authorized_ids]

	emps = frappe.get_all(
		"Employee",
		filters=emp_filters,
		fields=["name", "employee_name", "designation", "department", "user_id"],
		order_by="employee_name asc",
		limit=30,
	)
	if not emps:
		send_bot_text_reply(service_url, conversation_id, f"No active employees found for **{matched_designation or matched_department}** in your team.", settings)
		return True

	# Build Adaptive Card with Table for employee list
	rows = [
		{
			"type": "TableRow",
			"cells": [
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Name", "weight": "Bolder", "wrap": True}]},
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Designation", "weight": "Bolder", "wrap": True}]},
				{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Department", "weight": "Bolder", "wrap": True}]},
			],
		}
	]

	for e in emps:
		rows.append(
			{
				"type": "TableRow",
				"cells": [
					{"type": "TableCell", "items": [{"type": "TextBlock", "text": e.employee_name, "wrap": True}]},
					{"type": "TableCell", "items": [{"type": "TextBlock", "text": e.designation or "-", "wrap": True}]},
					{"type": "TableCell", "items": [{"type": "TextBlock", "text": e.department or "-", "wrap": True}]},
				],
			}
		)

	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"msteams": {"width": "Full"},
		"body": [
			{
				"type": "TextBlock",
				"text": f"{title} ({len(emps)})",
				"weight": "Bolder",
				"size": "Medium",
			},
			{
				"type": "Table",
				"columns": [
					{"width": "stretch"},
					{"width": "stretch"},
					{"width": "stretch"},
				],
				"rows": rows,
			},
		],
	}
	_send_card(service_url, conversation_id, card, title, settings)
	return True


def _universal_erpnext_search(
	raw_text: str,
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> bool:
	"""Search across ERPNext HR records by any word, alphabet, or numeric token."""
	tokens = [
		t for t in re.findall(r"[a-zA-Z0-9._@-]+", raw_text)
		if t.lower() not in _STOP_WORDS and len(t) >= 2
	]
	if not tokens:
		# Allow single alphanumeric characters if user typed a short code
		tokens = [t for t in re.findall(r"[a-zA-Z0-9]+", raw_text) if t.lower() not in _STOP_WORDS]
	if not tokens:
		return False

	query_term = " ".join(tokens[:4])
	authorized_ids = _get_authorized_employee_ids(resolved_email)
	facts: list[dict[str, str]] = []

	# 1. Search Employees (authorized)
	emp_filters: dict[str, Any] = {"status": "Active"}
	if authorized_ids is not None:
		if not authorized_ids:
			emp_filters = None
		else:
			emp_filters["name"] = ["in", authorized_ids]

	if emp_filters is not None:
		matched_emps = frappe.get_all(
			"Employee",
			filters=emp_filters,
			or_filters=[
				["name", "like", f"%{query_term}%"],
				["employee_name", "like", f"%{query_term}%"],
				["department", "like", f"%{query_term}%"],
				["designation", "like", f"%{query_term}%"],
				["cell_number", "like", f"%{query_term}%"],
				["user_id", "like", f"%{query_term}%"],
			],
			fields=["name", "employee_name", "department", "designation"],
			limit=8,
		)
		for e in matched_emps:
			facts.append(
				{
					"title": f"Employee • {e.employee_name}",
					"value": f"{e.designation or '-'} | {e.department or '-'} ({e.name})",
				}
			)

	# 2. Search Leave Types
	matched_lt = frappe.get_all("Leave Type", filters={"name": ["like", f"%{query_term}%"]}, pluck="name", limit=5)
	for lt in matched_lt:
		facts.append({"title": "Leave Type", "value": lt})

	# 3. Search Leave Applications (authorized)
	la_filters: dict[str, Any] = {"docstatus": ["<", 2]}
	if authorized_ids is not None:
		if not authorized_ids:
			la_filters = None
		else:
			la_filters["employee"] = ["in", authorized_ids]

	if la_filters is not None:
		matched_la = frappe.get_all(
			"Leave Application",
			filters=la_filters,
			or_filters=[
				["name", "like", f"%{query_term}%"],
				["employee_name", "like", f"%{query_term}%"],
				["leave_type", "like", f"%{query_term}%"],
				["status", "like", f"%{query_term}%"],
				["description", "like", f"%{query_term}%"],
			],
			fields=["name", "employee_name", "leave_type", "status", "from_date", "to_date"],
			order_by="creation desc",
			limit=6,
		)
		for la in matched_la:
			facts.append(
				{
					"title": f"Leave • {la.employee_name} ({la.status})",
					"value": f"{la.leave_type}: {format_date(la.from_date)} – {format_date(la.to_date)} ({la.name})",
				}
			)

	# 4. Search Holidays
	matched_holidays = frappe.get_all(
		"Holiday",
		filters={"description": ["like", f"%{query_term}%"], "weekly_off": 0},
		fields=["holiday_date", "description"],
		order_by="holiday_date desc",
		limit=5,
	)
	for h in matched_holidays:
		facts.append(
			{
				"title": f"Holiday • {format_date(h.holiday_date)}",
				"value": strip_html_tags(h.description or "Holiday").strip() or "Holiday",
			}
		)

	if not facts:
		return False

	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{"type": "TextBlock", "text": f"Search Results for \"{query_term}\"", "weight": "Bolder", "size": "Medium", "wrap": True},
			{"type": "FactSet", "facts": facts[:15]},
		],
	}
	_send_card(service_url, conversation_id, card, f"Search Results for {query_term}", settings)
	return True


def _is_holiday_today(today: str) -> bool:
	"""Return True if ``today`` is a Holiday in the default Company Holiday List."""
	company = frappe.defaults.get_global_default("company")
	holiday_list = frappe.db.get_value("Company", company, "default_holiday_list") if company else None
	if not holiday_list:
		return False
	return bool(frappe.db.exists("Holiday", {"parent": holiday_list, "holiday_date": today}))


def _get_team_present_ids(team_ids: list[str], date: str) -> set[str]:
	if not team_ids:
		return set()
	day_start = f"{date} 00:00:00"
	day_end = f"{date} 23:59:59"
	checkin_ids = set(
		frappe.get_all(
			"Employee Checkin",
			filters={"employee": ["in", team_ids], "time": ["between", [day_start, day_end]]},
			distinct=True,
			pluck="employee",
		)
	)
	wfh_ids = set(
		frappe.get_all(
			"Attendance",
			filters={
				"employee": ["in", team_ids],
				"attendance_date": date,
				"status": "Work From Home",
				"docstatus": 1,
			},
			distinct=True,
			pluck="employee",
		)
	)
	return checkin_ids | wfh_ids


def _get_team_on_leave_ids(team_ids: list[str], date: str) -> set[str]:
	if not team_ids:
		return set()
	return set(
		frappe.get_all(
			"Attendance",
			filters={
				"employee": ["in", team_ids],
				"attendance_date": date,
				"status": "On Leave",
				"docstatus": 1,
			},
			distinct=True,
			pluck="employee",
		)
	)


def _get_team_todays_birthday_employees(team_ids: list[str], date: str) -> list[dict[str, Any]]:
	if not team_ids:
		return []
	members = frappe.get_all(
		"Employee",
		filters={"name": ["in", team_ids], "status": "Active"},
		fields=["name", "employee_name", "first_name", "user_id", "department", "designation", "date_of_birth"],
		order_by="employee_name asc",
	)
	today_md = getdate(date).strftime("%m-%d")
	return [
		m
		for m in members
		if m.get("date_of_birth") and getdate(m.date_of_birth).strftime("%m-%d") == today_md
	]


def _build_daily_summary_popup_card(
	title: str,
	subtitle: str,
	headers: list[str],
	widths: list[int],
	rows: list[list[str]],
) -> dict[str, Any]:
	body: list[dict[str, Any]] = [
		{
			"type": "TextBlock",
			"text": title,
			"weight": "Bolder",
			"size": "Large",
			"color": "Accent",
			"wrap": True,
		},
		{
			"type": "TextBlock",
			"text": subtitle,
			"isSubtle": True,
			"size": "Small",
			"spacing": "None",
			"wrap": True,
		},
	]
	if not rows:
		body.append(
			{
				"type": "TextBlock",
				"text": "No records found.",
				"size": "Medium",
				"spacing": "Medium",
				"wrap": True,
			}
		)
	else:
		table_rows: list[dict[str, Any]] = [
			{
				"type": "TableRow",
				"style": "accent",
				"cells": [
					{
						"type": "TableCell",
						"items": [
							{
								"type": "TextBlock",
								"text": header,
								"weight": "Bolder",
								"size": "Small",
								"color": "Accent",
								"wrap": True,
							}
						],
					}
					for header in headers
				],
			}
		]
		for idx, row in enumerate(rows):
			table_rows.append(
				{
					"type": "TableRow",
					"style": "emphasis" if idx % 2 == 1 else "default",
					"cells": [
						{
							"type": "TableCell",
							"verticalContentAlignment": "Center",
							"items": [
								{
									"type": "TextBlock",
									"text": str(value or "-"),
									"size": "Small",
									"wrap": True,
								}
							],
						}
						for value in row
					],
				}
			)
		body.append(
			{
				"type": "Table",
				"spacing": "Medium",
				"firstRowAsHeader": True,
				"showGridLines": True,
				"gridStyle": "accent",
				"columns": [{"width": width} for width in widths],
				"rows": table_rows,
			}
		)
	return {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.5",
		"body": body,
	}


def _get_daily_summary_team_members(team_ids: list[str]) -> list[dict[str, Any]]:
	if not team_ids:
		return []
	return frappe.get_all(
		"Employee",
		filters={"name": ["in", team_ids], "status": "Active"},
		fields=["name", "employee_name", "designation", "department", "date_of_birth"],
		order_by="employee_name asc",
		limit=200,
	)


def build_daily_summary_metric_task(
	metric: str,
	action_date: str,
	resolved_email: str,
) -> dict[str, Any]:
	"""Build a Teams task-module popup payload for a daily summary metric click."""
	metric = (metric or "").strip()
	action_date = (action_date or "").strip() or nowdate()
	date_label = format_date(action_date)

	manager = _get_employee_for_user(resolved_email)
	if not manager:
		card = _build_daily_summary_popup_card(
			"Daily Summary",
			"Could not find an active Employee linked to your email.",
			[],
			[],
			[],
		)
		return {
			"title": "Daily Summary",
			"height": 320,
			"width": 680,
			"card": {
				"contentType": "application/vnd.microsoft.card.adaptive",
				"content": card,
			},
		}

	team_ids = [
		emp_id for emp_id in _get_subordinate_employee_ids([manager["name"]]) if emp_id != manager["name"]
	]
	members = _get_daily_summary_team_members(team_ids)

	title = "Daily Summary"
	subtitle = date_label
	headers: list[str] = ["Employee", "Department"]
	widths = [3, 2]
	rows: list[list[str]] = []

	if metric == "total":
		title = f"Total Employees ({len(members)})"
		subtitle = f"Active team members — {date_label}"
		headers = ["Employee", "Designation", "Department"]
		widths = [3, 2, 2]
		rows = [
			[m.get("employee_name") or m.get("name"), m.get("designation") or "-", m.get("department") or "-"]
			for m in members
		]
	elif metric == "present":
		present_ids = _get_team_present_ids(team_ids, action_date)
		present_members = [m for m in members if m.get("name") in present_ids]
		title = f"Present Employees ({len(present_members)})"
		subtitle = f"Employees present — {date_label}"
		rows = [
			[m.get("employee_name") or m.get("name"), m.get("department") or "-"]
			for m in present_members
		]
	elif metric == "absent":
		present_ids = _get_team_present_ids(team_ids, action_date)
		on_leave_ids = _get_team_on_leave_ids(team_ids, action_date)
		absent_members = [
			m for m in members if m.get("name") not in present_ids and m.get("name") not in on_leave_ids
		]
		title = f"Absent Employees ({len(absent_members)})"
		subtitle = f"Employees absent — {date_label}"
		rows = [
			[m.get("employee_name") or m.get("name"), m.get("department") or "-"]
			for m in absent_members
		]
	elif metric == "on_leave":
		on_leave_ids = _get_team_on_leave_ids(team_ids, action_date)
		on_leave_members = [m for m in members if m.get("name") in on_leave_ids]
		leave_type_map: dict[str, str] = {}
		if on_leave_ids:
			attendance_rows = frappe.get_all(
				"Attendance",
				filters={
					"employee": ["in", list(on_leave_ids)],
					"attendance_date": action_date,
					"status": "On Leave",
					"docstatus": 1,
				},
				fields=["employee", "leave_type"],
			)
			for att in attendance_rows:
				if att.get("employee") not in leave_type_map:
					leave_type_map[att["employee"]] = att.get("leave_type") or "-"
		title = f"On Leave ({len(on_leave_members)})"
		subtitle = f"Employees on leave — {date_label}"
		headers = ["Employee", "Department", "Leave Type"]
		widths = [3, 2, 2]
		rows = [
			[
				m.get("employee_name") or m.get("name"),
				m.get("department") or "-",
				leave_type_map.get(m.get("name") or "", "-"),
			]
			for m in on_leave_members
		]
	elif metric == "today_birthday":
		birthdays = _get_team_todays_birthday_employees(team_ids, action_date)
		title = f"🎂 Today's Birthdays ({len(birthdays)})"
		subtitle = f"Team birthdays on {date_label}"
		headers = ["Employee", "Department", "Birthday"]
		widths = [3, 2, 2]
		rows = [
			[
				emp.get("employee_name") or emp.get("name"),
				emp.get("department") or "-",
				format_date(emp.get("date_of_birth")) if emp.get("date_of_birth") else "-",
			]
			for emp in birthdays
		]
	elif metric == "upcoming_birthdays":
		birthdays = _get_team_upcoming_birthday_employees(team_ids, action_date)
		title = f"🎂 Upcoming Birthdays (Next 7 Days) ({len(birthdays)})"
		subtitle = f"Team birthdays after {date_label}"
		headers = ["Employee", "Department", "Birthday"]
		widths = [3, 2, 2]
		rows = [
			[
				emp.get("employee_name") or emp.get("name"),
				emp.get("department") or "-",
				format_date(emp.get("birthday_date")) if emp.get("birthday_date") else "-",
			]
			for emp in birthdays
		]
	else:
		subtitle = "Unknown metric."
		rows = []

	card = _build_daily_summary_popup_card(title, subtitle, headers, widths, rows)
	return {
		"title": title,
		"height": 520,
		"width": 720,
		"card": {
			"contentType": "application/vnd.microsoft.card.adaptive",
			"content": card,
		},
	}


def _get_team_upcoming_birthday_employees(team_ids: list[str], date: str, days: int = 7) -> list[dict[str, Any]]:
	if not team_ids:
		return []
	members = frappe.get_all(
		"Employee",
		filters={"name": ["in", team_ids], "status": "Active"},
		fields=["name", "employee_name", "first_name", "user_id", "department", "designation", "date_of_birth"],
	)
	upcoming_dates = {
		getdate(add_days(date, offset)).strftime("%m-%d"): add_days(date, offset) for offset in range(1, days + 1)
	}
	matched: list[tuple[str, dict[str, Any]]] = []
	for m in members:
		dob = m.get("date_of_birth")
		if not dob:
			continue
		dob_md = getdate(dob).strftime("%m-%d")
		if dob_md in upcoming_dates:
			emp = dict(m)
			emp["birthday_date"] = upcoming_dates[dob_md]
			matched.append((emp["birthday_date"], emp))
	matched.sort(key=lambda item: (getdate(item[0]), item[1].get("employee_name") or ""))
	return [emp for _, emp in matched]


def _send_daily_summary_present_list(
	team_ids: list[str],
	date: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> None:
	date_label = format_date(date)
	present_ids = _get_team_present_ids(team_ids, date)
	if not present_ids:
		send_bot_text_reply(service_url, conversation_id, f"No employees are present on {date_label}.", settings)
		return
	records = frappe.get_all(
		"Employee",
		filters={"name": ["in", list(present_ids)]},
		fields=["employee_name"],
		order_by="employee_name asc",
	)
	names = [r.employee_name for r in records if r.get("employee_name")]
	lines = "\n".join(f"• {name}" for name in names[:50])
	if len(names) > 50:
		lines += f"\n… +{len(names) - 50} more"
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.4",
		"body": [
			{
				"type": "TextBlock",
				"text": f"Present Employees ({date_label}) — {len(names)}",
				"weight": "Bolder",
				"size": "Medium",
				"wrap": True,
			},
			{"type": "TextBlock", "text": lines or "—", "wrap": True, "spacing": "Medium"},
		],
	}
	_send_card(service_url, conversation_id, card, f"Present Employees ({date_label})", settings)


def _send_daily_summary_birthday_popup(
	team_ids: list[str],
	manager: dict[str, Any],
	resolved_email: str,
	date: str,
	service_url: str,
	conversation_id: str,
	settings,
	sender: dict[str, Any] | None = None,
	upcoming: bool = False,
) -> None:
	date_label = format_date(date)
	birthdays = (
		_get_team_upcoming_birthday_employees(team_ids, date)
		if upcoming
		else _get_team_todays_birthday_employees(team_ids, date)
	)
	if not birthdays:
		empty_msg = (
			f"No upcoming birthdays in the next 7 days from {date_label}."
			if upcoming
			else f"No birthdays today ({date_label})."
		)
		send_bot_text_reply(service_url, conversation_id, empty_msg, settings)
		return

	sender_name = _resolve_sender_display_name(resolved_email, manager=manager, sender=sender)
	title = (
		f"🎂 Upcoming Birthdays (Next 7 Days) — {date_label}"
		if upcoming
		else f"🎂 Today's Birthdays — {date_label}"
	)
	body: list[dict[str, Any]] = [
		{
			"type": "TextBlock",
			"text": title,
			"weight": "Bolder",
			"size": "Medium",
			"wrap": True,
		}
	]
	for emp in birthdays:
		preview = _build_birthday_wish_card(emp, sender_name)
		item_text = f"**{emp['employee_name']}** • {emp.get('department') or '-'}"
		if upcoming and emp.get("birthday_date"):
			item_text += f" • {format_date(emp['birthday_date'])}"
		items: list[dict[str, Any]] = [
			{
				"type": "TextBlock",
				"text": item_text,
				"wrap": True,
			},
			*preview["body"],
		]
		if not upcoming:
			items.append(
				{
					"type": "ActionSet",
					"spacing": "Small",
					"actions": [
						{
							"type": "Action.Submit",
							"title": "🎉 Wish",
							"data": {
								"action": "daily_summary_birthday_wish",
								"employee": emp["name"],
							},
						}
					],
				}
			)
		body.append(
			{
				"type": "Container",
				"spacing": "Medium",
				"items": items,
			}
		)
	card = {
		"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
		"type": "AdaptiveCard",
		"version": "1.5",
		"body": body,
	}
	_send_card(service_url, conversation_id, card, title, settings)


def _handle_daily_summary_birthday_wish(
	value: dict[str, Any],
	manager: dict[str, Any],
	team_ids: list[str],
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	sender: dict[str, Any] | None = None,
) -> None:
	employee_id = (value.get("employee") or "").strip()
	if not employee_id or employee_id not in set(team_ids):
		send_bot_text_reply(
			service_url,
			conversation_id,
			"You can only send birthday wishes to your team members.",
			settings,
		)
		return

	target = frappe.db.get_value(
		"Employee",
		employee_id,
		["name", "employee_name", "user_id", "department", "designation"],
		as_dict=True,
	)
	if not target:
		send_bot_text_reply(service_url, conversation_id, "Could not find that employee record.", settings)
		return

	target_email = (target.get("user_id") or "").strip().lower()
	if not target_email:
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"**{target.employee_name}** does not have a linked Teams user email.",
			settings,
		)
		return

	first_name = (target.employee_name or "there").split()[0]
	sender_name = _resolve_sender_display_name(resolved_email, manager=manager, sender=sender)
	wish_card = _build_birthday_wish_card(target, sender_name)

	from teams_integration.integrations.teams_bot import send_bot_adaptive_card

	try:
		send_bot_adaptive_card(
			target_email,
			wish_card,
			settings,
			summary_text=f"🎂 Happy Birthday, {first_name}!",
		)
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"🎂 Birthday wish card sent to **{target.employee_name}** on Microsoft Teams!",
			settings,
		)
	except Exception as exc:
		frappe.log_error(title="Teams Birthday Wish Error", message=frappe.get_traceback())
		send_bot_text_reply(
			service_url,
			conversation_id,
			f"Could not send birthday wish to {target.employee_name}: {exc}",
			settings,
		)


def handle_daily_summary_action(
	value: dict[str, Any],
	resolved_email: str,
	service_url: str,
	conversation_id: str,
	settings,
	sender: dict[str, Any] | None = None,
) -> None:
	"""Handle clicks on the daily management summary card."""
	action = (value.get("action") or "").strip()
	manager = _get_employee_for_user(resolved_email)
	if not manager:
		send_bot_text_reply(
			service_url,
			conversation_id,
			"Could not find an active Employee linked to your email.",
			settings,
		)
		return

	team_ids = [
		emp_id for emp_id in _get_subordinate_employee_ids([manager["name"]]) if emp_id != manager["name"]
	]
	if not team_ids:
		send_bot_text_reply(service_url, conversation_id, "No team members found under your hierarchy.", settings)
		return

	action_date = (value.get("date") or nowdate()).strip()
	if action == "daily_summary_present":
		_send_daily_summary_present_list(team_ids, action_date, service_url, conversation_id, settings)
	elif action == "daily_summary_birthdays":
		_send_daily_summary_birthday_popup(
			team_ids,
			manager,
			resolved_email,
			action_date,
			service_url,
			conversation_id,
			settings,
			sender=sender,
			upcoming=(value.get("mode") or "").strip().lower() == "upcoming",
		)
	elif action == "daily_summary_birthday_wish":
		_handle_daily_summary_birthday_wish(
			value,
			manager,
			team_ids,
			resolved_email,
			service_url,
			conversation_id,
			settings,
			sender=sender,
		)
	else:
		send_bot_text_reply(service_url, conversation_id, f"Unsupported action: {action}", settings)


def send_daily_management_summary() -> None:
	"""Send a 9 AM daily team overview Adaptive Card to each manager (skipped on holidays)."""
	try:
		settings = frappe.get_single("Teams Integration Settings")
	except Exception:
		return

	if not cint(settings.enabled) or settings.integration_mode != "Direct Microsoft Teams Bot":
		return

	today = nowdate()
	if _is_holiday_today(today):
		return

	from teams_integration.integrations.teams_bot import send_bot_adaptive_card

	manager_ids = frappe.get_all(
		"Employee",
		filters={"status": "Active", "reports_to": ["is", "set"]},
		distinct=True,
		pluck="reports_to",
	)
	for mgr_emp_id in manager_ids:
		mgr = frappe.db.get_value(
			"Employee",
			mgr_emp_id,
			["user_id", "first_name", "employee_name"],
			as_dict=True,
		)
		if not mgr or not mgr.get("user_id"):
			continue

		mgr_email = mgr["user_id"].strip().lower()
		first_name = (mgr.get("first_name") or mgr.get("employee_name") or "there").split()[0]

		subordinate_ids = [
			emp_id for emp_id in _get_subordinate_employee_ids([mgr_emp_id]) if emp_id != mgr_emp_id
		]
		team_members = (
			frappe.get_all(
				"Employee",
				filters={"name": ["in", subordinate_ids], "status": "Active"},
				fields=["name", "date_of_birth"],
			)
			if subordinate_ids
			else []
		)
		team_ids = [m["name"] for m in team_members]
		total_employees = len(team_ids)
		if not total_employees:
			continue

		present_ids = _get_team_present_ids(team_ids, today)
		on_leave_ids = _get_team_on_leave_ids(team_ids, today)

		present = len(present_ids)
		on_leave = len(on_leave_ids)
		absent = len([eid for eid in team_ids if eid not in present_ids and eid not in on_leave_ids])

		pending_approvals = len(_get_pending_approval_rows(mgr_email, limit=None))

		todays_birthdays = 0
		upcoming_birthdays = 0
		today_md = getdate(today).strftime("%m-%d")
		upcoming_mds = {
			getdate(add_days(today, offset)).strftime("%m-%d") for offset in range(1, 8)
		}
		for m in team_members:
			dob = m.get("date_of_birth")
			if not dob:
				continue
			dob_md = getdate(dob).strftime("%m-%d")
			if dob_md == today_md:
				todays_birthdays += 1
			elif dob_md in upcoming_mds:
				upcoming_birthdays += 1

		def _metric_popup_action(metric: str) -> dict[str, Any]:
			return {
				"action": "daily_summary_metric_popup",
				"metric": metric,
				"date": today,
				"msteams": {"type": "task/fetch"},
			}

		metrics = [
			("Total Employees", total_employees, "", "Accent", _metric_popup_action("total")),
			("Present", present, "", "Good", _metric_popup_action("present")),
			("Absent", absent, "", "Attention" if absent else "Default", _metric_popup_action("absent")),
			("On Leave", on_leave, "", "Warning" if on_leave else "Default", _metric_popup_action("on_leave")),
			("Pending Approvals", pending_approvals, "", "Warning" if pending_approvals else "Default", {"action": "quick_query", "query": "summary_pending_approvals"}),
			("Today's Birthday", todays_birthdays, "", "Accent" if todays_birthdays else "Default", _metric_popup_action("today_birthday")),
			("Upcoming Birthdays", upcoming_birthdays, "", "Default", _metric_popup_action("upcoming_birthdays")),
		]

		table_rows: list[dict[str, Any]] = [
			{
				"type": "TableRow",
				"style": "accent",
				"cells": [
					{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Metric", "weight": "Bolder", "size": "Small", "color": "Accent"}]},
					{"type": "TableCell", "items": [{"type": "TextBlock", "text": "Count", "weight": "Bolder", "size": "Small", "color": "Accent", "horizontalAlignment": "Right"}]},
				],
			}
		]
		for idx, (label, count, url, color, action_data) in enumerate(metrics):
			if action_data:
				value_cell = {
					"type": "TableCell",
					"verticalContentAlignment": "Center",
					"items": [
						{
							"type": "ActionSet",
							"horizontalAlignment": "Right",
							"actions": [
								{
									"type": "Action.Submit",
									"title": str(count),
									"data": action_data,
								}
							],
						}
					],
				}
			else:
				value_cell = {
					"type": "TableCell",
					"verticalContentAlignment": "Center",
					"items": [
						{
							"type": "TextBlock",
							"text": f"[{count}]({url})",
							"size": "Small",
							"weight": "Bolder",
							"color": color,
							"horizontalAlignment": "Right",
						}
					],
				}
			table_rows.append(
				{
					"type": "TableRow",
					"style": "emphasis" if idx % 2 == 1 else "default",
					"cells": [
						{"type": "TableCell", "verticalContentAlignment": "Center", "items": [{"type": "TextBlock", "text": label, "size": "Small", "weight": "Bolder"}]},
						value_cell,
					],
				}
			)

		card = {
			"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
			"type": "AdaptiveCard",
			"version": "1.5",
			"body": [
				{
					"type": "Container",
					"style": "accent",
					"bleed": True,
					"items": [
						{
							"type": "TextBlock",
							"text": f"Good morning, {first_name}!",
							"weight": "Bolder",
							"size": "Large",
							"color": "Accent",
						},
						{
							"type": "TextBlock",
							"text": f"Here's your team overview for {format_date(today)}.",
							"isSubtle": True,
							"spacing": "None",
							"size": "Small",
						},
					],
				},
				{
					"type": "Table",
					"spacing": "Medium",
					"firstRowAsHeader": True,
					"showGridLines": True,
					"gridStyle": "accent",
					"columns": [{"width": 3}, {"width": 1}],
					"rows": table_rows,
				},
			],
		}
		try:
			send_bot_adaptive_card(
				mgr_email,
				card,
				settings,
				summary_text=f"Good morning, {first_name}! Here's your team overview for today.",
			)
		except Exception:
			frappe.log_error(
				title=f"Teams Daily Summary Error ({mgr_email})",
				message=frappe.get_traceback(),
			)


def send_daily_birthday_wishes() -> None:
	"""Cron (12:01 AM): Send a modern Happy Birthday Adaptive Card to employees whose birthday is today."""
	try:
		settings = frappe.get_single("Teams Integration Settings")
	except Exception:
		return

	if not cint(settings.enabled) or settings.integration_mode != "Direct Microsoft Teams Bot":
		return

	from teams_integration.integrations.teams_bot import send_bot_adaptive_card

	today = nowdate()
	today_md = today[5:]
	base_url = (settings.erpnext_base_url or get_url()).rstrip("/")
	birthday_img_url = f"{base_url}/assets/teams_integration/images/birthday-banner.jpg"
	employees = frappe.get_all(
		"Employee",
		filters={"status": "Active", "date_of_birth": ["is", "set"], "user_id": ["is", "set"]},
		fields=["name", "employee_name", "first_name", "user_id", "department", "company", "date_of_birth"],
	)

	for emp in employees:
		if not emp.get("date_of_birth") or str(emp.date_of_birth)[5:] != today_md:
			continue

		emp_email = (emp.get("user_id") or "").strip().lower()
		if not emp_email or "@" not in emp_email:
			continue

		first_name = (emp.get("first_name") or emp.get("employee_name") or "there").split()[0]
		company_name = emp.get("company") or "Your Team"

		card = {
			"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
			"type": "AdaptiveCard",
			"version": "1.5",
			"body": [
				{
					"type": "Image",
					"url": birthday_img_url,
					"size": "Stretch",
					"altText": f"Happy Birthday, {first_name}!",
				},
				{
					"type": "Container",
					"style": "accent",
					"bleed": True,
					"items": [
						{
							"type": "ColumnSet",
							"columns": [
								{
									"type": "Column",
									"width": "stretch",
									"items": [
										{
											"type": "TextBlock",
											"text": "✨ SPECIAL CELEBRATION ✨",
											"size": "Small",
											"weight": "Bolder",
											"color": "Accent",
										},
										{
											"type": "TextBlock",
											"text": f"🎂 Happy Birthday, {first_name}!",
											"weight": "Bolder",
											"size": "ExtraLarge",
											"color": "Accent",
											"spacing": "Small",
											"wrap": True,
										},
										{
											"type": "TextBlock",
											"text": f"Warmest wishes from everyone at {company_name}",
											"isSubtle": True,
											"spacing": "None",
											"size": "Small",
											"wrap": True,
										},
									],
								},
								{
									"type": "Column",
									"width": "auto",
									"verticalContentAlignment": "Center",
									"items": [
										{
											"type": "TextBlock",
											"text": "🎉🥳🎂",
											"size": "ExtraLarge",
										}
									],
								},
							],
						}
					],
				},
				{
					"type": "ColumnSet",
					"spacing": "Medium",
					"columns": [
						{
							"type": "Column",
							"width": "stretch",
							"style": "good",
							"items": [
								{"type": "TextBlock", "text": "🎈 Celebrate", "weight": "Bolder", "size": "Small", "horizontalAlignment": "Center", "color": "Good"},
								{"type": "TextBlock", "text": "Your Day!", "size": "Small", "horizontalAlignment": "Center", "spacing": "None"},
							],
						},
						{
							"type": "Column",
							"width": "stretch",
							"style": "accent",
							"items": [
								{"type": "TextBlock", "text": "🌟 Wishing You", "weight": "Bolder", "size": "Small", "horizontalAlignment": "Center", "color": "Accent"},
								{"type": "TextBlock", "text": "Joy & Health", "size": "Small", "horizontalAlignment": "Center", "spacing": "None"},
							],
						},
						{
							"type": "Column",
							"width": "stretch",
							"style": "warning",
							"items": [
								{"type": "TextBlock", "text": "🚀 Here's To", "weight": "Bolder", "size": "Small", "horizontalAlignment": "Center", "color": "Warning"},
								{"type": "TextBlock", "text": "Great Success", "size": "Small", "horizontalAlignment": "Center", "spacing": "None"},
							],
						},
					],
				},
				{
					"type": "Container",
					"style": "emphasis",
					"spacing": "Medium",
					"items": [
						{
							"type": "TextBlock",
							"text": f"Dear {first_name}, thank you for being a valued part of {company_name}. May this year bring you endless happiness, new milestones, and wonderful memories!",
							"wrap": True,
							"size": "Medium",
						}
					],
				},
			],
		}
		try:
			send_bot_adaptive_card(
				emp_email,
				card,
				settings,
				summary_text=f"🎂 Happy Birthday, {first_name}!",
			)
		except Exception:
			frappe.log_error(
				title=f"Teams Daily Birthday Wish Error ({emp_email})",
				message=frappe.get_traceback(),
			)


def send_daily_work_anniversary_wishes() -> None:
	"""Cron (12:01 AM): Send a modern Work Anniversary Adaptive Card to employees celebrating today."""
	try:
		settings = frappe.get_single("Teams Integration Settings")
	except Exception:
		return

	if not cint(settings.enabled) or settings.integration_mode != "Direct Microsoft Teams Bot":
		return

	from teams_integration.integrations.teams_bot import send_bot_adaptive_card

	today = nowdate()
	today_dt = getdate(today)
	today_md = today[5:]
	base_url = (settings.erpnext_base_url or get_url()).rstrip("/")
	anniversary_img_url = f"{base_url}/assets/teams_integration/images/work-anniversary-banner.jpg"
	employees = frappe.get_all(
		"Employee",
		filters={"status": "Active", "date_of_joining": ["is", "set"], "user_id": ["is", "set"]},
		fields=["name", "employee_name", "first_name", "user_id", "company", "date_of_joining"],
	)

	for emp in employees:
		doj = emp.get("date_of_joining")
		if not doj or str(doj)[5:] != today_md:
			continue

		years = today_dt.year - getdate(doj).year
		if years < 1:
			continue

		emp_email = (emp.get("user_id") or "").strip().lower()
		if not emp_email or "@" not in emp_email:
			continue

		first_name = (emp.get("first_name") or emp.get("employee_name") or "there").split()[0]
		company_name = emp.get("company") or "Your Team"
		year_label = f"{years} Year" if years == 1 else f"{years} Years"

		card = {
			"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
			"type": "AdaptiveCard",
			"version": "1.5",
			"body": [
				{
					"type": "Image",
					"url": anniversary_img_url,
					"size": "Stretch",
					"altText": f"Happy Work Anniversary, {first_name}!",
				},
				{
					"type": "Container",
					"style": "accent",
					"bleed": True,
					"items": [
						{
							"type": "ColumnSet",
							"columns": [
								{
									"type": "Column",
									"width": "stretch",
									"items": [
										{
											"type": "TextBlock",
											"text": f"✨ {year_label.upper()} MILESTONE ✨",
											"size": "Small",
											"weight": "Bolder",
											"color": "Accent",
										},
										{
											"type": "TextBlock",
											"text": f"🏆 Happy Work Anniversary, {first_name}!",
											"weight": "Bolder",
											"size": "ExtraLarge",
											"color": "Accent",
											"spacing": "Small",
											"wrap": True,
										},
										{
											"type": "TextBlock",
											"text": f"Celebrating {year_label} with {company_name}",
											"isSubtle": True,
											"spacing": "None",
											"size": "Small",
											"wrap": True,
										},
									],
								},
								{
									"type": "Column",
									"width": "auto",
									"verticalContentAlignment": "Center",
									"items": [
										{
											"type": "TextBlock",
											"text": "🎊🏆",
											"size": "ExtraLarge",
										}
									],
								},
							],
						}
					],
				},
				{
					"type": "ColumnSet",
					"spacing": "Medium",
					"columns": [
						{
							"type": "Column",
							"width": "stretch",
							"style": "good",
							"items": [
								{"type": "TextBlock", "text": f"🏅 {year_label}", "weight": "Bolder", "size": "Small", "horizontalAlignment": "Center", "color": "Good"},
								{"type": "TextBlock", "text": "Milestone", "size": "Small", "horizontalAlignment": "Center", "spacing": "None"},
							],
						},
						{
							"type": "Column",
							"width": "stretch",
							"style": "accent",
							"items": [
								{"type": "TextBlock", "text": "💼 Dedication", "weight": "Bolder", "size": "Small", "horizontalAlignment": "Center", "color": "Accent"},
								{"type": "TextBlock", "text": "& Impact", "size": "Small", "horizontalAlignment": "Center", "spacing": "None"},
							],
						},
						{
							"type": "Column",
							"width": "stretch",
							"style": "warning",
							"items": [
								{"type": "TextBlock", "text": "🌟 Thank You", "weight": "Bolder", "size": "Small", "horizontalAlignment": "Center", "color": "Warning"},
								{"type": "TextBlock", "text": "For Everything", "size": "Small", "horizontalAlignment": "Center", "spacing": "None"},
							],
						},
					],
				},
				{
					"type": "Container",
					"style": "emphasis",
					"spacing": "Medium",
					"items": [
						{
							"type": "TextBlock",
							"text": f"Congratulations on completing {year_label} with {company_name}, {first_name}! Thank you for your hard work, commitment, and contributions to our success.",
							"wrap": True,
							"size": "Medium",
						}
					],
				},
			],
		}
		try:
			send_bot_adaptive_card(
				emp_email,
				card,
				settings,
				summary_text=f"🏆 Happy {year_label} Work Anniversary, {first_name}!",
			)
		except Exception:
			frappe.log_error(
				title=f"Teams Daily Work Anniversary Error ({emp_email})",
				message=frappe.get_traceback(),
			)


def send_new_year_wishes() -> None:
	"""Cron: 0 0 1 1 * — send a New Year Adaptive Card to all active employees at midnight on Jan 1."""
	try:
		settings = frappe.get_single("Teams Integration Settings")
	except Exception:
		return

	if not cint(settings.enabled) or settings.integration_mode != "Direct Microsoft Teams Bot":
		return

	today = getdate(nowdate())
	if today.month != 1 or today.day != 1:
		return

	from teams_integration.integrations.teams_bot import send_bot_adaptive_card

	base_url = (settings.erpnext_base_url or get_url()).rstrip("/")
	new_year_img_url = f"{base_url}/assets/teams_integration/images/new-year-banner.jpg"
	logo_url = f"{base_url}/assets/teams_integration/images/teams-integration-logo.png"
	year = today.year

	employees = frappe.get_all(
		"Employee",
		filters={"status": "Active"},
		fields=["name", "employee_name", "first_name", "user_id", "company_email"],
	)
	sent_emails: set[str] = set()
	for emp in employees:
		emp_email = (emp.get("user_id") or emp.get("company_email") or "").strip().lower()
		if not emp_email or emp_email in sent_emails:
			continue
		sent_emails.add(emp_email)

		first_name = (emp.get("first_name") or emp.get("employee_name") or "there").split()[0]
		card = {
			"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
			"type": "AdaptiveCard",
			"version": "1.5",
			"msteams": {"width": "Full"},
			"body": [
				{
					"type": "Image",
					"url": new_year_img_url,
					"size": "Stretch",
					"altText": f"Happy New Year {year}!",
				},
				{
					"type": "Container",
					"style": "accent",
					"bleed": True,
					"items": [
						{
							"type": "ColumnSet",
							"columns": [
								{
									"type": "Column",
									"width": "auto",
									"verticalContentAlignment": "Center",
									"items": [
										{
											"type": "Image",
											"url": logo_url,
											"size": "Small",
											"style": "Person",
											"altText": "Team Integration",
										}
									],
								},
								{
									"type": "Column",
									"width": "stretch",
									"verticalContentAlignment": "Center",
									"items": [
										{
											"type": "TextBlock",
											"text": f"🎉 Happy New Year {year}, {first_name}!",
											"weight": "Bolder",
											"size": "Large",
											"color": "Accent",
											"wrap": True,
										},
										{
											"type": "TextBlock",
											"text": "From Assimilate Technologies — Wishing you a joyful, healthy, and successful year ahead!",
											"isSubtle": True,
											"spacing": "None",
											"wrap": True,
										},
									],
								},
							],
						}
					],
				},
				{
					"type": "TextBlock",
					"text": f"Thank you for being a valued part of our team. May {year} bring new milestones, great teamwork, and continued success!",
					"wrap": True,
					"spacing": "Medium",
				},
			],
		}
		try:
			send_bot_adaptive_card(
				emp_email,
				card,
				settings,
				summary_text=f"🎉 Happy New Year {year}, {first_name}!",
			)
		except Exception:
			frappe.log_error(
				title=f"Teams New Year Wishes Error ({emp_email})",
				message=frappe.get_traceback(),
			)
