# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

"""Login free printing for documents shared through Microsoft Teams.

A Teams power card carries a :func:`get_print_url` link so that whoever opens
the card - usually a guest on the Teams side - can pick an enabled Print Format
and download a PDF without signing in to the portal.

The link is protected by a token sealed with the site encryption key. The token
only ever names one document and expires, so a leaked link cannot be reused to
browse the site. A user who is already signed in and holds ``print`` permission
on the document can open the same page without a token.
"""

from __future__ import annotations

from contextlib import contextmanager
from urllib.parse import quote, urlencode

import frappe
from cryptography.fernet import Fernet, InvalidToken
from frappe import _, cint
from frappe.utils import add_to_date, encode, get_url, now_datetime

TOKEN_SETTING = "teams_print_token_ttl_days"
DEFAULT_TTL_DAYS = 30
TOKEN_PAYLOAD_VERSION = "1"

PRINT_PAGE_ROUTE = "/teams-print"
PDF_API_ROUTE = "/api/method/teams_integration.integrations.printing.download_print_pdf"


# -------------------------------------------------
# Print formats
# -------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["GET"])
def get_print_formats(doctype: str) -> list[str]:
	"""Enabled Print Format names of ``doctype``, newest creation first.

	``Standard`` is always part of the list: Frappe falls back to it whenever a
	document has no Print Format of its own, so it is never a dead end.
	"""
	return get_print_format_names(doctype)


def get_print_format_names(doctype: str) -> list[str]:
	"""Enabled Print Format names of ``doctype``, newest creation first.

	``JS`` formats are skipped - they only exist to hook the client side print
	dialog and cannot be rendered on a page.
	"""
	if not doctype or not frappe.db.exists("DocType", doctype):
		return []

	names = frappe.get_all(
		"Print Format",
		filters={"doc_type": doctype, "disabled": 0, "print_format_type": ["!=", "JS"]},
		pluck="name",
		order_by="creation desc",
	)
	if "Standard" not in names:
		names.append("Standard")
	return names


def has_print_formats(doctype: str) -> bool:
	"""Whether ``doctype`` offers a Print Format worth a Print button.

	``Standard`` alone is not enough: it is only a fallback, and offering a
	button for it would put Print on every card of every DocType.
	"""
	if not doctype or not frappe.db.exists("DocType", doctype):
		return False
	return bool(
		frappe.db.exists(
			"Print Format",
			{"doc_type": doctype, "disabled": 0, "print_format_type": ["!=", "JS"]},
		)
	)


def is_enabled_print_format(doctype: str, print_format: str) -> bool:
	"""Whether ``print_format`` may be used for ``doctype``."""
	if not print_format:
		return False
	if print_format == "Standard":
		return True
	return bool(
		frappe.db.exists(
			"Print Format",
			{"name": print_format, "doc_type": doctype, "disabled": 0, "print_format_type": ["!=", "JS"]},
		)
	)


# -------------------------------------------------
# Signed tokens
# -------------------------------------------------


def _fernet() -> Fernet:
	"""Site wide signer. Rebuilt per call so a rotated key is picked up."""
	from frappe.utils.password import get_encryption_key

	return Fernet(encode(get_encryption_key()))


def make_print_token(doctype: str, name: str, ttl_days: int | None = None) -> str:
	"""Seal ``doctype`` + ``name`` into a token valid for ``ttl_days`` days."""
	ttl_days = cint(ttl_days) or cint(frappe.conf.get(TOKEN_SETTING)) or DEFAULT_TTL_DAYS
	expiry = add_to_date(now_datetime(), days=ttl_days, as_string=True)
	payload = "|".join([TOKEN_PAYLOAD_VERSION, str(doctype), str(name), str(expiry)])
	return _fernet().encrypt(payload.encode()).decode()


def read_print_token(token: str, doctype: str | None = None, name: str | None = None) -> dict | None:
	"""Unseal ``token`` into ``{"d": doctype, "n": name, "e": expiry}``.

	Returns ``None`` when the token is malformed, forged, expired or - when
	``doctype``/``name`` are given - issued for another document. An unreadable
	token never grants anything.
	"""
	if not token:
		return None
	try:
		raw = _fernet().decrypt(token.encode()).decode()
	except (InvalidToken, ValueError, TypeError):
		return None

	try:
		version, token_doctype, token_name, expiry = raw.split("|", 3)
	except ValueError:
		return None

	if version != TOKEN_PAYLOAD_VERSION or not token_doctype or not token_name:
		return None
	if frappe.utils.getdate(expiry) < frappe.utils.getdate(now_datetime()):
		return None

	claims = {"d": token_doctype, "n": token_name, "e": expiry}
	if doctype and claims["d"] != doctype:
		return None
	if name and claims["n"] != name:
		return None
	return claims


def _read_form_token() -> str:
	"""Token carried by the current request, if any."""
	return frappe.form_dict.get("token") or (frappe.request.args.get("token") if frappe.request else "") or ""


# -------------------------------------------------
# Authorization
# -------------------------------------------------


