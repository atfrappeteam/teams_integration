# Direct Microsoft Teams Bot Setup Guide (100% Free — No Azure Subscription)

This guide covers the complete end-to-end setup for connecting ERPNext **Leave Application** and **Expense Claim** approvals directly to Microsoft Teams using a **free Teams-managed bot** (no Azure subscription and no Power Automate license required).

---

## Step 1: Get Your Microsoft Tenant ID

1. Open **Microsoft Entra Admin Center**: https://entra.microsoft.com
2. Sign in with your Microsoft 365 account.
3. On the **Overview** page, copy your **Tenant ID** (Directory ID).

---

## Step 2: Create the Bot in Teams Developer Portal (Free)

1. Open **Teams Developer Portal -> Bot management**: https://dev.teams.microsoft.com/tools/bots
2. Click **+ New bot** (under **Teams-managed bots**):
   - **Name:** `ERPNext Leave Bot`
   - Click **Add**.
3. Open the created bot and copy its **Bot ID** (shown in the browser URL or bot list—this is your **Bot App (Client) ID**).
4. Go to **Configure**:
   - **Endpoint address:**
     ```text
     https://<your-erpnext-domain>/api/method/teams_integration.integrations.teams_bot.messages
     ```
     *(Example: `https://hrms-uat.assimilate.co.in/api/method/teams_integration.integrations.teams_bot.messages`)*
   - Click **Save**.
5. Go to **Channels** -> enable **Microsoft Teams**.
6. Go to **Client secrets** -> click **Add a client secret** -> copy the secret **Value** immediately.

---

## Step 3: Grant Microsoft Graph Permissions (Auto-Install & Auto-Messaging)

Granting these two permissions allows ERPNext to look up any manager or employee by email, automatically install the bot in their Teams, and send cards without them having to message the bot first:

1. Open your bot's **API permissions** page in Microsoft Entra:
   ```text
   https://entra.microsoft.com/#view/Microsoft_AAD_RegisteredApps/ApplicationMenuBlade/~/CallAnAPI/appId/<YOUR_BOT_APP_ID>
   ```
2. Click **+ Add a permission** -> **Microsoft Graph** -> **Application permissions**.
3. Add both:
   - `User.Read.All`
   - `TeamsAppInstallation.ReadWriteForUser.All`
4. Click **Grant admin consent for \<Your Organization\>** (must be clicked by a Microsoft 365 **Global Admin**) and confirm both show green checkmarks (**Granted**).

---

## Step 4: Configure ERPNext & Download the Teams App `.zip`

1. In ERPNext, open **Teams Integration Settings**:
   ```text
   https://<your-erpnext-domain>/app/teams-integration-settings
   ```
2. Fill in:
   - **Enable Teams Integration:** Checked
   - **Integration Mode:** `Direct Microsoft Teams Bot`
   - **Microsoft Tenant ID:** *(from Step 1)*
   - **Bot App (Client) ID:** *(Bot ID from Step 2)*
   - **Bot App Client Secret:** *(Client secret Value from Step 2)*
   - **ERPNext Public Base URL:** `https://<your-erpnext-domain>`
   - **Verify Microsoft Bot JWT Signature:** Checked
   - **Notify Employee on Approval / Rejection:** Checked
3. Click **Save**.
4. Click **Download Teams App Package (.zip)** at the top right to download `erpnext-teams-leave-bot.zip`.

---

## Step 5: Upload & Publish the App in Teams Admin Center

1. Open **Teams Admin Center -> Manage apps** (requires **Teams Admin** or **Global Admin**):
   https://admin.teams.microsoft.com/policies/manage-apps
2. Click **+ Upload new app** -> upload `erpnext-teams-leave-bot.zip` (or if submitted by a user, open `ERPNext Leave Bot` and click **Publish**).
3. On the `ERPNext Leave Bot` details page:
   - Confirm **Publishing status** = `Published`, **Status** = `Allowed`, **Available to** = `Everyone`.
   - Copy the **App ID** (Teams Catalog GUID) shown on that page.
4. Paste that **App ID** into ERPNext **Teams Integration Settings -> Teams App Catalog ID (Optional)** -> **Save**.
5. *(Optional)* To auto-pin/install for all users in Teams:
   - Open **App setup policies**: https://admin.teams.microsoft.com/policies/app-setup
   - Open **Global (Org-wide default)** -> **Installed apps** -> **+ Add apps** -> add `ERPNext Leave Bot` -> **Save**.
6. *(Optional)* Direct install link for any user:
   ```text
   https://teams.microsoft.com/l/app/<TEAMS_APP_CATALOG_ID>
   ```

---

## Step 6: Supported Workflows & Testing

### 1. Leave Application
1. Create and **Save** a **Leave Application** (`Status = Open`) with a **Leave Approver** whose email matches their Microsoft 365 login.
2. The Leave Approver receives the **New Leave Approval Request** Adaptive Card in Teams.
3. Click **Approve** or **Reject** (enter reason -> **Confirm Reject**):
   - ERPNext submits the Leave Application (`Approved` or `Rejected`, supporting active Frappe Workflows).
   - The Teams card updates in-place removing the action buttons.
   - The employee receives a status notification card in Teams.

### 2. Expense Claim
1. Create and **Save** a **Draft Expense Claim** (`Approval Status = Draft`) with **Expense Approver** set.
2. The Expense Approver receives the **New Expense Claim Approval Request** Adaptive Card in Teams with KPI totals and an **Expenses Table** (`Date`, `Type`, `File`, `Description`, `Amount`, `Sanctioned`).
3. Click **Approve** or **Reject**:
   - ERPNext submits the Expense Claim (`Approved` or `Rejected`).
   - The Teams card updates in-place and notifies the employee.
