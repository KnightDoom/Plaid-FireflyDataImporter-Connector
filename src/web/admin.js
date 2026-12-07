"use strict";
const $ = id => document.getElementById(id);
const hoverHelp = $("hover-help");
const helpSelector = "[aria-description]";
let helpTrigger = null, helpTimeout;

function hideHelp() {
  clearTimeout(helpTimeout);
  hoverHelp.hidden = true;
  helpTrigger = null;
}

function showHelp(trigger) {
  clearTimeout(helpTimeout);
  if (helpTrigger === trigger) return;
  helpTrigger = trigger;
  hoverHelp.textContent = trigger.getAttribute("aria-description");
  hoverHelp.hidden = false;
  positionHelp();
}

function positionHelp() {
  if (!helpTrigger) return;
  const target = helpTrigger.getBoundingClientRect();
  if (!target.width || target.bottom <= 0 || target.top >= window.innerHeight) {
    hideHelp();
    return;
  }
  const tip = hoverHelp.getBoundingClientRect();
  const margin = 8, gap = 4;
  const left = target.left + (target.width - tip.width) / 2;
  const top = target.bottom + gap + tip.height + margin <= window.innerHeight
    ? target.bottom + gap : target.top - tip.height - gap;
  hoverHelp.style.left = `${Math.max(margin, Math.min(left, window.innerWidth - tip.width - margin))}px`;
  hoverHelp.style.top = `${Math.max(margin, top)}px`;
}

document.addEventListener("pointerover", event => {
  if (event.pointerType === "touch") return;
  const trigger = event.target.closest(helpSelector);
  if (trigger && !trigger.contains(event.relatedTarget)) showHelp(trigger);
  if (hoverHelp.contains(event.target)) clearTimeout(helpTimeout);
});
document.addEventListener("pointerout", event => {
  if (!helpTrigger || helpTrigger.matches(":focus-visible")) return;
  const within = node => helpTrigger.contains(node) || hoverHelp.contains(node);
  if (within(event.target) && !within(event.relatedTarget)) helpTimeout = setTimeout(hideHelp, 120);
});
document.addEventListener("focusin", event => {
  if (event.target.matches(`${helpSelector}:focus-visible`)) showHelp(event.target);
});
document.addEventListener("focusout", event => {
  if (event.target === helpTrigger && !helpTrigger.matches(":hover") && !hoverHelp.matches(":hover")) hideHelp();
});
document.addEventListener("keydown", event => { if (event.key === "Escape") hideHelp(); });
document.addEventListener("click", hideHelp, true);
window.addEventListener("scroll", positionHelp, true);
window.addEventListener("resize", positionHelp);

const escape = value => String(value == null ? "" : value).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

let formFieldSequence = 0;
function identifyFormFields(container, section) {
  for (const field of container.querySelectorAll("input, select, textarea")) {
    if (!field.id && !field.name) field.id = `${section}-field-${++formFieldSequence}`;
  }
}
const errorHelp = {
  CONNECTION_DISABLED: "Sync is paused for this bank. Enable imports and save its mappings before retrying.",
  ENVIRONMENT_MISMATCH: "The bank connection and service use different Plaid environments. Check that the installation and connection are both Sandbox or both Production.",
  MAPPING_REQUIRED: "An account is unmapped or its destination settings are incomplete. Map each account or mark it ignored, then save the mappings. Check the importer profile or Firefly settings for mapped accounts.",
  PROFILE_INCOMPLETE: "Delivery settings are missing or invalid. Check the assigned delivery profile and the CSV export or Firefly connection settings.",
  DIRECT_DESCRIPTION_MISSING: "None of the selected Plaid sources supplied a description. Review the transaction and add a fallback source in its Direct Mode Profile, then sync again.",
  DIRECT_DATE_MISSING: "None of the selected Plaid sources supplied a valid date. Review the transaction and add a fallback source in its Direct Mode Profile, then sync again.",
  DELIVERY_FAILED: "Open the matching job in Activity & results and select this run attempt. Any recorded failure reason appears in Run log and, for account failures, under Delivery by account.",
  LOCAL_PROCESSING_ERROR: "The worker hit an internal error during the sync. Check its container logs for the matching run and verify the SQLite and export volumes.",
  PLAID_UNAVAILABLE: "The connector could not complete the Plaid request. Check worker or admin logs for a network or TLS error, and check Plaid’s service status if it persists.",
  PLAID_ERROR: "Plaid returned an API error without a specific code. Check the request ID and service logs for more detail.",
  ITEM_ERROR: "Plaid reported a problem with this bank connection without a specific code. Check the connection and recent runs for more detail.",
  PAGINATION_MUTATION: "The bank’s transaction data changed while Plaid was paging through it, and the worker’s pagination retries were exhausted. Let the scheduled retry run or try Sync now again later.",
  TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION: "Plaid received new data during a paginated pull. Let the worker retry from the last saved cursor.",
  ITEM_LOGIN_REQUIRED: "The bank requires a fresh login or consent. Use Renew authorization on the existing connection, complete Plaid Link, then run Sync now.",
  needs_reauthorization: "The bank connection needs fresh credentials or consent. Use Renew authorization on the existing connection and complete Plaid Link.",
  ACCESS_NOT_GRANTED: "The bank’s consent flow did not grant a required permission. Use Renew authorization and approve the requested account and transaction access.",
  ADDITIONAL_CONSENT_REQUIRED: "This request requires a data scope the account holder has not granted. Renew authorization and review the consent options in Link.",
  USER_PERMISSION_REVOKED: "The account holder revoked Plaid’s permission. Ask them to restore consent through the bank authorization flow if they want to resume syncing.",
  INVALID_ACCESS_TOKEN: "Plaid rejected the saved token. Check that the connection and configured Plaid credentials belong to the same environment and Plaid account.",
  INVALID_API_KEYS: "Plaid rejected the configured API credentials. Check the server’s Plaid client ID and secret for the selected environment.",
  UNAUTHORIZED_ENVIRONMENT: "The configured Plaid credentials do not have access to this environment. Check the environment and authorized access in Plaid Dashboard.",
  INVALID_LINK_TOKEN: "The prepared Link token is invalid or expired. Prepare a fresh Link session and open it again.",
  INVALID_PUBLIC_TOKEN: "Plaid rejected the short-lived token from Link. Prepare a fresh Link session if the result can no longer be saved.",
  INVALID_CREDENTIALS: "The institution rejected the bank login. Verify the login on the bank’s website and try again through Link.",
  PASSWORD_RESET_REQUIRED: "The bank requires a password reset. Complete it on the bank’s website, then retry the authorization.",
  USER_SETUP_REQUIRED: "The bank requires an account setup step. Sign in to the bank directly and complete any prompts before retrying Link.",
  USER_INPUT_TIMEOUT: "Link timed out waiting for a response. Prepare a new session and complete any bank verification prompts.",
  ITEM_LOCKED: "The institution has locked online access for this account. Follow the bank’s instructions to unlock it, then renew authorization.",
  ITEM_NOT_FOUND: "Plaid could not find this connection. Verify the saved connection and the selected Plaid environment before linking again.",
  PRODUCT_NOT_READY: "Plaid is still preparing the requested data. Wait for the initial update or the next scheduled retry.",
  PRODUCT_NOT_ENABLED: "The requested Plaid product is unavailable for this connection. Check the product settings and granted consent in Plaid Dashboard.",
  PRODUCTS_NOT_SUPPORTED: "The bank or this connection does not support the requested Plaid product. Check the institution’s product support in Plaid Dashboard.",
  INVALID_PRODUCT: "The requested product is invalid or unavailable to the configured Plaid client. Check product access in Plaid Dashboard.",
  INSTITUTION_DOWN: "Plaid cannot reach the bank because of an outage or maintenance. Check the institution’s status and retry later.",
  INSTITUTION_NOT_RESPONDING: "The bank did not respond to Plaid in time. Check its service status and retry later.",
  INSTITUTION_NO_LONGER_SUPPORTED: "Plaid no longer supports this bank connection. Check the institution’s current support in Plaid Dashboard.",
  INTERNAL_SERVER_ERROR: "Plaid or the institution returned a server error. Let the retry run and use the request ID if you need to investigate a persistent failure.",
  RATE_LIMIT_EXCEEDED: "Plaid throttled the request. Let the scheduled retry run and space out manual sync requests.",
  ERROR: "This receipt is a Plaid Item error notification. Check the related Pull runs and Jobs for the specific failure code.",
  "HTTP 400": "The service rejected the request as invalid. Check the submitted fields and the service’s logs for the validation detail.",
  "HTTP 401": "The service rejected the credentials. Check the token or sign in again if your admin session expired.",
  "HTTP 403": "The service denied access. Check the account’s permissions and confirm the request is reaching the correct service.",
  "HTTP 404": "The requested endpoint or record was missing. Check the configured URL and reverse-proxy routes.",
  "HTTP 409": "The request conflicted with current server state. Refresh the dashboard and check for running jobs or duplicate configuration.",
  "HTTP 422": "The service could read the request but rejected its values. Check account mappings and the destination service’s validation logs.",
  "HTTP 429": "The service rejected requests sent too quickly. Wait before retrying and avoid repeatedly starting manual syncs.",
  "HTTP 500": "The destination reported an internal error. Check its logs for the matching request.",
  "HTTP 502": "The service could not get a valid response from its upstream. Check the configured URL, proxy logs and connectivity.",
  "HTTP 503": "The service was temporarily unavailable. Check readiness and service logs, then retry when it is reachable.",
  "HTTP 504": "The upstream service timed out. Check its reachability and response times before retrying."
};

function isErrorCode(value) {
  return typeof value === "string" && /^[A-Z][A-Z0-9_-]{1,99}$/.test(value);
}

function errorCodeMarkup(code) {
  if (!code) return "";
  const help = Object.hasOwn(errorHelp, code) ? errorHelp[code]
    : "The connector or provider reported this code. Check the container logs for the related run and use the request ID or Link session ID, if shown, to investigate.";
  return `<code class="error-code" tabindex="0" aria-description="${escape(help)}">${escape(code)}</code>`;
}
const date = value => value ? new Date(value * 1000).toLocaleString() : "—";
let csrf = "", state = null, selected = "", link = null, linkHandler = null, pendingFinish = null;
let refreshing = null;
let directFields = [], directSources = {}, directTagFields = [], directRequiredSources = {};
let advancedImporterEdited = false;
let fireflyAccounts = null;
let reviewedImport = null;
const debugLog = [];
const activityKeys = ["runs", "account_runs", "jobs", "link_sessions", "receipts", "audit", "reconciliation"];
const importerFields = [
  ["date", "Date"], ["authorized_date", "Authorized date"], ["description", "Description"],
  ["name", "Name"], ["merchant_name", "Merchant name"], ["original_description", "Original description"],
  ["amount", "Amount"], ["amount_absolute", "Absolute amount"], ["debit", "Debit"], ["credit", "Credit"],
  ["external_id", "External ID"], ["currency_code", "Currency code"], ["account_id", "Account ID"],
  ["account_name", "Account name"], ["transaction_id", "Transaction ID"], ["payment_channel", "Payment channel"],
  ["check_number", "Check number"], ["constant", "Constant value"], ["blank", "Blank"],
  ["firefly_account_id", "Firefly account ID"], ["firefly_account_name", "Firefly account name"]
];
const defaultImporterColumns = importerFields.map(([field, header]) =>
  field === "constant" ? {field, header, value:"Plaid connector"} : {field, header});
const fireflyAccountFields = ["firefly_account_id", "firefly_account_name"];
const defaultCsvTag = "%BANK_NAME%-%ACCOUNT_ALIAS%-plaid-di-import-%%date%%@%%time%%";
const defaultCsvFilename = "plaid-%EXPORT_DATE%-%BANK_KEY%-%ACCOUNT_ALIAS_OR_ID_LAST10%-%IMPORTER_PROFILE%-%CURSOR_HASH%.csv";
const fireflyDelimiters = {comma:",", semicolon:";", tab:"\t"};
const fireflyDateTokens = {Y:"%Y", y:"%y", m:"%m", d:"%d", M:"%b", F:"%B", D:"%a", l:"%A", H:"%H", h:"%I", i:"%M", s:"%S", A:"%p", O:"%z"};
const fireflyColumnRoles = {date:"date_transaction", authorized_date:"date_process", description:"description",
  merchant_name:"internal_reference", external_id:"external-id", currency_code:"currency-code", transaction_id:"note",
  firefly_account_id:"account-id"};
const notificationLimit = 30;
const notificationStorageKey = "connector-notifications";
let notices = [], nextNoticeId = 0, visibleNotice = null, noticeTimer, runNoticeTimer, pollingNotices = false;

function notificationMessage({text, error, code}) {
  const message = escape(text);
  if (code) return [message, errorCodeMarkup(code)].filter(Boolean).join(" ");
  if (error) return isErrorCode(text) ? errorCodeMarkup(text) : message.replace(/\bHTTP [45]\d{2}\b/g, errorCodeMarkup);
  return message;
}

function closeNotification() {
  clearTimeout(noticeTimer);
  visibleNotice = null;
  $("run-notice").hidden = true;
}

function scheduleNoticeDismissal() {
  clearTimeout(noticeTimer);
  const seconds = state?.settings?.notification_seconds ?? 8;
  if (seconds && visibleNotice && !visibleNotice.error && !visibleNotice.pending &&
      !$("run-notice").matches(":hover, :focus-within")) {
    noticeTimer = setTimeout(closeNotification, seconds * 1000);
  }
}

function renderNoticeResults(entry) {
  const results = $("run-notice-results");
  results.replaceChildren(...(entry.messages || []).map(message => {
    const row = document.createElement("p");
    row.textContent = message;
    return row;
  }));
}

function showNotification(entry) {
  if ($("run-notice").contains(helpTrigger)) hideHelp();
  visibleNotice = entry;
  $("status").innerHTML = notificationMessage(entry);
  renderNoticeResults(entry);
  $("run-notice-link").hidden = !entry.jobIds?.length;
  $("run-notice").classList.toggle("error", Boolean(entry.error));
  $("run-notice").hidden = false;
  scheduleNoticeDismissal();
}

function renderNotificationHistory() {
  const count = notices.length;
  $("notification-count").textContent = count;
  $("notification-count").hidden = !count;
  $("empty-notification-history").hidden = Boolean(count);
  $("dismiss-all-notifications").disabled = !count;
  const list = $("notification-list");
  const focused = document.activeElement?.dataset.dismissNotification;
  const scroll = list.scrollTop;
  if (list.contains(helpTrigger)) hideHelp();
  list.innerHTML = notices.map(entry => `<li>
    <div><time>${escape(date(entry.at))}</time><p class="${entry.error ? "error" : ""}">${notificationMessage(entry)}</p>
      ${(entry.messages || []).map(message => `<p class="help">${escape(message)}</p>`).join("")}
      ${entry.jobIds?.length ? '<a href="#view-history">Open Activity &amp; results</a>' : ""}</div>
    <button type="button" class="secondary small" data-dismiss-notification="${escape(entry.id)}" aria-label="Dismiss notification">×</button>
    </li>`).join("");
  list.scrollTop = scroll;
  if (focused) (list.querySelector(`[data-dismiss-notification="${CSS.escape(focused)}"]`) || list).focus();
}

