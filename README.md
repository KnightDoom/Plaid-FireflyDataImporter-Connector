# Plaid → Firefly III sync

This repository contains a small, scheduled Python worker that downloads
posted transactions from Plaid and imports them into Firefly III. It supports
two destinations:

- `direct` (default): create transactions through the Firefly III API.
- `importer`: render bank/account-specific CSV profiles and write them to
  bank-specific directories for Firefly III Data Importer to consume.

The image also supports a private administrator dashboard, a separate public
signature-verified Plaid webhook receiver, and a durable background worker.
Use [the service setup guide](docs/service.md) and `compose.yaml` for
that deployment. The legacy one-shot workflow below remains supported; do not
run it concurrently with service workers against the same database.
The dashboard includes SQLite/recovery exports and encrypted profile/Plaid-secret
transfer. Offline restore protects active workers. Optional Authentik OIDC SSO
is selected with `ADMIN_AUTH_MODE` in the same `.env`; no override file is needed.

The [Flux app-template reference](docs/kubernetes-reference/README.md) shows a
Kubernetes deployment with the same private admin, public webhook and worker
roles. Copy and tailor it in your private cluster repository; the root Compose
deployment remains the local deployment example.

## Safety model

- Plaid `/transactions/sync` cursors are persisted in SQLite.
- State is stored at `/config/state.sqlite` by default.
- `/tmp` is the only temporary-write location inside the container.
- The image runs as non-root UID/GID `10001`.
- The worker defaults to `DRY_RUN=true`; set it to `false` only after checking
  the sandbox results.
- Pending transactions are skipped, and modified/removed imported transactions
  are flagged for manual reconciliation.
- After each pull, the worker records a UTC-timestamped snapshot of each Plaid
  account's current, available, and limit balances in the `balance_snapshots`
  table in `STATE_DB`. Set `RECORD_ACCOUNT_BALANCES=false` to disable the
  additional Plaid balance request. When `IMPORTER_DESTINATIONS_JSON` is
  configured, it also writes one `Balance History/account-<account-id>.txt`
  CSV file per account under each bank's destination directory.
- Generated CSV files contain transaction data and should be treated as
  sensitive; share the output directory only with the intended importer.
- Plaid access tokens, mappings, importer profiles, and Firefly credentials
  belong in runtime environment variables or a secret manager, never in Git.

## Local tests

```sh
python -m pip install -r requirements.txt
python -m unittest discover --start-directory tests --verbose
```

## Build and run with Docker Compose

There is one root `.env.example` and one `compose.yaml`. Copy the example, fill
in deployment settings, and bootstrap secret files as described in the
[service setup guide](docs/service.md). Then start the default services:

```sh
cp .env.example .env
docker compose build
docker compose up -d
```

The services use named volumes mounted at `/config` and `/exports`, so
normal rootless Docker users do not need to prepare host directories or grant
root permissions. The volumes contain SQLite sync state and generated CSV
files. The container is read-only apart from those volumes and the 64 MiB
`/tmp` tmpfs.

Compose has three running containers: the private admin endpoint, the public
webhook upstream, and a worker sidecar with no published port. Migration,
backup, recovery, offline restore and legacy one-shot sync are actions in the
worker image's terminal menu:

```sh
docker compose run --rm --no-deps worker console
```

The dashboard also offers online exports and configuration imports. Stop all
running roles before using the menu's restore or legacy sync actions. The
legacy action needs the raw `PLAID_SECRET` and `FIREFLY_TOKEN` in `.env`.

For host folders instead of named volumes, set `CONFIG_STORAGE=./config/data`
and `EXPORT_STORAGE=./exports` in `.env`; ensure both directories are writable
by UID/GID `10001`. `SECRETS_DIR` selects the private host secret folder. The
`./exports` directory can be mounted into the
Firefly III Data Importer container as its import source.

## Legacy one-shot configuration

The required direct-mode variables are `PLAID_CLIENT_ID`, `PLAID_SECRET`,
`PLAID_ITEMS_JSON`, `FIREFLY_URL`, and `FIREFLY_TOKEN`. `PLAID_ITEMS_JSON`
contains one or more existing Plaid Item access tokens and explicit mappings
from Plaid account IDs to Firefly account IDs. Use `PLAID_ENV=sandbox` while
testing.

