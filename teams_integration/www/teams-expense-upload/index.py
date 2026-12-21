# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

from __future__ import annotations

import frappe

no_cache = 1


def get_context(context):
	token = (frappe.form_dict.get("token") or "").strip()
	context.no_cache = 1
	context.token = token
	context.csrf_token = frappe.sessions.get_csrf_token()
	context.valid = False
	context.files = []

	if token:
		cached = frappe.cache().get_value(f"teams_expense_upload:{token}")
		if isinstance(cached, dict):
			context.valid = True
			context.files = cached.get("files") or []

	return context
