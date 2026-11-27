# Plaid bank-linking setup tool

## Goal

Add a new HTML in tools to launch Link and obtain connection information for the
existing Firefly importer. Workflow: wf_e55014bd21757d6e.

## Scope

- User confirmed transactions and balances, no verification, no money movement;
  US/Canada scope and local server/file names confirmed in chat.
- Transactions in `products`; cached balances via `/accounts/get`. Balance is
  not a products entry (SELECT-001, BAL-001, BAL-008, CONV-001).
- No Auth, Identity, Investments, Liabilities or paid refresh add-ons requested;
  excluded to match the user's explicit transaction/balance scope.
- HTML/JavaScript plus Python standard-library Windows localhost server.
- Sandbox first; real-bank testing is not yet verified. Canada API configuration
  checked against official Link and customization docs; Europe/UK out of scope.
- Existing scheduled worker is unchanged. This setup tool does not fetch
  transactions, advance cursors, add polling, or implement webhook delivery.

## Human tasks

| Task | Why it matters | Where | State |
|---|---|---|---|
| Provide Sandbox keys privately in local .env | Link needs backend credentials; Plaid CLI unavailable | https://dashboard.plaid.com/developers/keys | needs_human |
| Verify use case and matching country/language customization | Customization name alone does not prove DTM complete | https://dashboard.plaid.com/ | cannot_verify |
| Register exact OAuth URI in the tested environment | Dashboard redirect list is empty | https://dashboard.plaid.com/ | needs_human |
| Verify company/security/institution prerequisites before live launch | Not exposed by MCP | https://dashboard.plaid.com/ | cannot_verify |
| Production Transactions/Balance access, US and CA | Both environments and both country grants returned by MCP | https://dashboard.plaid.com/ | verified |
| Dashboard webhook configuration / Android names | Local web setup utility has no webhook-dependent work or Android SDK | https://dashboard.plaid.com/ | not_applicable |

## Implementation checklist

- [x] Create Link tokens server-side, transactions only, configurable history,
  customization and redirect URI (GUIDE-001/004/010, TXN-009, WEB-010).
- [x] Exchange immediately on backend; DPAPI encrypted vault before account fetch;
  no access token in normal connection HTTP responses (GUIDE-002/015, WEB-002, DATA-001).
- [x] Profile ownership, global bank-key uniqueness, institution duplicate guard,
  update mode, remove Item, account metadata and explicit worker export
  (ITEM-001/003/005/011, DATA-005).
- [x] Same-origin cookie/CSRF/Host protections; no raw request or OAuth URL logs.
- [x] Preinitialize before user opens Link; OAuth resume with same token;
  diagnostic session IDs, exit/error handling and retry-save action
  (WEB-001/003/004/011, OAUTH-002/003/004/005).
- [x] Local Windows administration utility; not an authenticated multiuser app.
- [x] Explicit export exception: user subsequently requested copy/paste JSON and
  encrypted JSON. Authenticated /api/export-json returns profile-scoped tokens
  and metadata for deliberate local export. Shared browser helper encrypts with
  AES-256-GCM, PBKDF2-SHA256/310000, fresh 16-byte salt and 12-byte IV; import
  decrypts locally. Normal responses still omit tokens. Vault remains encrypted.

## Decisions made

- User requested self-contained HTML tools: export encryption/import helper is
  embedded in both HTML files. The JavaScript tests assert both copies match;
  the separate helper file and its server route were removed.
- User confirmed `tools/plaid-link.html`, localhost Python backend, US/CA,
  transactions/balances, no payments/verification (GUIDE-020).
- Windows DPAPI avoids adding packages or storing an encryption key next to
  the vault. The local-only backend is Windows-specific; HTML is browser-native.
- Existing .env-based connector needs a deliberate plaintext worker export.
  User additionally authorized local browser JSON copying/download and password
  encryption; that supersedes the default no-browser-token guidance specifically
  for export/import. API keys never enter the export. Never print credentials.
- No new sync endpoint: first worker run imports history using existing state;
  this tool must not advance a cursor without importing data (TXN-002).
- No live balance refresh here; existing worker's balance schedule is outside
  this change. A separate worker freshness/webhook audit remains future work.

## How to test

Run `python -m unittest discover -s tests -p test_plaid_link_tool.py -v` on Windows.
Tests mock Plaid but exercise real Windows encryption and real HTTP boundaries.
Run the server as documented in tools/README.md, link Sandbox First Platypus Bank
with user_good/pass_good, map accounts and export. Confirm the local snippet is
accepted by the existing environment generator. Test another profile with
multiple accounts, ignored accounts and null balances. Test update mode and
Platypus OAuth Bank after registering the Sandbox return URI.

## Acceptance

- Eight local tests pass on Windows with real DPAPI and a real HTTP test server;
  Plaid responses are mocked. JavaScript syntax and `git diff --check` pass.
- MCP acceptance round 0: FAIL, four unresolved items: CHECK-007 (redirect URI
  not registered), CHECK-008 (live Sandbox Link untested), CHECK-009 (human tasks
  remain), CHECK-012 (interactive browser/OAuth journeys unverified).
- CHECK-001/002/003/004/011/013/015 passed with mocked two-persona flow,
  encrypted storage and HTTP evidence. CHECK-005/006/010/014 not applicable to
  this bounded setup utility. No production-readiness claim.
- Existing worker test suite requires a newer Python than the locally installed
  Python 3.6; it was not run. New standalone utility/tests work with this Python.
- JSON export update: `node tests/test_link_export.js` passes normalization,
  encryption round trip, wrong-password/tamper rejection, large-file handling,
  and execution of the configurator's actual import handler with DOM stubs.
  Installed Node 13 uses a native Node crypto adapter for Web Crypto tests;
  browser-interactive validation remains unperformed.

## Maintenance

Consult Plaid MCP build_guidance before modifying Plaid code, then rerun
build_check_acceptance. Verdicts apply only to the code checked (GUIDE-014).

## Open questions

None for implementation. Live Sandbox and OAuth verification remain unperformed.
