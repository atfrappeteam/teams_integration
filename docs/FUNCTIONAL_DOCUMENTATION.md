# Functional Documentation — Dynamic Microsoft Teams Notification Rules

**App:** `teams_integration` (Team integration)
**Audience:** System Managers / HR Managers who configure notifications, and developers who maintain the app.
**Version:** v2.0 (2026-12-14) — table based rules (state → approver), one table per DocType

---

## 1. Overview

The **Teams Notification Rule** engine lets you send Microsoft Teams notifications for
**any DocType** without writing code.

You create **one configuration per DocType**, and inside it a **table of rows that
works like a workflow**: each row says *"when the document is in this state, notify
this approver"*. Every row has its own **enable/disable switch**, so single states can
be paused without touching the rest.

```
┌───────────────────────────────────────────────────────────────────────┐
│  Teams Notification Rule   →  DocType: Leave Application   [Enabled]  │
│  ┌─────────┬──────────────────┬──────────┬──────────────┬───────────┐ │
│  │ Enabled │ Condition        │ State    │ Approver Type│ Approver  │ │
│  ├─────────┼──────────────────┼──────────┼──────────────┼───────────┤ │
│  │ ✓       │ Workflow State   │ Pending  │ Role         │ HR Manager│ │
│  │ ✓       │ Status           │ Approved │ Document Field│ leave_…  │ │
│  │ ✗       │ Status           │ Rejected │ User         │ john@…    │ │
│  └─────────┴──────────────────┴──────────┴──────────────┴───────────┘ │
└───────────────────────────────────────────────────────────────────────┘
                                   │  document reaches a state
                                   ▼
                     ┌─────────────────────────────┐
                     │  Microsoft Teams            │
                     │  Adaptive Card per recipient│
                     └─────────────────────────────┘
                                   │
                                   ▼
                     ┌─────────────────────────────┐
                     │  Teams Notification Log     │  audit + de-duplication
                     └─────────────────────────────┘
```

### What exists

| Item | Purpose |
|---|---|
| **Teams Notification Rule** (DocType) | One record per DocType: enable/disable, status field, message, webhook and the **table of state rows**. |
| **Teams Notification Rule Entry** (child table) | One row = one state + who to notify + its own enable switch. |
| **Teams Notification Log** (DocType) | Records every delivery attempt (Sent/Failed), prevents duplicate cards, provides an audit trail. |
| **`dynamic_notification.py`** (module) | Evaluates the table rows on every document save and delivers the cards. |
| **Wildcard hook** (`doc_events "*"`) | Makes the engine work for *any* DocType automatically. |

### What is unchanged