def authorize_print_access(doctype: str, name: str, token: str | None = None) -> dict:
	"""Allow reading/printing ``doctype``+``name`` and say how it was granted.

	A signed token is a capability in itself, so it is checked first: a guest
	holding one may print. Otherwise the caller must be signed in and hold
	``print`` (or ``read``) permission on the document.
	"""
	claims = read_print_token(token if token is not None else _read_form_token(), doctype, name)
	if claims:
		return {"via": "token", "expires_on": claims["e"]}

	if frappe.session.user == "Guest":
		raise frappe.PermissionError(
			_("This print link has expired. Ask for a new link from Microsoft Teams.")
		)

	doc = frappe.get_doc(doctype, name)
	if not (doc.has_permission("print") or doc.has_permission("read")):
		doc.check_permission("print")

	return {"via": "permission"}


@contextmanager
def _rendering_without_permission():
	"""Let Frappe render a document for a caller that already proved its access.

	``frappe.flags.ignore_print_permissions`` is the switch Frappe itself uses
	for the same purpose (``frappe.attach_print``). It is only entered after
	:func:`authorize_print_access` has accepted the request, and always restored.
	"""
	ignore = frappe.flags.ignore_print_permissions
	frappe.flags.ignore_print_permissions = True
	try:
		yield
	finally:
		frappe.flags.ignore_print_permissions = ignore


def render_print_format(doctype: str, name: str, print_format: str | None = None, letterhead: str | None = None) -> dict:
	"""Render one Print Format of one document as HTML plus its print style.

	The caller must have passed :func:`authorize_print_access` first.
	"""
	from frappe.www.printview import get_print_format_doc, get_print_style, get_rendered_template, set_link_titles

	doc = frappe.get_doc(doctype, name)
	set_link_titles(doc)

	format_doc = get_print_format_doc(print_format, meta=doc.meta)
	if format_doc and isinstance(getattr(format_doc, "format_data", None), str):
		import json

		try:
			parsed = json.loads(format_doc.format_data)
			if isinstance(parsed, list):
				cleaned = [df for df in parsed if isinstance(df, dict)]
				format_doc.format_data = json.dumps(cleaned) if cleaned else None
			else:
				format_doc.format_data = None
		except Exception:
			format_doc.format_data = None

	with _rendering_without_permission():
		try:
			html = get_rendered_template(
				doc=doc,
				print_format=format_doc,
				meta=doc.meta,
				letterhead=letterhead,
				trigger_print=False,
			)
		except AttributeError:
			html = frappe.get_print(
				doctype,
				name,
				print_format,
				as_pdf=False,
				letterhead=letterhead,
			)
		style = get_print_style(print_format=format_doc)

	return {
		"html": html,
		"style": style,
		"print_format": getattr(format_doc, "name", None) or print_format or "Standard",
	}


# -------------------------------------------------
# URLs
# -------------------------------------------------


def _query(doctype: str, name: str, print_format: str | None, token: str) -> str:
	"""Query string of a print link, document first.

	``quote_via=quote`` keeps spaces as ``%20`` and ``/`` as ``%2F`` so the URL
	survives being embedded in an Adaptive Card JSON blob.
	"""
	params: list[tuple[str, str]] = [("doctype", doctype), ("name", name)]
	if print_format:
		params.append(("format", print_format))
	params.append(("token", token))
	return urlencode(params, quote_via=quote)


def page_url(doctype: str, name: str, token: str, print_format: str | None = None) -> str:
	"""Path of the login free print page for one document and format."""
	return f"{PRINT_PAGE_ROUTE}?{_query(doctype, name, print_format, token)}"


def download_pdf_url(doctype: str, name: str, print_format: str | None, token: str) -> str:
	"""Path of the login free PDF download for one document and format."""
	return f"{PDF_API_ROUTE}?{_query(doctype, name, print_format, token)}"


def get_print_url(doctype: str, name: str, settings=None) -> str | None:
	"""Absolute print page URL for a card payload, or ``None`` if not printable.

	``None`` is how a payload tells Power Automate to leave the Print button
	out: there is nothing but the ``Standard`` fallback to show.
	"""
	if not has_print_formats(doctype):
		return None

	from teams_integration.integrations.power_automate import get_erpnext_base_url

	base = get_erpnext_base_url(settings).rstrip("/")
	token = make_print_token(doctype, name)
	return f"{base}{page_url(doctype, name, token)}"


# -------------------------------------------------
# Download entry point
# -------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["GET"])
def download_print_pdf(
	doctype: str,
	name: str,
	print_format: str | None = None,
	letterhead: str | None = None,
	token: str | None = None,
):
	"""Stream the PDF of one Print Format, with or without a login.

	Guests are accepted only when ``token`` names this exact document and has
	not expired; everyone else needs ``print`` permission.
	"""
	authorize_print_access(doctype, name, token)
	if not is_enabled_print_format(doctype, print_format or "Standard"):
		frappe.throw(_("This Print Format is not enabled for {0}.").format(doctype))

	with _rendering_without_permission():
		pdf = frappe.get_print(
			doctype,
			name,
			print_format,
			as_pdf=True,
			letterhead=letterhead,
		)

	safe_name = str(name).replace(" ", "-").replace("/", "-")
	frappe.local.response.filename = f"{safe_name}.pdf"
	frappe.local.response.filecontent = pdf
	frappe.local.response.type = "pdf"
