# Administrator service

One image runs three long-lived roles: `admin` and `webhook` are network
endpoints, while `worker` is a background sidecar with no published port.
`docker compose up -d --build` starts those three containers. The single root
`compose.yaml` has no one-shot maintenance services. `.env.example` documents
shared and legacy settings; the legacy section is for migration or one-shot
sync, not ongoing dashboard configuration.

Run the maintenance menu in a temporary container using the worker's storage
and secrets. This does not publish another port:

```sh
docker compose run --rm --no-deps worker console
```

The menu provides legacy migration, SQLite backup, encrypted configuration and
full recovery exports, configuration import, offline restore, and legacy
one-shot sync. CLI roles remain available for scripts as
`docker compose run --rm --no-deps worker <role> [options]`.

The admin interface is private. Only `POST /webhooks/plaid` on the separate
receiver is meant for public HTTPS exposure. Banks do not call the receiver:
Plaid signs its notifications, while bank authentication takes place in Link
and the account holder's browser. No public admin or bank-callback URL is needed
for the initial desktop popup flow.

## Build and bootstrap

1. Copy `.env.example` to root `.env`, or merge it into an existing file.
   Set `PLAID_ENV`, `PLAID_CLIENT_ID`, `ADMIN_ORIGIN` and `PLAID_WEBHOOK_URL`.
   Keep actual API secrets out of source control and command arguments.
2. Build the image: `docker build -t plaid-firefly-sync:local .`.
3. Create the encryption key and password hash. With Python 3.12 and the project's
   requirements installed, run:

   ```sh
   python src/connector_service.py init --directory config/secrets
   ```

   This prompts for an admin password without displaying it and refuses to
   overwrite existing files. It writes `connector_key` and `admin_password_hash`.
   These bootstrap secrets do not require a running server or database.

   Alternatively, on Linux use the image with a private host directory:

   ```sh
   mkdir -p config/secrets
   chmod 700 config/secrets
   docker run --rm -it --user "$(id -u):$(id -g)" \
     -v "$PWD/config/secrets:/secrets" --entrypoint python \
     plaid-firefly-sync:local /app/connector_service.py init --directory /secrets
   ```

4. Privately save the environment's Plaid secret in `config/secrets/plaid_secret`.
   Use an editor, not a shell argument that will enter command history. API keys
   are available in your Plaid Dashboard. Never paste keys into chat or logs.
5. On Linux, keep the host secret directory private and grant the container UID
   10001 read/traverse access. Admin mounts the folder read-only, so it needs
   directory access as well as file access. Other roles mount only the key and
   Plaid secret files. For example, on a standard rootful Linux host with ACLs:

   ```sh
   chmod 700 config/secrets
   setfacl -m u:10001:rx config/secrets
   setfacl -m u:10001:r config/secrets/*
   ```

   Apply the file ACL again when adding the optional Authentik secret. Use the
   correct mapped host UID for rootless/user-namespaced Docker. Verify secret
   permissions on your platform; Docker file mounts retain host permissions.
6. Configure public and private HTTPS reverse proxies using
   [nginx-service.conf.example](nginx-service.conf.example) as a starting point.
   Use your own hostnames, private bind address and certificates. Only the public
   webhook hostname should be internet-routable; never forward the dashboard
   port publicly. The sample uses a host-level proxy; adapt upstreams if your
   proxy itself runs in a container.
7. Start the services:

   ```sh
   docker compose up -d --build admin webhook worker
   ```

8. Open `ADMIN_ORIGIN` through your LAN/VPN, sign in with the bootstrap password,
   and create a profile. The origin must exactly match the browser's scheme,
   hostname and port; it is also used for CSRF/Host validation. No forwarded
   client-address headers are trusted. Requests behind the private proxy share
   a conservative login rate limit.

For local testing only, `ADMIN_ORIGIN=http://localhost:8080` plus
`ADMIN_ALLOW_HTTP=true` allows loopback HTTP. Secure cookies are the default for
HTTPS. Do not use the HTTP exception for normal financial administration.

Compose publishes both services on host loopback by default. The admin origin
does not expose its port by itself. Only an explicitly configured reverse proxy
publishes the webhook on public port 443. The receiver has no static files,
health route, admin APIs, login or debug/docs routes.

## Storage and upgrading an existing installation