function saveNotificationHistory() {
  try { sessionStorage.setItem(notificationStorageKey, JSON.stringify(notices)); }
  catch (_) { /* History remains available in this page. */ }
  renderNotificationHistory();
}

function setNotificationHistoryOpen(open) {
  $("notification-bell").setAttribute("aria-expanded", String(open));
  $("notification-history").hidden = !open;
}

function addNotification(text, error = false, code = "", jobIds = []) {
  const entry = {id:++nextNoticeId, at:Date.now() / 1000, text, error, code, jobIds, pending:jobIds.length > 0};
  if (!$("workspace").hidden) {
    notices = [entry, ...notices].slice(0, notificationLimit);
    saveNotificationHistory();
  }
  showNotification(entry);
  scheduleRunNoticePoll(0);
}

function status(text, error = false, code = "") {
  addNotification(text, error, code);
}

function restoreNotificationHistory() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(notificationStorageKey) || "[]");
    notices = Array.isArray(saved) ? saved.slice(0, notificationLimit) : [];
  } catch (_) { notices = []; }
  nextNoticeId = Math.max(0, ...notices.map(entry => entry.id));
  renderNotificationHistory();
  scheduleRunNoticePoll(0);
}

function clearNotificationHistory() {
  notices = [];
  closeNotification();
  saveNotificationHistory();
}

$("notification-bell").onclick = () => setNotificationHistoryOpen($("notification-history").hidden);
$("dismiss-all-notifications").onclick = () => {
  clearNotificationHistory();
  $("notification-bell").focus();
};
$("notification-list").addEventListener("click", event => {
  const button = event.target.closest("[data-dismiss-notification]");
  if (button) {
    const id = Number(button.dataset.dismissNotification);
    notices = notices.filter(entry => entry.id !== id);
    if (visibleNotice?.id === id) closeNotification();
    saveNotificationHistory();
  } else if (event.target.closest("a")) setNotificationHistoryOpen(false);
});
document.addEventListener("click", event => {
  const path = event.composedPath();
  if (!path.includes($("notification-history")) && !path.includes($("notification-bell"))) {
    setNotificationHistoryOpen(false);
  }
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && !$("notification-history").hidden) {
    setNotificationHistoryOpen(false);
    $("notification-bell").focus();
  }
});
for (const event of ["pointerenter", "focusin"]) $("run-notice").addEventListener(event, () => clearTimeout(noticeTimer));
for (const event of ["pointerleave", "focusout"]) $("run-notice").addEventListener(event, () => setTimeout(scheduleNoticeDismissal));
$("dismiss-run-notice").onclick = () => {
  if (visibleNotice?.pending && visibleNotice.jobIds?.length) {
    visibleNotice.popupDismissed = true;
    saveNotificationHistory();
  }
  closeNotification();
};
const runOutcomeLabels = {
  success: "Succeeded", failed: "Failed", awaiting_configuration: "Needs configuration",
  not_run: "Not run", dry_run: "Dry run", already_staged: "Already staged", cancelled: "Cancelled",
  interrupted_restore: "Interrupted by database restore"
};
const runOutcome = value => runOutcomeLabels[value] || "—";
function queuedRunNotice(text, jobIds) {
  addNotification(text, false, "", jobIds);
}

function scheduleRunNoticePoll(delay = 3000) {
  if (!runNoticeTimer && !pollingNotices && notices.some(entry => entry.pending)) {
    runNoticeTimer = setTimeout(pollRunNotices, delay);
  }
}