Importer mode additionally requires `IMPORTER_DESTINATIONS_JSON` and a
complete `IMPORTER_PROFILES_JSON` mapping. The destination mapping uses the
Plaid Item `key` as the bank key and maps it to an absolute writable directory
inside the container. For example:

```text
IMPORTER_DESTINATIONS_JSON={"bank-one":"/exports/bank-one"}
```

Each mapped account selects a CSV profile through `importer_profile`. Profiles
must contain the exported Data Importer `importer_config` JSON and exactly one
CSV `external_id` column; they can differ for every bank and account type. Each
sync batch is written as a matching deterministic CSV/JSON pair under the
configured bank directory; no `/autoupload` request is made. The JSON sidecar
is required by Data Importer's local-directory importer unless a shared
`_fallback.json` is configured there.
For automatic ingestion, mount the same host directory into this container and
the Firefly III Data Importer container.

To inspect the balance history in a bind-mounted state database, query it with
SQLite, for example:

```sh
sqlite3 ./config/state.sqlite \
  'SELECT pulled_at, item_key, account_id, account_alias, current_balance, available_balance, currency_code, firefly_balance, firefly_currency_code, firefly_balance_fetched_at, account_type, account_subtype FROM balance_snapshots ORDER BY pulled_at;'
```

The `Balance` column records Plaid's current balance at pull time. If a pull
contains several transactions, they share that pull's snapshot; the worker
does not claim an exact historical balance after each individual transaction.

Each balance-history text file contains:

```text
Pull Time,Balance,Currency Code,Account Type,Account Subtype,New Transactions,Account Alias,Firefly Balance,Firefly Currency Code,Firefly Balance Fetched At
2026-11-16T03:00:00Z,1234.56,CAD,credit,credit card,3,Everyday,1200.00,CAD,2026-11-16T03:00:01Z
```

`Account Type` and `Account Subtype` come from Plaid. `New Transactions` counts
new posted transactions selected for import during that pull for the account.
The Firefly balance is captured from the mapped account during the same run.
The entry retains the alias configured when it was recorded.
Pending, ignored, date-filtered, and already-seen transactions are not counted.

See [`.env.example`](.env.example) for a non-secret template. Do not commit
`.env`, access tokens, personal access tokens, importer secrets, or raw account
mappings.

To generate the consolidated `.env` interactively without running a webserver, open
[`tools/env-config-generator.html`](tools/env-config-generator.html) directly
in a browser. Fill in the service settings and, if needed, enable the optional
legacy bank/account mappings and importer profiles. Click **Generate .env**
and copy the result into `.env`. The page runs locally; optional account lookups
make requests to the configured Firefly URL or local Plaid lookup proxy.
For the Flux example, the same page can generate its ConfigMap and two sops
Secret templates; see the [Kubernetes reference](docs/kubernetes-reference/README.md).

## GHCR publishing

The workflow in
[`.github/workflows/plaid-firefly-image.yaml`](.github/workflows/plaid-firefly-image.yaml)
runs unit tests and builds the lean image from the repository root. Pull
requests build without publishing. A push to `main`, a manual run, or the
weekly scheduled run creates a UTC ISO-calendar Git tag and publishes to:

```text
ghcr.io/<owner>/<repository>
```

Release versions use `YYYY.WW.D`, where `WW` is the ISO week and `D` is the ISO
weekday (`1` through `7`). If another release already exists on that same day,
the workflow appends `.1`, `.2`, and so on. For example: `2026.46.3`, then
`2026.46.3.1`.

Published images receive both the calendar version and an immutable
`sha-<commit>` tag. Release builds also update `latest`; pin the SHA tag or
digest in scheduled deployments when reproducibility matters.
After the image is published, the workflow creates a GitHub release at
`/releases/tag/<version>`. Its notes include a copyable
`docker pull ghcr.io/<owner>/<repository>:<version>@sha256:<digest>` command
using the digest of the published multi-platform image.

## Deployment scope

The service includes private Plaid Link onboarding, token exchange, account
mapping, webhook processing, durable background sync and recovery tools. The
Flux HelmRelease under `docs/kubernetes-reference/` is an example for a private
cluster repository; it still needs site-specific image, ingress, TLS, storage,
Authentik and secret configuration before deployment. The original one-shot
worker remains available for offline legacy use.