The existing built-in approval cards (Leave Application, Expense Claim, Attendance
Regularization with Approve/Reject buttons) continue to work exactly as before.
The rule engine is an **additional, configurable layer** — see
[§10](#10-coexistence-with-the-built-in-approval-flows).

---

## 2. Prerequisites

1. **Teams Integration Settings** is configured and **Enable Teams Integration** is ✓:
   - *Direct Microsoft Teams Bot* mode → `Microsoft Tenant ID`, `Bot App (Client) ID`,
     `Bot App Client Secret`, and the Bot messaging endpoint set up in Azure.
   - *Power Automate Webhook* mode → `Approver Notification Webhook URL` set.
   - `ERPNext Public Base URL` filled in (used for the *Open in ERPNext* button).
2. **Every recipient has a Teams identity:**
   - In Bot mode the recipient's ERPNext **User email must match their Microsoft 365
     login**, or they must have chatted with the bot once (a *Teams User Mapping* row
     is then created automatically), or Graph `User.Read.All` + *Teams App Catalog ID*
     must be configured so the bot can open the chat itself.
   - In Power Automate mode, the webhook flow is responsible for delivery.
3. You have the **System Manager** or **HR Manager** role.

---

## 3. Quick start — one table for your first DocType

1. Go to **Teams Notification Rule** → **Add Rules** (search "Teams Notification
   Rule" in the Awesomebar).
2. Fill the header:

   | Field | Example value |
   |---|---|
   | **DocType** | `Leave Application` *(the record is named after it — one table per DocType)* |
   | **Enabled** | ✓ (master switch for the whole table) |
   | **Status Field** | `status` (used by rows with Condition = *Status*) |
   | **Card Title** | *(optional)* `Leave approval needed` |

3. In the **Rules** table add the rows — one per state, like a workflow:

   | Enabled | Condition | State / Value | Doc Status | Approver Type | Approver |
   |---|---|---|---|---|---|
   | ✓ | Workflow State | `Pending Manager Approval` | Draft | Role | `HR Manager` |
   | ✓ | Status | `Open` | Draft | Document Field | `leave_approver` |
   | ✗ | Status | `Rejected` | Any | User | `john@company.com` |

4. **Save.** Every matching document now notifies the configured people on Teams.
5. (Optional) Click **Send Test Notification** to push a test card per row
   immediately and verify connectivity before relying on the table.

> **Tip:** rows are validated on save — a wrong state, role, user or field name is
> rejected with a message that lists the valid options.

---

## 4. Field reference

### 4.1 Header — Teams Notification Rule (one per DocType)

| Field | Type | Required | Description |
|---|---|---|---|
| **DocType** | Link → DocType | ✓ | The document type this table listens to. Also the record name, so there is exactly **one table per DocType**. |
| **Enabled** | Check | – | **Master enable/disable switch** for every row of this DocType. |
| **Status Field** | Data (default `status`) | – | Which field rows with *Condition = Status* compare against (`status`, `approval_status`, …). Must exist on the DocType if any such row exists. |
| **Last Notified On** | Datetime (read-only) | – | Timestamp of the most recent successful delivery from this table. |
| **Rules** | Table | ✓ | The state → approver rows (§4.2). At least one row is required. |
| **Card Fields** | Table | – | **Pick which fields appear on the Teams card**, in order. Each row chooses one field; child-table (Table) fields render as a table with the columns you choose. Leave empty to auto-show the first 10 filled scalar fields. |
| **Show Approve / Reject Buttons** | Check | – | Add **Approve** and **Reject** buttons to the card. With a Workflow the click advances the DocType's **current** state by exactly one layer (§4.5); without one, the status values below are written to the Status Field. |
| **Status Value on Approve** | Data | – | *When enabled above and no Workflow:* value written to Status Field on Approve. |
| **Status Value on Reject** | Data | – | *When enabled above and no Workflow:* value written to Status Field on Reject. |
| **Submit on Approve** | Check | – | *When enabled above and no Workflow:* also submit the document after Approve (draft documents only). |
| **Card Title** | Data | – | Optional card heading. Defaults to `"<DocType> Notification"`. |
| **Custom Message** | Small Text | – | Optional line rendered on every card of this DocType. |
| **Power Automate Webhook URL (Override)** | Data | – | *Power Automate mode only* — per-DocType webhook, falls back to **Approver Notification Webhook URL** from Teams Integration Settings. |
| **Allow Repeat Notifications** | Check | – | Off (default): a document + state + recipient is notified **once, ever**. On: every matching save sends again. |
| **Send Test Notification** | Button | – | Sends a test card **per row** to that row's recipients (works even while rows/the table are disabled). |

### 4.2 Table rows — Teams Notification Rule Entry (state → approver)

| Column | Type | Required | Description |
|---|---|---|---|
| **Enabled** | Check | – | **Per-row enable/disable switch.** Disabled rows are ignored but kept. |
| **Condition** | Select: `Workflow State` / `Status` | ✓ | What to compare: the document's `workflow_state`, or the header's **Status Field**. |
| **State / Value** | Data | ✓ | The exact value, e.g. `Pending Manager Approval` or `Open`. Comparison is case-insensitive and trimmed. If the DocType has a Workflow, the value must be one of its states (the error lists the valid ones). |
| **Doc Status** | Select: `Any` / `Draft` / `Submitted` | – | Limit the row to draft (`docstatus 0`) or submitted (`docstatus 1`) documents. Default *Any*. |
| **Approver Type** | Select | ✓ | How the recipient is chosen — see §4.3. |
| **Approver** | Data | see §4.3 | The value for that approver type (User ID/email, role name, fieldname…). |

**Row matching:** a row fires when **all** of its filled conditions match
(Doc Status + State/Value). Rows are evaluated independently — several rows can fire
for the same document, each with its own recipients.

### 4.3 Approver types (the *Approver* column)

| Approver Type | *Approver* column contains | Who gets the card |
|---|---|---|
| **User** | A User ID (`james`) or an email (`james@company.com`) | That one person. Disabled users are skipped. |
| **Role** | A role name, e.g. `HR Manager` | **Every active user** having that role (each gets their own card in Bot mode). |
| **Document Field** | A fieldname on the DocType, e.g. `leave_approver`, `custom_project_manager` | Whoever is stored in that field of the document. |
| **Employee Approver** | The field holding the Employee (blank = `employee`) | That Employee's **`leave_approver`** from the Employee master — the same source the Leave Application flow uses. |

Recipient resolution details:

- Users are resolved to their **User email**, which must be the Microsoft 365 address.
- **Disabled users are skipped** (important for Role recipients).
- Duplicates are removed — one card per person per row.
- Values that are not a User record but contain `@` are treated as raw email addresses.
- If **no** recipient can be resolved, a **Failed** log row is written explaining why.

---

### 4.4 Card Fields (which fields appear on the Teams card)

The **Card Fields** table lets you design the exact layout of the Adaptive Card.

| Column | Type | Required | Description |
|---|---|---|---|
| **Field** | Data | ✓ | Fieldname on the DocType (e.g. `supplier`, `grand_total`, `items`). |
| **Label** | Data | – | Optional heading shown instead of the field's own label. |
| **Table Columns** | Data | – | *Table fields only:* comma-separated child fieldnames to show as columns, e.g. `item_code,item_name,qty,rate,amount`. Leave empty for the first visible columns of the child table. |

**Behaviour:**
- Fields appear in the same order as the table rows.
- **Scalar fields** (Data, Date, Currency, Link, Select, etc.) render in the **FactSet**.
- **Table / Table MultiSelect fields** render as a **Teams Adaptive Card Table** with the columns you chose (or the first ~5 columns if left empty). Up to 10 rows are shown, with a note if more exist.
- If the **Card Fields** table is empty, the engine falls back to the original behaviour: the first 10 filled scalar fields of the document.

**Example for a Purchase Order:**

| Field | Label | Table Columns |
|---|---|---|
| `supplier` | Supplier | — |
| `transaction_date` | PO Date | — |
| `schedule_date` | Required By | — |
| `currency` | Currency | — |
| `grand_total` | Grand Total | — |
| `items` | Line Items | `item_code,item_name,qty,rate,amount` |

---

### 4.5 Approve / Reject Buttons

Enable **Show Approve / Reject Buttons** to add decision buttons to every card produced by this rule.

| Setting | When it applies | What it does |
|---|---|---|
| **Show Approve / Reject Buttons** | Always | Adds *Approve* (green), *Reject* (red, opens sub-card for reason), and *Open in ERPNext* buttons. |
| **Status Value on Approve** | No Workflow on the DocType | Value written to **Status Field** when Approve is clicked. |
| **Status Value on Reject** | No Workflow on the DocType | Value written to **Status Field** when Reject is clicked. |
| **Submit on Approve** | No Workflow, draft documents | Also submits the document after setting the status. |

**With a Workflow — Approve does *not* mean "submit".** The card only knows which
document it is about; the DocType's **active Workflow** decides what a click means.
The engine reads the transition out of the document's **current state** and applies
exactly that one, so with several layers of approver each click moves the document a
single layer:

| Document state (example workflow) | Approve does | Who is notified next |
|---|---|---|
| `Pending Manager Approval` | → `Manager Approved` | the HR layer (state `Pending For HR Approval` fires its own rule row) |
| `Manager Approved` | → `Pending For HR Approval` | HR |
| `Pending For HR Approval` | → `Approved By HR` (terminal) | nobody — the workflow is finished |

Rules the resolver follows when picking the transition:

1. **Never a reject branch.** A *Decline / Reject / Cancel* transition is skipped even
   when Approve is clicked and it is listed first.
2. An action or destination that reads like an approval wins (`Approve`, `Sign Off`, `→ Approved`).
3. Otherwise, **if there is exactly one way forward from the state, that is the next
   layer** — whatever it is called (`Send to Finance`, `HR Review`, `Submit To HR`, …).
4. Otherwise the first transition that actually leaves the current state is taken.
5. If the state has **no forward transition at all**, the click is refused with a
   message listing the actions that *are* available — the document is never silently
   rejected, and never submitted just because the button said Approve.

Whether a state submits the document, hands it to the next approver or closes it is
therefore entirely the workflow's configuration — change the Workflow, not the app.

**Terminal state:** a second click on an already-finished document returns
`already_processed: true` with the current status instead of an error.

**Role check:** transitions are filtered by the acting approver's roles. If the
workflow defines a transition out of this state but the clicker's roles are not
allowed to take it, a clear `PermissionError` is raised rather than the state being
advanced anyway.

**Without a Workflow:** the engine writes the configured status values to the **Status
Field** and optionally submits (**Submit on Approve**). The approver must be one of the
people the rule actually notified (checked via the log + current row recipients).

**Security:** the decision endpoint verifies the acting Microsoft Teams user matches a notified approver (User email / Teams mapping / Graph lookup). Unauthorized clicks are rejected.

---

### 4.6 Print (login-free PDF)

Every card that belongs to a document also carries a **Print** action. It opens a
sub-card with the DocType's enabled Print Formats; picking one shows:

| Button | Opens |
|---|---|
| **Show Print Format** | `/teams-print?doctype=…&name=…&format=…&token=…` — renders the format in the browser. |
| **Download PDF** | `/api/method/teams_integration.integrations.printing.download_print_pdf?…` — streams the PDF. |
| **Print Another Format** | the format picker again. |
| **Open in ERPNext** | the document. |

**No ERPNext login is ever asked for.** Both links carry a token sealed with the
site `encryption_key` that names exactly one document and expires after
`teams_print_token_ttl_days` (site config, default 30) days. A signed-in user who
already holds *print* permission may open the same page without a token.

The **Print** action is only added when the DocType has at least one enabled
Print Format record (`disabled = 0`, `JS` formats excluded). `Standard` is always
listed as a fallback, but on its own it does not earn a button — create a Print
Format for *Leave Application* / *Expense Claim* / *Attendance Regularization*
to turn Print on for the built-in cards.

Power Automate payloads carry the same thing as `print_formats` (the list) and
`print_url` (the signed page, `null` when there is nothing to print), so a flow
can render its own button — see §8.

---

## 5. How a notification flows through the system

```
Document saved (any DocType)
        │
        ▼
wildcard doc_events["*"].on_update          ← dynamic_notification.on_document_update
        │  • skipped during install/migrate/patch
        │  • skipped for excluded DocTypes (Version, Comment, Log, …)
        │  • skipped when DocType has no enabled table (cached, no SQL)
        │  • never raises: errors go to the Error Log, the save is never blocked
        ▼
For each enabled row of the DocType's table whose state matches
        ▼
frappe.enqueue("…send_rule_notification")    ← runs AFTER the transaction commits
        │
        ▼
Background job (queue: short)
        │  1. reload table + document, re-check every row
        │  2. resolve recipients for the matching row (User / Role / Field / Employee)
        │  3. drop recipients already notified for this document + state
        │     (unless Allow Repeat Notifications)
        │  4. build Adaptive Card (title, state badge, document facts, Open button)
        ▼
Delivery
   • Direct Microsoft Teams Bot  → one 1-1 card per recipient
   • Power Automate             → one webhook call per row carrying its recipients
        │
        ▼
Teams Notification Log row (Sent / Failed) + table "Last Notified On"
```

### When Approve / Reject is clicked

```
Card button  →  POST teams_rule_decision  (or the built-in Leave/Expense/Attendance API)
        │  • verify the clicker is a notified approver of this document
        │  • verify the rule has Show Approve / Reject Buttons enabled
        │  • lock the row (for_update) to stop double clicks
        ▼
Does the DocType have an active Workflow?
   ├─ YES → read the transition out of the document's CURRENT state and apply it
   │        • Approve  → the one forward transition  (one layer per click; the next
   │                     layer's rule row fires and its approvers get notified)
   │        • Reject   → the workflow's reject branch
   │        • no forward transition → already_processed (nothing left to do)
   │        • state not allowed for this user's roles → PermissionError
   │        • never submits on its own: submitting is the workflow's own final step
   └─ NO  → write Status Value on Approve / Reject to the Status Field,
            optionally submit when Submit on Approve is ticked
        ▼
audit fields (custom_teams_action_by / _on / _source), an Info comment,
card updated in-place with the new state, and the next layer notified.
```

### Failure handling

- A failure for one recipient does **not** stop the others; each gets its own log row.
- Failures are written to the log's **Error** column (truncated) and to the site's
  **Error Log** with the full traceback, titled
  `Teams Notification Rule Failed (<table> -> <document>)`.
- A `Failed` row does **not** block a retry: the next matching save tries again.

---

## 6. Teams Notification Log

**Path:** search "Teams Notification Log".

| Column | Meaning |
|---|---|
| **Rule** | The DocType configuration that produced the card. |
| **DocType / Document** | The source document (click to open). |
| **Recipient Email / User** | Who was notified. |
| **Trigger State / Status** | The state/value of the row that fired. |
| **Status** | `Sent` or `Failed`. |
| **Sent On** | Timestamp. |
| **Teams Activity ID** | Bot-mode activity ID (used for in-place card updates). |
| **Error** | Failure reason for `Failed` rows. |

**De-duplication:** a `(Rule, Document, Recipient, State)` combination with status
`Sent` is never sent again while **Allow Repeat Notifications** is off. To force a
re-notification:

- delete the corresponding log row, **or**
- enable **Allow Repeat Notifications** on the table.

Because the state is part of the key, a document moving from *Pending* → *Approved*
**does** notify again — each state is announced once.

**Permissions:** System Manager (full) and HR Manager (read/report only) — the log is
written by the system.

---

## 7. Worked examples

### 7.1 Leave Application — pending state to a role, decision to a field

**Header:** DocType `Leave Application`, Status Field `status`, Card Title `Leave request`

| Enabled | Condition | State / Value | Doc Status | Approver Type | Approver |
|---|---|---|---|---|---|
| ✓ | Status | `Open` | Draft | Role | `HR Manager` |
| ✓ | Status | `Approved` | Any | Document Field | `leave_approver` |
| ✓ | Status | `Rejected` | Any | Document Field | `leave_approver` |

### 7.2 Attendance Regularization — driven by the workflow

**Header:** DocType `Attendance Regularization`, Status Field `status`

| Enabled | Condition | State / Value | Doc Status | Approver Type | Approver |
|---|---|---|---|---|---|
| ✓ | Workflow State | `Pending Manager Approval` | Draft | Document Field | `leave_approver` |
| ✓ | Workflow State | `Manager Approved` | Draft | User | `pm@company.com` |

> Type the state exactly as it appears in your Workflow — if it is wrong, the save
> error lists every valid state of that workflow.

### 7.3 Expense Claim — notify the whole finance team

**Header:** DocType `Expense Claim`, Status Field `approval_status`

| Enabled | Condition | State / Value | Doc Status | Approver Type | Approver |
|---|---|---|---|---|---|
| ✓ | Status | `Draft` | Draft | Role | `Accounts Manager` |

### 7.4 Employee's own approver (Leave-style)

| Enabled | Condition | State / Value | Doc Status | Approver Type | Approver |
|---|---|---|---|---|---|
| ✓ | Status | `Open` | Draft | Employee Approver | *(blank = `employee`)* |

### 7.5 Any custom DocType (no workflow)

**Header:** DocType `Loan Application` *(custom)*, Status Field `status`,
Card Title `Loan approval required`, Custom Message `Please review before payroll cut-off.`

| Enabled | Condition | State / Value | Doc Status | Approver Type | Approver |
|---|---|---|---|---|---|
| ✓ | Status | `Pending Approval` | Draft | Role | `Finance Manager` |
| ✗ | Status | `On Hold` | Draft | User | `cfo@company.com` |

---

## 8. Delivery modes

| | Direct Microsoft Teams Bot | Power Automate Webhook |
|---|---|---|
| **Recipient** | Each resolved user gets a personal 1-1 card. | One HTTP POST per row execution; the flow fans out to recipients. |
| **Card** | Native Adaptive Card: **picked fields (FactSet)**, **child tables (Adaptive Card Table)**, **Approve / Reject buttons** (when enabled), *Open in ERPNext*. After a decision the card is updated in-place to show the final status. | JSON payload (`event`, `rule`, `doctype`, `document`, `document_url`, `title`, `trigger_value`, `facts`, `tables`, `recipients`, `decision` with `action_url`, plus `print_formats` and the signed `print_url` — see §4.6). The webhook flow builds its own card; a separate `teams_rule_decision` event is POSTed back when a button is clicked. |
| **Per-DocType webhook** | n/a | Use **Power Automate Webhook URL (Override)**; otherwise the global *Approver Notification Webhook URL*. |
| **Requirements** | Bot credentials + a Teams mapping/Graph for each recipient. | A Power Automate HTTP trigger flow. |

The test payload uses `event = "teams_notification_rule_test"` so a flow can tell test
cards apart from real ones (`event = "teams_notification_rule"`). Decision clicks send `event = "teams_rule_decision"`.

---

## 9. Performance & technical notes

- **One wildcard hook for the whole site.** It returns immediately unless the
  document's DocType has at least one enabled table — the list of such DocTypes is
  cached in Redis and invalidated automatically whenever a table or row changes.
  There is therefore **no extra SQL on ordinary saves**.
- The hook **never raises**: an unexpected error is written to the Error Log instead
  of breaking the user's save.
- Delivery always runs **after commit** in the `short` queue, so notifications never
  slow down or break a save. One queued job re-checks all rows of the table.
- Excluded DocTypes (`Version`, `Comment`, `Activity Log`, our own DocTypes, …)
  never reach the engine.
- The engine honours `doc.flags.skip_teams_notification` and the global
  **Enable Teams Integration** switch.

### Files

| File | Role |
|---|---|
| `teams_integration/integrations/dynamic_notification.py` | Engine: matching, recipients, delivery, logging, `send_test_notification` API. |
| `teams_integration/team_integration/doctype/teams_notification_rule/*` | Table (header) form: JSON/Python/JS, per-row validation, cache invalidation. |
| `teams_integration/team_integration/doctype/teams_notification_rule_entry/*` | Child row definition (state → approver). |
| `teams_integration/team_integration/doctype/teams_notification_log/*` | Audit log form. |
| `teams_integration/hooks.py` | Registers the wildcard `doc_events` hook. |
| `teams_integration/integrations/teams_bot.py` | Bot delivery + card renderer (reused). |
| `teams_integration/integrations/power_automate.py` | Webhook delivery + settings (reused). |
| `teams_integration/integrations/leave_approval.py` | Built-in Leave decision **and** the workflow resolver (`resolve_workflow_action`, `defined_workflow_transitions`, `current_workflow_state`) shared by every rule card (§4.5). |
| `teams_integration/integrations/printing.py` | Print formats, signed tokens, login-free URLs, `download_print_pdf` API (§4.6). |
| `teams_integration/integrations/teams_print.py` | Card-side Print action, format picker and result card (§4.6). |
| `teams_integration/www/teams-print/` | The public `/teams-print` page (§4.6). |

### Whitelisted API

```
POST /api/method/teams_integration.integrations.dynamic_notification.send_test_notification
args: rule=<DocType of the rule, e.g. "Leave Application">
→ {"sent": ["a@b.com"], "failed": []}
```

---

## 10. Coexistence with the built-in approval flows

The app still ships hard-wired approval cards with **Approve / Reject buttons** for
*Leave Application*, *Expense Claim* and *Attendance Regularization*. Rules send
**informational cards** (details + *Open in ERPNext*) for any DocType.

To avoid two cards for the same event:

- use rule rows only for DocTypes/states the built-in flow does **not** cover, **or**
- keep the built-in card and give the rows different conditions (e.g. notify a
  different role at a later workflow state), **or**
- disable individual rows with their own switch.

Both layers read the same **Teams Integration Settings**, so a single switch
(**Enable Teams Integration**) turns everything off.

---

## 11. Permissions & security

- Tables can be created/edited by **System Manager** and **HR Manager** only.
- The log is readable (read/report/export) by System Manager and HR Manager.
- Test sends require *write* permission on the table.
- Bot JWT verification, callback secrets and timeouts are governed centrally by
  **Teams Integration Settings** — rules cannot weaken them.

---

## 12. Troubleshooting / FAQ

| Symptom | Check |
|---|---|
| No card received | Is the header **Enabled** *and* the row **Enabled**? Does the document match the row (state value, status field, doc status)? Is **Enable Teams Integration** on? |
| No card received (Bot mode) | Is there a **Failed** log row? Common causes: recipient's email ≠ Microsoft 365 login, user never chatted with the bot and Graph `User.Read.All` missing, bot app credentials wrong. |
| Card received twice | More than one row matches, a second table exists for the event, **Allow Repeat Notifications** is on, or the built-in approval flow also covers it (§10). |
| Save error *"…is not a state of the … workflow. Valid states: …"* | Type the state exactly as listed. |
| Save error *"DocType has no field …"* | The Status Field / Approver field does not exist on the selected DocType (custom fields count — use the full fieldname, e.g. `custom_project_manager`). |
| Save error *"… is not a valid User ID or email"* | Enter the User's login (User ID) or their email address. |
| Role recipients missing a person | The user is disabled, or does not have the role directly (role via Role Profile is copied onto the user, so it should appear). |
| Rule seems ignored after a change | Rules are cached per DocType; the cache invalidates on save. If you edited rows directly in the DB, run `bench --site <site> execute teams_integration.integrations.dynamic_notification.invalidate_rules_cache`. |
| Where do I see errors? | **Teams Notification Log → Error** column, and **Error Log** (`Teams Notification Rule …`). |
| How do I re-send to someone? | Delete their log row and re-save the document, or enable **Allow Repeat Notifications**. |
| No **Print** button on a card | The DocType has no enabled Print Format record. Create one (Print Format → DocType = …, **Disabled** unticked). `Standard` alone does not switch the button on. |
| *Approve* used to submit the document | It no longer does when the DocType has an active Workflow: it applies only the transition out of the **current** state, so each click moves one approver layer (§4.5). To get single-step approval, make the workflow's first approve transition land on the final state. |
| *Approve* says *"has already been processed"* | The document is in a terminal workflow state — nothing is left to transition. This is not an error. |
| *Approve* says the state *"your roles are not allowed to act on"* | The workflow defines a transition there, but the clicking user's roles do not match the transition's **Allowed** role. Act as a user with that role. |
| Print link says *"no longer valid"* | The token expired (default 30 days, `teams_print_token_ttl_days`) or the card linked another document. Send the card again. |

---

## 13. Test coverage

Run with:

```bash
bench --site <site> run-tests \
  --module teams_integration.team_integration.doctype.teams_notification_rule.test_teams_notification_rule \
  --skip-before-tests
```

Covered (14 tests): table validation (at least one row, condition value, unknown
user/role/document field/employee field, unknown workflow state), row matching for
workflow state / status / doc-status filters, recipient resolution (Document Field,
Employee Approver), card-field validation (field existence, table columns), and an
end-to-end flow with stubbed delivery (table save → wildcard hook → job → card
with picked fields/tables/buttons → log → de-duplication).

Print (§4.6) is covered by two more modules — 16 + 27 tests:

```bash
bench --site <site> run-tests --module teams_integration.integrations.test_teams_print --skip-before-tests
bench --site <site> run-tests --module teams_integration.integrations.test_printing --skip-before-tests
```

They cover the enabled-format list and its gating, the signed token (round trip,
scoping, forgery, expiry), URL building, guest vs. signed-in authorization, the
`/teams-print` page (list, preview, error paths) and the `download_print_pdf`
endpoint.

Workflow-driven decisions (§4.5) are covered by one more module — 14 tests:

```bash
bench --site <site> run-tests --module teams_integration.integrations.test_workflow_decision --skip-before-tests
```

It pins `resolve_workflow_action` down with explicit transition lists: multi-layer
approval stops at the next layer, a reject branch is never taken on Approve, a
single forward transition is used verbatim, neutral transitions fall back to
"first state that actually changes", reject picks the reject branch by action *or*
destination state, and a state with no forward path refuses instead of guessing.
It also checks `defined_workflow_transitions` returns `[]` for a DocType without a
workflow, and runs a property pass over every active Workflow on the site: from
each state Approve must name one of that state's own transitions and never a
reject one while a forward one exists.
