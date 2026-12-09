# Direct Microsoft Teams Bot Setup Guide (100% Free — No Power Automate)

This mode connects ERPNext **directly** to Microsoft Teams using an **Azure Bot (Free F0 tier)**. Approvers receive Leave Approval Adaptive Cards in Teams and click **Approve** or **Reject** directly inside the card (which updates in-place).

---

## Step 1: Create a Free Azure Bot in Azure Portal

1. Sign in to **https://portal.azure.com** with your Microsoft 365 / Azure account.
2. Search **`Azure Bot`** in the top bar -> click **+ Create**.
3. Fill in:
   - **Bot handle:** e.g. `erpnext-leave-bot`
   - **Pricing:** click **Change plan** -> choose **F0 (Free)**
   - **Type of App:** **Single Tenant**
   - **Creation type:** **Create new Microsoft App ID**
4. Click **Review + create** -> **Create**.

### Configure the Bot & Copy Credentials
Open your newly created **Azure Bot** resource:

1. **Channels:**
   - Go to **Channels** -> click the **Microsoft Teams** icon -> accept terms -> click **Apply**.
2. **Configuration:**
   - Copy **Microsoft App ID** and **App Tenant ID**.
   - Paste **Messaging endpoint**:
     ```text
     https://hrms-uat.assimilate.co.in/api/method/teams_integration.integrations.teams_bot.messages
     ```
     Click **Apply**.
   - Click **Manage Password** next to **Microsoft App ID** (this opens **Microsoft Entra ID -> Certificates & secrets**):
     - Click **+ New client secret** -> enter a description -> **Add**.
     - Copy the secret **Value** immediately (you cannot view it again later).

---

## Step 2: Grant Microsoft Graph Permissions (Recommended)

Granting these two permissions allows ERPNext to message any Leave Approver or Employee by email **even if they have never opened the bot before**:

1. Still in the Entra ID App Registration (from Step 1), click **API permissions** -> **+ Add a permission**.
2. Choose **Microsoft Graph** -> **Application permissions**.
3. Add:
   - `User.Read.All`
   - `TeamsAppInstallation.ReadWriteForUser.All`
4. Click **Grant admin consent for \<Your Organization\>** (must be done by a Microsoft 365 Global/App Admin).

*(If you skip Graph permissions during initial testing, any user can simply open the bot in Teams and send `hi` or `link their.email@domain.com` once to register their chat.)*

---

## Step 3: Configure ERPNext & Download the Teams App `.zip`

1. In ERPNext, open **Teams Integration Settings** (`/app/teams-integration-settings`):
   - **Enable Teams Integration:** Checked
   - **Integration Mode:** `Direct Microsoft Teams Bot`
   - **Microsoft Tenant ID:** Paste **App Tenant ID**
   - **Bot App (Client) ID:** Paste **Microsoft App ID**
   - **Bot App Client Secret:** Paste the client secret **Value**
   - **ERPNext Public Base URL:** `https://hrms-uat.assimilate.co.in`
   - **Verify Microsoft Bot JWT Signature:** Checked
2. Click **Save**.
3. Click the **Download Teams App Package (.zip)** button at the top of the form to download `erpnext-teams-leave-bot.zip`.

---

## Step 4: Upload the App to Microsoft Teams

### Option A — Company-wide via Teams Admin Center (Recommended)
1. Open **https://admin.teams.microsoft.com**.
2. Go to **Teams apps -> Manage apps -> + Upload new app** -> upload `erpnext-teams-leave-bot.zip`.
3. Open the uploaded app in **Manage apps**, copy its **App ID** (the Teams catalog GUID), and paste it into **Teams App Catalog ID (Optional)** in ERPNext **Teams Integration Settings** -> **Save**.

### Option B — Quick Personal Test (Sideload in Teams)
1. In Microsoft Teams, click **Apps** (bottom-left) -> **Manage your apps** -> **Upload an app** -> **Upload a custom app** -> select `erpnext-teams-leave-bot.zip` -> click **Add**.
2. Open the chat with **ERPNext Leave Bot** and send `hi` (or `link your.email@yourdomain.com` if Graph permissions aren't enabled yet).

---

## Step 5: Test End-to-End

1. Create and **Save** a new **Leave Application** (`Status = Open`) in ERPNext with a **Leave Approver** whose email matches their Microsoft 365 login.
2. The Leave Approver receives the **New Leave Approval Request** Adaptive Card in Teams.
3. Click **Approve** (or **Reject** -> enter reason -> **Confirm Reject**):
   - ERPNext submits the Leave Application (`Approved` or `Rejected`).
   - The Teams card updates in-place removing the action buttons.
   - The employee receives a status notification card in Teams.