- SQLite lives at `/config/state.sqlite`; it includes the original ledger,
  cursors and balance snapshots plus new service tables. SQLite uses WAL on a
  local volume; do not share it across machines or network filesystems.
  See the [SQLite database layout](#sqlite-database-layout) for the table map.
- Exports live at `/exports/<bank-key>/` by default, with a configurable bank
  subdirectory beneath `EXPORT_ROOT`. Paths cannot escape that root. Mount the
  export volume into Data Importer as before.
- The master encryption key is a Docker secret outside the database volume.
  Profile tokens, Item access tokens, account metadata and staged transaction
  data are encrypted. Normal admin responses never contain access tokens.
  This is field encryption, not whole-database encryption: ledger, audit and
  balance-history tables still contain financial identifiers/data. Protect the
  volume and backups accordingly.
- `SECRETS_DIR` (default `./config/secrets`) selects the host secret folder;
  it is distinct from the named `/config` database volume. Admin mounts it at
  `/run/connector-admin-secrets` read-only; the other roles receive only
  `/run/secrets/connector_key` and `/run/secrets/plaid_secret`.
- Optional `CONFIG_STORAGE=./config/data` and `EXPORT_STORAGE=./exports` select
  host bind folders without editing YAML. Otherwise the named volumes selected
  by `CONFIG_VOLUME_NAME` and `EXPORT_VOLUME_NAME` are used. Internal mount paths
  remain `/config` and `/exports`; keep STATE_DB/EXPORT_ROOT within those mounts.

For an upgrade, stop the old scheduled worker before migration and leave it
disabled afterwards. Do not run legacy sync and service workers simultaneously
against the same database. Back up existing SQLite and export files first.


### SQLite database layout

`STATE_DB` selects the live database path. The dashboard download is named
`connector.sqlite`. This table map covers the current service schema, including
the tables inherited from legacy sync.

| Table | Primary key | What it stores |
| --- | --- | --- |
| `profiles` | `id` | A named set of Firefly and Data Importer settings, stored in encrypted `config`. |
| `connections` | `key` | A Plaid Item (bank connection), its profile, institution, environment and status. The access `token`, mapping `config` and account `metadata` are encrypted. |
| `service_secrets` | `name` | Encrypted `value` for Plaid API credentials saved through recovery, keyed by environment. |
| `service_meta` | `key` | Schema version and an encrypted check value used to verify the connector key. |
| `cursors` | `item_key` | The Plaid sync cursor for a connection, used to resume an incremental pull. |
| `ledger` | `external_id` | Per-transaction fingerprint and processing status, with the Firefly transaction group ID when available. |
| `balance_snapshots` | `id` | Account balance history by connection, account and pull time, with currency and account metadata. |
| `jobs` | `id` | The worker queue, including trigger, state, retries and worker lease. |
| `batches` | `id` | Staged Plaid changes, with an encrypted `payload`, cursor, delivery state and optional replay information. |
| `batch_exports` | `batch_id`, `account_id` | Per-account output path reservation and publish/delivery state for a batch. |
| `runs` | `id` | Sync attempt history, including associated job, connection, timing, outcome and error details. |
| `account_runs` | `id` | Per-account results for a run, with counts, error code and output path. |
| `receipts` | `digest` | Webhook receipt metadata and handling outcome, tracked by delivery digest. |
| `audit` | `id` | Timestamped administrative actions and their targets. |
| `link_sessions` | `id` | Temporary Plaid Link setup or update state, including the encrypted Link `token`. |
| `auth_sessions` | `digest` | Active dashboard sign-ins, including the cookie digest, CSRF token, expiry, login method and identity. |
| `oidc_states` | `digest` | In-progress Authentik sign-ins, with expiry, browser binding and encrypted `payload`. |
| `login_limits` | `address` | Temporary failed local login counters by client address. |

SQLite enforces foreign keys from `connections.profile` to `profiles.id`,
`jobs.bank_key` to `connections.key`, `batch_exports.batch_id` to `batches.id`,
and `account_runs.run_id` to `runs.id`. The worker also uses `connections.key`
as `bank_key` in batches and runs and as `item_key` in cursors and balance
snapshots. `runs.job_id` associates a run with its queue job. Plaid's own Item
identifier is `connections.item_id` and is unique within each Plaid environment.

To see the exact columns, types and indexes in a downloaded snapshot without
reading any row values, run these commands from the directory containing it.

```sh
sqlite3 -readonly connector.sqlite '.tables'
sqlite3 -readonly connector.sqlite '.schema'
```

The snapshot is readable as SQLite without the connector key. The matching key
is needed to decrypt protected fields and restore the snapshot. Output paths in
the database reference files on the export volume, which is backed up separately.



Set `CONFIG_VOLUME_NAME` and `EXPORT_VOLUME_NAME` to the **actual existing volume
names**, using `docker volume ls`; legacy Compose usually prefixes names with
its project name. Different defaults will create new volumes and appear empty.

If your old `.env` still contains worker configuration, the one-time command is:

```sh
docker compose run --rm --no-deps worker migrate-env --profile default
```

It imports `PLAID_ITEMS_JSON`, Firefly destination settings and
`IMPORTER_PROFILES_JSON` from the existing environment. Keep bank keys unchanged:
they are the identifiers used by the old ledger/cursors. Existing custom export
directories from `IMPORTER_DESTINATIONS_JSON` are retained only when beneath
`EXPORT_ROOT`; adjust mounts/root deliberately before migration otherwise.
Never discard a cursor just to make a migration succeed.

In the private dashboard’s **Import, export & maintenance** view, paste a plain
or encrypted Link export, generated `.env` text, or a JSON object. The `.env`
import reads the bank, destination, importer profile, and Firefly settings. It
ignores deployment settings and Plaid API keys. **Preview import** shows the
effective delivery mode, bank mappings, export directories, importer profiles,
and conflicts before any changes are saved. A destination-only assignment can
update existing banks in the selected profile. Import checks for conflicts
again when you confirm. Missing Item IDs are resolved by the worker through
`/item/get`.

The database becomes authoritative after migration. Editing legacy
`PLAID_ITEMS_JSON` no longer changes the service's connections. The Windows
DPAPI local-tool vault cannot be mounted directly into Linux; use its portable
JSON export to migrate connections.

## Link and account configuration

Configure a personal finance/budgeting use case under Plaid Dashboard's Link
customization/Data Transparency Messaging settings. Match English and the selected
US/Canada countries to the customization. Verify actual Production/institution
approvals separately; Sandbox success does not grant Production access.

Select a profile and unique bank key, prepare Link, then open it. Production
Items may incur subscription charges. The account holder grants bank consent.
Desktop popup OAuth works without an app redirect URI; if a return URI is used,
it must be exactly registered and HTTPS in Production, reachable by the browser
on your LAN/VPN. The webhook route is never that OAuth return page.

After exchange, the worker fetches metadata and stages initial updates. Unmapped
accounts show `awaiting_mapping`; map each desired account or ignore it. Each
mapping needs a Firefly account ID, currency, and (in importer mode) a named
importer profile. To choose an asset account by name, save the profile’s Firefly
URL and API token and use **Load Firefly accounts** under **Accounts & mappings**.
Selecting an account fills its ID and currency. Manual ID entry also works.
In the admin portal, open **Profiles & accounts**, create or
select a profile, and use **Data Importer CSV profiles**. New cards start with
all supported CSV columns. **Download mock CSV** exports a synthetic outflow
and inflow using the card's settings. **Download mock JSON** provides a Firefly
configuration with roles in CSV column order. The template uses a signed Amount
column when available, and uses Debit and Credit roles for split amounts. The
seeded default account ID is `1`. Confirm the account, roles, rules and webhook
settings in Firefly III Data Importer before using the configuration.

Paste or choose the exported Firefly JSON in the card. **Check configuration**
compares the date, header and delimiter settings and reports role differences.
**Load configuration** applies those CSV settings and keeps the exported JSON,
provided the column count and External ID position match. To reload column
headers, connector fields and other CSV options too, use **Load profiles JSON**
in the advanced editor with the full `IMPORTER_PROFILES_JSON` mapping. Save the
connector profile and select it under **Accounts & mappings**.

Choose a Firefly asset account or enter its numeric ID in **Accounts &
mappings**. Direct deliveries use that ID as the withdrawal source or deposit
destination. CSV exports include the mapped **Firefly account ID** and **Firefly
account name** for every row. The ID is also the sidecar's default account and
is assigned Firefly's `account-id` role. The account picker saves the name for
the CSV, or you can supply it when entering an ID manually. For ID-only
mappings, the worker also looks up the name when Firefly credentials are
configured. The ID can route the import if the name is unavailable. The editor
and exporter add these columns to existing layouts without shifting other columns.

Set **CSV import tag** on an account to customize `custom_tag` in the generated
importer JSON. The default is
`%BANK_NAME%-%ACCOUNT_ALIAS%-plaid-di-import-%%date%%@%%time%%`.
The export directory, CSV filename format, and CSV import tag open with editable
defaults. Clear a field and save the mappings to restore its default. If an
account has no alias, the connector uses its Plaid account ID in the tag.
The connector's `%DATE%` and `%TIME%` use the export batch timestamp in UTC.
The default tag passes `%date%` and `%time%` through to Data Importer.
Use `%%` for a literal percent sign. For example, `%BANK_NAME% import on %%date%%`
expands the bank name and writes `%date%` into the JSON for Data Importer.

Use **Duplicate profile** to reuse a CSV layout and its Firefly configuration.
Changing a column field refreshes its generated header and preserves custom
headers. When you rename a saved importer profile in its card, **Save profile**
shows the number of affected saved mappings and updates those mappings together
with the profile. Unsaved mapping edits stay in the form.

Under **Activity & results → Debug log & state export**, copy or download the
browser action log or a state summary. The summary includes mapping edit types
and column positions with incomplete or duplicate headers. It excludes
credentials, account identifiers, balances and pasted JSON. The browser log
clears at sign-out.

New profiles default to dry run. Dry run does not stage/advance a new cursor,
write CSVs or deliver transactions. Switch to Live only after inspecting your
configuration. Saving mappings queues work; use Activity and Refresh for status.
Disabled connections pause work but remain connected/billable. Disconnect calls
Plaid `/item/remove` and keeps redacted history; existing downstream transactions
and export files are retained. Disconnect is refused while a job is running.

Link sessions can be closed, reopened from the original browser tab, or retried
after an uncertain save. Renew through update mode; do not add the same bank
again to repair login errors. The separate-login checkbox deliberately permits
a second Item at the same institution when genuinely required.

## Webhooks and worker recovery

The receiver requires Plaid ES256 signature verification, a current signing key,
an issuance time within five minutes (30-second future clock tolerance), and the
signed hash of the exact raw request body. Invalid/unsigned events cannot queue
work. Configure NTP/time synchronization on the host. It checks a fixed Plaid
key API, not arbitrary URLs from JWT headers. Key requests have a short timeout.

Accepted events are persisted before 2xx and coalesce into per-Item jobs. Replays
of the same signed notification are deduplicated; new signed updates with an
identical body still work. Unknown Items are recorded without creating profiles.
Transient persistence/key retrieval failures return 503 for Plaid retries.
Proxy/app request limits bound abuse; signatures, not IP addresses, establish
authenticity.

New Items receive `PLAID_WEBHOOK_URL` when Link tokens are created. For migrated
Items use **Set webhook URL** after Item IDs resolve. Verify actual Sandbox
delivery. The Dashboard webhook subscriptions list does not describe all
Item-level webhook URLs.

The worker serializes each Item with a renewable lease, pages the entire sync
stream, atomically stages encrypted changes and terminal cursor, and delivers
from that durable staging data. A failure leaves pending data for retry. CSV
ledger marks commit together after deterministic CSV/JSON publication. Direct
delivery uses Firefly external-ID searches to recover uncertain write outcomes.
Jobs retry transient failures up to eight attempts with capped backoff/jitter.
Configuration/reauthorization failures require an admin action rather than a
busy retry loop. Queue a new sync after fixing one.

Normal updates come from webhooks. After receiver downtime, **Queue recovery
sync for all enabled banks** can catch up immediately. Pending jobs survive
restarts. Operate one worker by default. This SQLite deployment is designed for
a single host.

To run syncs on a schedule, open **Settings → Scheduled bank sync**, enter a
five-field cron expression and IANA time zone, enable the schedule, and save.
For example, `0 3 * * *` in `America/New_York` runs daily at 3 a.m. Eastern
time. In **Profiles & accounts → Accounts & mappings**, turn on **Enable
scheduled sync for this bank** for each participating connection. Both switches
default to off. The worker queues a normal sync for opted-in banks with imports
enabled and skips banks that already have a queued or running job. After
downtime, the worker queues at most one catch-up sync per eligible bank.
Turning off scheduling stops future scheduled jobs from being queued. Manual
and webhook syncs still run, and queued or running jobs can be cancelled in
**Activity & results**.

To pull one bank manually, select its profile in **Profiles & accounts** and
click **Sync now** under that bank in **Accounts & mappings**. Make sure the
bank is enabled. Set **Write behavior** to **Live** and save the profile if you
want the worker to persist the Plaid cursor and deliver updates. The worker
saves the cursor when it stages a pull. **Activity & results** shows delivery
separately. In CSV mode, the worker exports a CSV/JSON pair for Firefly III Data
Importer to process. There is no separate Firefly cursor in the connector.

For a missed export, select a **Recovery start date** on the bank and click
**Replay from date**. Replay uses the date inclusively and is limited to the
transaction history currently available from Plaid. CSV replay keeps the saved
sync position and can regenerate files with the same External IDs. Confirm
duplicate detection in Data Importer before consuming replay files. Direct
Firefly replay checks each eligible transaction by External ID and restores it
if missing, even when the connector previously recorded it as imported. After
restoring missing history, the worker runs normal sync from the saved Plaid
cursor to capture newer updates and removals and advance the bank's cursor.

Under **Accounts & mappings**, set aliases that are unique within the bank
regardless of case. New CSV/JSON pairs and `balance-history.txt` files go under
`<bank export directory>/account_<account ID>_<alias>/`; a blank alias omits
the last part of the folder name. Configure Data Importer to pick up files in
the account subfolders. Each balance history entry includes the cursor hash
and the account alias configured when the entry was recorded. For mapped
accounts with Firefly credentials, it captures the Firefly balance, currency,
and lookup time after the worker delivers transactions or publishes the CSV.
In importer mode, this can precede the import into Firefly. Firefly fields
are blank when the balance is unavailable or the row predates this feature.

By default, the CSV and its matching JSON use the same filename stem, such as
`plaid-2026-12-05-bank-one-Everyday-standard-a1b2c3d4e5f67890.csv` and its `.json`
counterpart. The date is the UTC date the connector first exports the files. The account portion uses the
saved alias when available. Otherwise it uses the last 10 characters of the
Plaid account ID, or the entire ID if it is shorter.

**CSV filename format** and **Direct Firefly tags (one per line)** support
`%DATE%` (UTC batch date), `%TIME%` (UTC batch time), `%CURSOR_HASH%`,
`%IMPORTER_PROFILE%`, `%ACCOUNT_ALIAS%`, `%ACCOUNT_ID%`, `%BANK_KEY%`, and
`%BATCH_ID%`. Filename templates also support `%EXPORT_DATE%` (UTC YYYY-MM-DD)
and `%ACCOUNT_ALIAS_OR_ID_LAST10%`.
An unset account alias falls back to the account ID in templates.
The connector adds the CSV extension when omitted and adds a batch suffix if
the target name already exists. Direct Firefly tags apply to new transactions.
Check **Override cursor hash in exports and tags** to edit the hash. The field
starts with the currently derived hash when no override is saved.

## Notifications

Dashboard alerts and run updates share a notification card. The bell opens
the latest 30 notifications in the current browser tab. You can dismiss entries
individually or clear the list. The list survives reloads and clears on sign-out.
Closing a card leaves its entry in the list.

Open **Profiles & accounts → Notifications** inside a connector profile.
Enable ntfy, Apprise, or both, and choose which live job outcomes to send.
Then **Save profile** and select **Test saved notifications**.

- For ntfy, enter a topic URL such as `https://ntfy.sh/my-topic` and an
  optional access token.
- For Apprise, enter a notify endpoint on an existing Apprise API server.
  Use a saved configuration endpoint such as `http://apprise:8000/notify/my-config`
  or `http://apprise:8000/notify/` with server-side default destinations.
  Fill in both Basic Auth fields if the endpoint requires authentication.

Notifications include the job and run numbers and the sync and delivery outcomes.
Failed jobs notify after retries finish. Jobs that need configuration can notify
immediately. Dry runs and cancellations skip alerts. Delivery is best-effort
and notification failures appear in the worker log and the job's Run log.
Destinations and authentication settings are stored in the encrypted profile
configuration and travel with encrypted configuration and full database
recovery bundles.

## Direct mode profiles

To customize direct delivery, open **Direct Mode Profiles** in **Profile &
Firefly destination**. Add a named profile, select the Plaid sources for the
Firefly fields, and save. With **Firefly API · direct import** selected, assign
the saved profile under **Accounts & mappings** and save the mappings. The
**Built-in mapping** option uses the connector defaults. New custom profiles
require at least one Plaid source for **Description** and **Transaction date**.
The worker tries those sources in order. If a transaction is still missing a
description or valid date, its reference appears in **Account delivery results**
and the batch stays pending. Add a fallback and sync again to retry the batch.
**Notes** adds a labeled line for each populated source in the order shown.
Select **Cached balance at import** under **Notes** to include the account's
cached current balance, currency when available, and the UTC time the worker
retrieved it from Plaid. New transactions for that account share the snapshot
for the run. The line is omitted when Plaid provides no current balance.
**Omit counterparty** leaves the optional withdrawal
destination or deposit source out of the request. Firefly may assign its cash
account for that side.

Enter one tag template per line. For example, `%ACCOUNT_ALIAS%-%TRANSACTION_DATE%`
uses the saved account alias and the Plaid posted date. `%ACCOUNT_NAME%` uses
the mapped Firefly account name or the Plaid account name when available.
`%DATE%`, `%TIME%`, and `%BATCH_ID%` identify the worker batch.
Profile tags are added to any bank-level tags for new writes.
Direct delivery sets the Firefly tag Date to the UTC date when it creates
an import tag. Existing tags keep their saved date.

## History, balances and CSV semantics

From the Compose project directory, view recent worker logs with
`docker compose logs --tail=200 worker` or follow them with
`docker compose logs -f worker`. The run number identifies the attempt.
The admin and webhook roles log `Ready` after opening the database and binding
their listeners. The worker logs its startup, emits a heartbeat about once a
minute when idle, and logs each job’s attempt, Plaid pull, delivery phase,
per-account counts, elapsed time, and scheduled retry. During direct delivery,
it logs the current transaction position when each phase starts and about
every ten seconds as transactions advance. Transaction payloads are available
in the admin view. To confirm that webhooks are reaching the service and imports are
completing, check **Verified webhook receipts** and **Account delivery results**
under **Activity & results**.

If SQLite is missing at `STATE_DB`, the service logs that it is initializing a
new database. On an upgrade, verify the mounted volume if you see this message
and expected existing state. SQLite open, write, integrity, and lock failures
have their own diagnostics. The logs also report listener binding failures and
outbound request failures to Plaid, Firefly, or Authentik using the HTTP status or
network error type. Provider checks happen when an operation uses the service.

The worker logs the failed write or publish step for CSV, importer JSON, and
balance history exports. Look for the operation and OS error name, such as
`EACCES` or `ENOSPC`, when checking the mounted export volume. For direct
Firefly delivery, the logs distinguish connection failures, HTTP errors, and
responses the worker cannot verify. The run number links the failure to
**Account delivery results**. An uncertain Firefly write is checked by external
ID before retrying. The CSV mode worker reports file export status. Check the
Data Importer’s own logs for failures when it consumes those files.

Activity shows the latest 200 rows per category: Link sessions, Item runs,
per-account delivery outcomes, jobs, verified receipts, reconciliation and admin
audit. Times are stored in UTC and displayed using browser local time.
Open a section to see its details. The view reloads activity when you open it.
Use **Refresh activity** to fetch the latest results while keeping your open
sections and unsaved account mapping edits in place.
Bank action and Prepare Link failures appear in the notification card and in **Administrator
audit history**. Use the displayed reference to find the corresponding
entry in `docker compose logs --tail=200 --timestamps admin`. Disconnect
also records successful revocations. If a running job blocks Disconnect, the
message includes its job number. If Plaid cannot confirm revocation, imports
stay paused and the connector keeps the access token so you can retry.
Each activity section scrolls independently when its results exceed the
available space. The **Jobs** list shows running jobs first.
Under **Pull runs**, select a run number to browse the transaction changes Plaid
returned in that run, then expand an entry to see its fields. The worker records
added, modified, and removed entries, including dry runs and replay pulls.
Transaction history is encrypted in SQLite and pruned with the run. Runs created
before transaction capture have no saved list.
Under **Jobs**, select a job number to open its **Run log** and **Delivery by account**.
Account failures include the same diagnostic as the worker log, such as a
Firefly validation error or a failed file export step.
Expand **Transaction details** on a transaction-specific failure to inspect the
Plaid record and, if a write was attempted, the Firefly request body. These
snapshots are encrypted and pruned with their account delivery results.
Use **Run attempt** to open an earlier attempt after a retry. While
a job is queued or running, the detail view refreshes every two seconds.
Use **Cancel job** in the detail view to cancel queued work or request that
the worker stop at its next checkpoint. A request already in flight may finish.
Completed writes and staged batches are kept. A later sync can resume pending work.
Hover over an underlined error code or move keyboard focus to it to see its
meaning and suggested next steps. Keep the run number, request ID, or Link
session ID handy when looking up the matching failure.

- Direct mode records confirmed API imports separately from successful pulls.
- Importer mode writes matching CSV + JSON sidecar pairs and reports
  `exported_awaiting_importer`; no downstream acknowledgement is fabricated.
- Modified/removed previously delivered records are flagged for manual review.
  Acknowledge only after reviewing/correcting Firefly; this does not alter money
  records automatically.
- Routine balances come from cached `/accounts/get`. Successful live runs record
  cached snapshots and balance-history files. They are not bank-guaranteed
  real-time balances. **Live balance** is an explicit, separately billed action
  that can take 30+ seconds; it is not performed on a schedule.

Files and historical transactions contain financial data even if tokens are
encrypted. Restrict storage access. Retention pruning deletes old completed
history and delivered staging batches, preserving active state, pending data
and deduplication ledger. Manage CSV retention separately after Data Importer
has consumed files. Avoid editing generated batch files during delivery.
**Clear transaction history** removes past runs, including pulled transactions,
failed payloads, and progress logs, along with completed jobs and delivered or
cancelled staging data. In-flight runs and pending batches are kept for recovery.
Profiles, bank connections, credentials, sign-in sessions, and export files
are kept.

**Settings** controls the number of automatic retries for temporary job
failures and the initial retry delay. Retries are counted after the first
attempt. The default is seven retries with an initial delay of 15 seconds
plus jitter. The page also sets the default age for manual history pruning
and the time before routine notification cards close.

## Export, backup, restore and password changes

**Export selected profile** includes bank connections and mappings, saved Data
Importer profiles with their CSV layouts, and Direct Mode Profiles. The
dashboard can export these as plaintext or password-encrypted JSON.
Use **Import a selected profile** to open that file or paste its contents.
Choose an existing or new target profile ID and preview the import.
Enable **Import delivery profiles only** to copy definitions while keeping
existing bank connections and other settings.
Encrypted JSON uses AES-256-GCM/PBKDF2 and is compatible
with both local HTML tools. Normal operations need no browser token exposure.
Export files/passwords must be protected; export excludes the Plaid API secret.

The **Database & complete recovery** section adds separate, password-encrypted
recovery bundles. These intentionally include Plaid API credentials, all saved
profiles (including Firefly tokens/importer settings), and bank connections.
The full database option additionally wraps a SQLite snapshot and its encryption
key inside the encrypted payload. These bundles are not the bank-only Link JSON
format used by the standalone tools. Configuration bundles import through the
dashboard or CLI; full database bundles restore offline only. CSV files, the
Authentik client secret, admin password hash, and deployment `.env` are not
included and need their own backup procedures.

Configuration recovery imports are additive and atomic: duplicate IDs reject
the import, imported connections start disabled, and no existing profile is
silently overwritten. Imported Plaid credentials are stored encrypted per
environment and take precedence over environment/Docker-secret credentials on
subsequent calls by every role. Replacing a different Plaid client ID while
existing connections use the current client is rejected. Review settings and
enable imported connections deliberately.

To make a consistent SQLite backup, choose a new protected target path:

```sh
docker compose run --rm --no-deps worker backup --output /config/backups/state-YYYYMMDD.sqlite
```

The dashboard also offers **Download SQLite snapshot**. These snapshots use the
SQLite backup API, including committed WAL state, and remove login/OIDC sessions.
Copy the file to protected backup storage and protect its encryption key
separately. Do not copy a running `.sqlite` file alone and assume WAL is included.
he SQLite snapshot and the snapshot inside a full recovery bundle keep the
`auth_sessions`, `oidc_states` and `login_limits` tables but empty their rows.
Downloading a backup leaves current dashboard sessions active. After restoring
it, the dashboard requires a fresh sign-in because the old browser cookie has
no matching session record. Any in-progress Authentik sign-in must be started
again, and temporary failed-login counters start empty. Saved bank connections,
profiles and sync data are carried in the snapshot. Plaid Link uses the separate
`link_sessions` table, which the snapshot retains.

For portable configuration or a complete database/key/secret bundle:

```sh
docker compose run --rm --no-deps worker export-recovery --kind config --output /config/backups/config-recovery.json
docker compose run --rm --no-deps worker export-recovery --kind database --output /config/backups/full-recovery.json
docker compose run --rm --no-deps worker import-recovery --input /config/backups/config-recovery.json
```

The commands prompt privately for the password; do not pass passwords in shell
arguments. Existing output files are never overwritten. The dashboard can create
the same encrypted bundles. Raw snapshots are limited to supported connector
schemas; they are not arbitrary SQLite imports.

To replace the entire database, stop all roles and old scheduled workers first:

```sh
docker compose stop admin webhook worker
docker compose run --rm --no-deps worker restore --input /config/backups/full-recovery.json --confirm-restore
docker compose up -d admin webhook worker
```

For a raw snapshot from this installation, use the same restore command with the
`.sqlite` input. To migrate a raw snapshot from another encryption key, supply
`--source-key-file /protected/path/to/old-key` within the restore container. A
full encrypted recovery bundle contains its old key securely and does not need
that extra file. The destination still needs its own configured CONNECTOR_KEY.

Restore acquires an exclusive lifecycle lock (normal service/legacy commands hold
shared locks), rejects active processes, verifies integrity/schema/references
and encrypted fields, then re-encrypts records under the destination key. It
retains a consistent `state.sqlite.pre-restore-*.sqlite` safety snapshot, clears
old login/OIDC sessions, and queues interrupted jobs for recovery. Data/key
validation completes before live state is replaced; invalid files/passwords
leave the original database intact. Verify UID 10001 volume permissions and queue
a recovery sync after restart. Raw snapshots retain encrypted fields and require
the correct source key; the system never silently creates a replacement key.

The running dashboard deliberately has no SQLite replacement/upload endpoint.
This avoids invalidating open worker connections during an import. Its restore
panel gives the offline command. Config-only recovery import remains available
online. The current recovery bundle size cap is 256 MiB of SQLite; for larger
databases, plan a separately tested operational migration. The container's
temporary storage limit can require using the CLI/raw backup path sooner.

For an admin password change, generate a new Werkzeug password hash via a private
interactive script/editor, replace only `admin_password_hash` and restart admin.
Never rotate `connector_key` by replacing the file: existing encrypted data
requires deliberate decrypt/re-encrypt migration. Before password recovery,
stop admin and clear the `auth_sessions` table to revoke old active sessions.

## Authentik SSO

This is native OpenID Connect login, not trusted-header/forward-auth login.
Untrusted identity headers never grant access. Profiles remain organizational
records managed by any explicitly authorized administrator; SSO users do not
become individual bank profiles automatically.

1. In Authentik, create an **OAuth2/OpenID Connect confidential provider** and
   application, for example slug `firefly-connector`. Select an RSA signing key
   (RS256), and configure the exact strict redirect URI
   `https://connector.internal.example.com/auth/oidc/callback` using your actual
   `ADMIN_ORIGIN`. This is a private, browser-facing admin route, separate from
   the public Plaid webhook and any Plaid bank OAuth return URL.
2. Set `AUTHENTIK_DISCOVERY_URL` to the application's well-known URL, for example
   `https://auth.example.com/application/o/firefly-connector/.well-known/openid-configuration`.
   The connector reads the exact issuer from that document, including its
   trailing slash and global/per-application issuer mode. You do not need a
   separate `AUTHENTIK_ISSUER`. An optional issuer value can still pin the
   discovered value; mismatches are rejected. Discovery, issuer and endpoints
   must use the same trusted HTTPS Authentik host. The admin container
   must reach discovery, token and JWKS endpoints over trusted HTTPS; the browser
   must reach Authentik and the private callback, using VPN if necessary.
3. Configure `AUTHENTIK_CLIENT_ID` and `AUTHENTIK_CLIENT_SECRET` in your private
   `.env`. Single-quote the secret if it contains dollar signs, spaces or `#`.
   Compose passes this raw secret only to admin, explicitly clearing it in the
   worker and public receiver. A nonempty environment
   secret takes precedence over a secret file. Alternatively leave it empty and
   save the value in `SECRETS_DIR/authentik_client_secret` (default
   `config/secrets/authentik_client_secret`); admin can read it through its
   read-only directory mount. No extra YAML or secret file is needed for the
   environment-variable option.
4. Create/bind a `firefly-admin` group or use a stable subject allowlist. Ensure
   the provider includes the configured `groups` claim in the **ID token** via
   its scope/property mappings; userinfo-only groups are not sufficient. Also
   restrict application access in Authentik with its application policies.
5. Set these deployment values:

   ```text
   ADMIN_AUTH_MODE=authentik
   AUTHENTIK_DISCOVERY_URL=https://auth.example.com/application/o/firefly-connector/.well-known/openid-configuration
   AUTHENTIK_CLIENT_ID=replace-me
   AUTHENTIK_CLIENT_SECRET='replace-me'
   AUTHENTIK_ADMIN_GROUPS=firefly-admin
   AUTHENTIK_GROUPS_CLAIM=groups
   # Optional comma-separated exact subject IDs, not email addresses:
   AUTHENTIK_ADMIN_SUBJECTS=
   ```

6. Save `.env` and recreate admin with the same Compose file:

   ```sh
   docker compose up -d --build
   ```

   `ADMIN_AUTH_MODE=local` preserves password login; `both` explicitly enables
   local fallback plus SSO. `authentik` disables password login and rejects old
   local sessions. SSO-only mode does not require or read a local password hash;
   `local` and `both` require `SECRETS_DIR/admin_password_hash`. Add the optional
   Authentik secret file only if you are not setting its value in `.env`, with
   the container read permissions above.

The connector uses authorization code flow, S256 PKCE, single-use server-side
state bound to a secure browser cookie, and nonce checks. ID tokens must match
the configured issuer/client, valid RSA signature, expiry, authorized party and
admin group/subject policy. A valid Authentik identity without the configured
admin authorization is rejected. ID/access/refresh tokens are not retained in
cookies or DB. App sessions expire at the earlier of ID-token expiry or one hour,
so policy changes are rechecked on the next login.

Sign out revokes the connector session; it does not globally sign out of
Authentik or other applications. The public webhook app has no SSO routes and
continues to accept only verified Plaid messages. Keep callback query strings
and tokens out of proxy access logs (the private nginx sample disables them).
Real-provider testing remains necessary after configuring your Authentik issuer.

References: [Authentik OAuth/OIDC provider](https://docs.goauthentik.io/add-secure-apps/providers/oauth2/),
[PyJWT validation](https://pyjwt.readthedocs.io/en/latest/api.html).

## Validation

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
node tests/test_link_export.js
```

Optional actual-browser smoke test: install Playwright in a development runtime
and use installed Edge, then run `python tests/browser_service.py`. It uses
synthetic Plaid Link responses and real loopback services. No test requires
real bank credentials. Live Sandbox Link, Production approvals, public HTTPS
routing and webhook delivery must still be tested in your deployment.
`python tests/browser_sso.py` additionally exercises a real local HTTPS browser
redirect/callback with a signed synthetic OIDC provider. It does not establish
connectivity or policies for your actual Authentik installation.
