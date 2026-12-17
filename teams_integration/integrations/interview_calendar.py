# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

from __future__ import annotations

from urllib.parse import quote

import frappe
import requests
from frappe import _
from frappe.utils import cint, format_date, format_time, get_system_timezone

from teams_integration.integrations.teams_bot import get_graph_access_token, lookup_aad_user


def on_interview_after_insert(doc, method=None):
	"""Book a Teams calendar event for interviewers and email the meeting link to the job applicant."""
	try:
		settings = frappe.get_single("Teams Integration Settings")
	except Exception:
		return

	if not cint(settings.enabled):
		return

	generate_link = doc.get("generate_interview_link")
	if generate_link is None and doc.get("interview_type"):
		generate_link = frappe.db.get_value(
			"Interview Type", doc.interview_type, "generate_interview_link"
		)

	if not cint(generate_link):
		return

	if not (doc.get("scheduled_on") and doc.get("from_time") and doc.get("to_time")):
		return

	interviewer_emails = _get_interviewer_emails(doc)
	if not interviewer_emails:
		return

	applicant_email, applicant_name = _get_job_applicant_contact(doc.get("job_applicant"))

	try:
		meeting_info = create_teams_calendar_event(
			doc=doc,
			interviewer_emails=interviewer_emails,
			applicant_email=applicant_email,
			applicant_name=applicant_name,
			settings=settings,
		)
	except Exception:
		frappe.log_error(
			title="Teams Interview Calendar Booking Error",
			message=frappe.get_traceback(),
		)
		return

	join_url = (meeting_info or {}).get("join_url")
	if not join_url:
		return

	if applicant_email:
		try:
			_send_meeting_link_to_applicant(
				doc=doc,
				applicant_email=applicant_email,
				applicant_name=applicant_name,
				join_url=join_url,
			)
		except Exception:
			frappe.log_error(
				title="Teams Interview Applicant Email Error",
				message=frappe.get_traceback(),
			)

	try:
		doc.add_comment(
			"Info",
			_("Teams meeting scheduled: {0}").format(join_url),
		)
	except Exception:
		pass

	_send_teams_bell_notifications(
		doc=doc,
		interviewer_emails=interviewer_emails,
		applicant_name=applicant_name,
		join_url=join_url,
		settings=settings,
	)


def _get_interviewer_emails(doc) -> list[str]:
	"""Extract unique interviewer emails from the interview_details child table."""
	emails: list[str] = []
	for row in doc.get("interview_details") or []:
		interviewer = (row.get("interviewer") or "").strip()
		if not interviewer:
			continue
		email = frappe.db.get_value("User", interviewer, "email") or interviewer
		email = (email or "").strip()
		if email and "@" in email and email not in emails:
			emails.append(email)
	return emails


def _get_job_applicant_contact(job_applicant: str | None) -> tuple[str | None, str | None]:
	"""Return (email_id, applicant_name) for the Job Applicant."""
	if not job_applicant:
		return None, None

	applicant = frappe.db.get_value(
		"Job Applicant",
		job_applicant,
		["email_id", "applicant_name"],
		as_dict=True,
	)
	if applicant:
		return (applicant.get("email_id") or "").strip() or None, (applicant.get("applicant_name") or "").strip() or None

	if "@" in job_applicant:
		return job_applicant.strip(), None

	return None, None


def _format_graph_datetime(date_val, time_val) -> str:
	"""Format Frappe date and time values as ISO 8601 datetime string (YYYY-MM-DDTHH:MM:SS)."""
	date_str = str(date_val).strip()
	time_str = str(time_val).strip()
	if "." in time_str:
		time_str = time_str.split(".", 1)[0]
	parts = time_str.split(":")
	if len(parts) == 2:
		time_str = f"{parts[0].zfill(2)}:{parts[1].zfill(2)}:00"
	elif len(parts) == 3:
		time_str = f"{parts[0].zfill(2)}:{parts[1].zfill(2)}:{parts[2].zfill(2)}"
	return f"{date_str}T{time_str}"


