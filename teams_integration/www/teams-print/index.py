# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

"""``/teams-print`` - the print page a Teams power card links to.

Served as a website page so a guest who received a card in Teams can pick a
Print Format and download a PDF without ever signing in to the portal. Access
comes from the signed ``token`` in the URL (see
``teams_integration.integrations.printing``); a signed in user with ``print``
permission on the document may open the same page without one.

The page only ever lists the formats of the one document the token names, so it
cannot be used to browse the site.
"""

import frappe
from frappe import _

from teams_integration.integrations.printing import (
	authorize_print_access,
	download_pdf_url,
	get_print_format_names,
	is_enabled_print_format,
	page_url,
	render_print_format,
)

no_cache = 1
sitemap = 0


def get_context(context):
	context.title = _("Print")
	context.no_cache = 1
	context.lang = frappe.local.lang
	context.print_formats = []
	context.links = []
	context.html = ""
	context.style = ""
	context.format = ""
	context.error = ""

	doctype = (frappe.form_dict.get("doctype") or "").strip()
	name = (frappe.form_dict.get("name") or "").strip()
	selected = (frappe.form_dict.get("format") or "").strip()
	token = (frappe.form_dict.get("token") or "").strip()

	# Always present in the template, even when the link turns out to be invalid.
	context.doctype = doctype
	context.name = name

	try:
		authorize_print_access(doctype, name, token)
	except (frappe.PermissionError, frappe.DoesNotExistError):
		# Either the token expired or it was issued for another document; both
		# read the same way to a stranger: no document, no formats.
		context.error = _("This print link is no longer valid. Open it again from Microsoft Teams.")
		return context

	if not doctype or not frappe.db.exists("DocType", doctype) or not frappe.db.exists(doctype, name):
		context.error = _("This document no longer exists.")
		return context

	context.print_formats = get_print_format_names(doctype)
	context.links = [
		{
			"format": print_format,
			"view": page_url(doctype, name, token, print_format),
			"download": download_pdf_url(doctype, name, print_format, token),
		}
		for print_format in context.print_formats
	]
	if not context.print_formats:
		context.error = _("No print format is enabled for {0}.").format(doctype)
		return context

	# No format picked yet: show the list and let the reader choose one.
	if not selected:
		return context

	if not is_enabled_print_format(doctype, selected):
		context.error = _("This Print Format is not enabled for {0}.").format(doctype)
		return context

	try:
		rendered = render_print_format(doctype, name, selected)
	except frappe.PermissionError:
		context.error = _("You are not allowed to print {0}.").format(doctype)
		return context
	except (frappe.exceptions.PrintFormatError, frappe.exceptions.TemplateNotFoundError) as exc:
		# The chosen Print Format itself is broken or missing - say so instead of
		# handing the reader a stack trace.
		context.error = str(exc) or _("The print template for {0} could not be loaded.").format(selected)
		return context

	context.format = selected
	context.html = rendered["html"]
	context.style = rendered["style"]
	context.view_url = page_url(doctype, name, token, selected)
	context.download_url = download_pdf_url(doctype, name, selected, token)

	return context
