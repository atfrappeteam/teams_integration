# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

import secrets

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_url
from frappe.utils.password import get_decrypted_password

BOT_ENDPOINT_PATH = "/api/method/teams_integration.integrations.teams_bot.messages"


class TeamsIntegrationSettings(Document):
	def onload(self):
		self._sync_messaging_endpoint()

	def validate(self):
		if cint(self.request_timeout_seconds) <= 0:
			self.request_timeout_seconds = 15

		if not self.integration_mode:
			self.integration_mode = "Direct Microsoft Teams Bot"

		for fieldname in ("approver_webhook_url", "employee_webhook_url", "erpnext_base_url", "bot_service_url"):
			value = (self.get(fieldname) or "").strip()
			if value and not value.startswith(("https://", "http://")):
				frappe.throw(_("{0} must start with https:// or http://").format(self.meta.get_label(fieldname)))
			if fieldname == "erpnext_base_url":
				value = value.rstrip("/")
			self.set(fieldname, value)

		self._sync_messaging_endpoint()

		if cint(self.enabled):
			if self.integration_mode == "Power Automate Webhook":
				if not (self.approver_webhook_url or "").strip():
					frappe.throw(
						_("Approver Notification Webhook URL is required in Power Automate Webhook mode.")
					)
			elif self.integration_mode == "Direct Microsoft Teams Bot":
				if not (self.bot_tenant_id or "").strip():
					frappe.throw(_("Microsoft Tenant ID is required in Direct Microsoft Teams Bot mode."))
				if not (self.bot_app_id or "").strip():
					frappe.throw(_("Bot App (Client) ID is required in Direct Microsoft Teams Bot mode."))
				has_secret = bool((self.bot_app_secret or "").strip()) or bool(
					get_decrypted_password(
						"Teams Integration Settings",
						"Teams Integration Settings",
						"bot_app_secret",
						raise_exception=False,
					)
				)
				if not has_secret:
					frappe.throw(_("Bot App Client Secret is required in Direct Microsoft Teams Bot mode."))

	def _sync_messaging_endpoint(self):
		base_url = (self.erpnext_base_url or "").strip().rstrip("/") or get_url().rstrip("/")
		self.bot_messaging_endpoint = f"{base_url}{BOT_ENDPOINT_PATH}"


@frappe.whitelist()
def generate_callback_secret() -> str:
	"""Generate a cryptographically random secret token for Power Automate callbacks."""
	frappe.only_for(("System Manager", "HR Manager"))
	return secrets.token_urlsafe(32)


@frappe.whitelist()
def download_teams_app_manifest(bot_name: str = "ERPNext Leave Bot") -> dict:
	"""Return a ready-to-use Microsoft Teams manifest.json for uploading into Teams Admin Center."""
	frappe.only_for(("System Manager", "HR Manager"))
	settings = frappe.get_doc("Teams Integration Settings")
	if not (settings.bot_app_id or "").strip():
		frappe.throw(_("Please enter Bot App (Client) ID and save Teams Integration Settings first."))

	app_id = settings.bot_app_id.strip()
	domain = (settings.erpnext_base_url or get_url()).replace("https://", "").replace("http://", "").split("/")[0]

	manifest = {
		"$schema": "https://developer.microsoft.com/en-us/json-schemas/teams/v1.17/MicrosoftTeams.schema.json",
		"manifestVersion": "1.17",
		"version": "1.0.0",
		"id": app_id,
		"developer": {
			"name": "Assimilate Technologies Pvt Ltd",
			"websiteUrl": settings.erpnext_base_url or get_url(),
			"privacyUrl": settings.erpnext_base_url or get_url(),
			"termsOfUseUrl": settings.erpnext_base_url or get_url(),
		},
		"icons": {
			"color": "color.png",
			"outline": "outline.png",
		},
		"name": {
			"short": (bot_name or "ERPNext Leave Bot")[:30],
			"full": "ERPNext Leave Approval Bot",
		},
		"description": {
			"short": "Approve or reject ERPNext Leave Applications directly in Microsoft Teams.",
			"full": "Receive instant Leave Application notifications in Microsoft Teams and approve or reject them with one click.",
		},
		"accentColor": "#2490EF",
		"bots": [
			{
				"botId": app_id,
				"scopes": ["personal"],
				"supportsFiles": False,
				"isNotificationOnly": False,
			}
		],
		"permissions": ["identity", "messageTeamMembers"],
		"validDomains": [domain] if domain else [],
	}
	return manifest
