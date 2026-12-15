# Microsoft Power Automate & Teams Setup Guide


This guide connects the `teams_integration` Frappe/ERPNext app to Microsoft Teams using **Power Automate**.

---

## 1. Install and Configure `teams_integration` in ERPNext

Run on your Frappe bench:

```bash
bench --site <your-site> install-app teams_integration
bench --site <your-site> migrate
```

In ERPNext:

1. Create or choose an **Integration User** (e.g., `teams.integration@yourdomain.com`) with `System Manager` or `HR Manager` API permissions and generate an **API Key & API Secret** (`User -> API Access -> Generate Keys`).
2. Open **Teams Integration Settings** (`/app/teams-integration-settings`):
   - Check **Enable Teams Integration**
   - Click **Generate Callback Secret** and copy the generated secret
   - Keep **Require Callback Secret** checked
   - Optionally check **Require Rejection Reason** if approvers must enter a reason when rejecting
   - Set **ERPNext Public Base URL** if your site is behind a proxy/domain (e.g. `https://erp.yourdomain.com`)

---

## 2. Power Automate Flow 1 — Approver Notification & Callback

Create an **Automated / Instant Cloud Flow** in Power Automate:

### Step 2.1 — Trigger: `When an HTTP request is received`

Use this JSON schema for the request body:

```json
{
	"type": "object",
	"properties": {
		"event": { "type": "string" },
		"leave_application": { "type": "string" },
		"leave_application_url": { "type": "string" },
		"employee": { "type": "string" },
		"employee_name": { "type": "string" },
		"employee_email": { "type": "string" },
		"department": { "type": "string" },
		"company": { "type": "string" },
		"leave_type": { "type": "string" },
		"from_date": { "type": "string" },
		"to_date": { "type": "string" },
		"from_date_formatted": { "type": "string" },
		"to_date_formatted": { "type": "string" },
		"half_day": { "type": "integer" },
		"half_day_date": { "type": "string" },
		"total_leave_days": { "type": "number" },
		"leave_balance": { "type": "number" },
		"reason": { "type": "string" },
		"status": { "type": "string" },
		"posting_date": { "type": "string" },
		"leave_approver": { "type": "string" },
		"leave_approver_email": { "type": "string" },
		"leave_approver_name": { "type": "string" },
		"require_rejection_reason": { "type": "integer" },
		"print_formats": {
			"type": "array",
			"items": { "type": "string" },
			"description": "Enabled Print Formats of the DocType; always contains \"Standard\""
		},
		"print_url": {
			"type": "string",
			"description": "Signed login-free print page for this document; null when the DocType has no Print Format of its own"
		}
	}
}
```

Save the flow and paste the generated HTTP POST URL into **Teams Integration Settings -> Approver Notification Webhook URL**.

### Step 2.2 — Action: `Post adaptive card and wait for a response` (Microsoft Teams)

- **Post as:** `Flow bot`
- **Post in:** `Chat with Flow bot`
- **Recipient:** `@{triggerBody()?['leave_approver_email']}`
- **Message:** Paste the contents of `docs/adaptive_cards/leave_approval_card.json`
- **Update message:** `Your response has been recorded for Leave Application @{triggerBody()?['leave_application']}.`

> **Print button (optional).** Both cards in `docs/adaptive_cards/` open
> `@{coalesce(triggerBody()?['print_url'], triggerBody()?['leave_application_url'])}`
> for the *Print* action. `print_url` is a signed, login-free link to
> `/teams-print` that lists the DocType's enabled Print Formats — no ERPNext
> sign-in is ever requested. It is `null` until a Print Format exists for
> *Leave Application*, in which case the `coalesce` falls back to the document
> link.

### Step 2.3 — Action: `HTTP` (Call ERPNext Approval/Rejection API)

- **Method:** `POST`
- **URI:** `https://<your-erpnext-domain>/api/method/teams_integration.integrations.leave_approval.process_leave_decision`
  - *(Or call `approve_leave_application` / `reject_leave_application` separately inside a Condition branch.)*
- **Headers:**
  - `Authorization`: `token <API_KEY>:<API_SECRET>`
  - `X-Teams-Webhook-Secret`: `<Callback Secret from Teams Integration Settings>`
  - `Content-Type`: `application/json`
- **Body:**

```json
{
	"leave_application": "@{triggerBody()?['leave_application']}",
	"action": "@{outputs('Post_adaptive_card_and_wait_for_a_response')?['body/data/action']}",
	"approver_email": "@{outputs('Post_adaptive_card_and_wait_for_a_response')?['body/responder/email']}",
	"rejection_reason": "@{outputs('Post_adaptive_card_and_wait_for_a_response')?['body/data/rejection_reason']}"
}
```

> **Note:** Check `responder/email` vs `responder/userPrincipalName` in your tenant's Teams connector output if your Microsoft 365 login UPN differs from the primary email property.

### Step 2.4 — Optional: Post Confirmation / Error Back to Approver

Add a `Post message in a chat or channel` action after the HTTP call:
- **Recipient:** `@{triggerBody()?['leave_approver_email']}`
- **Message:** `@{body('HTTP')?['message']?['message']}`

If ERPNext returns `"already_processed": true`, the message clearly tells the approver that the leave was already Approved/Rejected without modifying the record again.

---

## 3. Power Automate Flow 2 — Employee Status Notification (Optional)

Create a second flow for notifying the employee when a Leave Application is Approved or Rejected:

### Step 3.1 — Trigger: `When an HTTP request is received`

```json
{
	"type": "object",
	"properties": {
		"event": { "type": "string" },
		"leave_application": { "type": "string" },
		"leave_application_url": { "type": "string" },
		"employee": { "type": "string" },
		"employee_name": { "type": "string" },
		"employee_email": { "type": "string" },
		"leave_type": { "type": "string" },
		"from_date": { "type": "string" },
		"to_date": { "type": "string" },
		"from_date_formatted": { "type": "string" },
		"to_date_formatted": { "type": "string" },
		"total_leave_days": { "type": "number" },
		"status": { "type": "string" },
		"leave_approver": { "type": "string" },
		"leave_approver_email": { "type": "string" },
		"leave_approver_name": { "type": "string" },
		"action_by": { "type": "string" },
		"action_source": { "type": "string" },
		"rejection_reason": { "type": "string" },
		"print_formats": { "type": "array", "items": { "type": "string" } },
		"print_url": { "type": "string" }
	}
}
```

Save the flow and paste its URL into **Teams Integration Settings -> Employee Status Webhook URL**.

### Step 3.2 — Action: `Post card in a chat or channel` (Microsoft Teams)

- **Post as:** `Flow bot`
- **Post in:** `Chat with Flow bot`
- **Recipient:** `@{triggerBody()?['employee_email']}`
- **Adaptive Card:** Paste the contents of `docs/adaptive_cards/employee_status_card.json`
