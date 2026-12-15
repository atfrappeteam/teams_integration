# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

"""Print support for Microsoft Teams notification cards.

Every card that belongs to a document carries a **Print** action. Clicking it
expands a sub-card listing the *enabled Print Formats* of the card's DocType
(the same list Frappe offers in its own print dialog). Picking a format posts a
follow-up card with:

* **Show Print Format** - opens Frappe's print view of that format, and
* **Download PDF**      - downloads the document rendered as that format.

The interactive part runs through the Direct Microsoft Teams Bot messaging
endpoint (``teams_bot.messages``). Power Automate payloads simply carry the
same list in ``print_formats`` so the flow can render its own buttons.
"""

import frappe
from frappe import _

from teams_integration.integrations.power_automate import get_erpnext_base_url
from teams_integration.integrations.printing import (
	download_pdf_url,
	get_print_format_names,
	has_print_formats,
	make_print_token,
	page_url,
)

PRINT_EVENT = "teams_print_format"
PRINT_ACTION = "Print"


def get_enabled_print_formats(doctype: str) -> list[str]:
	"""Return the enabled Print Formats of ``doctype`` with ``Standard`` first.

	Thin alias of ``printing.get_print_format_names`` (the single source of
	truth) kept under this name because the cards, the payloads and the tests
	all speak about "enabled print formats".
	"""
	return get_print_format_names(doctype)


def build_print_card_action(doctype: str, document: str) -> dict | None:
	"""Adaptive Card *Print* action expanding the enabled print formats.

	Only offered when the DocType actually has an enabled Print Format to pick
	(``Standard`` on its own is not a choice worth a button).
	"""
	if not (doctype or "").strip() or not (document or "").strip():
		return None

	if not has_print_formats(doctype):
		return None

	formats = get_enabled_print_formats(doctype)
	if not formats:
		return None

	return {
		"type": "Action.ShowCard",
		"title": _("Print"),
		"card": {
			"type": "AdaptiveCard",
			"body": [
				{
					"type": "TextBlock",
					"text": _("Select a print format, then choose Show Print Format or Download PDF."),
					"isSubtle": True,
					"size": "Small",
					"wrap": True,
				},
				{
					"type": "Input.ChoiceSet",
					"id": "print_format",
					"label": _("Print Format"),
					"style": "compact",
					"value": formats[0],
					"choices": [{"title": name, "value": name} for name in formats],
				},
			],
			"actions": [
				{
					"type": "Action.Submit",
					"title": _("Show Print Format"),
					"style": "positive",
					"data": {
						"event": PRINT_EVENT,
						"action": PRINT_ACTION,
						"doctype": doctype,
						"document": document,
					},
				}
			],
		},
	}


def add_print_action(actions: list, doctype: str, document: str) -> list:
	"""Return ``actions`` with the Print action in front of *Open in ERPNext*."""
	action = build_print_card_action(doctype, document)
	if not action:
		return actions

	actions = list(actions)
	open_index = next(
		(index for index, entry in enumerate(actions) if entry.get("type") == "Action.OpenUrl"),
		len(actions),
	)
	actions.insert(open_index, action)
	return actions


def build_print_urls(doctype: str, document: str, print_format: str, base_url: str) -> tuple[str, str]:
	"""(login free print view URL, login free PDF download URL) for one format.

	Both links carry a signed token, so opening them from Teams never asks for
	an ERPNext login.
	"""
	base = (base_url or "").rstrip("/")
	token = make_print_token(doctype, document)
	view_url = f"{base}{page_url(doctype, document, token, print_format)}"
	download_url = f"{base}{download_pdf_url(doctype, document, print_format, token)}"
	return view_url, download_url


