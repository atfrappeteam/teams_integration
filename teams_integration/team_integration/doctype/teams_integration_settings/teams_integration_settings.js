// Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
// For license information, please see license.txt

frappe.ui.form.on("Teams Integration Settings", {
	refresh(frm) {
		if (frm.doc.integration_mode === "Power Automate Webhook") {
			frm.add_custom_button(__("Generate Callback Secret"), () => {
				frappe.call({
					method: "teams_integration.team_integration.doctype.teams_integration_settings.teams_integration_settings.generate_callback_secret",
					callback(r) {
						if (r.message) {
							frm.set_value("callback_secret", r.message);
							frappe.show_alert({
								message: __("New callback secret generated. Save the document and copy it into Power Automate."),
								indicator: "green",
							});
						}
					},
				});
			});
		}

		if (frm.doc.integration_mode === "Direct Microsoft Teams Bot" && frm.doc.bot_app_id) {
			frm.add_custom_button(__("Download Teams App Package (.zip)"), () => {
				window.open(
					"/api/method/teams_integration.integrations.teams_bot.download_teams_manifest_zip",
					"_blank"
				);
			});
		}
	},
});