def create_teams_calendar_event(
	doc,
	interviewer_emails: list[str],
	applicant_email: str | None,
	applicant_name: str | None,
	settings,
) -> dict[str, str]:
	"""Create an Outlook/Teams calendar event with an online Teams meeting via Microsoft Graph."""
	token = get_graph_access_token(settings)
	timeout = cint(settings.request_timeout_seconds) or 15
	timezone = get_system_timezone() or "UTC"

	organizer_email = interviewer_emails[0]
	aad_user = lookup_aad_user(organizer_email, settings)
	organizer_id = (aad_user or {}).get("id") or organizer_email

	attendees = []
	for email in interviewer_emails:
		attendees.append(
			{
				"emailAddress": {"address": email},
				"type": "required",
			}
		)
	if applicant_email and applicant_email not in interviewer_emails:
		attendees.append(
			{
				"emailAddress": {
					"address": applicant_email,
					"name": applicant_name or applicant_email,
				},
				"type": "required",
			}
		)

	interview_round = doc.get("custom_interview_round_name") or doc.get("interview_round") or _("Interview")
	interview_type = doc.get("interview_type") or ""
	applicant_display = applicant_name or doc.get("job_applicant") or doc.name
	subject = f"{interview_round} - {applicant_display}"

	start_dt = _format_graph_datetime(doc.scheduled_on, doc.from_time)
	end_dt = _format_graph_datetime(doc.scheduled_on, doc.to_time)

	scheduled_date_str = format_date(doc.scheduled_on)
	from_time_str = format_time(doc.from_time)
	to_time_str = format_time(doc.to_time)

	body_rows = [
		("Applicant", applicant_display),
		("Interview Type", interview_type),
		("Interview Round", interview_round),
		("Scheduled On", scheduled_date_str),
		("From Time", from_time_str),
		("To Time", to_time_str),
		("Reference", doc.name),
	]
	rows_html = "".join(
		f"<tr><td style=\"padding:4px 12px 4px 0;font-weight:600;\">{frappe.utils.escape_html(label)}</td>"
		f"<td style=\"padding:4px 0;\">{frappe.utils.escape_html(str(val))}</td></tr>"
		for label, val in body_rows
		if val
	)

	payload = {
		"subject": subject,
		"body": {
			"contentType": "HTML",
			"content": (
				f"<p>Interview scheduled for <b>{frappe.utils.escape_html(applicant_display)}</b>.</p>"
				f"<table style=\"border-collapse:collapse;\">{rows_html}</table>"
			),
		},
		"start": {
			"dateTime": start_dt,
			"timeZone": timezone,
		},
		"end": {
			"dateTime": end_dt,
			"timeZone": timezone,
		},
		"attendees": attendees,
		"isOnlineMeeting": True,
		"onlineMeetingProvider": "teamsForBusiness",
	}

	resp = requests.post(
		f"https://graph.microsoft.com/v1.0/users/{quote(organizer_id)}/events",
		headers={
			"Authorization": f"Bearer {token}",
			"Content-Type": "application/json",
		},
		json=payload,
		timeout=timeout,
	)

	if not resp.ok:
		frappe.throw(
			_("Microsoft Graph calendar event creation failed ({0}): {1}").format(
				resp.status_code, resp.text[:500]
			)
		)

	data = resp.json()
	join_url = ((data.get("onlineMeeting") or {}).get("joinUrl") or "").strip()
	return {
		"event_id": data.get("id") or "",
		"web_link": data.get("webLink") or "",
		"join_url": join_url,
	}


def _send_meeting_link_to_applicant(
	doc,
	applicant_email: str,
	applicant_name: str | None,
	join_url: str,
) -> None:
	"""Email the Teams meeting link and schedule details to the job applicant."""
	interview_round = doc.get("custom_interview_round_name") or doc.get("interview_round") or _("Interview")
	interview_type = doc.get("interview_type") or ""
	scheduled_date = format_date(doc.scheduled_on)
	from_time = format_time(doc.from_time)
	to_time = format_time(doc.to_time)
	greeting_name = applicant_name or _("Candidate")

	subject = _("Interview Scheduled: {0} on {1}").format(interview_round, scheduled_date)
	type_line = (
		f"<b>Interview Type:</b> {frappe.utils.escape_html(interview_type)}<br>"
		if interview_type
		else ""
	)
	message = _(
		"<p>Dear {0},</p>"
		"<p>Your <b>{1}</b> has been scheduled.</p>"
		"<p>{2}"
		"<b>Scheduled On:</b> {3}<br>"
		"<b>Time:</b> {4} - {5}<br>"
		"<b>Reference:</b> {6}</p>"
		"<p><b>Microsoft Teams Meeting Link:</b> <a href=\"{7}\">{7}</a></p>"
		"<p>Best regards,<br>HR Team</p>"
	).format(
		frappe.utils.escape_html(greeting_name),
		frappe.utils.escape_html(interview_round),
		type_line,
		frappe.utils.escape_html(scheduled_date),
		frappe.utils.escape_html(from_time),
		frappe.utils.escape_html(to_time),
		frappe.utils.escape_html(doc.name),
		frappe.utils.escape_html(join_url),
	)

	frappe.sendmail(
		recipients=[applicant_email],
		subject=subject,
		message=message,
		reference_doctype=doc.doctype,
		reference_name=doc.name,
	)


def _send_teams_bell_notifications(
	doc,
	interviewer_emails: list[str],
	applicant_name: str | None,
	join_url: str,
	settings,
) -> None:
	"""Send a Microsoft Teams Activity Feed (bell icon) notification to each interviewer."""
	try:
		token = get_graph_access_token(settings)
	except Exception:
		frappe.log_error(
			title="Teams Interview Bell Notification Token Error",
			message=frappe.get_traceback(),
		)
		return

	timeout = cint(settings.request_timeout_seconds) or 15
	headers = {
		"Authorization": f"Bearer {token}",
		"Content-Type": "application/json",
	}

	interview_round = doc.get("custom_interview_round_name") or doc.get("interview_round") or _("Interview")
	applicant_display = applicant_name or doc.get("job_applicant") or doc.name
	scheduled_date = format_date(doc.scheduled_on)
	from_time = format_time(doc.from_time)
	to_time = format_time(doc.to_time)

	payload = {
		"topic": {
			"source": "text",
			"value": f"{interview_round} - {applicant_display}",
			"webUrl": join_url,
		},
		"activityType": "interviewScheduled",
		"previewText": {
			"content": f"Interview scheduled on {scheduled_date} ({from_time} - {to_time})",
		},
	}

	for email in interviewer_emails:
		try:
			aad_user = lookup_aad_user(email, settings)
			user_id = (aad_user or {}).get("id") or email
			resp = requests.post(
				f"https://graph.microsoft.com/v1.0/users/{quote(user_id)}/teamwork/sendActivityNotification",
				headers=headers,
				json=payload,
				timeout=timeout,
			)
			if not resp.ok:
				frappe.log_error(
					title="Teams Interview Bell Notification Error",
					message=f"User: {email}\nStatus: {resp.status_code}\nResponse: {resp.text[:500]}",
				)
		except Exception:
			frappe.log_error(
				title="Teams Interview Bell Notification Error",
				message=frappe.get_traceback(),
			)
