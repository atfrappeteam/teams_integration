# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

from typing import Any

import requests

import frappe
from frappe import _
from frappe.utils import cint, get_url
from frappe.utils.password import get_decrypted_password

SETTINGS_DOCTYPE = "Teams Integration Settings"


def get_teams_settings():
	"""Return cached Teams Integration Settings if DocType exists and integration is enabled."""
	if not frappe.db.exists("DocType", SETTINGS_DOCTYPE):
		return None

	settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)
	if not cint(settings.enabled):
		return None
	return settings


def get_callback_secret() -> str:
	"""Return configured callback secret from Teams Integration Settings or site_config."""
	secret = None
	if frappe.db.exists("DocType", SETTINGS_DOCTYPE):
		secret = get_decrypted_password(
			SETTINGS_DOCTYPE,
			SETTINGS_DOCTYPE,
			"callback_secret",
			raise_exception=False,
		)
	if not secret:
		secret = frappe.conf.get("teams_callback_secret")
	return (secret or "").strip()


def get_erpnext_base_url(settings=None) -> str:
	"""Return public base URL for building ERPNext document links."""
	configured = (getattr(settings, "erpnext_base_url", None) or "").strip() if settings else ""
	return configured.rstrip("/") if configured else get_url().rstrip("/")


def post_to_power_automate(webhook_url: str, payload: dict[str, Any], timeout: int = 15) -> dict[str, Any]:
	"""Send a JSON payload to a Power Automate HTTP trigger endpoint."""
	url = (webhook_url or "").strip()
	if not url:
		frappe.throw(_("Power Automate webhook URL is not configured."))

	response = requests.post(
		url,
		json=payload,
		headers={"Content-Type": "application/json"},
		timeout=cint(timeout) or 15,
	)

	if not (200 <= response.status_code < 300):
		frappe.throw(
			_("Power Automate webhook returned HTTP {0}: {1}").format(
				response.status_code,
				(response.text or "")[:500],
			)
		)

	try:
		return response.json() if response.text else {"status_code": response.status_code}
	except ValueError:
		return {"status_code": response.status_code, "body": response.text}
