// Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
// For license information, please see license.txt

frappe.ui.form.on("Teams Notification Rule", {
	refresh(frm) {
		if (!frm.is_new()) {
			frm.add_custom_button(__("Send Test Notification"), () => {
				frappe.call({
					method:
						"teams_integration.integrations.dynamic_notification.send_test_notification",
					args: { rule: frm.doc.name },
					freeze: true,
					freeze_message: __("Sending test notification..."),
					callback(r) {
						const message = r.message || {};
						const sent = (message.sent || []).length;
						const failed = (message.failed || []).length;
						frappe.show_alert({
							message: __(
								"Test notification sent to {0} recipient(s){1}.",
								[sent, failed ? `, ${failed} failed` : ""]
							),
							indicator: failed ? "orange" : "green",
						});
					},
				});
			});
		}
	},

	target_doctype(frm) {
		frm.set_value("status_field", "status");
	},
});

frappe.ui.form.on("Teams Notification Rule Entry", {
	condition_type(frm, cdt, cd) {
		// A workflow-less DocType can only be matched on a status field.
		const row = locals[cdt][cd];
		if (row.condition_type === "Workflow State" && frm.doc.target_doctype) {
			frappe.model.with_doc("DocType", frm.doc.target_doctype, () => {
				const dt = locals["DocType"][frm.doc.target_doctype];
				if (dt && !dt.fields.some((f) => f.fieldname === "workflow_state")) {
					frappe.msgprint({
						message: __(
							"{0} has no workflow_state field - use Condition = 'Status' for this row.",
							[frm.doc.target_doctype]
						),
						indicator: "orange",
					});
				}
			});
		}
	},

	approver_value(frm, cdt, cd) {
		// Trim as the user types so validation compares clean values.
		const row = locals[cdt][cd];
		if (row.approver_value && row.approver_value !== row.approver_value.trim()) {
			frappe.model.set_value(cdt, cd, "approver_value", row.approver_value.trim());
		}
	},
});
