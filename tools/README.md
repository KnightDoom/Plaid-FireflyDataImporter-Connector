# Local setup tools

## Link a bank and obtain connection information

[`plaid-link.html`](./plaid-link.html) launches Plaid Link using
[`plaid_link_server.py`](./plaid_link_server.py), a Windows-only localhost
administration server with no third-party dependencies. Unlike the environment
generator, this page must be opened through its server, not as a file.

1. In your private repository-root `.env`, set `PLAID_ENV=sandbox`,
   `PLAID_CLIENT_ID`, and `PLAID_SECRET` using your Sandbox API keys from
   [Plaid Dashboard](https://dashboard.plaid.com/developers/keys). Process
   environment variables override `.env`. Do not paste keys into chat.
   A complete tool-specific template is available in
   [`plaid-link.env.example`](./plaid-link.env.example); merge it into an existing
   root `.env`, or copy it there if no `.env` exists.
2. Select your personal finance / budgeting use case under Dashboard →
   Customize → Link → Data Transparency Messaging. Optionally set
   `PLAID_LINK_CUSTOMIZATION_NAME=default` in `.env`. Match the customization's
   countries and English language to the page's country selection.
3. From the repository root run `python tools/plaid_link_server.py`, then open
   **http://localhost:8766/plaid-link.html**. Set `PLAID_LINK_PORT` to change the
   port. Use the printed localhost URL, not the numeric IP address.
4. Enter an opaque profile ID and a globally unique bank key. Profiles group
   connections for a local administrator; this is not a hosted multiuser login
   system. A bank key must be unique across profiles sharing a worker state DB.
5. Click **Prepare bank connection**, then **Add a bank account**. In Sandbox,
   use First Platypus Bank with `user_good` / `pass_good`. Production uses real
   credentials inside Link or the bank's website, never in this page.
6. After linking, review account IDs, masks, types, currencies, and cached
   balances. Enter each account's Firefly account ID and optional importer
   profile, or mark the account ignored. Use **Refresh accounts** if the first
   fetch is not ready. **Reconnect / update** reauthorizes the existing Item
   without creating another subscription.
7. Click **Save worker configuration**. The server writes
   `config/plaid-link-<profile>-<environment>.env` with `PLAID_ENV` and
   `PLAID_ITEMS_JSON` for all mapped banks in that profile. Merge it into your
   existing `.env`, retaining API keys, Firefly configuration, destinations and
   importer profiles. Do not replace the whole `.env` with this snippet.

The server keeps access tokens, Item IDs, institution IDs, account metadata,
profile ownership, and mappings in `config/plaid-link.vault`, encrypted using
Windows user-scoped DPAPI. Use the same Windows account to reopen it. The browser
receives no API secret. Access tokens are returned only when you explicitly
export profile JSON for the configurator. An OAuth session's temporary Link token
is kept in tab session storage only while authorization is in progress.

The explicit worker export is **plaintext and contains access tokens**, because
the existing worker reads environment JSON. Both vault and exports are under the
Git-ignored `config/` directory; do not share them. Encrypt deployment secrets
using your existing secret-management process. The server does not serve these
files over HTTP. Export does not advance transaction cursors or change the worker
database. Run the existing worker to import transactions; initial data may take
a few minutes to arrive. Balances shown here come from `/accounts/get` and may
be stale after linking; no paid live balance refresh is performed by this tool.

For OAuth banks, register an exact return URI in Dashboard and set
`PLAID_REDIRECT_URI` before restarting the server. Sandbox can use
`http://localhost:8766/plaid-link.html`. Production OAuth requires HTTPS; integrate
these flows into an authenticated HTTPS application before testing institutions
that require a redirect. This localhost utility does not provide HTTPS hosting
or a production deployment. The HTML resumes OAuth with the original Link token. Keep the server and
original tab running; restart or a missing session requires preparing a new
session. Dashboard approvals and institution-specific prerequisites still apply.

The tool supports US and Canadian banks only. The MCP confirmed Transactions and
Balance production access in both countries, but no registered redirect URI.
Europe/UK require additional regional implementation and approval.

**Disconnect from Plaid** calls `/item/remove` and removes the local connection.
Also remove its entries from exported files and the worker `.env`. Removing only
a local file does not revoke a Plaid Item or stop its subscription.

## Copy or download a bank-link JSON export

In the linking page, enter the profile ID, then use **Export profile JSON**:

- **Encrypted JSON (password)** is the default. Use a password of at least
  12 characters. The browser encrypts with AES-256-GCM using a fresh random salt
  and IV and PBKDF2-SHA256 (310,000 iterations). Remember the password; this
  export is portable and does not depend on the Windows vault encryption.
- **JSON** exports plaintext, including access tokens. Keep it private.

Use **Copy JSON** or **Download JSON**. Both formats contain every saved bank in
the selected profile/environment and its account metadata, including accounts
without Firefly mappings. Mappings already saved in the vault are included;
unsaved edits on the linking page are not. No Plaid API secret is exported.
JSON export does not require mapping accounts or creating the plaintext worker
configuration first. The explicit export brings tokens into the local browser
tab; encryption happens there before the output is displayed or downloaded.

Open `env-config-generator.html` directly. Export encryption/import code is
embedded in both HTML files; no separate JavaScript file is required. Under
**Load existing configuration → Import a Plaid Link export**, paste either
export format, enter its password if encrypted, and click **Import Plaid Link
JSON**. The generator fills bank keys, tokens, account IDs/names, currencies,
saved Firefly mappings and ignored accounts. Enter any missing Firefly IDs and
importer profiles before generating the `.env` block.

Import replaces the bank/account section and Plaid environment, preserves
existing destinations for matching bank keys, and retains other runtime settings
and importer profiles. Invalid JSON, a wrong password, or damaged ciphertext
leaves existing fields intact. Pasted text and password are cleared after a
successful import. Decrypted tokens remain in the tab's bank fields so it can
generate the worker configuration. Logs do not include the imported JSON.
The shared JavaScript performs no network requests or persistent browser storage.

## Environment configuration generator

[`env-config-generator.html`](./env-config-generator.html) is a standalone browser tool for creating and updating the JSON values used by this project’s `.env` file.

It does not require Node.js, Python, a webserver, or network access.

## Open the tool

Open [`env-config-generator.html`](./env-config-generator.html) directly in a browser. For example:

```text
file:///path/to/Plaid-FireflyDataImporter-Connector/tools/env-config-generator.html
```

The tool keeps entered values in the current browser tab. It does not send them to Plaid, Firefly III, or any other service.

## Load existing configuration

Paste your complete `.env` block into **ENV block**, then click **Load JSON**. The tool extracts the runtime settings and JSON mappings used by the connector. Block values take precedence over individual fields.

Under **Load individual JSON values**, the tool also accepts:

- Raw JSON, such as `{"bank-one":"/exports/bank-one"}`.
- A generated environment line, such as `IMPORTER_DESTINATIONS_JSON={...}`.
- The complete generated `.env` block.

Paste one or more values into the matching fields and click **Load JSON**. The tool populates the bank, account, destination, and profile editors. Existing profile fields that are not represented by the form are preserved when the configuration is regenerated.

The tool can also export a complete editor snapshot with **Export state JSON**. This snapshot is useful for troubleshooting or later editing, but it may contain access tokens and importer configuration data.

## Configure banks and accounts

Each bank has:

- A unique bank key. This is the Plaid Item `key` and is also used by `IMPORTER_DESTINATIONS_JSON`.
- A Plaid access token.
- A writable container destination, such as `/exports/bank-one`.
- One or more Plaid account mappings.

Each account mapping includes:

- The Plaid account ID.
- The Firefly account ID.
- A three-letter ISO currency code, such as `CAD` or `USD`.
- An importer profile selected from the profile dropdown.

The generated structure is equivalent to:

```json
{
  "items": [
    {
      "key": "bank-one",
      "access_token": "replace-me",
      "accounts": {
        "plaid-account-id": {
          "firefly_account_id": 1,
          "currency": "CAD",
          "importer_profile": "bank-one-chequing"
        }
      }
    }
  ]
}
```

## Configure importer profiles

You do not need a real bank CSV to create the first profile. Define the desired CSV headers and settings in the tool, then click **Download mock CSV** on the profile card. Import that mock file into Firefly III Data Importer, configure the column roles and duplicate detection, then export the Data Importer configuration JSON. Paste that exported JSON into the profile’s **Exported Data Importer JSON** field.

The mock file contains the configured headers and two representative rows, including an outflow and an inflow. It is only for configuring the Data Importer; the connector will later replace those rows with Plaid transactions.

The CSV settings in the tool must produce the same column order, delimiter, and header behavior expected by the exported Data Importer configuration. Every profile must contain exactly one `external_id` column.

Each generated profile has this shape:

```json
{
  "bank-one-chequing": {
    "importer_config": {
      "version": 3,
      "flow": "file",
      "content_type": "csv"
    },
    "csv": {
      "delimiter": ",",
      "include_header": true,
      "columns": [
        {"header": "Date", "field": "date"},
        {"header": "Description", "field": "description"},
        {"header": "Amount", "field": "amount"},
        {"header": "Currency", "field": "currency_code"},
        {"header": "External ID", "field": "external_id"}
      ]
    }
  }
}
```

The `importer_config` object should be the complete exported configuration, not just the abbreviated example above. The generated CSV and JSON sidecar use the same filename stem so Firefly III Data Importer can process them as a pair.

## Generate and troubleshoot

1. Fill in the banks, accounts, destinations, and profiles.
2. Click **Generate JSON**.
3. Review the copy-ready `.env` block.
4. Click **Copy .env block** and paste it into `.env`.

If generation fails:

- Read the error shown above the output.
- Click **Copy logs** to copy the diagnostic log.
- Click **Export state JSON** to save all current fields, including incomplete values.
- Share the logs and state only through a secure channel. Redact access tokens before sharing.

The tool generates these environment variables:

```text
PLAID_ENV=...
PLAID_CLIENT_ID=...
PLAID_SECRET=...
PLAID_ITEMS_JSON=...
FIREFLY_URL=...
FIREFLY_TOKEN=...
MODE=...
DRY_RUN=...
LOG_LEVEL=...
RECORD_ACCOUNT_BALANCES=...
IMPORTER_DESTINATIONS_JSON=...
IMPORTER_PROFILES_JSON=...
# IMPORT_START_DATE=... (when set)
```

When `RECORD_ACCOUNT_BALANCES=true`, the worker records one current Plaid
balance snapshot per account after each pull in the `balance_snapshots` table
inside the configured `STATE_DB`, with the UTC pull time and sync cursor. When
`IMPORTER_DESTINATIONS_JSON` is configured, it also writes one
`Balance History/account-<account-id>.txt` CSV file per account beneath the
bank's destination directory. Each row includes the pull time, current balance,
currency code, Plaid account type/subtype, and count of new posted transactions
selected for import.

## Load Firefly accounts

Enter `FIREFLY_URL` and `FIREFLY_TOKEN` in **Runtime settings**, then click
**Load Firefly accounts**. The tool requests the Firefly asset accounts and
shows each account's ID, name, and currency in the account selector. Selecting
an account fills its Firefly account ID and currency code. The Firefly instance
must allow browser requests from the page's origin; otherwise the browser's
CORS policy will block the lookup.

## Load Plaid accounts

Enter `PLAID_ENV`, `PLAID_CLIENT_ID`, and `PLAID_SECRET` in **Runtime
settings**, then start the local proxy from the repository root:

```powershell
python tools/account_lookup_proxy.py
```

Enter or load a bank's Plaid access token and click **Load Plaid accounts** on
that bank card. The browser sends the credentials to the localhost proxy; the
proxy sends the request to Plaid over HTTPS and returns only account metadata.
The tool shows each Plaid account ID, name, and currency. Selecting an account
fills the Plaid account ID and currency code. Keep the page and proxy private.

For the runtime and Compose volume setup, see the repository [README](../README.md) and the configuration comments in [`../.env.example`](../.env.example).
