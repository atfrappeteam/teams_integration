# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

from __future__ import annotations

import importlib
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.tests.utils import FrappeTestCase

from teams_integration.integrations.printing import (
	authorize_print_access,
	download_pdf_url,
	download_print_pdf,
	get_print_format_names,
	get_print_url,
	has_print_formats,
	is_enabled_print_format,
	make_print_token,
	page_url,
	read_print_token,
	render_print_format,
)

print_page = importlib.import_module("teams_integration.www.teams-print.index")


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


def as_guest():
	"""Context manager running the block as the Guest user."""
	return _switched_to("Guest")


def as_user(user: str) -> _switched_to:
	"""Context manager running the block as ``user``."""
	return _switched_to(user)


class _switched_to:
	"""Temporarily switch the session user, then put it back."""

	def __init__(self, user: str):
		self.user = user
		self.previous = None

	def __enter__(self):
		self.previous = frappe.session.user
		frappe.set_user(self.user)

	def __exit__(self, *exc):
		frappe.set_user(self.previous or "Administrator")


class TestPrintingTokens(FrappeTestCase):
	def test_token_roundtrips_to_the_same_document(self):
		token = make_print_token("Leave Application", "HR-APP/001")

		claims = read_print_token(token, "Leave Application", "HR-APP/001")

		self.assertEqual(claims["d"], "Leave Application")
		self.assertEqual(claims["n"], "HR-APP/001")
		self.assertTrue(claims["e"])

	def test_token_is_scoped_to_one_document(self):
		token = make_print_token("Leave Application", "HR-APP-0001")

		self.assertIsNone(read_print_token(token, "Leave Application", "HR-APP-0002"))
		self.assertIsNone(read_print_token(token, "Expense Claim", "HR-APP-0001"))

	def test_forged_or_empty_token_grants_nothing(self):
		self.assertIsNone(read_print_token(""))
		self.assertIsNone(read_print_token("not-a-token"))
		self.assertIsNone(read_print_token(frappe.generate_hash(length=64)))

	def test_expired_token_is_rejected(self):
		# ttl_days < 0 puts expiry in the past, which is what a lapsed link looks like.
		token = make_print_token("Leave Application", "HR-APP-0001", ttl_days=-1)

		self.assertIsNone(read_print_token(token, "Leave Application", "HR-APP-0001"))


class TestPrintingFormats(FrappeTestCase):
	def test_standard_is_always_offered_as_a_fallback(self):
		self.assertIn("Standard", get_print_format_names("Leave Application"))

	def test_only_enabled_non_js_formats_are_listed(self):
		make_print_format("Print Test Enabled", disabled=0)
		make_print_format("Print Test Disabled", disabled=1)
		make_print_format("Print Test JS", print_format_type="JS")

		formats = get_print_format_names("Leave Application")

		self.assertIn("Print Test Enabled", formats)
		self.assertNotIn("Print Test Disabled", formats)
		self.assertNotIn("Print Test JS", formats)

	def test_unknown_doctype_has_no_formats(self):
		self.assertEqual(get_print_format_names("This Doctype Does Not Exist"), [])
		self.assertEqual(get_print_format_names(""), [])

	def test_button_needs_more_than_the_standard_fallback(self):
		# Leave Application has no Print Format of its own on a clean site.
		self.assertFalse(has_print_formats("This Doctype Does Not Exist"))

		make_print_format("Print Test Gate")
		self.assertTrue(has_print_formats("Leave Application"))
		self.assertTrue(is_enabled_print_format("Leave Application", "Print Test Gate"))
		self.assertFalse(is_enabled_print_format("Expense Claim", "Print Test Gate"))
		self.assertFalse(is_enabled_print_format("Leave Application", "Print Test Disabled"))
		self.assertTrue(is_enabled_print_format("Leave Application", "Standard"))


class TestPrintingUrls(FrappeTestCase):
	def test_page_url_keeps_the_document_readable_and_encoded(self):
		url = page_url("Leave Application", "HR-APP/001", "tok", "My Format")

		self.assertTrue(url.startswith("/teams-print?doctype=Leave%20Application&name=HR-APP%2F001"))
		self.assertIn("format=My%20Format", url)
		self.assertIn("token=tok", url)

	def test_download_url_points_at_the_whitelisted_method(self):
		url = download_pdf_url("Leave Application", "HR-APP-001", "Standard", "tok")

		self.assertTrue(
			url.startswith(
				"/api/method/teams_integration.integrations.printing.download_print_pdf?"
			)
		)
		self.assertIn("doctype=Leave%20Application", url)
		self.assertIn("format=Standard", url)

	def test_get_print_url_is_none_when_there_is_nothing_to_print(self):
		self.assertIsNone(get_print_url("This Doctype Does Not Exist", "X"))

	def test_get_print_url_is_absolute_and_signed(self):
		make_print_format("Print Test Url")

		url = get_print_url("Leave Application", "HR-APP-0001")

		self.assertTrue(url.startswith("http"))
		self.assertIn("/teams-print?doctype=Leave%20Application", url)
		token = parse_qs(urlparse(url).query)["token"][0]
		self.assertEqual(read_print_token(token, "Leave Application", "HR-APP-0001")["n"], "HR-APP-0001")


