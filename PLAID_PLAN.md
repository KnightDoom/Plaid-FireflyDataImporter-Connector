# Private admin dashboard and public Plaid webhook: implementation plan

## Goal and status

Upgrade the connector into an administrator-managed service for profiles, bank
connections, account mappings, connection history, and per-account pull/import
outcomes. The dashboard stays private; only the Plaid webhook receiver is
exposed to the internet.

This is an implementation plan, not an implemented service. The Docker image
currently remains a one-shot worker. No deployment/runtime settings changed in
this planning update. Existing local tools remain available during migration;
their implementation history is preserved in
[docs/plaid-link-tool-plan.md](docs/plaid-link-tool-plan.md). Earlier workflow
wf_e55014bd21757d6e covered those tools, not this new service.

## Confirmed scope

- One authenticated administrator manages every profile, bank, account and
  Firefly destination. Profiles are organizational records, not separate logins.
- Transactions and balances, initially US/Canada. No payments, identity/income
  verification, investments or liabilities.
- The administrator initiates Link and renewal. Account holders still complete
  the bank's required authentication and consent.
- Preserve direct Firefly API and Data Importer CSV/JSON modes, existing state,
  and JSON/password-encrypted JSON migration/import/export capabilities.

## Architecture and exposure

One Linux Docker image provides independently selectable service roles. Compose
runs separate containers from that image, keeping one process role per service.

| Role | Network exposure | Responsibility |
|---|---|---|
| Admin web service | Private LAN/VPN only | Login, profiles, Link APIs, mappings, history and manual actions |
| Webhook receiver | Public HTTPS through reverse proxy; webhook POST route only | Authenticate Plaid notifications and enqueue work |
| Worker | No published listener | Initial sync, queued jobs, retries and Firefly delivery |
| SQLite/export volumes | Internal containers only | Durable configuration, encrypted secrets, jobs, cursors and history |

Keep the existing one-shot worker command for compatibility and recovery.
Proposed public route: `POST /webhooks/plaid`; finalize endpoint names during
implementation. The receiver is a separate application/listener: no dashboard,
login, Link APIs, exports, static files, debug pages or API documentation on it.
Health endpoints stay private. The reverse proxy rejects other paths/methods.

Bind the dashboard to an explicitly configured private address or loopback
behind VPN/private reverse proxy, never default host-wide port publication.
Use HTTPS for admin sessions. Enforce size/time/rate limits on public requests.

**The webhook receives Plaid events, not bank callbacks.** The internet listener
can receive untrusted requests, but accepts work only after cryptographic Plaid
verification. IP restrictions may supplement signature verification, not replace
it. Server egress goes to fixed Plaid API hosts and configured Firefly targets;
never follow URLs supplied in webhook payloads or JWT headers. Bank sign-in
happens through Plaid Link and the account holder's browser.

## Connection lifecycle and OAuth

1. Admin creates/selects a profile and starts adding a bank.
2. Backend creates a Link token with an opaque profile ID, required
   `transactions`, and the public webhook URL. Balance is not a Link product.
3. Browser opens Link; account holder authorizes with the institution.
4. Backend exchanges the public token, encrypts/persists the access token, Item
   ownership and institution ID, then fetches account metadata and queues sync.
5. Admin maps accounts/destinations or ignores them. Unmapped accounts show
   awaiting configuration and are not silently imported.
6. Connection/consent errors prompt Link update mode on the existing Item rather
   than creating duplicate subscriptions. Record Link session outcomes safely.
7. Disconnect calls `/item/remove`, cancels future work, removes the active
   credential and retains redacted audit history.

Desktop browser popup OAuth is the initial supported workflow and does not
universally require an app redirect URI. If a redirect workflow is needed, use
an exact registered HTTPS return URI reachable by the browser on LAN/VPN and
test it against target institutions. Never use the public webhook as an OAuth
return page or automatically expose the admin interface for another platform.
Mobile embedded webviews and external client self-service are outside phase one.

Check for duplicate profile/institution connections before exchange, allowing a
deliberate exception for genuinely separate bank logins. Preserve stable worker
keys during migration so cursors and import deduplication remain intact.

## Webhook verification and durable processing

- Require case-insensitive `Plaid-Verification`; verify ES256 using a maintained
  JWT library. Fetch JWKs by `kid` only through Plaid's fixed
  `/webhook_verification_key/get` API; cache with expiry and rotation handling.
- Validate issuance time, rejecting messages older than five minutes or
  implausibly future-dated. Compare the signed SHA-256 with the original request
  bytes using constant-time comparison; never hash reserialized JSON.
- Validate the verified event and route by `(environment, item_id)` to its
  profile. Unknown/disconnected Items cannot create profiles or trigger imports.
- Persist verified receipt/job state before returning 2xx, within Plaid's
  response deadline. Storage failures return retryable errors; slow product
  calls run in the worker, not the HTTP handler.
- Coalesce jobs per Item and handle duplicates, replay and out-of-order events.
  Notifications trigger API retrieval of current state, not direct transaction
  imports or blind overwriting of newer connection status.
- Handle `SYNC_UPDATES_AVAILABLE` and relevant Item errors, consent warnings,
  revocation and login repair. Keep minimal safe receipt diagnostics.
- Pass the receiver URL in `/link/token/create`; migrate existing Items via
  `/item/webhook/update`. Item/product webhooks differ from Dashboard-configured
  webhook subscriptions; an empty Dashboard list does not establish Item state.

## State, secrets and administration

