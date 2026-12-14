### Team integration

Team Integration

### Features

- Direct Microsoft Teams Bot and Power Automate delivery modes
- Approval Adaptive Cards (with Approve/Reject actions) for Leave Application,
  Expense Claim and Attendance Regularization
- **Dynamic notification rules** — send Teams cards for *any* DocType based on
  workflow state / status, to a User, a Role, a document field or the Employee's
  approver (see below)

### Documentation

- [Functional Documentation — Dynamic Microsoft Teams Notification Rules](docs/FUNCTIONAL_DOCUMENTATION.md)
- [Direct Microsoft Teams Bot Setup](docs/DIRECT_TEAMS_BOT_SETUP.md)
- [Power Automate Setup](docs/POWER_AUTOMATE_SETUP.md)

### Installation

You can install this app using the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch develop
bench install-app teams_integration
```

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/teams_integration
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier
- pyupgrade

### License

mit