class TestPrintingAuthorization(FrappeTestCase):
	def setUp(self):
		self.user = frappe.session.user
		self.document = make_print_format("Print Test Auth")

	def tearDown(self):
		frappe.set_user(self.user)

	def test_guest_with_a_matching_token_may_print(self):
		token = make_print_token("Print Format", self.document)

		with as_guest():
			grant = authorize_print_access("Print Format", self.document, token)

		self.assertEqual(grant["via"], "token")

	def test_guest_without_a_token_is_rejected(self):
		with as_guest():
			with self.assertRaises(frappe.PermissionError):
				authorize_print_access("Print Format", self.document, "")

	def test_guest_with_a_token_for_another_document_is_rejected(self):
		token = make_print_token("Print Format", "Some Other Print Format")

		with as_guest():
			with self.assertRaises(frappe.PermissionError):
				authorize_print_access("Print Format", self.document, token)

	def test_signed_in_user_with_permission_does_not_need_a_token(self):
		with as_user("Administrator"):
			grant = authorize_print_access("Print Format", self.document, "")

		self.assertEqual(grant["via"], "permission")


class TestPrintingRender(FrappeTestCase):
	def setUp(self):
		self.user = frappe.session.user
		self.document = make_print_format("Print Test Render")

	def tearDown(self):
		frappe.set_user(self.user)

	def test_renders_html_and_style_for_a_guest_holding_a_token(self):
		token = make_print_token("Print Format", self.document)

		with as_guest():
			authorize_print_access("Print Format", self.document, token)
			rendered = render_print_format("Print Format", self.document, "Standard")

		self.assertIn(self.document, rendered["html"])
		self.assertTrue(rendered["style"])
		self.assertEqual(rendered["print_format"], "Standard")
		# The switch used to render for a guest must never leak into the next request.
		self.assertFalse(frappe.flags.ignore_print_permissions)

	def test_disabled_format_is_not_renderable(self):
		make_print_format("Print Test Disabled Render", disabled=1)

		self.assertFalse(is_enabled_print_format("Leave Application", "Print Test Disabled Render"))


class TestPrintingDownload(FrappeTestCase):
	def setUp(self):
		self.user = frappe.session.user
		self.document = make_print_format("Print Test Download")
		# The endpoint writes its payload onto frappe.local.response, which only
		# exists during a real HTTP request.
		frappe.local.response = frappe._dict()

	def tearDown(self):
		frappe.set_user(self.user)

	def test_guest_downloads_a_pdf_with_a_valid_token(self):
		token = make_print_token("Print Format", self.document)

		# wkhtmltopdf has to fetch the site to render; that only works while the
		# server is running, so the wiring of the response is what is under test.
		with (
			as_guest(),
			patch("frappe.get_print", return_value=b"%PDF-1.4 test") as mocked,
		):
			download_print_pdf(
				doctype="Print Format",
				name=self.document,
				print_format="Standard",
				token=token,
			)

			self.assertEqual(mocked.call_args.args[:3], ("Print Format", self.document, "Standard"))
			self.assertEqual(frappe.local.response.type, "pdf")
			self.assertEqual(frappe.local.response.filecontent, b"%PDF-1.4 test")
			self.assertIn(self.document.replace(" ", "-"), frappe.local.response.filename)

	def test_guest_without_a_token_cannot_download(self):
		with as_guest():
			with self.assertRaises(frappe.PermissionError):
				download_print_pdf(
					doctype="Print Format",
					name=self.document,
					print_format="Standard",
					token="",
				)

	def test_a_format_of_another_doctype_is_refused(self):
		make_print_format("Print Test Foreign", doc_type="Leave Application")
		token = make_print_token("Print Format", self.document)

		with as_guest():
			with self.assertRaises(frappe.exceptions.ValidationError):
				download_print_pdf(
					doctype="Print Format",
					name=self.document,
					print_format="Print Test Foreign",
					token=token,
				)


class TestPrintingPage(FrappeTestCase):
	def setUp(self):
		self.user = frappe.session.user
		self.document = make_print_format("Print Test Page")
		self.token = make_print_token("Print Format", self.document)

	def tearDown(self):
		frappe.local.form_dict = frappe._dict()
		frappe.set_user(self.user)

	def _open(self, **params):
		frappe.local.form_dict = frappe._dict(params)
		return print_page.get_context(frappe._dict())

	def test_format_list_is_shown_without_any_login(self):
		with as_guest():
			context = self._open(doctype="Print Format", name=self.document, token=self.token)

		self.assertFalse(context.error)
		self.assertIn("Standard", context.print_formats)
		self.assertTrue(context.links)
		self.assertTrue(context.links[0]["view"].startswith("/teams-print?"))
		self.assertIn("token=", context.links[0]["download"])

	def test_no_format_selected_means_no_rendering(self):
		with as_guest():
			context = self._open(doctype="Print Format", name=self.document, token=self.token)

		self.assertEqual(context.html, "")
		self.assertEqual(context.format, "")

	def test_picking_a_format_renders_it_for_the_guest(self):
		with as_guest():
			context = self._open(
				doctype="Print Format",
				name=self.document,
				format="Standard",
				token=self.token,
			)

		self.assertFalse(context.error)
		self.assertEqual(context.format, "Standard")
		self.assertIn(self.document, context.html)
		self.assertIn("download_print_pdf", context.download_url)

	def test_expired_or_foreign_token_shows_an_error_page(self):
		other = make_print_token("Print Format", "Another Print Format")

		with as_guest():
			context = self._open(doctype="Print Format", name=self.document, token=other)

		self.assertTrue(context.error)
		self.assertEqual(context.print_formats, [])

	def test_guest_without_a_token_sees_only_an_error(self):
		with as_guest():
			context = self._open(doctype="Print Format", name=self.document, token="")

		self.assertTrue(context.error)
		self.assertEqual(context.print_formats, [])

	def test_disabled_format_cannot_be_opened_directly(self):
		make_print_format("Print Test Page Disabled", disabled=1)

		with as_guest():
			context = self._open(
				doctype="Print Format",
				name=self.document,
				format="Print Test Page Disabled",
				token=self.token,
			)

		self.assertTrue(context.error)
		self.assertEqual(context.html, "")
