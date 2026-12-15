# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlparse

import frappe
from frappe.tests.utils import FrappeTestCase

from teams_integration.integrations.dynamic_notification import build_rule_card
from teams_integration.integrations.printing import read_print_token
from teams_integration.integrations.teams_print import (
	add_print_action,
	build_print_card_action,
	build_print_result_card,
	build_print_urls,
	get_enabled_print_formats,
	handle_print_card_action,
)


def make_print_format(name: str, doc_type: str = "Leave Application", **kwargs) -> str:
	# Tests of this class share one transaction, so replace a fixture left by a
	# previous test instead of hitting the primary key twice.
	if frappe.db.exists("Print Format", name):
		frappe.db.delete("Print Format", {"name": name})

	doc = frappe.get_doc(
		{
			"doctype": "Print Format",
			"name": name,
			"doc_type": doc_type,
			"standard": "No",
			"custom_format": 1,
			"html": "<div>{{ doc.name }}</div>",
			**kwargs,
		}
	).insert(ignore_permissions=True)
	return doc.name


def make_rule_payload(**kwargs) -> dict:
	payload = {
		"event": "teams_notification_rule",
		"rule": "Purchase Order",
		"doctype": "Purchase Order",
		"document": "PUR-ORD-2026-00008",
		"document_url": "https://erp.example.com/app/purchase-order/PUR-ORD-2026-00008",
		"title": "Purchase Order Notification",
		"workflow_state": "",
		"status": "Submitted",
		"trigger_value": "Submitted",
		"custom_message": "",
		"facts": [{"title": "Status", "value": "Submitted"}],
		"tables": [],
	}
	payload.update(kwargs)
	return payload