async function pollRunNotices() {
  runNoticeTimer = null;
  const pendingNotices = notices.filter(entry => entry.pending);
  if (!pendingNotices.length) return;
  pollingNotices = true;
  try {
    if (!await refresh(false, {activityOnly:true, background:true})) return;
    const runs = new Map();
    for (const run of state.runs) if (!runs.has(run.job_id)) runs.set(run.job_id, run);
    const jobs = new Map(state.jobs.map(job => [job.id, job]));
    let changed = false, completedNotice;
    for (const entry of pendingNotices) {
      if (!notices.includes(entry)) continue;
      const {jobIds} = entry;
      let pending = false, failed = false;
      const messages = jobIds.map(id => {
        const job = jobs.get(id), run = runs.get(id);
        const label = jobIds.length > 1 ? (job?.bank_key || "Job " + id) + " · " : "";
        if (!job) return label + "Results unavailable";
        const active = job.state === "running" || job.state === "queued";
        pending ||= active;
        failed ||= job.state === "failed";
        if (active && job.cancel_requested) return label + "Cancellation requested…";
        if (job.state === "running") return label + "Running…";
        if (job.state === "cancelled") return label + "Cancelled";
        if (!run?.finished) return label + (active ? "Waiting for the worker…" : "Results unavailable");
        const retry = active ? "Retry queued · " : "";
        const exported = run.delivery_status === "success" && state.account_runs.some(
          account => account.run_id === run.id && account.status === "exported_awaiting_importer");
        const delivery = exported ? "CSV exported, awaiting importer" : runOutcome(run.delivery_status);
        return label + retry + "Data sync: " + runOutcome(run.sync_status) + " · Delivery: " + delivery;
      });
      if (pending === entry.pending && messages.join("\n") === entry.messages?.join("\n")) continue;
      Object.assign(entry, {pending, messages, error:failed});
      changed = true;
      if (entry === visibleNotice) {
        renderNoticeResults(entry);
        $("run-notice").classList.toggle("error", entry.error);
        scheduleNoticeDismissal();
      } else if (!pending && !entry.popupDismissed && !visibleNotice) {
        completedNotice ||= entry;
      }
    }
    if (changed) saveNotificationHistory();
    if (completedNotice) showNotification(completedNotice);
  } catch (_) {
    // A temporary read failure leaves the tracked jobs available for the next poll.
  } finally {
    pollingNotices = false;
    scheduleRunNoticePoll();
  }
}
async function api(path, data, download = false) {
  const options = data === undefined ? {} : {method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":csrf},body:JSON.stringify(data)};
  let response;
  try {
    response = await fetch(path, options);
  } catch (_) {
    throw Object.assign(Error("Could not reach the connector. Refresh to check whether the action finished before retrying."), {network:true});
  }
  if (response.ok && download) return response.blob();
  const result = await response.json().catch(() => null);
  const reference = response.headers.get("X-Request-ID");
  if (!response.ok) {
    if (state) logDebug("Admin request", reference ? `HTTP ${response.status} · reference ${reference}` : `HTTP ${response.status}`);
    if (response.status === 401 && path !== "/api/login") showLogin();
    const message = result?.error || `Request failed (HTTP ${response.status}).`;
    throw Object.assign(Error(message), {status:response.status, reference, paused:result?.paused === true});
  }
  if (result === null) throw Object.assign(Error("The connector returned an unreadable response. Refresh to check the action."), {status:response.status, reference});
  return result;
}
function showLogin() {
  hideHelp();
  clearNotificationHistory();
  setNotificationHistoryOpen(false);
  $("notification-bell").hidden = true;
  $("job-dialog").close();
  clearJobDetail();
  $("run-transaction-dialog").close();
  clearRunTransactions();
  $("workspace").hidden = true; $("login-panel").hidden = false; $("logout").hidden = true;
  state = null; $("profile-token").value = ""; $("export-document").value = "";
  editNotifications();
  $("import-password").value = ""; $("import-document").value = "";
  $("import-file").value = ""; $("import-profiles-only").checked = false;
  for (const id of ["banks","deleted-banks","runs","account-runs","sessions","jobs","receipts","audit","reviews","profile-select","importer-profile-list","direct-profile-list"]) $(id).replaceChildren();
  $("deleted-bank-connections").hidden = true;
  $("deleted-bank-connections").open = false;
  $("import-profile-options").replaceChildren();
  for (const id of ["profile-id","profile-name","profile-url","profile-start","profile-importers","export-password","recovery-input","recovery-password","recovery-import-password"]) $(id).value = "";
  debugLog.length = 0; renderDebugLog();
  fireflyAccounts = null; clearImportReview(); $("debug-state").value = ""; $("debug-state-preview").hidden = true;
}
function activate() {
  $("workspace").hidden = false; $("login-panel").hidden = true; $("logout").hidden = false;
  $("notification-bell").hidden = false;
  restoreNotificationHistory();
  if (location.hash === "#view-history") showView("history");
  if (location.hash === "#profile-import-heading") showView("transfer");
}
function restoreLink() {
  const saved = sessionStorage.getItem("connector-link");
  if (!saved) {
    if (new URLSearchParams(location.search).has("oauth_state_id")) throw Error("OAuth session is missing. Prepare a new session from the original tab.");
    return false;
  }
  link = JSON.parse(saved);
  initializeLink(new URLSearchParams(location.search).has("oauth_state_id"));
  status("Restored the prepared Link session. Open it to continue, or close it to start another.");
  return true;
}
function messageWithReference(message, reference) {
  return reference ? `${message} Reference: ${reference}.` : message;
}
async function action(button, fn) {
  button.disabled = true;
  const label = button.textContent.trim() || button.labels?.[0]?.textContent.trim();
  try {
    const result = await fn();
    if (state) logDebug(label, result === false ? "cancelled" : "completed");
  }
  catch (error) {
    if (state) {
      const detail = [error.status ? `HTTP ${error.status}` : error.network ? "network unavailable" : "",
        error.reference ? `reference ${error.reference}` : ""].filter(Boolean).join(" · ");
      logDebug(label, detail ? `failed · ${detail}` : "failed");
    }
    status(messageWithReference(error.message, error.reference), true);
  }
  finally { button.disabled = false; }
}
function errorCell(code, detail = "", prefix = "", accountResultId) { return {errorCode:code, detail, prefix, accountResultId}; }
function failedTransactionMarkup(id) {
  return id ? `<details class="failed-transaction" data-failed-result="${escape(id)}">
    <summary>Transaction details</summary><div></div></details>` : "";
}
document.addEventListener("toggle", async event => {
  const disclosure = event.target;
  if (!(disclosure instanceof HTMLDetailsElement) || !disclosure.open || !disclosure.dataset.failedResult || disclosure.dataset.loaded) return;
  disclosure.dataset.loaded = "loading";
  const content = disclosure.querySelector("div");
  content.textContent = "Loading transaction…";
  try {
    const {plaid, firefly} = await api(`/api/account-results/${disclosure.dataset.failedResult}/transaction`);
    if (!disclosure.isConnected) return;
    content.replaceChildren();
    for (const [label, value] of [["Plaid transaction", plaid], ["Firefly request", firefly]]) {
      if (value == null) continue;
      const title = document.createElement("strong");
      title.textContent = label;
      const pre = document.createElement("pre");
      pre.textContent = JSON.stringify(value, null, 2);
      content.append(title, pre);
    }
  } catch (error) {
    if (!disclosure.isConnected) return;
    content.textContent = error.status === 404 ? "Transaction details are no longer available." : "Could not load transaction details. Close and reopen to retry.";
    delete disclosure.dataset.loaded;
  }
}, true);
function table(target, headers, rows) {
  const element = $(target);
  if (element.contains(helpTrigger)) hideHelp();
  const cellMarkup = cell => {
    if (cell && Object.hasOwn(cell, "errorCode")) {
      return escape(cell.prefix) + [errorCodeMarkup(cell.errorCode), escape(cell.detail)].filter(Boolean).join(" / ") +
        failedTransactionMarkup(cell.accountResultId);
    }
    if (cell && Object.hasOwn(cell, "deliveryDetail")) {
      return escape(cell.deliveryDetail) + failedTransactionMarkup(cell.accountResultId);
    }
    if (cell && Object.hasOwn(cell, "jobId")) {
      const id = escape(cell.jobId);
      return `<button class="job-link" type="button" data-job-id="${id}" aria-label="View job ${id}">${id}</button>`;
    }
    if (cell && Object.hasOwn(cell, "runId")) {
      const id = escape(cell.runId);
      return `<button class="job-link" type="button" data-run-id="${id}" aria-label="View transactions for run ${id}">${id}</button>`;
    }
    return escape(cell);
  };
  element.innerHTML = rows.length ? `<table><thead><tr>${headers.map(h => `<th scope="col">${escape(h)}</th>`).join("")}</tr></thead><tbody>${rows.map(row => `<tr>${row.map(cell => `<td>${cellMarkup(cell)}</td>`).join("")}</tr>`).join("")}</tbody></table>` : '<p class="help">No records yet.</p>';
}
function profileValue() { if (!selected) throw Error("Create or select a profile first."); return selected; }
function importerFieldOptions(selectedField) {
  return importerFields.map(([value, label]) => `<option value="${value}"${value === selectedField ? " selected" : ""}>${label}</option>`).join("");
}
function importerHeader(field) {
  return (importerFields.find(([value]) => value === field) || ["", "Column"])[1];
}
function importerDefaults() {
  return {importer_config:{}, csv:{date_format:"%Y-%m-%d", delimiter:",", encoding:"utf-8", decimal_separator:".",
    thousands_separator:"", amount_sign:"inflow_positive", line_ending:"crlf", include_header:true,
    columns:defaultImporterColumns.map(column => ({...column}))}};
}
function withAccountColumnRoles(config, columns) {
  const roles = config.roles, count = roles && typeof roles === "object" ? Object.keys(roles).length : 0;
  if (!count || count >= columns.length || columns.slice(0, count).some((_, i) => typeof roles[i] !== "string") ||
      columns.slice(count).some(column => !fireflyAccountFields.includes(column.field))) return config;
  return {...config, roles:columns.map((column, i) => i < count ? roles[i] : fireflyColumnRoles[column.field] || "_ignore"),
    do_mapping:{...config.do_mapping, ...Object.fromEntries(columns.slice(count).map((_, i) => [count + i, false]))}};
}
function importerCardColumns(card) {
  return Array.from(card.querySelectorAll("[data-importer-column]")).map(row => {
    const column = {...JSON.parse(row.dataset.columnExtras), header:row.querySelector("[data-column-header]").value,
      field:row.querySelector("[data-column-field]").value};
    if (column.field === "constant") column.value = row.querySelector("[data-column-value]").value;
    return column;
  });
}
function addImporterColumn(card, values) {
  const field = values?.field || "blank";
  const label = importerHeader(field);
  let header = values?.header ?? label;
  if (!values) {
    const headers = new Set(importerCardColumns(card).map(column => column.header));
    for (let suffix = 2; headers.has(header); suffix++) header = `${label} ${suffix}`;
  }
  const row = document.createElement("tr");
  row.dataset.importerColumn = "true";
  row.dataset.autoHeader = String(!values || header === label);
  row.dataset.columnExtras = JSON.stringify(importerExtras(values, ["header", "field", "value"]));
  row.innerHTML = `<td><input data-column-header aria-label="CSV header" value="${escape(header)}" placeholder="CSV header"></td>
    <td><select data-column-field aria-label="Connector field">${importerFieldOptions(field)}</select></td>
    <td><input data-column-value aria-label="Constant value" value="${escape(values?.value ?? "")}" placeholder="Only for constant"></td>
    <td><button type="button" class="danger small" data-remove-column aria-description="Remove this column from the draft CSV layout.">Remove</button></td>`;
  identifyFormFields(row, "csv-column");
  card.querySelector("tbody").append(row);
}
function importerMockName(card) {
  const name = card.querySelector("[data-importer-name]").value.trim().replace(/[^A-Za-z0-9_-]+/g, "-") || "importer-profile";
  return `mock-${name}`;
}
async function downloadMockCsv(card) {
  const filename = `${importerMockName(card)}.csv`;
  const blob = await api("/api/importer-profiles/mock-csv", {csv:readImporterCsv(card)}, true);
  downloadBlob(blob, filename);
  status(`Downloaded ${filename}. Open it in Firefly III Data Importer to configure the column roles.`);
}
function fireflyDateFormat(format) {
  const tokens = Object.fromEntries(Object.entries(fireflyDateTokens).map(([php, python]) => [python, php]));
  return format.replace(/%[\s\S]?|[A-Za-z\\]/g, token => {
    if (token === "%%") return "%";
    if (Object.hasOwn(tokens, token)) return tokens[token];
    if (token.startsWith("%")) throw Error("This date format has a Python directive without a supported Firefly equivalent.");
    return `\\${token}`;
  });
}
function connectorDateFormat(format) {
  return format.replace(/\\[\s\S]?|[A-Za-z%]/g, token => {
    if (token === "\\") throw Error("The Firefly date format ends in an incomplete escape.");
    if (token === "%" || token === "\\%") return "%%";
    if (token.startsWith("\\")) return token.slice(1);
    if (Object.hasOwn(fireflyDateTokens, token)) return fireflyDateTokens[token];
    throw Error("The Firefly date format contains a directive the connector cannot load automatically.");
  });
}
function suggestedFireflyRoles(csv) {
  const signedAmount = csv.amount_sign !== "absolute" && csv.columns.some(column => column.field === "amount");
  const roles = {...fireflyColumnRoles};
  if (signedAmount) roles.amount = csv.amount_sign === "outflow_positive" ? "amount_negated" : "amount";
  else { roles.debit = "amount_debit"; roles.credit = "amount_credit"; }
  return csv.columns.map(column => roles[column.field] || "_ignore");
}
function needsEncodingConversion(csv) { return ["cp1252", "iso-8859-1"].includes(csv.encoding); }
async function downloadMockJson(card) {
  const csv = readImporterCsv(card), filename = importerMockName(card);
  const delimiter = Object.keys(fireflyDelimiters).find(key => fireflyDelimiters[key] === csv.delimiter);
  if (!delimiter) throw Error("Firefly configuration supports comma, semicolon and tab delimiters.");
  const roles = suggestedFireflyRoles(csv);
  const timestamp = new Date().toISOString();
  const configuration = {
    version:3, source:"plaid-firefly-connector-mock", created_at:timestamp,
    date:fireflyDateFormat(csv.date_format), default_account:1, delimiter, headers:csv.include_header,
    rules:true, webhooks:true, skip_form:false, add_import_tag:true, roles,
    do_mapping:roles.map(() => false), mapping:{}, duplicate_detection_method:"classic",
    ignore_duplicate_lines:false, unique_column_index:0, unique_column_type:"note", pseudo_identifier:[],
    flow:"file", content_type:"csv", camt_type:"",
    custom_tag:"Example Bank-mock-account-plaid-di-import-%date%@%time%",
    file_name:`${filename}.csv`,
    identifier:"0", connection:"0", ignore_spectre_categories:false, grouped_transaction_handling:"",
    use_entire_opposing_address:false, map_all_data:true, pending_transactions:false, access_token:"",
    accounts:{}, new_accounts:[], date_range:"", date_range_number:30, date_range_unit:"d",
    date_range_not_after_unit:"", date_range_not_after_number:0, date_not_before:"", date_not_after:"",
    nordigen_country:"", nordigen_bank:"", nordigen_requisitions:{}, nordigen_max_days:"90", lunch_flow_api_key:"",
    enable_banking_country:"", enable_banking_bank:"", enable_banking_auth_id:"", enable_banking_sessions:[],
    conversion:needsEncodingConversion(csv), ignore_duplicate_transactions:true
  };
  await api("/api/importer-profiles/check", {profiles:{mock:{csv, importer_config:configuration}}});
  downloadJson(configuration, `${filename}.json`);
  status(`Downloaded ${filename}.json. Confirm the default Firefly asset account before use.`);
}
function importerExtras(profile, keys) {
  return Object.fromEntries(Object.entries(profile || {}).filter(([key]) => !keys.includes(key)));
}
function importerCard(card, name, profile = importerDefaults(), originalName = "") {
  const csv = profile.csv || {};
  const columns = Array.isArray(csv.columns) && csv.columns.length ? [...csv.columns] : [...defaultImporterColumns];
  for (const field of fireflyAccountFields) {
    if (columns.some(column => column.field === field)) continue;
    const label = importerHeader(field);
    let header = label;
    for (let suffix = 2; columns.some(column => column.header === header); suffix++) header = `${label} (${suffix})`;
    columns.push({field, header});
  }
  const config = withAccountColumnRoles(profile.importer_config || {}, columns);
  const profileExtras = importerExtras(profile, ["importer_config", "csv"]);
  const csvExtras = importerExtras(csv, ["date_format", "delimiter", "encoding", "decimal_separator", "thousands_separator", "amount_sign", "line_ending", "include_header", "columns"]);
  card.className = "importer-card";
  card.dataset.originalName = originalName;
  card.dataset.profileExtras = JSON.stringify(profileExtras);
  card.dataset.csvExtras = JSON.stringify(csvExtras);
  card.dataset.importerConfig = JSON.stringify(config);
  card.open = true;
  card.innerHTML = `<summary>${escape(name || "Importer profile")}</summary><div class="section-heading">
      <div class="button-row"><button type="button" class="secondary small" data-duplicate-importer aria-description="Copy the CSV layout and Firefly configuration into a new draft profile.">Duplicate profile</button><button type="button" class="secondary small" data-download-mock aria-description="Download two synthetic transactions formatted with this card’s CSV settings.">Download mock CSV</button><button type="button" class="secondary small" data-download-mock-json aria-description="Download a Firefly configuration with roles in CSV column order. Confirm the default asset account in Firefly.">Download mock JSON</button><button type="button" class="danger small" data-remove-importer aria-description="Remove this card from the draft. Review any bank mappings that use it before saving.">Remove profile</button></div></div>
    <div class="grid">
      <label>Profile name<input data-importer-name value="${escape(name)}" required pattern="[A-Za-z0-9_\\-]{1,80}" maxlength="80" placeholder="bank-chequing"></label>
      <label>Date format (Python strftime)<input data-date-format value="${escape(csv.date_format ?? "%Y-%m-%d")}"></label>
      <label>Delimiter<input data-delimiter value="${escape(csv.delimiter === "\t" ? "\\t" : csv.delimiter ?? ",")}"></label>
      <label>Encoding<select data-encoding><option${(csv.encoding || "utf-8") === "utf-8" ? " selected" : ""}>utf-8</option><option${csv.encoding === "utf-8-sig" ? " selected" : ""}>utf-8-sig</option><option${csv.encoding === "cp1252" ? " selected" : ""}>cp1252</option><option${csv.encoding === "iso-8859-1" ? " selected" : ""}>iso-8859-1</option></select></label>
      <label>Decimal separator<select data-decimal><option${(csv.decimal_separator || ".") === "." ? " selected" : ""}>.</option><option${csv.decimal_separator === "," ? " selected" : ""}>,</option></select></label>
      <label>Thousands separator<select data-thousands><option${!csv.thousands_separator ? " selected" : ""} value="">none</option><option${csv.thousands_separator === "." ? " selected" : ""}>.</option><option${csv.thousands_separator === "," ? " selected" : ""}>,</option><option${csv.thousands_separator === " " ? " selected" : ""} value=" ">space</option></select></label>
      <label>Amount sign<select data-amount-sign><option${(csv.amount_sign || "inflow_positive") === "inflow_positive" ? " selected" : ""}>inflow_positive</option><option${csv.amount_sign === "outflow_positive" ? " selected" : ""}>outflow_positive</option><option${csv.amount_sign === "absolute" ? " selected" : ""}>absolute</option></select></label>
      <label>Line ending<select data-line-ending><option${(csv.line_ending || "crlf") === "crlf" ? " selected" : ""}>crlf</option><option${csv.line_ending === "lf" ? " selected" : ""}>lf</option></select></label>
      <label class="check"><input data-include-header type="checkbox"${csv.include_header === false ? "" : " checked"}>Include CSV header</label>
    </div>
    <details open><summary>CSV columns and headers</summary><div class="scroll"><table class="importer-columns"><thead><tr><th>CSV header</th><th>Connector field</th><th>Constant value</th><th></th></tr></thead><tbody></tbody></table></div>
      <button type="button" class="secondary small" data-add-column aria-description="Append a column to the CSV layout. Choose its connector field and header.">Add CSV column</button></details>
    <details open><summary>Data Importer configuration</summary>
    <label>Choose a Firefly Data Importer configuration file<input data-importer-file type="file" accept=".json,application/json"></label>
    <label>Or paste the Firefly Data Importer configuration JSON<textarea data-importer-config rows="4" spellcheck="false" placeholder='Paste the JSON exported by Firefly Data Importer'>${Object.keys(config).length ? escape(JSON.stringify(config, null, 2)) : ""}</textarea></label>
    <div class="button-row"><button type="button" class="secondary small" data-check-config aria-description="Compare the pasted Firefly JSON with the current CSV layout and format settings.">Check configuration</button><button type="button" class="secondary small" data-load-config aria-description="Validate the JSON, attach it to this draft and apply its date, delimiter and header settings.">Load configuration</button></div></details>`;
  identifyFormFields(card, "importer-profile");
  columns.forEach(column => addImporterColumn(card, column));
}
function readImporterCsv(card) {
  const delimiter = card.querySelector("[data-delimiter]").value;
  return {...JSON.parse(card.dataset.csvExtras), date_format:card.querySelector("[data-date-format]").value,
    delimiter:delimiter === "\\t" ? "\t" : delimiter,
    encoding:card.querySelector("[data-encoding]").value, decimal_separator:card.querySelector("[data-decimal]").value,
    thousands_separator:card.querySelector("[data-thousands]").value, amount_sign:card.querySelector("[data-amount-sign]").value,
    line_ending:card.querySelector("[data-line-ending]").value, include_header:card.querySelector("[data-include-header]").checked,
    columns:importerCardColumns(card)};
}
function parseImporterConfig(text) {
  let config;
  try { config = JSON.parse(text || "{}"); }
  catch (_) { throw Error("The JSON could not be parsed."); }
  if (!config || typeof config !== "object" || Array.isArray(config)) throw Error("Expected a Data Importer configuration object.");
  return config;
}
function checkFireflyConfig(card, load) {
  const input = card.querySelector("[data-importer-config]");
  const config = withAccountColumnRoles(parseImporterConfig(input.value), importerCardColumns(card));
  if (![1,2,3].includes(config.version) || config.flow !== "file" || (config.content_type ?? "csv") !== "csv") {
    throw Error("Choose a Firefly Data Importer configuration for a CSV file.");
  }
  if (!Object.hasOwn(fireflyDelimiters, config.delimiter) || typeof config.headers !== "boolean" || typeof config.date !== "string") {
    throw Error("The configuration needs a supported delimiter, a header flag, and a date format.");
  }
  const csv = readImporterCsv(card), delimiter = fireflyDelimiters[config.delimiter], dateFormat = connectorDateFormat(config.date);
  const roles = config.roles;
  if (!roles || typeof roles !== "object" || Object.keys(roles).length !== csv.columns.length ||
      csv.columns.some((_, index) => typeof roles[index] !== "string" || !roles[index])) {
    throw Error(`The configuration must specify a role for each of the ${csv.columns.length} CSV columns in order.`);
  }
  if (csv.columns.filter(column => column.field === "external_id").length !== 1 ||
      csv.columns.some((column, index) => (roles[index] === "external-id") !== (column.field === "external_id"))) {
    throw Error("The External ID role must match the position of the connector’s External ID column.");
  }
  if (config.do_mapping !== undefined && (!config.do_mapping || typeof config.do_mapping !== "object" ||
      Object.keys(config.do_mapping).some(key => !Object.hasOwn(roles, key) || typeof config.do_mapping[key] !== "boolean"))) {
    throw Error("Column mapping flags must be booleans indexed by column position.");
  }
  if (config.default_account !== undefined && (!Number.isInteger(config.default_account) || config.default_account < 0)) {
    throw Error("The default Firefly account must be a non-negative integer.");
  }
  const flags = ["rules", "webhooks", "skip_form", "add_import_tag", "conversion", "ignore_duplicate_lines", "ignore_duplicate_transactions"];
  if (flags.some(key => Object.hasOwn(config, key) && typeof config[key] !== "boolean")) {
    throw Error("Firefly settings such as rules, conversion and duplicate flags must be booleans.");
  }
  if (Object.hasOwn(config, "duplicate_detection_method") && !["none", "classic", "cell"].includes(config.duplicate_detection_method)) {
    throw Error("The duplicate detection method must be none, classic or cell.");
  }
  const changed = [];
  if (csv.delimiter !== delimiter) changed.push("delimiter");
  if (csv.include_header !== config.headers) changed.push("header setting");
  if (csv.date_format !== dateFormat) changed.push("date format");
  const customRoles = suggestedFireflyRoles(csv).flatMap((role, index) => role === roles[index] ? [] : [index + 1]);
  const roleNote = customRoles.length ? ` Review custom Firefly roles at columns ${customRoles.join(", ")}.` : "";
  const encodingNote = Object.hasOwn(config, "conversion") && config.conversion !== needsEncodingConversion(csv)
    ? " Review Firefly’s UTF-8 conversion setting for the selected CSV encoding." : "";
  if (load) {
    card.querySelector("[data-delimiter]").value = delimiter === "\t" ? "\\t" : delimiter;
    card.querySelector("[data-include-header]").checked = config.headers;
    card.querySelector("[data-date-format]").value = dateFormat;
    card.dataset.importerConfig = JSON.stringify(config);
    input.value = JSON.stringify(config, null, 2);
    input.dataset.pending = "false";
    syncImporterJson();
  }
  status((load ? "Configuration loaded." : changed.length ? `Different settings: ${changed.join(", ")}. Load to apply them.` : "The configuration matches the CSV settings.") + roleNote + encodingNote);
}
function readImporterCards(requireConfig = true) {
  const profiles = new Map();
  for (const card of document.querySelectorAll(".importer-card")) {
    const name = card.querySelector("[data-importer-name]").value.trim();
    if (!name) throw Error("Each importer profile needs a name.");
    if (profiles.has(name)) throw Error(`Importer profile ${name}: names must be unique.`);
    if (requireConfig && card.querySelector("[data-importer-config]").dataset.pending === "true") {
      throw Error(`Importer profile ${name}: click Load configuration to apply the pasted JSON.`);
    }
    const config = JSON.parse(card.dataset.importerConfig);
    if (requireConfig && !Object.keys(config).length) throw Error(`Importer profile ${name}: load or paste the exported Data Importer configuration.`);
    profiles.set(name, {...JSON.parse(card.dataset.profileExtras), importer_config:config, csv:readImporterCsv(card)});
  }
  return Object.fromEntries(profiles);
}
function syncImporterJson() {
  if (advancedImporterEdited) return;
  try { $("profile-importers").value = JSON.stringify(readImporterCards(false), null, 2); } catch (_) {}
}
function renderImporterProfiles(profiles) {
  const list = $("importer-profile-list"); list.replaceChildren();
  const saved = state.profiles.find(profile => profile.id === $("profile-id").value)?.config.importer_profiles || {};
  for (const [name, profile] of Object.entries(profiles)) {
    const card = document.createElement("details"); importerCard(card, name, profile, Object.hasOwn(saved, name) ? name : ""); list.append(card);
  }
}
const directFieldHelp = {
  name:"Name this mapping so you can select it for an account under Accounts & mappings.",
  description:"The main text shown for the transaction in Firefly. Firefly receives the first populated Plaid source in the list.",
  counterparty:"The other account in Firefly. It is the To account for withdrawals and the From account for deposits. Choose Omit counterparty to leave it blank.",
  date:"The main transaction date in Firefly. Plaid’s Posted date is when the bank posted it. Authorized date is when the bank approved it, if available. The first valid source wins.",
  book_date:"An optional date for when the bank recorded the transaction in its books. Choose Posted date to use the date it appeared on the account.",
  process_date:"An optional date for when the bank processed the transaction. Leave it blank if neither Plaid date represents processing.",
  category_name:"Sets the Firefly category from a Plaid value, such as the primary or detailed category.",
  notes:"Adds one labeled line per populated Plaid source, in the order shown.",
  internal_reference:"An optional reference saved on the Firefly transaction, such as a check number or payment reference.",
  tags:"Adds the selected Plaid value as one Firefly tag alongside any tags from templates.",
  tag_templates:"Adds one tag per line. Use placeholders to insert values such as the account alias, batch ID, or transaction date."
};

function directHelp(field) {
  return `aria-description="${escape(directFieldHelp[field])}"`;
}

function directHelpLabel(field, label) {
  return `<span class="direct-help-label" ${directHelp(field)}>${escape(label)}</span>`;
}

function directOptions(target, group, selected) {
  return Object.entries(directSources[group])
    .filter(([value]) => target !== "description" || value !== "description")
    .map(([value, label]) => `<option value="${escape(value)}"${selected === value ? " selected" : ""}>${escape(label)}</option>`)
    .join("");
}
function addDirectSource(list, source = "") {
  const [target, label, group] = directFields.find(([field]) => field === list.dataset.directSources);
  const row = document.createElement("div");
  row.className = "direct-source-row";
  row.innerHTML = `<select ${directHelp(target)}><option value="">Choose a Plaid source</option>${directOptions(target, group, source)}</select>
    <div class="button-row">
      <button type="button" class="secondary small" data-direct-up aria-label="Move ${escape(label)} source up">↑</button>
      <button type="button" class="secondary small" data-direct-down aria-label="Move ${escape(label)} source down">↓</button>
      <button type="button" class="secondary small" data-direct-remove aria-label="Remove ${escape(label)} source">Remove</button>
    </div>`;
  identifyFormFields(row, "direct-source");
  list.append(row);
  updateDirectSourceRows(list);
  return row.querySelector("select");
}
function updateDirectSourceRows(list) {
  const [, label] = directFields.find(([field]) => field === list.dataset.directSources);
  Array.from(list.children).forEach((row, index) => {
    row.querySelector("select").setAttribute("aria-label", `${label} source ${index + 1}`);
    row.querySelector("[data-direct-up]").disabled = index === 0;
    row.querySelector("[data-direct-down]").disabled = index === list.children.length - 1;
  });
}
function directProfileCard(name, profile = {}, saved = false) {
  const card = document.createElement("details");
  card.className = "direct-profile-card";
  card.open = !saved;
  const fields = profile.fields || {};
  card.innerHTML = `<summary>${escape(name || "New direct mode profile")}</summary>
    <label>${directHelpLabel("name", "Direct mode profile name")}<input data-direct-name ${directHelp("name")} value="${escape(name)}" maxlength="80"${saved ? " readonly" : ""}></label>
    <div class="grid">${directFields.map(([target, label, group, fallback]) => {
      if (Object.hasOwn(directRequiredSources, target) || target === "notes") {
        return `<fieldset class="direct-source-group"><legend>${directHelpLabel(target, label)}</legend>
          <div data-direct-sources="${escape(target)}"></div>
          <button type="button" class="secondary small" data-add-direct-source ${directHelp(target)}>Add ${escape(label.toLowerCase())} source</button></fieldset>`;
      }
      const omit = target === "counterparty" ? `<option value="omit"${fields[target] === "omit" ? " selected" : ""}>Omit counterparty</option>` : "";
      const defaultLabel = fallback ? `Default · ${directSources[group][fallback]}` : "Omit field";
      return `<label>${directHelpLabel(target, label)}<select aria-label="${escape(label)}" ${directHelp(target)} data-direct-field="${escape(target)}"><option value="">${escape(defaultLabel)}</option>${omit}${directOptions(target, group, fields[target])}</select></label>`;
    }).join("")}</div>
    <label>${directHelpLabel("tag_templates", "Firefly tag templates (one per line)")}<textarea data-direct-tags ${directHelp("tag_templates")} rows="3" spellcheck="false"
      placeholder="%ACCOUNT_ALIAS%-%TRANSACTION_DATE%&#10;batch-%BATCH_ID%">${escape((profile.tag_templates || []).join("\n"))}</textarea></label>
    <p class="help profile-tag-fields">Placeholders ${directTagFields.map(field => `<code>%${escape(field)}%</code>`).join(" ")}. DATE and TIME use the batch timestamp in UTC.</p>
    <button type="button" class="danger small" data-remove-direct>Remove direct mode profile</button>`;
  identifyFormFields(card, "direct-profile");
  for (const list of card.querySelectorAll("[data-direct-sources]")) {
    const target = list.dataset.directSources;
    const value = fields[target], defaults = directRequiredSources[target] || [];
    const selected = Array.isArray(value) ? value : [...new Set([
      ...(value && !(target === "description" && value === "description") ? [value] : []), ...defaults
    ])];
    for (const source of selected) addDirectSource(list, source);
  }
  if (saved && profile.version !== 2) {
    card.legacyDirectProfile = profile;
    card.initialDirectDraft = JSON.stringify(readDirectProfile(card));
  }
  return card;
}
function readDirectProfile(card) {
  const fields = Object.fromEntries(Array.from(card.querySelectorAll("[data-direct-field]"))
    .filter(input => input.value).map(input => [input.dataset.directField, input.value]));
  for (const list of card.querySelectorAll("[data-direct-sources]")) {
    const target = list.dataset.directSources;
    const sources = Array.from(list.querySelectorAll("select"), input => input.value).filter(Boolean);
    if (sources.length || Object.hasOwn(directRequiredSources, target)) fields[target] = sources;
  }
  const tag_templates = card.querySelector("[data-direct-tags]").value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  return {version:2, fields, tag_templates};
}
function readDirectProfiles() {
  const profiles = Object.create(null);
  for (const card of $("direct-profile-list").children) {
    const input = card.querySelector("[data-direct-name]");
    const name = input.value.trim();
    if (!/^[A-Za-z0-9_-]{1,80}$/.test(name) || Object.hasOwn(profiles, name)) {
      $("direct-profile-editor").open = true;
      card.open = true;
      input.focus();
      throw Error("Enter a unique direct mode profile name using letters, digits, underscores or hyphens.");
    }
    const draft = readDirectProfile(card);
    for (const [target, label] of directFields) {
      if (Object.hasOwn(directRequiredSources, target) && !draft.fields[target].length) {
        $("direct-profile-editor").open = true;
        card.open = true;
        const list = card.querySelector(`[data-direct-sources="${target}"]`);
        (list.querySelector("select") || list.nextElementSibling).focus();
        throw Error(`Select at least one Plaid source for ${label}.`);
      }
    }
    profiles[name] = card.legacyDirectProfile && JSON.stringify(draft) === card.initialDirectDraft
      ? card.legacyDirectProfile : draft;
  }
  return profiles;
}

function sortedJson(value) {
  if (Array.isArray(value)) return value.map(sortedJson);
  if (value && typeof value === "object") return Object.fromEntries(Object.keys(value).sort().map(key => [key, sortedJson(value[key])]));
  return value;
}
async function checkAdvancedProfiles(load) {
  const text = $("profile-importers").value;
  const profiles = parseImporterConfig(text);
  await api("/api/importer-profiles/check", {profiles});
  if (!state || text !== $("profile-importers").value) return;
  if (load) {
    renderImporterProfiles(profiles);
    advancedImporterEdited = false;
    syncImporterJson();
    status("Importer profiles loaded. Save the connector profile to keep them.");
  } else {
    const current = readImporterCards(false);
    const normalized = Object.fromEntries(Object.entries(profiles).map(([name, profile]) =>
      [name, {...profile, csv:{...importerDefaults().csv, ...profile.csv}}]));
    const matches = JSON.stringify(sortedJson(normalized)) === JSON.stringify(sortedJson(current));
    status(matches ? "The JSON matches the profile cards." : "The JSON is valid and differs from the profile cards. Load to apply it.");
  }
}
const notificationFields = {ntfy:["url", "token"], apprise:["url", "username", "password"]};

function updateNotificationFields(provider) {
  for (const field of notificationFields[provider]) {
    $(`${provider}-${field}`).disabled = !$(`${provider}-enabled`).checked;
  }
}

function editNotifications(settings) {
  $("notification-success").checked = settings?.success ?? false;
  $("notification-failure").checked = settings?.failure ?? true;
  $("test-notifications").disabled = !settings?.providers.length;
  const urlExamples = {ntfy:"https://ntfy.sh/my-topic", apprise:"http://apprise:8000/notify/my-config"};
  for (const [provider, fields] of Object.entries(notificationFields)) {
    const saved = settings?.providers.includes(provider) ?? false;
    $(`${provider}-enabled`).checked = saved;
    for (const field of fields) {
      const input = $(`${provider}-${field}`);
      input.value = "";
      input.placeholder = saved ? "Leave blank to retain" : field === "url" ? urlExamples[provider] : "";
    }
    updateNotificationFields(provider);
  }
}

function readNotifications() {
  const settings = {success:$("notification-success").checked, failure:$("notification-failure").checked};
  for (const [provider, fields] of Object.entries(notificationFields)) {
    if (!$(`${provider}-enabled`).checked) continue;
    settings[provider] = Object.fromEntries(fields.map(field => [field, $(`${provider}-${field}`).value.trim()])
      .filter(([, value]) => value));
  }
  return settings;
}

for (const provider of Object.keys(notificationFields)) {
  $(`${provider}-enabled`).onchange = () => updateNotificationFields(provider);
}
$("test-notifications").onclick = async event => {
  const button = event.currentTarget;
  const id = $("profile-id").value;
  await action(button, async () => {
    const {results} = await api(`/api/profiles/${encodeURIComponent(id)}/notifications/test`, {});
    if (!state || $("profile-id").value !== id) return;
    const labels = {ntfy:"ntfy", apprise:"Apprise"};
    status(Object.entries(results).map(([provider, outcome]) => `${labels[provider]}: ${outcome}`).join(" · "),
      Object.values(results).some(outcome => outcome !== "sent"));
  });
  const current = state?.profiles.find(profile => profile.id === $("profile-id").value);
  button.disabled = !current?.notifications?.providers.length;
};

function editProfile(id) {
  const profile = state.profiles.find(p => p.id === id), config = profile ? profile.config : {};
  $("profile-id").value = profile ? profile.id : ""; $("profile-id").readOnly = Boolean(profile);
  $("profile-name").value = profile ? profile.name : ""; $("profile-mode").value = config.mode || "importer";
  $("profile-dry").value = String(config.dry_run !== false); $("profile-url").value = config.firefly_url || "";
  $("profile-token").value = ""; $("profile-token").placeholder = profile && profile.has_firefly_token ? "Token saved; leave blank to retain" : "Firefly API token";
  $("profile-start").value = config.import_start_date || "";
  editNotifications(profile?.notifications);
  const importers = config.importer_profiles || {};
  $("profile-importers").value = JSON.stringify(importers, null, 2);
  advancedImporterEdited = false; renderImporterProfiles(importers);
  $("direct-profile-list").replaceChildren(...Object.entries(config.direct_profiles || {})
    .map(([name, direct]) => directProfileCard(name, direct, true)));
}
async function refresh(resetEditor = false, {activityOnly = false, background = false} = {}) {
  const session = csrf;
  // Serialize state reads so an older response cannot replace a newer view.
  while (refreshing) {
    try { await refreshing; } catch (_) { /* The caller that started the request reports the error. */ }
  }
  if ($("workspace").hidden || csrf !== session) return;
  refreshing = api("/api/state");
  try {
    const snapshot = await refreshing;
    if ($("workspace").hidden || csrf !== session) return;
    if (activityOnly && state) {
      if (background && activityKeys.every(key => JSON.stringify(state[key]) === JSON.stringify(snapshot[key]))) return true;
      for (const key of activityKeys) state[key] = snapshot[key];
      renderHistory();
      return true;
    }
    state = snapshot;
    applyRetentionDefault(state.settings);
    renderScheduleNextRun(state.settings);
    if (!state.profiles.some(p => p.id === selected)) selected = state.profiles[0]?.id || "";
    $("profile-select").innerHTML = state.profiles.length ? state.profiles.map(p => `<option value="${escape(p.id)}">${escape(p.name)} (${escape(p.id)})</option>`).join("") : '<option value="">Create your first profile</option>';
    $("profile-select").value = selected;
    $("import-profile-options").replaceChildren(...state.profiles.map(profile => new Option(profile.name, profile.id)));
    if (resetEditor) editProfile(selected);
    renderBanks(); renderHistory();
    return true;
  } finally { refreshing = null; }
}
function refreshActivity() {
  const button = $("refresh-activity");
  if (button.disabled) return;
  return action(button, async () => {
    if (await refresh(false, {activityOnly:true})) status("Activity refreshed.");
  });
}
function renderBanks() {
  const bankList = $("banks"), deletedBankList = $("deleted-banks"), deletedSection = $("deleted-bank-connections");
  if (bankList.contains(helpTrigger) || deletedBankList.contains(helpTrigger)) hideHelp();
  bankList.replaceChildren();
  deletedBankList.replaceChildren();
  if (deletedSection.dataset.profile !== selected) deletedSection.open = false;
  deletedSection.dataset.profile = selected;
  const banks = state.connections.filter(c => c.profile === selected);
  for (const bank of banks) {
    const section = document.createElement("article"); section.className = "bank"; section.dataset.bank = bank.key;
    const profile = state.profiles.find(p => p.id === selected);
    const importerNames = Object.keys(profile.config.importer_profiles || {});
    const directNames = Object.keys(profile.config.direct_profiles || {});
    const directMode = profile.config.mode === "direct";
    const ignored = bank.config.ignore_accounts || [], mappings = bank.config.accounts || {};
    const override = bank.config.cursor_hash_override || "";
    section.innerHTML = `<h3>${escape(bank.institution_name)} · ${escape(bank.key)}</h3><p class="help">${escape(bank.environment)} · Item ${escape(bank.item_id)} · <span class="status-label">${isErrorCode(bank.status) || bank.status === "needs_reauthorization" ? errorCodeMarkup(bank.status) : escape(bank.status)}</span></p>
      <label class="check"><input type="checkbox" data-enabled ${bank.enabled ? "checked" : ""}>Enable imports for this connection</label>
      <label class="check"><input type="checkbox" data-scheduled-sync ${bank.scheduled_sync ? "checked" : ""}
        aria-description="Use the sync schedule configured in Settings when imports are enabled for this bank.">Enable scheduled sync for this bank</label>
      <label>Export directory<input data-destination value="${escape(bank.config.destination || bank.default_export_directory)}" aria-description="Choose a directory beneath the server’s EXPORT_ROOT or clear the field to restore the default."></label>
      <details class="bank-delivery-settings"><summary>Export, tags &amp; recovery</summary>
        <div class="grid">
          <label>CSV filename format<input data-filename-template maxlength="200" value="${escape(bank.config.export_filename_template || defaultCsvFilename)}" aria-description="Edit the filename format or clear it to restore the default."></label>
          <label>Direct Firefly tags (one per line)<textarea data-tag-templates rows="2" spellcheck="false" placeholder="plaid-%ACCOUNT_ALIAS%${"\n"}import-%DATE%">${escape((bank.config.firefly_tag_templates || []).join("\n"))}</textarea></label>
        </div>
        <p class="help">Templates support <code>%BANK_NAME%</code>, <code>%ACCOUNT_NAME%</code>, <code>%DATE%</code>, <code>%TIME%</code>, <code>%CURSOR_HASH%</code>, <code>%IMPORTER_PROFILE%</code>, <code>%ACCOUNT_ALIAS%</code>, <code>%ACCOUNT_ID%</code>, <code>%BANK_KEY%</code> and <code>%BATCH_ID%</code>. CSV filenames also support <code>%EXPORT_DATE%</code> and <code>%ACCOUNT_ALIAS_OR_ID_LAST10%</code>. Date and time use UTC.</p>
        <label class="check"><input type="checkbox" data-override-hash${override ? " checked" : ""}>Override cursor hash in exports and tags</label>
        <label data-cursor-override-field${override ? "" : " hidden"}>Cursor hash override<input data-cursor-override maxlength="64" spellcheck="false" value="${escape(override || bank.cursor_hash || "")}"><span class="help">Current derived hash: ${escape(bank.cursor_hash || "Unavailable until the first live sync")}. Plaid’s saved sync cursor stays in place.</span></label>
        <label>Recovery start date<input data-replay-start type="date" value="${escape(profile.config.import_start_date || "")}"></label>
        <button type="button" class="secondary" data-replay aria-description="${profile.config.mode === "direct" ? "Restore missing Firefly transactions from this date, then catch up the bank’s regular sync cursor." : "Regenerate CSV exports from available history while keeping the bank’s regular sync cursor."}">Replay from date</button>
      </details>
      <div class="scroll"><table><thead><tr><th>Account</th><th>Account alias</th><th>Cached balance</th><th>Firefly asset account</th><th>Currency</th><th>${directMode ? "Direct mode profile" : "Importer profile"}</th><th>Ignore</th></tr></thead><tbody>${bank.metadata.map(a => {
        const mapping = mappings[a.account_id] || {}, balance = a.balances || {};
        return `<tr data-account="${escape(a.account_id)}"><td>${escape(a.name || "Account")} · ${escape(a.mask || "")}<br><code>${escape(a.account_id)}</code><br>${escape(a.type || "")} / ${escape(a.subtype || "")}</td>
          <td><input data-account-alias maxlength="80" value="${escape(bank.config.account_aliases?.[a.account_id] || "")}" aria-label="Account alias"></td>
          <td>${balance.current == null ? "Unavailable" : escape(balance.current)}</td>
          <td><select data-firefly-picker aria-label="Firefly asset account" hidden></select>
            <input data-firefly type="number" min="1" value="${escape(mapping.firefly_account_id)}" aria-label="Firefly account ID" aria-description="Routes direct imports and CSV imports to this Firefly asset account.">
            <input data-firefly-name maxlength="255" value="${escape(mapping.firefly_account_name || "")}" placeholder="Account name (optional)" aria-label="Firefly account name"></td>
          <td><input data-currency maxlength="3" value="${escape(mapping.currency || balance.iso_currency_code || "")}" aria-label="Currency"></td>
          <td><div${directMode ? " hidden" : ""}><select data-importer aria-label="Importer profile"><option value="">None</option>${importerNames.map(name => `<option ${name === mapping.importer_profile ? "selected" : ""} value="${escape(name)}">${escape(name)}</option>`).join("")}</select>
            <label>CSV import tag<input data-csv-custom-tag maxlength="255" autocomplete="off" value="${escape(mapping.csv_custom_tag || defaultCsvTag)}" aria-description="Edit the import tag template or clear it to restore the default. Use %%date%% to pass %date% to Data Importer."></label></div>
            <label${directMode || mapping.direct_profile ? "" : " hidden"}>${directMode ? "" : "Direct mode profile"}
              <select data-direct-profile aria-label="Direct mode profile"><option value="">Built-in mapping</option>${directNames.map(name => `<option ${name === mapping.direct_profile ? "selected" : ""} value="${escape(name)}">${escape(name)}</option>`).join("")}</select></label></td>
          <td><input type="checkbox" data-ignore ${ignored.includes(a.account_id) ? "checked" : ""} aria-label="Ignore this account"></td></tr>`;
      }).join("")}</tbody></table></div><div class="toolbar" data-actions></div>`;
    identifyFormFields(section, "bank-settings");
    const toolbar = section.querySelector("[data-actions]");
    if (bank.status === "disconnected") {
      toolbar.remove();
      section.querySelector("[data-replay]").remove();
      for (const field of section.querySelectorAll("input, select, textarea")) field.disabled = true;
      deletedBankList.append(section);
      continue;
    }
    function button(label, help, fn, danger = false) {
      const b = document.createElement("button"); b.type = "button"; b.textContent = label; b.className = danger ? "danger" : "secondary";
      b.setAttribute("aria-description", help);
      b.onclick = () => action(b, fn);
      toolbar.append(b);
    }
    const path = `/api/connections/${encodeURIComponent(bank.key)}`;
    const scheduledSync = section.querySelector("[data-scheduled-sync]");
    scheduledSync.onchange = () => action(scheduledSync, async () => {
      try {
        const result = await api(path + "/action", {action:"schedule", enabled:scheduledSync.checked});
        bank.scheduled_sync = result.scheduled_sync;
        status(bank.scheduled_sync ? "Scheduled sync enabled for this bank." : "Scheduled sync disabled for this bank.");
      } finally {
        scheduledSync.checked = Boolean(bank.scheduled_sync);
      }
    });
    const overrideCheckbox = section.querySelector("[data-override-hash]");
    const overrideField = section.querySelector("[data-cursor-override]");
    overrideCheckbox.onchange = () => { section.querySelector("[data-cursor-override-field]").hidden = !overrideCheckbox.checked; };
    const replayButton = section.querySelector("[data-replay]");
    replayButton.onclick = () => action(replayButton, async () => {
      const start = section.querySelector("[data-replay-start]").value;
      if (!start) throw Error("Choose a recovery start date.");
      const warning = profile.config.mode === "direct" ? "The worker will restore missing Firefly transactions for all mapped accounts and then catch up the bank’s regular sync cursor. Transactions still in Firefly are matched by External ID."
        : "This can recreate previously exported transactions. Review duplicate detection in Firefly Data Importer before processing the files.";
      if (!confirm(`Replay available transactions from ${start}?\n${warning}`)) return;
      const result = await api(path + "/action", {action:"replay",start_date:start});
      queuedRunNotice(`Queued recovery replay as job ${result.job_id}.`, [result.job_id]);
    });
    button("Save mappings", "Save account assignments, ignored accounts and connection settings. An enabled bank queues a sync.", async () => {
      const accounts = {}, ignore_accounts = [], account_aliases = Object.create(null);
      for (const row of section.querySelectorAll("tr[data-account]")) {
        const id = row.dataset.account;
        const alias = row.querySelector("[data-account-alias]").value.trim();
        if (alias) account_aliases[id] = alias;
        if (row.querySelector("[data-ignore]").checked) { ignore_accounts.push(id); continue; }
        const value = row.querySelector("[data-firefly]").value;
        if (!value) continue; // Unmapped remains visibly awaiting configuration.
        const mapping = {firefly_account_id:Number(value), currency:row.querySelector("[data-currency]").value.trim().toUpperCase()};
        const name = row.querySelector("[data-firefly-name]").value.trim();
        if (name) mapping.firefly_account_name = name;
        const importer = row.querySelector("[data-importer]").value; if (importer) mapping.importer_profile = importer;
        mapping.direct_profile = row.querySelector("[data-direct-profile]").value;
        const csvTag = row.querySelector("[data-csv-custom-tag]").value.trim();
        if (csvTag && csvTag !== defaultCsvTag) mapping.csv_custom_tag = csvTag;
        accounts[id] = mapping;
      }
      const cursor_hash_override = overrideCheckbox.checked ? overrideField.value.trim() : "";
      if (overrideCheckbox.checked && !cursor_hash_override) throw Error("Enter a cursor hash override or clear the checkbox.");
      const filename = section.querySelector("[data-filename-template]").value.trim();
      const destination = section.querySelector("[data-destination]").value.trim();
      const result = await api(path + "/configure", {accounts,ignore_accounts,account_aliases,cursor_hash_override,
        export_filename_template:filename === defaultCsvFilename ? "" : filename,
        firefly_tag_templates:section.querySelector("[data-tag-templates]").value.split(/\r?\n/).map(tag => tag.trim()).filter(Boolean),
        destination:destination === bank.default_export_directory ? "" : destination,enabled:section.querySelector("[data-enabled]").checked});
      if (result.job_id) queuedRunNotice(`Mappings saved. Queued job ${result.job_id}.`, [result.job_id]);
      else status("Mappings saved.");
      await refresh();
    });
    button("Sync now", "Queue a transaction pull for this bank. Live runs save the Plaid cursor when updates are staged. Dry runs preview changes.", async () => {
      const result = await api(path + "/action", {action:"sync"});
      queuedRunNotice(`Queued job ${result.job_id}.`, [result.job_id]);
    });
    button("Refresh accounts", "Reload bank account details and cached balances. Use Sync now to pull transactions.", async () => { await api(path + "/action", {action:"accounts"});await refresh();status("Account metadata and cached balances refreshed."); });
    button("Live balance", "Request a fresh balance from Plaid. This call can be slow and is billed separately.", async () => {
      if (!confirm("Request a separately billed live balance refresh? This can take 30 seconds or more.")) return;
      await api(path + "/action", {action:"balance"}); await refresh(); status("Live balance request completed.");
    });
    button("Renew authorization", "Select this bank for reauthorization. Prepare and open Link to continue.", async () => { $("bank-key").value = bank.key;$("link-mode").value = "update";$("link-form").scrollIntoView({behavior:"smooth"});status("Existing connection selected. Prepare Link, then open it to renew authorization."); });
    button("Set webhook URL", "Send the server’s configured webhook URL to Plaid for this connection.", async () => { await api(path + "/action", {action:"webhook"});status("Webhook URL update requested from Plaid. Check verified receipts for acknowledgement/delivery."); });
    button("Disconnect", "Revoke Plaid access and stop imports for this bank. Exported files and Firefly records are retained.", async () => {
      if (!confirm("Revoke this bank connection in Plaid and stop importing it? Exported CSV files and downstream records remain.")) {
        status("Disconnect cancelled.");
        return false;
      }
      showNotification({text:"Disconnecting this bank in Plaid…", pending:true});
      let result;
      try {
        result = await api(path + "/action", {action:"disconnect"});
      } catch (error) {
        if (error.paused) {
          const drafts = bankDrafts().filter(field => field.bank !== bank.key || field.attribute !== "data-enabled");
          refresh().then(() => restoreBankDrafts(drafts, {})).catch(() => {});
        }
        throw error;
      }
      const message = messageWithReference(result.message || "Disconnected in Plaid.", result.reference);
      const refreshed = await refresh().catch(() => false);
      status(refreshed ? `${message} See Deleted bank connections.` : `${message} Refresh the dashboard to see the updated state.`);
    }, true);
    bankList.append(section);
  }
  deletedSection.hidden = !deletedBankList.childElementCount;
  if (!bankList.childElementCount) bankList.textContent = "No active bank connections in this profile.";
  renderFireflyPickers(fireflyAccounts?.profile === selected ? fireflyAccounts.accounts : []);
}
function renderFireflyPickers(accounts) {
  for (const picker of $("banks").querySelectorAll("[data-firefly-picker]")) {
    const row = picker.closest("tr"), id = row.querySelector("[data-firefly]"), name = row.querySelector("[data-firefly-name]");
    picker.replaceChildren(new Option("Choose a Firefly asset account", ""), ...accounts.map(account =>
      new Option(`${account.name} · ${account.currency || "No currency"} (#${account.id})`, account.id)));
    picker.value = id.value;
    if (!picker.value) picker.selectedIndex = 0;
    if (!name.value && picker.value) name.value = accounts.find(account => account.id === picker.value).name;
    picker.hidden = accounts.length === 0;
    picker.onchange = () => {
      const account = accounts.find(entry => entry.id === picker.value);
      if (!account) return;
      id.value = account.id;
      name.value = account.name;
      if (/^[A-Z]{3}$/.test(account.currency)) row.querySelector("[data-currency]").value = account.currency;
    };
    id.oninput = () => {
      picker.value = id.value;
      if (!picker.value) picker.selectedIndex = 0;
      name.value = accounts.find(account => account.id === id.value)?.name || "";
    };
  }
}
function bankDrafts() {
  const drafts = [];
  const attributes = ["data-firefly", "data-firefly-name", "data-csv-custom-tag", "data-currency", "data-ignore", "data-importer", "data-direct-profile", "data-enabled", "data-destination",
    "data-account-alias", "data-override-hash", "data-cursor-override", "data-filename-template", "data-tag-templates", "data-replay-start"];
  for (const bank of $("banks").querySelectorAll("[data-bank]")) {
    for (const attribute of attributes) {
      for (const input of bank.querySelectorAll(`[${attribute}]`)) {
        const property = input.type === "checkbox" ? "checked" : "value";
        const original = input instanceof HTMLSelectElement
          ? (Array.from(input.options).find(option => option.defaultSelected) || input.options[0])?.value
          : property === "checked" ? input.defaultChecked : input.defaultValue;
        if (input[property] !== original) drafts.push({bank:bank.dataset.bank, account:input.closest("tr")?.dataset.account,
          attribute, property, value:input[property]});
      }
    }
  }
  return drafts;
}
function restoreBankDrafts(drafts, renames) {
  for (const field of drafts) {
    const bank = $("banks").querySelector(`[data-bank="${CSS.escape(field.bank)}"]`);
    const parent = field.account ? bank?.querySelector(`[data-account="${CSS.escape(field.account)}"]`) : bank;
    const input = parent?.querySelector(`[${field.attribute}]`);
    if (!input) continue;
    input[field.property] = field.attribute === "data-importer" && Object.hasOwn(renames, field.value) ? renames[field.value] : field.value;
    if (field.attribute === "data-override-hash") input.onchange();
  }
}
let jobDetail = null;
const jobDialog = $("job-dialog");
const jobLogSection = $("job-log-section");
const jobLog = $("job-log");
const jobAttempt = $("job-attempt");
const cancelJob = $("cancel-job");
const jobIsActive = job => job.state === "running" || job.state === "queued";

function clearJobDetail() {
  clearTimeout(jobDetail?.timer);
  jobDetail = null;
  $("job-context").textContent = "";
  $("job-state").textContent = "";
  $("job-refresh-error").textContent = "";
  $("job-events").replaceChildren();
  $("job-accounts").replaceChildren();
  $("job-account-results").hidden = true;
  $("job-attempt-control").hidden = true;
  cancelJob.hidden = true;
  jobLogSection.hidden = true;
}

$("jobs").addEventListener("click", event => {
  const button = event.target.closest("[data-job-id]");
  if (!button) return;
  const job = state.jobs.find(row => String(row.id) === button.dataset.jobId);
  clearJobDetail();
  jobDetail = {id:job.id, active:jobIsActive(job)};
  $("job-title").textContent = `Job ${job.id}`;
  $("job-context").textContent = `${job.bank_key} · ${job.trigger}`;
  $("job-state").textContent = "Loading progress…";
  jobDialog.showModal();
  refreshJobDetail(jobDetail);
});
jobDialog.addEventListener("close", () => {
  if (jobDialog.open || !jobDetail) return;
  const id = jobDetail.id;
  clearJobDetail();
  $("jobs").querySelector(`[data-job-id="${id}"]`)?.focus({preventScroll:true});
});

jobAttempt.addEventListener("change", () => {
  clearTimeout(jobDetail.timer);
  jobDetail = {...jobDetail, selectedRun:jobAttempt.value};
  jobLogSection.hidden = true;
  $("job-account-results").hidden = true;
  refreshJobDetail(jobDetail);
});

cancelJob.addEventListener("click", async () => {
  if (!confirm("Cancel this job? Any work already completed will be kept.")) return;
  const id = jobDetail.id;
  cancelJob.disabled = true;
  jobDetail.cancelling = true;
  try {
    await api(`/api/jobs/${id}/cancel`, {});
    if (jobDetail?.id !== id) return;
    clearTimeout(jobDetail.timer);
    jobDetail = {...jobDetail, cancelling:false};
    refreshJobDetail(jobDetail);
  } catch (error) {
    if (jobDetail?.id !== id) return;
    jobDetail.cancelling = false;
    cancelJob.disabled = false;
    $("job-refresh-error").textContent = error.message;
  }
});

const missingDeliveryDiagnostic = "No specific delivery failure reason was saved for this attempt.";
function displayRunMessage(message) {
  return message.replace("Delivery stopped before this account finished. Check the worker logs for the matching run.",
    missingDeliveryDiagnostic);
}

function accountDiagnostic(row) {
  if (row.diagnostic) return displayRunMessage(row.diagnostic);
  return row.error_code === "DELIVERY_FAILED" ? missingDeliveryDiagnostic : "";
}

function renderJobAccounts(selection, bankKey, results) {
  const section = $("job-account-results");
  section.hidden = !results.length;
  const snapshot = JSON.stringify(results);
  if (selection.accounts === snapshot) return;
  selection.accounts = snapshot;
  const bank = state?.connections.find(connection => connection.key === bankKey);
  const names = new Map((bank?.metadata || []).map(account => [account.account_id, account.name]));
  const rows = [...results].sort((a, b) =>
    Number(Boolean(b.error_code || b.diagnostic)) - Number(Boolean(a.error_code || a.diagnostic)));
  table("job-accounts", ["Account", "Result", "Delivered / review", "Details"], rows.map(row => {
    const name = bank?.config.account_aliases?.[row.account_id] || names.get(row.account_id);
    const detail = accountDiagnostic(row) || (Object.hasOwn(errorHelp, row.error_code) ? errorHelp[row.error_code] : "");
    const lines = [detail, row.error_code,
      row.review_external_id && `Transaction reference: ${row.review_external_id}`,
      row.output_path && `Output: ${row.output_path}`].filter(Boolean);
    return [name ? `${name} · ${row.account_id}` : row.account_id, row.status.replaceAll("_", " "),
      `${row.counts.delivered} / ${row.counts.review}`, {deliveryDetail:lines.join("\n") || "—",
        accountResultId:row.has_failed_transaction ? row.id : null}];
  }));
}

function renderJobDetail(selection, {job, run, attempts, events, account_results:accountResults}) {
  const options = '<option value="">Latest attempt</option>' + attempts.map(attempt => {
    const label = attempt.attempt ? `Attempt ${attempt.attempt}` : `Run ${attempt.id}`;
    const outcome = attempt.finished ? runOutcomeLabels[attempt.status] || attempt.status
      : job.state === "running" && job.attempts === attempt.attempt ? "Running" : "Interrupted";
    return `<option value="${escape(attempt.id)}">${escape(label)} · ${escape(outcome)}</option>`;
  }).join("");
  if (selection.options !== options) {
    selection.options = options;
    jobAttempt.innerHTML = options;
    jobAttempt.value = selection.selectedRun || "";
  }
  const startingAttempt = attempts.length && job.state === "running" && attempts[0].attempt !== job.attempts;
  $("job-attempt-control").hidden = attempts.length < 2 && !startingAttempt;
  const restoreFocus = document.activeElement === cancelJob;
  cancelJob.hidden = !jobIsActive(job) || Boolean(job.cancel_requested);
  cancelJob.disabled = Boolean(selection.cancelling);
  if (cancelJob.hidden && restoreFocus) jobDialog.querySelector("[autofocus]").focus();
  const labels = {queued:"Queued", running:"Running", done:"Done", failed:"Failed", cancelled:"Cancelled"};
  const cancelling = jobIsActive(job) && job.cancel_requested;
  const status = [cancelling ? "Cancellation requested" : labels[job.state] || job.state];
  if (job.attempts) status.push(`Attempt ${job.attempts}`);
  if (cancelling) {
    status.push("Waiting for the worker to stop.");
  } else if (job.state === "running" && (!selection.selectedRun || run?.attempt === job.attempts)) {
    status.push(events.at(-1)?.message || (run ? "Worker started." : "Waiting for the worker to start the run."));
  } else if (job.state === "queued" && job.last_error) {
    status.push(`Retry available ${date(job.available)}`);
  }
  const message = status.join(" · ");
  if ($("job-state").textContent !== message) $("job-state").textContent = message;
  renderJobAccounts(selection, job.bank_key, accountResults);
  const entries = [];
  if (run) {
    const label = run.attempt ? `Attempt ${run.attempt} started (run ${run.id}).` : `Run ${run.id} started.`;
    entries.push({at:run.started, message:label}, ...events);
  }
  if (run?.finished) {
    const outcome = runOutcomeLabels[run.status] || run.status.replaceAll("_", " ");
    const result = [outcome, `Data sync: ${runOutcome(run.sync_status)}`, `Delivery: ${runOutcome(run.delivery_status)}`];
    if (run.error_code) result.push(run.error_code);
    if (run.request_id) result.push(`Request ID: ${run.request_id}`);
    entries.push({at:run.finished, message:result.join(" · ")});
  }
  const selectedWasCancelled = run?.attempt === job.attempts && (!run.finished || run.finished >= job.cancel_requested);
  if (job.cancel_requested && (!selection.selectedRun || selectedWasCancelled)) {
    entries.push({at:job.cancel_requested, message:"Cancellation requested by an administrator."});
    entries.sort((first, second) => first.at - second.at);
  }
  if (!entries.length) {
    jobLogSection.hidden = true;
    return;
  }
  const markup = entries.map(entry => `<li><time>${escape(date(entry.at))}</time>${escape(displayRunMessage(entry.message))}</li>`).join("");
  if (jobLogSection.hidden || selection.markup !== markup) {
    const follow = jobLogSection.hidden || selection.runId !== run?.id ||
      jobLog.scrollHeight - jobLog.scrollTop - jobLog.clientHeight <= 2;
    selection.markup = markup;
    selection.runId = run?.id;
    $("job-events").innerHTML = markup;
    jobLogSection.hidden = false;
    if (follow) jobLog.scrollTop = jobLog.scrollHeight;
  }
}

async function refreshJobDetail(selection) {
  if (jobDetail !== selection || !jobDialog.open) return;
  try {
    const suffix = selection.selectedRun ? `?run=${encodeURIComponent(selection.selectedRun)}` : "";
    const detail = await api(`/api/jobs/${selection.id}${suffix}`);
    if (jobDetail !== selection || !jobDialog.open) return;
    $("job-refresh-error").textContent = "";
    renderJobDetail(selection, detail);
    if (!jobIsActive(detail.job)) {
      if (selection.active) refresh(false, {activityOnly:true, background:true}).catch(() => {});
      return;
    }
    selection.active = true;
  } catch (error) {
    if (jobDetail !== selection || !jobDialog.open) return;
    if (error.status === 404) {
      $("job-state").textContent = "Job details are unavailable.";
      return;
    }
    $("job-refresh-error").textContent = "Could not refresh job progress. Retrying…";
  }
  selection.timer = setTimeout(() => refreshJobDetail(selection), 2000);
}

const runTransactionDialog = $("run-transaction-dialog");
const runTransactionList = $("run-transactions");
const runTransactionPrevious = $("run-transaction-previous");
const runTransactionNext = $("run-transaction-next");
let runTransactionRequest = null;

function clearRunTransactions() {
  runTransactionRequest = null;
  $("run-transaction-context").textContent = "";
  $("run-transaction-status").textContent = "";
  runTransactionList.replaceChildren();
  runTransactionList.hidden = true;
  runTransactionPrevious.hidden = true;
  runTransactionNext.hidden = true;
}

$("runs").addEventListener("click", event => {
  const button = event.target.closest("[data-run-id]");
  if (!button) return;
  $("run-transaction-title").textContent = `Pull run ${button.dataset.runId}`;
  runTransactionDialog.showModal();
  loadRunTransactions(button.dataset.runId, 1);
});
runTransactionDialog.addEventListener("close", () => {
  if (runTransactionDialog.open || !runTransactionRequest) return;
  const {id} = runTransactionRequest;
  clearRunTransactions();
  $("runs").querySelector(`[data-run-id="${id}"]`)?.focus({preventScroll:true});
});
for (const [id, offset] of [["run-transaction-refresh", 0], ["run-transaction-previous", -1], ["run-transaction-next", 1]]) {
  $(id).onclick = () => {
    if (runTransactionRequest) loadRunTransactions(runTransactionRequest.id, runTransactionRequest.page + offset);
  };
}

function renderRunTransactions({run, pulls, transactions, page, page_size:pageSize, total}) {
  $("run-transaction-context").textContent = `${run.bank_key} · ${run.trigger} · ${date(run.started)}`;
  const labels = {sync:"Transaction sync", replay:"Replay history", dry_run:"Dry run"};
  const bank = state?.connections.find(connection => connection.key === run.bank_key);
  const accountNames = new Map((bank?.metadata || []).map(account => [account.account_id, account.name]));
  const pullById = new Map(pulls.map(pull => [pull.id, pull]));
  let lastPull;
  runTransactionList.innerHTML = transactions.map(row => {
    const tx = row.details;
    let heading = "";
    if (row.pull_id !== lastPull) {
      const pull = pullById.get(row.pull_id);
      heading = `<h3>${escape(labels[pull.kind] || pull.kind)} <span class="help">${escape(date(pull.fetched_at))}</span></h3>`;
      lastPull = row.pull_id;
    }
    const account = bank?.config.account_aliases?.[tx.account_id] || accountNames.get(tx.account_id) || tx.account_id;
    const amount = tx.amount == null ? "" : [tx.amount, tx.iso_currency_code || tx.unofficial_currency_code].filter(value => value != null).join(" ");
    const summary = [row.change, tx.date, tx.merchant_name || tx.name || tx.transaction_id, amount, account].filter(Boolean).join(" · ");
    const fields = [
      ["Transaction ID", tx.transaction_id], ["Plaid account ID", tx.account_id], ["Authorized date", tx.authorized_date],
      ["Plaid name", tx.name], ["Original bank description", tx.original_description],
      ["Category", tx.personal_finance_category?.detailed || tx.personal_finance_category?.primary],
      ["Payment channel", tx.payment_channel], ["Pending", tx.pending == null ? null : tx.pending ? "Yes" : "No"]
    ].filter(([, value]) => value != null && value !== "");
    return `${heading}<details class="run-transaction"><summary>${escape(summary)}</summary>
      <dl class="run-transaction-fields">${fields.map(([label, value]) => `<dt>${label}</dt><dd>${escape(value)}</dd>`).join("")}</dl>
      <details><summary>All Plaid fields (JSON)</summary><pre>${escape(JSON.stringify(tx, null, 2))}</pre></details>
      </details>`;
  }).join("");
  runTransactionList.hidden = !transactions.length;
  runTransactionList.scrollTop = 0;
  runTransactionPrevious.hidden = page <= 1;
  runTransactionNext.hidden = page * pageSize >= total;
  $("run-transaction-status").textContent = total
    ? `Showing ${(page - 1) * pageSize + 1}–${(page - 1) * pageSize + transactions.length} of ${total} transaction changes.`
    : pulls.length ? "Plaid returned no transaction changes."
      : run.status === "running" ? "No completed pull yet." : "No transaction history was recorded for this run.";
}

async function loadRunTransactions(id, page) {
  const request = {id, page};
  runTransactionRequest = request;
  $("run-transaction-status").textContent = "Loading transactions…";
  for (const button of [runTransactionPrevious, runTransactionNext]) button.disabled = true;
  try {
    const result = await api(`/api/runs/${id}/transactions?page=${page}`);
    if (runTransactionRequest !== request || !runTransactionDialog.open) return;
    request.page = result.page;
    renderRunTransactions(result);
  } catch (error) {
    if (runTransactionRequest !== request || !runTransactionDialog.open) return;
    $("run-transaction-status").textContent = error.status === 404
      ? "This run is no longer available." : "Could not load transactions. Use Refresh transactions to try again.";
    runTransactionList.replaceChildren();
    runTransactionList.hidden = true;
  } finally {
    if (runTransactionRequest === request) {
      for (const button of [runTransactionPrevious, runTransactionNext]) button.disabled = false;
    }
  }
}

function renderHistory() {
  if ($("view-history").contains(helpTrigger)) hideHelp();
  table("runs", ["Run", "Bank", "Trigger", "Started", "Finished", "Status", "Data sync", "Delivery", "Error / request ID"],
    state.runs.map(r => [{runId:r.id},r.bank_key,r.trigger,date(r.started),date(r.finished),r.status,runOutcome(r.sync_status),runOutcome(r.delivery_status),errorCell(r.error_code, r.request_id)]));
  table("account-runs", ["Run", "Time triggered", "Account", "Result", "Added / modified / removed", "Delivered / review", "Output / error"],
    state.account_runs.map(r => {
      const detail = [accountDiagnostic(r), r.review_external_id || r.output_path].filter(Boolean).join(" / ");
      return [r.run_id,date(r.triggered_at),r.account_id,r.status,`${r.counts.added} / ${r.counts.modified} / ${r.counts.removed}`,
        `${r.counts.delivered} / ${r.counts.review}`,errorCell(r.error_code, detail, "", r.has_failed_transaction ? r.id : null)];
    }));
  table("sessions", ["Bank / profile", "Action", "Started", "Result", "Session ID", "Error"], state.link_sessions.map(r => [r.bank_key + " / " + r.profile,r.mode,date(r.created),r.state,r.link_session_id,errorCell(r.error_code)]));
  const focusedJob = document.activeElement.dataset.jobId;
  table("jobs", ["Job", "Bank", "Trigger", "Status", "Attempts", "Available", "Error"],
    state.jobs.map(r => [{jobId:r.id},r.bank_key,r.trigger,
      jobIsActive(r) && r.cancel_requested ? "cancelling" : r.state,r.attempts,date(r.available),errorCell(r.last_error)]));
  if (focusedJob) $("jobs").querySelector(`[data-job-id="${focusedJob}"]`)?.focus({preventScroll:true});
  table("receipts", ["Received", "Item", "Event", "Outcome"], state.receipts.map(r => [date(r.received),r.item_id,
    r.webhook_type === "ITEM" && r.webhook_code === "ERROR" ? errorCell("ERROR", "", "ITEM / ") : `${r.webhook_type} / ${r.webhook_code}`,r.outcome]));
  table("audit", ["Time", "Action", "Target / details"], state.audit.map(r => [date(r.at),r.action,r.target]));
  $("reviews").replaceChildren();
  const reviews = state.reconciliation.filter(r => r.status !== "review_acknowledged");
  if (!reviews.length) $("reviews").textContent = "No unresolved review records.";
  for (const record of reviews) {
    const p = document.createElement("p");p.textContent = record.external_id + " · " + record.status + " ";
    const b = document.createElement("button");b.className = "secondary";b.textContent = "Acknowledge reviewed";
    b.setAttribute("aria-description", "Mark the item as reviewed after checking Firefly. This action only updates the review record.");
    b.onclick = () => action(b, async () => {
      if (!confirm("Have you reviewed and corrected the destination as needed? This only acknowledges the review.")) return;
      await api("/api/reconciliation", {external_id:record.external_id});await refresh(false, {activityOnly:true});
    });p.append(b);$("reviews").append(p);
  }
}
async function recordLink(event, meta = {}) {
  if (!link) return;
  try { await api(`/api/link/${link.id}/event`, {event,link_session_id:meta.link_session_id,error_code:meta.error_code}); } catch (_) { /* No token-bearing event logging. */ }
}
function clearLink() { sessionStorage.removeItem("connector-link");link = null;pendingFinish = null;$("retry-link").hidden = true;$("open-link").disabled = true;if (linkHandler) linkHandler.destroy();linkHandler = null; }
async function finishLink() {
  if (!link || !pendingFinish) return;
  const button = $("retry-link"); button.disabled = true;
  try { await api(`/api/link/${link.id}/finish`,pendingFinish);clearLink();await refresh();status("Connection saved and initial sync queued. Map the retrieved accounts when the worker has fetched them."); }
  catch (error) {
    button.hidden = false;
    const retry = "Retry saving this result before starting a new connection.";
    if (isErrorCode(error.message)) status(retry, true, error.message);
    else status(`${error.message} ${retry}`, true);
  }
  finally {button.disabled = false;}
}
function initializeLink(resume = false) {
  if (!window.Plaid) throw Error("Plaid Link did not load. Check browser network access and reload.");
  if (linkHandler) linkHandler.destroy();
  const options = {token:link.link_token,
    onLoad:() => { $("open-link").disabled = false;if (resume) queueMicrotask(() => linkHandler.open()); },
    onEvent:(event, meta) => { if (["OPEN","SELECT_INSTITUTION","OPEN_OAUTH","HANDOFF"].includes(event)) recordLink(event, meta); },
    onSuccess:async (public_token, metadata) => {
      $("open-link").disabled = true;pendingFinish = {public_token,institution:metadata.institution,link_session_id:metadata.link_session_id};
      status("Saving the authorized connection…");await finishLink();
    },
    onExit:async (error, metadata) => {
      await recordLink("EXIT", {...metadata,error_code:error?.error_code});clearLink();await refresh();
      if (!error) status("Link closed. You can prepare another session.");
      else {
        const message = error.display_message && error.display_message !== error.error_code ? error.display_message : "Link ended.";
        status(`${message} Prepare a new session to retry.`, true, error.error_code);
      }
    }
  };
  if (resume) options.receivedRedirectUri = location.href;
  linkHandler = Plaid.create(options);
}
$("login-form").onsubmit = e => {e.preventDefault();action(e.submitter || $("login-form").querySelector("button"),async () => {
  const result = await api("/api/login",{password:$("login-password").value});csrf = result.csrf;$("login-password").value = "";activate();await refresh(true);if (!restoreLink()) status("Signed in. Manage profiles and connections below.");
});};
$("logout").onclick = () => action($("logout"),async () => {if (link) await recordLink("EXIT");await api("/api/logout",{});clearLink();showLogin();status("Signed out.");});
$("refresh").onclick = () => action($("refresh"),async () => {await refresh();status("Status refreshed. Unsaved profile settings have been retained; account mapping rows were reloaded.");});
$("refresh-activity").onclick = refreshActivity;
$("profile-select").onchange = () => {selected = $("profile-select").value;editProfile(selected);renderBanks();};
$("new-profile").onclick = () => {editProfile("");$("profile-editor").open = true;$("profile-id").focus();};
$("load-firefly-accounts").onclick = event => action(event.currentTarget, async () => {
  const profile = profileValue();
  const {accounts} = await api(`/api/profiles/${encodeURIComponent(profile)}/firefly-accounts`, {});
  if (!state || selected !== profile) return;
  fireflyAccounts = {profile, accounts};
  renderFireflyPickers(accounts);
  status(accounts.length ? `Loaded ${accounts.length} Firefly asset account(s).` : "Firefly has no asset accounts for this token.");
});
function addImporterCard(base, profile) {
  const list = $("importer-profile-list");
  const names = new Set(Array.from(list.querySelectorAll("[data-importer-name]"), input => input.value.trim()));
  let name = base.slice(0, 80);
  for (let number = 2; names.has(name); number++) {
    const suffix = `-${number}`;
    name = base.slice(0, 80 - suffix.length) + suffix;
  }
  const card = document.createElement("details");
  importerCard(card, name, profile);
  list.append(card);
  syncImporterJson();
  card.querySelector("[data-importer-name]").focus();
  return card;
}
$("add-importer-profile").onclick = () => addImporterCard("importer-profile");
$("add-direct-profile").onclick = () => {
  const card = directProfileCard("");
  $("direct-profile-list").append(card);
  card.querySelector("[data-direct-name]").focus();
};
$("direct-profile-list").addEventListener("input", event => {
  if (event.target.matches("[data-direct-name]")) {
    event.target.closest("details").querySelector("summary").textContent = event.target.value.trim() || "New direct mode profile";
  }
});
$("direct-profile-list").addEventListener("click", event => {
  const button = event.target.closest("button");
  if (!button) return;
  if (button.matches("[data-remove-direct]")) {
    button.closest("details").remove();
  } else if (button.matches("[data-add-direct-source]")) {
    addDirectSource(button.previousElementSibling).focus();
  } else {
    const row = button.closest(".direct-source-row");
    if (!row) return;
    const list = row.parentElement;
    if (button.matches("[data-direct-remove]")) {
      row.remove();
      list.nextElementSibling.focus();
    } else {
      if (button.matches("[data-direct-up]")) row.previousElementSibling.before(row);
      if (button.matches("[data-direct-down]")) row.nextElementSibling.after(row);
      row.querySelector("select").focus();
    }
    updateDirectSourceRows(list);
  }
});
$("profile-form").addEventListener("invalid", event => {
  for (let details = event.target.closest("details"); details; details = details.parentElement.closest("details")) details.open = true;
}, true);
$("profile-importers").addEventListener("input", () => { advancedImporterEdited = true; });
$("check-importer-profiles").onclick = event => action(event.currentTarget, () => checkAdvancedProfiles(false));
$("load-importer-profiles").onclick = event => action(event.currentTarget, () => checkAdvancedProfiles(true));
$("discard-importer-edits").onclick = () => { advancedImporterEdited = false; syncImporterJson(); status("Advanced edits discarded."); };
$("importer-profile-list").addEventListener("input", event => {
  const input = event.target;
  if (input.matches("[data-importer-name]")) input.closest(".importer-card").querySelector("summary").textContent = input.value.trim() || "Importer profile";
  if (input.matches("[data-column-header]")) input.closest("tr").dataset.autoHeader = "false";
  if (input.matches("[data-column-field]")) {
    const row = input.closest("tr"), header = row.querySelector("[data-column-header]");
    if (row.dataset.autoHeader === "true" || !header.value) {
      const label = importerHeader(input.value);
      const siblings = new Set(Array.from(row.parentElement.querySelectorAll("[data-column-header]"), item => item === header ? "" : item.value));
      header.value = label;
      for (let suffix = 2; siblings.has(header.value); suffix++) header.value = `${label} ${suffix}`;
      row.dataset.autoHeader = "true";
    }
  }
  if (input.matches("[data-importer-config]")) { input.dataset.pending = "true"; return; }
  if (!input.matches("[data-importer-file]")) syncImporterJson();
});
$("importer-profile-list").addEventListener("change", async event => {
  const input = event.target;
  if (!input.matches("[data-importer-file]") || !input.files.length) return;
  const file = input.files[0], card = input.closest(".importer-card");
  try {
    const text = await file.text();
    if (!card.isConnected || input.files[0] !== file) return;
    const draft = card.querySelector("[data-importer-config]");
    draft.value = text;
    draft.dataset.pending = "true";
    status("File ready. Check or load the configuration.");
  } catch (_) {
    status("Could not read the selected file.", true);
  } finally {
    if (input.files[0] === file) input.value = "";
  }
});
$("importer-profile-list").addEventListener("click", event => {
  const target = event.target, card = target.closest(".importer-card");
  if (!card) return;
  if (target.closest("[data-duplicate-importer]")) {
    const name = card.querySelector("[data-importer-name]").value.trim() || "importer-profile";
    const clone = addImporterCard(`${name.slice(0, 75)}-copy`, {...JSON.parse(card.dataset.profileExtras),
      csv:readImporterCsv(card), importer_config:JSON.parse(card.dataset.importerConfig)});
    const source = card.querySelector("[data-importer-config]"), draft = clone.querySelector("[data-importer-config]");
    if (source.dataset.pending === "true") { draft.value = source.value; draft.dataset.pending = "true"; }
  }
  if (target.closest("[data-add-column], [data-remove-column]")) {
    if (target.closest("[data-add-column]")) addImporterColumn(card);
    else target.closest("tr").remove();
    syncImporterJson();
  }
  const download = target.closest("[data-download-mock]");
  if (download) action(download, () => downloadMockCsv(card));
  const downloadJson = target.closest("[data-download-mock-json]");
  if (downloadJson) action(downloadJson, () => downloadMockJson(card));
  const configAction = target.closest("[data-check-config], [data-load-config]");
  if (configAction) action(configAction, () => checkFireflyConfig(card, configAction.hasAttribute("data-load-config")));
  if (target.closest("[data-remove-importer]")) { card.remove(); syncImporterJson(); }
});
$("profile-form").onsubmit = e => {e.preventDefault();action(e.submitter,async () => {
  const id = $("profile-id").value.trim();
  if (advancedImporterEdited) throw Error("Load the edited advanced JSON before saving, or discard the advanced edits.");
  const importerProfiles = readImporterCards();
  const directProfiles = readDirectProfiles();
  const renames = Object.fromEntries(Array.from($("importer-profile-list").querySelectorAll(".importer-card"), card =>
    [card.dataset.originalName, card.querySelector("[data-importer-name]").value.trim()]).filter(([old, name]) => old && old !== name));
  const drafts = id === selected ? bankDrafts() : [];
  if (Object.keys(renames).length) {
    const changes = Object.entries(renames).map(([old, name]) => {
      const affected = state.connections.filter(bank => bank.profile === id && bank.status !== "disconnected").flatMap(bank =>
        Object.values(bank.config.accounts || {}).filter(mapping => mapping.importer_profile === old)).length;
      return `${old} → ${name} (${affected} saved account mapping(s))`;
    });
    if (!confirm(`Apply these importer profile renames?\n${changes.join("\n")}`)) return;
  }
  await api("/api/profiles",{id,name:$("profile-name").value.trim(),importer_renames:renames,config:{mode:$("profile-mode").value,dry_run:$("profile-dry").value === "true",firefly_url:$("profile-url").value.trim(),firefly_token:$("profile-token").value.trim(),import_start_date:$("profile-start").value,importer_profiles:importerProfiles,direct_profiles:directProfiles,notifications:readNotifications()}});
  fireflyAccounts = null;
  selected = id;await refresh(true);restoreBankDrafts(drafts, renames);
  status("Profile saved. Live mode enables actual imports; dry run preserves cursors.");
});};
$("delete-profile").onclick = () => action($("delete-profile"),async () => {if (!confirm("Delete this empty profile? Profiles with connection history are retained.")) return;await api(`/api/profiles/${encodeURIComponent(profileValue())}/delete`,{});selected = "";await refresh(true);status("Empty profile deleted.");});
$("link-form").onsubmit = e => {e.preventDefault();action($("prepare-link"),async () => {
  if (link) throw Error("Close the existing prepared session first.");
  link = await api("/api/link/start",{profile:profileValue(),key:$("bank-key").value.trim(),countries:$("countries").value.split(","),days:Number($("history-days").value),update:$("link-mode").value === "update",allow_duplicate:$("separate-login").checked});
  sessionStorage.setItem("connector-link",JSON.stringify(link));initializeLink();status("Link is prepared. Select Add / renew bank account.");
});};
$("open-link").onclick = () => linkHandler?.open();
$("cancel-link").onclick = () => action($("cancel-link"),async () => {if (link) await recordLink("EXIT");clearLink();await refresh();status("Prepared session closed.");});
$("retry-link").onclick = finishLink;
$("recover").onclick = () => action($("recover"), async () => {
  if (!confirm("Queue one recovery sync for each enabled bank?")) return;
  const result = await api("/api/recover", {});
  if (result.queued) queuedRunNotice(`Queued recovery for ${result.queued} connection(s).`, result.job_ids);
  else status("No enabled connections to queue.");
});
function clearImportReview() {
  reviewedImport = null;
  $("import-review").hidden = true;
  $("import-review-details").textContent = "";
  $("import-review-banks").replaceChildren();
  $("import-review-mappings").replaceChildren();
  $("confirm-import").disabled = true;
}
$("import-form").addEventListener("input", clearImportReview);
$("import-file").addEventListener("change", async event => {
  const input = event.target, file = input.files[0];
  if (!file) return;
  const documentInput = $("import-document");
  clearImportReview();
  documentInput.value = "";
  try {
    const text = await file.text();
    if (input.files[0] !== file || documentInput.value) return;
    clearImportReview();
    documentInput.value = text;
  } catch (_) {
    status("Could not read the selected export file.", true);
  } finally {
    if (input.files[0] === file) input.value = "";
  }
});
function profileImportRequest() {
  return {profile:$("import-profile").value.trim(), document:$("import-document").value,
    password:$("import-password").value, profiles_only:$("import-profiles-only").checked};
}
$("import-form").onsubmit = e => {e.preventDefault();action(e.submitter,async () => {
  clearImportReview();
  const request = profileImportRequest();
  const preview = await api("/api/import/preview", request);
  const current = profileImportRequest();
  if (!state || Object.keys(request).some(key => request[key] !== current[key])) return;
  $("import-review").hidden = false;
  $("import-review-details").textContent = [
    `${preview.new_profile ? "New" : "Existing"} profile ${preview.profile} (${preview.environment})`,
    `${preview.mode === "direct" ? "Direct import" : "Data Importer"} · ${preview.dry_run ? "Dry run" : "Live"}`,
    ...(request.profiles_only ? ["Delivery profiles only"] : []),
    `Importer profiles: ${preview.importer_profiles.join(", ") || "None"}`,
    ...((preview.direct_profiles || []).length ? [`Direct mode profiles: ${preview.direct_profiles.join(", ")}`] : []),
    ...preview.conflicts, ...preview.warnings
  ].join("\n");
  if (preview.banks.length) table("import-review-banks", ["Bank", "Action", "Mapped accounts", "Ignored accounts", "CSV destination"],
    preview.banks.map(bank => [bank.key, bank.action, bank.mappings, bank.ignored, bank.destination]));
  const mappings = preview.banks.flatMap(bank => bank.account_mappings.map(mapping =>
    [bank.key, mapping.account, mapping.firefly_account_id, mapping.currency,
      mapping.importer_profile || "None", mapping.direct_profile || "Built-in mapping"]));
  if (mappings.length) table("import-review-mappings", ["Bank", "Plaid account", "Firefly account ID", "Currency", "Importer profile", "Direct mode profile"], mappings);
  if (!preview.conflicts.length) { reviewedImport = request; $("confirm-import").disabled = false; }
});};
$("confirm-import").onclick = event => action(event.currentTarget, async () => {
  if (!reviewedImport) return;
  const request = reviewedImport;
  clearImportReview();
  const result = await api("/api/import", request);
  $("import-document").value = "";$("import-password").value = "";$("import-profiles-only").checked = false;selected = request.profile;
  await refresh(true);status(result.imported ? `Imported ${result.imported} bank(s). Review destinations and account mappings.`
    : request.profiles_only ? "Delivery profiles imported." : "Configuration imported.");
}).then(() => { $("confirm-import").disabled = !reviewedImport; });
$("export-form").onsubmit = e => {e.preventDefault();action(e.submitter,async () => {
  $("export-document").value = "";const encrypted = $("export-format").value === "encrypted";
  const result = await api("/api/export",{profile:profileValue(),encrypted,password:$("export-password").value});
  $("export-document").value = JSON.stringify(result,null,2);$("export-password").value = "";status(encrypted ? "Encrypted export ready. Keep the password separate." : "Plaintext export ready; it contains access tokens. Keep it private.");
});};
$("copy-export").onclick = () => action($("copy-export"),async () => {if (!$("export-document").value) return;try {await navigator.clipboard.writeText($("export-document").value);status("Export copied.");}catch (_) {$("export-document").select();status("Select and copy the JSON manually.");}});
$("download-export").onclick = () => {if (!$("export-document").value) return;const url = URL.createObjectURL(new Blob([$("export-document").value],{type:"application/json"})),a = document.createElement("a");a.href = url;a.download = "plaid-link-export.json";a.click();setTimeout(() => URL.revokeObjectURL(url),1000);};
$("clear-export").onclick = () => {$("export-document").value = "";$("export-password").value = "";};
$("retention-form").onsubmit = e => {e.preventDefault();action(e.submitter,async () => {if (!confirm("Permanently prune old history? Active state and deduplication ledger will be retained.")) return;await api("/api/maintenance",{history_days:Number($("retention-days").value)});await refresh();status("History pruned; active data retained.");});};
$("clear-transaction-history").onclick = event => action(event.currentTarget, async () => {
  if (!confirm("Permanently clear saved transactions, failed payloads, and logs from past runs? Active work, bank connections, credentials, and sign-in sessions will be kept.")) return;
  await api("/api/maintenance", {clear_history:true});
  await refresh(false, {activityOnly:true});
  status("Transaction history cleared. Active work and sync state were kept.");
});
function downloadBlob(blob, name) {const url=URL.createObjectURL(blob),a=document.createElement("a");a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
function downloadJson(value, name) {
  downloadBlob(new Blob([JSON.stringify(value, null, 2) + "\n"], {type:"application/json"}), name);
}
function renderDebugLog() {
  const output = $("debug-log");
  output.value = debugLog.map(entry => `[${entry.at}] ${entry.action}: ${entry.result}`).join("\n");
  output.scrollTop = output.scrollHeight;
}
function logDebug(action, result) {
  debugLog.push({at:new Date().toISOString(), action, result});
  if (debugLog.length > 200) debugLog.shift();
  renderDebugLog();
}
function diagnosticState() {
  const keys = ["profiles", "connections", "runs", "account_runs", "jobs", "link_sessions", "receipts", "audit", "reconciliation"];
  return {
    schema_version:1,
    exported_at:new Date().toISOString(),
    service_counts:Object.fromEntries(keys.map(key => [key, state[key].length])),
    connections:state.connections.map(connection => ({status:connection.status, enabled:Boolean(connection.enabled),
      accounts:connection.metadata.length, mapped:Object.keys(connection.config.accounts || {}).length,
      ignored:(connection.config.ignore_accounts || []).length})),
    editor:{mode:$("profile-mode").value, dry_run:$("profile-dry").value === "true", pending_profiles_json:advancedImporterEdited,
      edited_mapping_fields:bankDrafts().map(field => field.attribute),
      importer_profiles:Array.from(document.querySelectorAll(".importer-card"), card => {
        const csv = readImporterCsv(card);
        return {encoding:csv.encoding, delimiter:Object.keys(fireflyDelimiters).find(key => fireflyDelimiters[key] === csv.delimiter) || "custom",
          include_header:csv.include_header, amount_sign:csv.amount_sign, line_ending:csv.line_ending,
          decimal_separator:csv.decimal_separator, thousands_separator:csv.thousands_separator,
          fields:csv.columns.map(column => column.field),
          blank_headers:csv.columns.flatMap((column, index) => column.header ? [] : [index + 1]),
          duplicate_headers:csv.columns.flatMap((column, index) => csv.columns.findIndex(other => other.header === column.header) < index ? [index + 1] : []),
          blank_constants:csv.columns.flatMap((column, index) => column.field === "constant" && !column.value ? [index + 1] : []),
          pending_rename:Boolean(card.dataset.originalName && card.dataset.originalName !== card.querySelector("[data-importer-name]").value.trim()),
          pending_importer_json:card.querySelector("[data-importer-config]").dataset.pending === "true",
          has_loaded_config:Object.keys(JSON.parse(card.dataset.importerConfig)).length > 0};
      })},
    log:debugLog
  };
}
$("export-debug-state").onclick = event => action(event.currentTarget, () => {
  downloadJson(diagnosticState(), "connector-debug-state.json");
  status("Diagnostics state downloaded.");
});
$("download-debug-log").onclick = () => {
  downloadBlob(new Blob([$("debug-log").value], {type:"text/plain"}), "connector-debug.log");
};
async function copyDiagnostic(field, message) {
  try { await navigator.clipboard.writeText(field.value); status(message); }
  catch (_) { field.select(); status("Copy the selected text manually."); }
}
$("copy-debug-log").onclick = event => action(event.currentTarget, () => copyDiagnostic($("debug-log"), "Debug log copied."));
$("copy-debug-state").onclick = event => action(event.currentTarget, () => {
  $("debug-state-preview").hidden = false;
  $("debug-state").value = JSON.stringify(diagnosticState(), null, 2);
  return copyDiagnostic($("debug-state"), "Diagnostic state copied.");
});
$("clear-debug-log").onclick = () => { debugLog.length = 0; renderDebugLog(); };
$("download-sqlite").onclick=()=>action($("download-sqlite"),async()=>{
  const response=await fetch("/api/database/export",{method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":csrf},body:"{}"});
  if(!response.ok)throw Error("SQLite export failed. Check your session and server storage.");
  downloadBlob(await response.blob(),"connector.sqlite");status("SQLite snapshot downloaded. Keep the matching encryption key separately; restore only with all services stopped.");
});
$("recovery-export-form").onsubmit=e=>{e.preventDefault();action(e.submitter,async()=>{
  const document=await api("/api/recovery/export",{kind:$("recovery-kind").value,password:$("recovery-password").value});
  $("recovery-password").value="";downloadBlob(new Blob([JSON.stringify(document)],{type:"application/json"}),"connector-recovery.json");
  status("Encrypted recovery bundle downloaded. Keep the password separately; full database bundles require offline restore.");
});};
$("recovery-import-form").onsubmit=e=>{e.preventDefault();action(e.submitter,async()=>{
  const result=await api("/api/recovery/import",{document:$("recovery-input").value,password:$("recovery-import-password").value});
  $("recovery-input").value="";$("recovery-import-password").value="";await refresh(true);
  status(`Imported ${result.profiles} profile(s) and ${result.connections} connection(s). Connections are paused until you review and enable them.`);
});};
const settingsFields = {
  job_retries:"settings-job-retries", retry_delay_seconds:"settings-retry-delay",
  history_days:"settings-retention", notification_seconds:"settings-notice-duration"
};
function applyRetentionDefault(settings) {
  const input = $("retention-days");
  const untouched = input.value === input.defaultValue;
  input.defaultValue = settings.history_days;
  if (untouched) input.value = settings.history_days;
}
function renderScheduleNextRun(settings) {
  const next = settings.cron_next_run;
  $("settings-cron-next").textContent = next ? `Next scheduled run (your time): ${date(next)}` : "The saved schedule is off.";
}
function renderServiceSettings(settings) {
  for (const [key, id] of Object.entries(settingsFields)) $(id).value = settings[key];
  $("settings-cron-enabled").checked = settings.cron_enabled;
  $("settings-cron-expression").value = settings.cron_expression;
  $("settings-cron-timezone").value = settings.cron_timezone;
  renderScheduleNextRun(settings);
}
$("service-settings-form").onsubmit = event => {
  event.preventDefault();
  action(event.submitter, async () => {
    const changes = Object.fromEntries(Object.entries(settingsFields).map(([key, id]) => [key, $(id).valueAsNumber]));
    changes.cron_enabled = $("settings-cron-enabled").checked;
    changes.cron_expression = $("settings-cron-expression").value;
    changes.cron_timezone = $("settings-cron-timezone").value;
    const {settings} = await api("/api/settings", changes);
    state.settings = settings;
    applyRetentionDefault(settings);
    renderServiceSettings(settings);
    status("Settings saved.");
  });
};

function showView(view) {
  for (const button of document.querySelectorAll("[data-view]")) {
    const active = button.dataset.view === view;
    $("view-" + button.dataset.view).hidden = !active;
    button.classList.toggle("active", active);
  }
  if (view === "settings" && state?.settings) {
    renderServiceSettings(state.settings);
  }
}
function loadActivityView() {
  refresh(false, {activityOnly:true}).catch(error => status(messageWithReference(error.message, error.reference), true));
}
for (const button of document.querySelectorAll("[data-view]")) button.onclick = () => {
  const view = button.dataset.view;
  const url = new URL(location.href);
  url.hash = view === "history" ? "view-history" : "";
  history.replaceState(null, "", url);
  showView(view);
  if (view === "history") loadActivityView();
};
window.addEventListener("hashchange", () => {
  if (location.hash === "#view-history" && !$("workspace").hidden) {
    showView("history");
    $("view-history").focus();
    loadActivityView();
  } else if (location.hash === "#profile-import-heading" && !$("workspace").hidden) {
    showView("transfer");
    $("profile-import-heading").focus();
  } else if (!location.hash) showView("manage");
});
(async () => {
  try {
    const boot = await api("/api/bootstrap");csrf = boot.csrf;
    directFields = boot.direct_fields;
    directSources = boot.direct_sources;
    directTagFields = boot.direct_tag_fields;
    directRequiredSources = boot.direct_required_sources;
    $("sso-login").hidden = !boot.sso_login;
    $("login-form").hidden = boot.local_login === false;
    $("environment").textContent = boot.environment.toUpperCase() + " · private admin";
    if (!boot.authenticated) {showLogin();status("Sign in to manage bank connections.");return;}
    activate();await refresh(true);
    if (!restoreLink()) status(boot.webhook_configured ? "Ready. Select a profile to manage connections." : "Configure the server’s public PLAID_WEBHOOK_URL before linking banks.");
  } catch (error) {status(error.message,true);}
})();
