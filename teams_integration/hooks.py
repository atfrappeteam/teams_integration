app_name = "teams_integration"
app_title = "Team integration"
app_publisher = "Assimilate Technologies Pvt Ltd"
app_description = "Team Integration"
app_email = "info@assimilatetechnologies.com"
app_license = "mit"
app_logo_url = "/assets/teams_integration/images/team-integration-logo.svg"

add_to_apps_screen = [
	{
		"name": "teams_integration",
		"logo": "/assets/teams_integration/images/team-integration-logo.svg",
		"title": "Team integration",
		"route": "/app/teams-integration-settings",
	}
]

required_apps = ["hrms"]

after_install = "teams_integration.setup.after_install"
after_migrate = "teams_integration.setup.after_migrate"
before_uninstall = "teams_integration.setup.before_uninstall"

auth_hooks = [
	"teams_integration.integrations.teams_bot.validate_bot_auth_hook",
]

after_request = [
	"teams_integration.integrations.teams_assistant.allow_teams_task_module_embedding",
]

doc_events = {
	# Dynamic, rule driven notifications: evaluated for every DocType that has
	# at least one enabled Teams Notification Rule (see dynamic_notification.py).
	"*": {
		"on_update": "teams_integration.integrations.dynamic_notification.on_document_update",
	},
	"Leave Application": {
		"on_update": "teams_integration.integrations.teams_notification.on_leave_application_update",
		"on_submit": "teams_integration.integrations.teams_notification.on_leave_application_submit",
	},
	"Expense Claim": {
		"on_update": "teams_integration.integrations.teams_notification.on_expense_claim_update",
		"on_submit": "teams_integration.integrations.teams_notification.on_expense_claim_submit",
	},
	"Attendance Regularization": {
		"on_update": "teams_integration.integrations.teams_notification.on_attendance_regularization_update",
		"on_submit": "teams_integration.integrations.teams_notification.on_attendance_regularization_submit",
	},
	"Interview": {
		"after_insert": "teams_integration.integrations.interview_calendar.on_interview_after_insert",
	},
}

scheduler_events = {
	"cron": {
		"1 0 * * *": [
			"teams_integration.integrations.teams_assistant.send_daily_birthday_wishes",
			"teams_integration.integrations.teams_assistant.send_daily_work_anniversary_wishes",
		],
		"30 10 * * *": [
			"teams_integration.integrations.teams_assistant.send_daily_management_summary",
		],
		"0 0 1 1 *": [
			"teams_integration.integrations.teams_assistant.send_new_year_wishes",
		],
	},
}