Extend SQLite with migrations for profiles/destinations, connections, accounts
and mappings, Link session summaries, verified webhook receipts, durable jobs,
leases, run/account outcomes, delivery ledger and administrator audit history.
Keep user profiles distinct from CSV importer profiles.

Persist UTC timestamps and safe request/session IDs. Never store bank passwords,
public tokens, raw Link events or secrets in logs/history. Store history
retention settings and label displayed timezones explicitly.

Use Linux-compatible authenticated encryption from a maintained library. Supply
the master key separately through Docker secrets or equivalent, not inside the
image or beside the database. Windows DPAPI remains a local-tool format; import
existing configuration/portable JSON through the private authenticated service.
Preserve existing keys, cursors and ledger. Back up and restore the database and
encryption key through separately protected procedures.

Use SQLite WAL on a local persistent volume, short transactions, atomic queue
claims and expiring per-Item leases. Never hold database writes open during
network requests. Do not run replicas over SQLite on shared network storage.

Provide one admin account with secure password hashing, explicit bootstrap,
expiring sessions, secure HttpOnly cookies, CSRF protection and login rate limits.
Normal APIs keep tokens server-side; sensitive JSON export requires explicit
admin action and retains the user's requested password-encryption option.
Deployment secrets remain in environment/secret storage; after migration the
database becomes authoritative for admin-managed profiles and connections.

Preserve Python 3.12, non-root execution, read-only root filesystem, dropped
capabilities, dedicated writable volumes and graceful shutdown. Select/pin the
web framework, JWT/crypto libraries and test tooling during implementation.

## Sync, delivery and history

- Initial sync after linking, then webhook-driven updates. Manual sync and
  bounded recovery reconciliation cover missed notifications without replacing
  webhooks with an unbounded polling loop.
- Fetch all `/transactions/sync` pages, restarting from the original cursor on
  pagination mutation. Atomically persist staged changes and the final cursor;
  a retryable outbox/ledger delivers downstream so failures cannot lose updates.
- Serialize work per Item, use bounded backoff/jitter, and recover jobs after
  restarts. Show retryable failures separately from required admin action.
- Record trigger, timestamps, duration, account results, added/modified/removed
  counts, ignored/pending counts, delivery results and safe error/request IDs.
  A successful Item pull does not imply successful delivery for every account.
- Current worker modified/removed records require manual reconciliation. Audit
  this behavior and provide a visible reconciliation queue; do not imply that
  these changes already update/delete Firefly records automatically.
- **Direct mode:** distinguish Plaid pull success from confirmed Firefly API
  delivery. **Importer mode:** report CSV/JSON as exported/awaiting confirmation,
  not imported, unless downstream acknowledgement is actually integrated.
- Use cached `/accounts/get` balances for routine display. Offer explicit manual
  live balance refresh with billing/latency notice. Revise the existing worker's
  scheduled live-balance calls as part of migration.

## Implementation phases

1. **State and migration:** schemas, Linux encryption, admin authentication,
   import/export, stable-key migration and backup/restore.
2. **Private dashboard:** profiles/destinations/accounts, Link/update/remove,
   session history, statuses and initial-sync jobs.
3. **Public receiver:** isolated listener, signature/hash/time checks, durable
   jobs, Item event handling and webhook URL migration.
4. **Worker/history:** leases, staging/outbox, per-account pull/delivery history,
   retries, reconciliation and balance behavior.
5. **Packaging/acceptance:** Compose roles, proxy examples, operations docs and
   actual Sandbox end-to-end verification before any Production-readiness claim.

Test authentication/CSRF, public-path isolation, invalid/expired signatures,
body tampering, key rotation, duplicates/reordered events, unknown Items,
restart/outage recovery, concurrent manual/webhook jobs, profile isolation,
state migration, encrypted backup/restore and destination failures. Exercise two
different Sandbox personas plus initial link/update/disconnect. Verify deployed
public routing cannot expose admin APIs, configuration, credentials or history.

## Deployment tasks and open inputs

- Choose the public webhook hostname and HTTPS reverse proxy; choose the private
  admin bind address/hostname and VPN access. Only the receiver is public.
- Supply Plaid credentials, encryption key and admin bootstrap secret privately.
- Re-read Dashboard product/country/environment access and verify current DTM,
  customization and institution prerequisites before rollout. Earlier MCP
  US/CA product evidence is historical, not fresh deployment verification.
- Configure Item webhook URLs and test signed delivery in Sandbox.
- Register an exact HTTPS redirect URI only if the chosen OAuth flow needs it;
  absent redirects do not automatically block desktop popup OAuth.

Hostnames and credentials are deployment inputs, not blockers for implementing
the agreed architecture. No public deployment is authorized by this plan alone.
No new-service acceptance has been performed; historical tool tests do not
establish dashboard/webhook correctness.

## References and maintenance

- [Plaid OAuth guide](https://plaid.com/docs/link/oauth/)
- [Webhook verification](https://plaid.com/docs/api/webhooks/webhook-verification/)
- [Webhook configuration](https://plaid.com/docs/api/webhooks/)
- [Transactions](https://plaid.com/docs/transactions/)

Relevant MCP guidance: GUIDE-001/002/004/014, DATA-001/005/007,
WEB-001/002/003/004, ITEM-001/003/005/011, WEBHOOK-001 through WEBHOOK-007,
TXN-001/002/003/004/007/008, BAL-001/002/008 and TASK-001/002/003/007.
Consult current guidance before Plaid code changes and rerun acceptance for the
exact implementation tested. This document supersedes the local-tool plan as
the current product direction.