class TestTeamsPrint(FrappeTestCase):
	# ------------------------------------------------------------------ #
	# Enabled print formats of a DocType
	# ------------------------------------------------------------------ #
	def test_standard_is_always_available(self):
		self.assertIn("Standard", get_enabled_print_formats("Leave Application"))

	def test_disabled_and_js_formats_are_excluded(self):
		make_print_format("Team Print Enabled", disabled=0)
		make_print_format("Team Print Disabled", disabled=1)
		make_print_format("Team Print JS", print_format_type="JS")

		formats = get_enabled_print_formats("Leave Application")
		self.assertIn("Team Print Enabled", formats)
		self.assertNotIn("Team Print Disabled", formats)
		self.assertNotIn("Team Print JS", formats)

	def test_unknown_or_missing_doctype_has_no_formats(self):
		self.assertEqual(get_enabled_print_formats(""), [])
		self.assertEqual(get_enabled_print_formats("This Doctype Does Not Exist"), [])

	# ------------------------------------------------------------------ #
	# Print action on the card
	# ------------------------------------------------------------------ #
	def test_print_action_lists_enabled_formats(self):
		make_print_format("Team Print Enabled")

		action = build_print_card_action("Leave Application", "HR-APP-0001")

		self.assertEqual(action["type"], "Action.ShowCard")
		body = action["card"]["body"]
		choices = next(element for element in body if element["type"] == "Input.ChoiceSet")["choices"]
		self.assertIn("Standard", [choice["value"] for choice in choices])

		data = action["card"]["actions"][0]["data"]
		self.assertEqual(data["event"], "teams_print_format")
		self.assertEqual(data["action"], "Print")
		self.assertEqual(data["doctype"], "Leave Application")
		self.assertEqual(data["document"], "HR-APP-0001")
		# Only default/positive/destructive are valid here: Graph rejects the
		# whole card with HTTP 400 BadSyntax for anything else.
		self.assertEqual(action["card"]["actions"][0]["style"], "positive")

	@patch("teams_integration.integrations.teams_print.has_print_formats", return_value=False)
	def test_print_action_skipped_when_no_format_is_enabled(self, _mock_formats):
		self.assertIsNone(build_print_card_action("Leave Application", "HR-APP-0001"))

	def test_print_action_skipped_without_a_document(self):
		self.assertIsNone(build_print_card_action("", ""))
		self.assertIsNone(build_print_card_action("Leave Application", ""))

	def test_add_print_action_keeps_open_url_last_and_input_intact(self):
		make_print_format("Team Print Action")
		actions = [{"type": "Action.OpenUrl", "title": "Open in ERPNext", "url": "https://x"}]

		result = add_print_action(actions, "Leave Application", "HR-APP-0001")

		self.assertEqual([entry["type"] for entry in result], ["Action.ShowCard", "Action.OpenUrl"])
		self.assertEqual(len(actions), 1)

	# ------------------------------------------------------------------ #
	# URLs and the follow-up card
	# ------------------------------------------------------------------ #
	def test_print_urls_are_login_free_and_encoded(self):
		view_url, pdf_url = build_print_urls(
			"Leave Application", "HR-APP/001", "My Format", "https://erp.example.com/"
		)

		self.assertTrue(
			view_url.startswith(
				"https://erp.example.com/teams-print?doctype=Leave%20Application&name=HR-APP%2F001"
			)
		)
		self.assertIn("format=My%20Format", view_url)
		self.assertTrue(
			pdf_url.startswith(
				"https://erp.example.com/api/method/teams_integration.integrations.printing.download_print_pdf?"
			)
		)
		self.assertIn("doctype=Leave%20Application", pdf_url)
		self.assertIn("format=My%20Format", pdf_url)

		# Both links carry a token that resolves to this very document, so no
		# ERPNext login is needed to open them.
		token = parse_qs(urlparse(view_url).query)["token"][0]
		self.assertEqual(read_print_token(token, "Leave Application", "HR-APP/001")["n"], "HR-APP/001")
		self.assertIn(f"token={quote(token, safe='')}", pdf_url)

	def test_result_card_offers_show_download_and_print_again(self):
		card = build_print_result_card(
			"Leave Application", "HR-APP-0001", "Standard", "https://erp.example.com"
		)

		titles = [action["title"] for action in card["actions"]]
		self.assertEqual(
			titles,
			["Show Print Format", "Download PDF", "Print Another Format", "Open in ERPNext"],
		)
		self.assertIn("/teams-print?doctype=", card["actions"][0]["url"])
		self.assertIn("download_print_pdf?doctype=", card["actions"][1]["url"])
		self.assertIn("token=", card["actions"][0]["url"])
		self.assertEqual(card["actions"][3]["url"], "https://erp.example.com/app/leave-application/HR-APP-0001")

	# ------------------------------------------------------------------ #
	# Rule cards (any DocType)
	# ------------------------------------------------------------------ #
	def test_rule_card_carries_the_print_action(self):
		make_print_format("Team Print Rule", doc_type="Purchase Order")

		card = build_rule_card(make_rule_payload())

		titles = [action["title"] for action in card["actions"]]
		self.assertIn("Print", titles)
		self.assertEqual(titles[-1], "Open in ERPNext")

		print_action = next(action for action in card["actions"] if action["title"] == "Print")
		self.assertEqual(print_action["type"], "Action.ShowCard")

	def test_test_send_card_has_no_print_action(self):
		card = build_rule_card(
			make_rule_payload(event="teams_notification_rule_test", document="Test Notification")
		)

		self.assertNotIn("Print", [action["title"] for action in card["actions"]])

	# ------------------------------------------------------------------ #
	# Bot callback (Print sub-card submit)
	# ------------------------------------------------------------------ #
	def test_handle_print_rejects_a_disabled_or_unknown_format(self):
		result = handle_print_card_action(
			value={"doctype": "Leave Application", "document": "HR-APP-0001", "print_format": "Nope"},
			responder_email="someone@example.com",
			service_url="",
			conversation_id="",
			settings=None,
		)

		# The document itself does not exist, so that is reported first.
		self.assertFalse(result["ok"])
		self.assertIn("HR-APP-0001", result["error"])

	def test_handle_print_rejects_unknown_format_on_existing_document(self):
		make_print_format("Team Print Callback")

		result = handle_print_card_action(
			value={
				"doctype": "Print Format",
				"document": "Team Print Callback",
				"print_format": "Not Enabled",
			},
			responder_email="someone@example.com",
			service_url="",
			conversation_id="",
			settings=None,
		)

		self.assertFalse(result["ok"])
		self.assertIn("print formats", result["error"])

	def test_handle_print_rejects_a_responder_without_an_erpnext_user(self):
		make_print_format("Team Print Callback")

		result = handle_print_card_action(
			value={
				"doctype": "Print Format",
				"document": "Team Print Callback",
				"print_format": "Standard",
			},
			responder_email="nobody@example.com",
			service_url="",
			conversation_id="",
			settings=None,
		)

		self.assertFalse(result["ok"])
		self.assertIn("not linked", result["error"])

	def test_handle_print_posts_the_result_card_when_allowed(self):
		make_print_format("Team Print Callback")

		with (
			patch(
				"teams_integration.integrations.teams_print._resolve_print_user",
				return_value="Administrator",
			),
			patch("frappe.has_permission", return_value=True),
		):
			result = handle_print_card_action(
				value={
					"doctype": "Print Format",
					"document": "Team Print Callback",
					"print_format": "Standard",
				},
				responder_email="someone@example.com",
				service_url="",
				conversation_id="",
				settings=None,
			)

		self.assertTrue(result["ok"])
		self.assertEqual(result["print_format"], "Standard")

	def test_handle_print_denies_without_permission(self):
		make_print_format("Team Print Callback")

		with (
			patch(
				"teams_integration.integrations.teams_print._resolve_print_user",
				return_value="some.user@example.com",
			),
			patch("frappe.has_permission", return_value=False),
		):
			result = handle_print_card_action(
				value={
					"doctype": "Print Format",
					"document": "Team Print Callback",
					"print_format": "Standard",
				},
				responder_email="someone@example.com",
				service_url="",
				conversation_id="",
				settings=None,
			)

		self.assertFalse(result["ok"])
		self.assertIn("permission", result["error"])