def build_print_result_card(doctype: str, document: str, print_format: str, base_url: str) -> dict:
	"""Follow-up card shown after a format was picked: show / download / again."""
	from teams_integration.integrations.teams_bot import _build_adaptive_card

	base = (base_url or "").rstrip("/")
	view_url, download_url = build_print_urls(doctype, document, print_format, base)
	document_url = f"{base}/app/{doctype.lower().replace(' ', '-')}/{document}"

	actions: list[dict] = [
		{"type": "Action.OpenUrl", "title": _("Show Print Format"), "url": view_url},
		{"type": "Action.OpenUrl", "title": _("Download PDF"), "url": download_url},
	]
	again = build_print_card_action(doctype, document)
	if again:
		again["title"] = _("Print Another Format")
		actions.append(again)
	actions.append({"type": "Action.OpenUrl", "title": _("Open in ERPNext"), "url": document_url})

	return _build_adaptive_card(
		title=_("Print Format: {0}").format(print_format),
		subtitle=f"{doctype} • {document}",
		color="Accent",
		header_style="accent",
		badge_text=_("Print"),
		facts=[
			{"title": _("Print Format:"), "value": print_format},
			{"title": _("Document:"), "value": f"{doctype} {document}"},
		],
		actions=actions,
	)


def _resolve_print_user(email: str | None) -> str | None:
	"""Map a Teams identity onto an enabled ERPNext User (login or email)."""
	email = (email or "").strip().lower()
	if not email:
		return None

	user = frappe.db.get_value("User", {"email": email, "enabled": 1}, "name")
	if user:
		return user
	if frappe.db.exists("User", {"name": email, "enabled": 1}):
		return email
	return None


def handle_print_card_action(
	*,
	value: dict,
	responder_email: str,
	service_url: str,
	conversation_id: str,
	settings,
) -> dict:
	"""Bot callback for the Print sub-card: validate and post the result card.

	The Teams identity must map to an enabled ERPNext User that may read or
	print the document; the picked format must still be enabled for the DocType.
	"""
	from teams_integration.integrations.teams_bot import (
		send_bot_card_to_conversation,
		send_bot_text_reply,
	)

	doctype = (value.get("doctype") or "").strip()
	document = (value.get("document") or "").strip()
	print_format = (value.get("print_format") or "").strip()

	def _reject(message: str) -> dict:
		send_bot_text_reply(service_url, conversation_id, message, settings)
		return {"ok": False, "error": message}

	if not doctype or not document:
		return _reject(_("The Print action is missing its document details."))

	if not frappe.db.exists("DocType", doctype) or not frappe.db.exists(doctype, document):
		return _reject(_("{0} {1} no longer exists.").format(doctype, document))

	formats = get_enabled_print_formats(doctype)
	if not formats:
		return _reject(_("No print format is enabled for {0}.").format(doctype))
	if print_format not in formats:
		return _reject(
			_("Pick one of the enabled print formats for {0}: {1}").format(doctype, ", ".join(formats))
		)

	user = _resolve_print_user(responder_email)
	if not user:
		return _reject(
			_("{0} is not linked to an enabled ERPNext user, so the document cannot be printed.").format(
				responder_email or _("Unknown user")
			)
		)

	doc = frappe.get_doc(doctype, document)
	if not (
		frappe.has_permission(doctype, "read", doc=doc, user=user)
		or frappe.has_permission(doctype, "print", doc=doc, user=user)
	):
		return _reject(_("You do not have permission to print {0} {1}.").format(doctype, document))

	card = build_print_result_card(doctype, document, print_format, get_erpnext_base_url(settings))
	try:
		send_bot_card_to_conversation(
			service_url,
			conversation_id,
			card,
			settings,
			summary_text=f"Print {doctype} {document}: {print_format}",
		)
	except Exception:
		frappe.log_error(
			title=f"Teams Print Card Failed ({doctype} {document})",
			message=frappe.get_traceback(),
		)
		return _reject(_("Could not prepare the print options for {0}.").format(document))

	return {"ok": True, "doctype": doctype, "document": document, "print_format": print_format}
