"use strict";
const $ = id => document.getElementById(id);
const escape = value => String(value == null ? "" : value).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const date = value => value ? new Date(value * 1000).toLocaleString() : "—";
let csrf = "", state = null, selected = "", link = null, linkHandler = null, pendingFinish = null;
let refreshing = false;
let importerBuilderDirty = false;
const importerFields = [
  ["date", "Date"], ["authorized_date", "Authorized date"], ["description", "Description"],
  ["name", "Name"], ["merchant_name", "Merchant name"], ["original_description", "Original description"],
  ["amount", "Amount"], ["amount_absolute", "Absolute amount"], ["debit", "Debit"], ["credit", "Credit"],
  ["external_id", "External ID"], ["currency_code", "Currency code"], ["account_id", "Account ID"],
  ["account_name", "Account name"], ["transaction_id", "Transaction ID"], ["payment_channel", "Payment channel"],
  ["check_number", "Check number"], ["constant", "Constant value"], ["blank", "Blank"]
];
const defaultImporterColumns = [
  {header:"Date", field:"date"}, {header:"Description", field:"description"},
  {header:"Amount", field:"amount"}, {header:"External ID", field:"external_id"}
];
function status(text, error = false) { $("status").textContent = text; $("status").classList.toggle("error", error); }
async function api(path, data, download = false) {
  const options = data === undefined ? {} : {method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":csrf},body:JSON.stringify(data)};
  const response = await fetch(path, options);
  if (response.ok && download) return response.blob();
  const result = await response.json();
  if (!response.ok) {
    if (response.status === 401 && path !== "/api/login") showLogin();
    throw Error(result.error || "Request failed.");
  }
  return result;
}
function showLogin() {
  $("workspace").hidden = true; $("login-panel").hidden = false; $("logout").hidden = true;
  state = null; $("profile-token").value = ""; $("export-document").value = "";
  $("import-password").value = ""; $("import-document").value = "";
  for (const id of ["banks","runs","account-runs","sessions","jobs","receipts","audit","reviews","profile-select","importer-profile-list"]) $(id).replaceChildren();
  for (const id of ["profile-id","profile-name","profile-url","profile-start","profile-importers","export-password","recovery-input","recovery-password","recovery-import-password"]) $(id).value = "";
}
function activate() { $("workspace").hidden = false; $("login-panel").hidden = true; $("logout").hidden = false; }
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
async function action(button, fn) {
  button.disabled = true;
  try { await fn(); } catch (error) { status(error.message, true); } finally { button.disabled = false; }
}
function table(target, headers, rows) {
  $(target).innerHTML = rows.length ? `<table><thead><tr>${headers.map(h => `<th scope="col">${escape(h)}</th>`).join("")}</tr></thead><tbody>${rows.map(row => `<tr>${row.map(cell => `<td>${escape(cell)}</td>`).join("")}</tr>`).join("")}</tbody></table>` : '<p class="help">No records yet.</p>';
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
function importerCardColumns(card) {
  return Array.from(card.querySelectorAll("[data-importer-column]")).map(row => {
    const column = {header:row.querySelector("[data-column-header]").value, field:row.querySelector("[data-column-field]").value};
    if (column.field === "constant") column.value = row.querySelector("[data-column-value]").value;
    return column;
  });
}
function addImporterColumn(card, values = {}) {
  const field = values.field || "external_id";
  const row = document.createElement("tr");
  row.dataset.importerColumn = "true";
  row.innerHTML = `<td><input data-column-header aria-label="CSV header" value="${escape(values.header ?? importerHeader(field))}" placeholder="CSV header"></td>
    <td><select data-column-field aria-label="Connector field">${importerFieldOptions(field)}</select></td>
    <td><input data-column-value aria-label="Constant value" value="${escape(values.value ?? "")}" placeholder="Only for constant"></td>
    <td><button type="button" class="danger small" data-remove-column>Remove</button></td>`;
  card.querySelector("tbody").append(row);
}
async function downloadMockCsv(card) {
  const name = card.querySelector("[data-importer-name]").value.trim().replace(/[^A-Za-z0-9_-]+/g, "-") || "importer-profile";
  const filename = `mock-${name}.csv`;
  const blob = await api("/api/importer-profiles/mock-csv", {csv:readImporterCsv(card)}, true);
  downloadBlob(blob, filename);
  status(`Downloaded ${filename}. Open it in Firefly III Data Importer to configure the column roles.`);
}
function importerExtras(profile, keys) {
  return Object.fromEntries(Object.entries(profile || {}).filter(([key]) => !keys.includes(key)));
}
function importerCard(card, name, profile = importerDefaults()) {
  const csv = profile.csv || {};
  const columns = Array.isArray(csv.columns) && csv.columns.length ? csv.columns : defaultImporterColumns;
  const config = profile.importer_config && typeof profile.importer_config === "object" ? profile.importer_config : {};
  const profileExtras = importerExtras(profile, ["importer_config", "csv"]);
  const csvExtras = importerExtras(csv, ["date_format", "delimiter", "encoding", "decimal_separator", "thousands_separator", "amount_sign", "line_ending", "include_header", "columns"]);
  card.className = "importer-card";
  card.dataset.profileExtras = JSON.stringify(profileExtras);
  card.dataset.csvExtras = JSON.stringify(csvExtras);
  card.innerHTML = `<div class="section-heading"><h4>Importer profile</h4>
      <div class="button-row"><button type="button" class="secondary small" data-download-mock>Download mock CSV</button><button type="button" class="danger small" data-remove-importer>Remove profile</button></div></div>
    <div class="grid">
      <label>Profile name<input data-importer-name value="${escape(name)}" required pattern="[A-Za-z0-9_\\-]{1,80}" maxlength="80" placeholder="bank-chequing"></label>
      <label>Date format (Python strftime)<input data-date-format value="${escape(csv.date_format ?? "%Y-%m-%d")}"></label>
      <label>Delimiter<input data-delimiter value="${escape(csv.delimiter ?? ",")}"></label>
      <label>Encoding<select data-encoding><option${(csv.encoding || "utf-8") === "utf-8" ? " selected" : ""}>utf-8</option><option${csv.encoding === "utf-8-sig" ? " selected" : ""}>utf-8-sig</option><option${csv.encoding === "cp1252" ? " selected" : ""}>cp1252</option><option${csv.encoding === "iso-8859-1" ? " selected" : ""}>iso-8859-1</option></select></label>
      <label>Decimal separator<select data-decimal><option${(csv.decimal_separator || ".") === "." ? " selected" : ""}>.</option><option${csv.decimal_separator === "," ? " selected" : ""}>,</option></select></label>
      <label>Thousands separator<select data-thousands><option${!csv.thousands_separator ? " selected" : ""} value="">none</option><option${csv.thousands_separator === "." ? " selected" : ""}>.</option><option${csv.thousands_separator === "," ? " selected" : ""}>,</option><option${csv.thousands_separator === " " ? " selected" : ""} value=" ">space</option></select></label>
      <label>Amount sign<select data-amount-sign><option${(csv.amount_sign || "inflow_positive") === "inflow_positive" ? " selected" : ""}>inflow_positive</option><option${csv.amount_sign === "outflow_positive" ? " selected" : ""}>outflow_positive</option><option${csv.amount_sign === "absolute" ? " selected" : ""}>absolute</option></select></label>
      <label>Line ending<select data-line-ending><option${(csv.line_ending || "crlf") === "crlf" ? " selected" : ""}>crlf</option><option${csv.line_ending === "lf" ? " selected" : ""}>lf</option></select></label>
      <label class="check"><input data-include-header type="checkbox"${csv.include_header === false ? "" : " checked"}>Include CSV header</label>
    </div>
    <details open><summary>CSV columns and headers</summary><div class="scroll"><table class="importer-columns"><thead><tr><th>CSV header</th><th>Connector field</th><th>Constant value</th><th></th></tr></thead><tbody></tbody></table></div>
      <button type="button" class="secondary small" data-add-column>Add CSV column</button></details>
    <label>Load Firefly Data Importer configuration file<input data-importer-file type="file" accept=".json,application/json"></label>
    <label>Or paste the exported Data Importer configuration JSON<textarea data-importer-config rows="4" spellcheck="false" placeholder='Paste the JSON exported by Firefly Data Importer'>${escape(JSON.stringify(config, null, 2))}</textarea></label>`;
  columns.forEach(column => addImporterColumn(card, column));
}
function readImporterCsv(card) {
  return {...JSON.parse(card.dataset.csvExtras), date_format:card.querySelector("[data-date-format]").value,
    delimiter:card.querySelector("[data-delimiter]").value,
    encoding:card.querySelector("[data-encoding]").value, decimal_separator:card.querySelector("[data-decimal]").value,
    thousands_separator:card.querySelector("[data-thousands]").value, amount_sign:card.querySelector("[data-amount-sign]").value,
    line_ending:card.querySelector("[data-line-ending]").value, include_header:card.querySelector("[data-include-header]").checked,
    columns:importerCardColumns(card)};
}
function parseImporterConfig(text) {
  const config = JSON.parse(text || "{}");
  if (!config || typeof config !== "object" || Array.isArray(config)) throw Error("Expected a Data Importer configuration object.");
  return config;
}
function readImporterCards(requireConfig = true) {
  const profiles = new Map();
  for (const card of document.querySelectorAll(".importer-card")) {
    const name = card.querySelector("[data-importer-name]").value.trim();
    if (!name) throw Error("Each importer profile needs a name.");
    if (profiles.has(name)) throw Error(`Importer profile ${name}: names must be unique.`);
    let config;
    try { config = parseImporterConfig(card.querySelector("[data-importer-config]").value); }
    catch (_) { throw Error(`Importer profile ${name}: configuration JSON is invalid.`); }
    if (requireConfig && !Object.keys(config).length) throw Error(`Importer profile ${name}: load or paste the exported Data Importer configuration.`);
    profiles.set(name, {...JSON.parse(card.dataset.profileExtras), importer_config:config, csv:readImporterCsv(card)});
  }
  return Object.fromEntries(profiles);
}
function syncImporterJson() {
  importerBuilderDirty = true;
  try { $("profile-importers").value = JSON.stringify(readImporterCards(false), null, 2); } catch (_) {}
}
function renderImporterProfiles() {
  const list = $("importer-profile-list"); list.replaceChildren();
  let profiles;
  try { profiles = JSON.parse($("profile-importers").value || "{}"); }
  catch (_) { list.innerHTML = '<p class="help error">The advanced JSON is invalid. Fix it before using the guided editor.</p>'; return; }
  if (!profiles || typeof profiles !== "object" || Array.isArray(profiles) || Object.values(profiles).some(profile => !profile || typeof profile !== "object" || Array.isArray(profile))) {
    list.innerHTML = '<p class="help error">Importer profiles must be a JSON object.</p>'; return;
  }
  for (const [name, profile] of Object.entries(profiles)) {
    const card = document.createElement("article"); importerCard(card, name, profile); list.append(card);
  }
}
function editProfile(id) {
  const profile = state.profiles.find(p => p.id === id), config = profile ? profile.config : {};
  $("profile-id").value = profile ? profile.id : ""; $("profile-id").readOnly = Boolean(profile);
  $("profile-name").value = profile ? profile.name : ""; $("profile-mode").value = config.mode || "importer";
  $("profile-dry").value = String(config.dry_run !== false); $("profile-url").value = config.firefly_url || "";
  $("profile-token").value = ""; $("profile-token").placeholder = profile && profile.has_firefly_token ? "Token saved; leave blank to retain" : "Firefly API token";
  $("profile-start").value = config.import_start_date || "";
  $("profile-importers").value = JSON.stringify(config.importer_profiles || {}, null, 2);
  importerBuilderDirty = false; renderImporterProfiles();
}
async function refresh(resetEditor = false) {
  if (refreshing) return; refreshing = true;
  try {
    state = await api("/api/state");
    if (!state.profiles.some(p => p.id === selected)) selected = state.profiles[0]?.id || "";
    $("profile-select").innerHTML = state.profiles.length ? state.profiles.map(p => `<option value="${escape(p.id)}">${escape(p.name)} (${escape(p.id)})</option>`).join("") : '<option value="">Create your first profile</option>';
    $("profile-select").value = selected;
    if (resetEditor) editProfile(selected);
    renderBanks(); renderHistory();
  } finally { refreshing = false; }
}
function renderBanks() {
  $("banks").replaceChildren();
  const banks = state.connections.filter(c => c.profile === selected);
  if (!banks.length) { $("banks").textContent = "No bank connections in this profile."; return; }
  for (const bank of banks) {
    const section = document.createElement("article"); section.className = "bank";
    const profile = state.profiles.find(p => p.id === selected);
    const importerNames = Object.keys(profile.config.importer_profiles || {});
    const ignored = bank.config.ignore_accounts || [], mappings = bank.config.accounts || {};
    section.innerHTML = `<h3>${escape(bank.institution_name)} · ${escape(bank.key)}</h3><p class="help">${escape(bank.environment)} · Item ${escape(bank.item_id)} · <span class="status-label">${escape(bank.status)}</span></p>
      <label class="check"><input type="checkbox" data-enabled ${bank.enabled ? "checked" : ""}>Enable imports for this connection</label>
      <label>Export directory (optional; must be beneath the server’s EXPORT_ROOT)<input data-destination value="${escape(bank.config.destination || "")}" placeholder="Default: /exports/${escape(bank.key)}/"></label>
      <div class="scroll"><table><thead><tr><th>Account</th><th>Cached balance</th><th>Firefly account ID</th><th>Currency</th><th>Importer profile</th><th>Ignore</th></tr></thead><tbody>${bank.metadata.map(a => {
        const mapping = mappings[a.account_id] || {}, balance = a.balances || {};
        return `<tr data-account="${escape(a.account_id)}"><td>${escape(a.name || "Account")} · ${escape(a.mask || "")}<br><code>${escape(a.account_id)}</code><br>${escape(a.type || "")} / ${escape(a.subtype || "")}</td>
          <td>${balance.current == null ? "Unavailable" : escape(balance.current)}</td>
          <td><input data-firefly type="number" min="1" value="${escape(mapping.firefly_account_id)}" aria-label="Firefly account ID"></td>
          <td><input data-currency maxlength="3" value="${escape(mapping.currency || balance.iso_currency_code || "")}" aria-label="Currency"></td>
          <td><select data-importer aria-label="Importer profile"><option value="">None</option>${importerNames.map(name => `<option ${name === mapping.importer_profile ? "selected" : ""} value="${escape(name)}">${escape(name)}</option>`).join("")}</select></td>
          <td><input type="checkbox" data-ignore ${ignored.includes(a.account_id) ? "checked" : ""} aria-label="Ignore this account"></td></tr>`;
      }).join("")}</tbody></table></div><div class="toolbar" data-actions></div>`;
    const toolbar = section.querySelector("[data-actions]");
    function button(label, fn, danger = false) {
      const b = document.createElement("button"); b.type = "button"; b.textContent = label; b.className = danger ? "danger" : "secondary";
      b.disabled = bank.status === "disconnected"; b.onclick = () => action(b, fn); toolbar.append(b);
    }
    const path = `/api/connections/${encodeURIComponent(bank.key)}`;
    button("Save mappings", async () => {
      const accounts = {}, ignore_accounts = [];
      for (const row of section.querySelectorAll("tr[data-account]")) {
        const id = row.dataset.account;
        if (row.querySelector("[data-ignore]").checked) { ignore_accounts.push(id); continue; }
        const value = row.querySelector("[data-firefly]").value;
        if (!value) continue; // Unmapped remains visibly awaiting configuration.
        const mapping = {firefly_account_id:Number(value), currency:row.querySelector("[data-currency]").value.trim().toUpperCase()};
        const importer = row.querySelector("[data-importer]").value; if (importer) mapping.importer_profile = importer;
        accounts[id] = mapping;
      }
      await api(path + "/configure", {accounts,ignore_accounts,destination:section.querySelector("[data-destination]").value.trim(),enabled:section.querySelector("[data-enabled]").checked});
      status("Mappings saved. Enabled connections have queued work; refresh Activity for results."); await refresh();
    });
    button("Sync now", async () => { const result = await api(path + "/action", {action:"sync"});status("Queued job " + result.job_id + ". Activity will show pull and account delivery outcomes."); });
    button("Refresh accounts", async () => { await api(path + "/action", {action:"accounts"});await refresh();status("Account metadata and cached balances refreshed."); });
    button("Live balance", async () => {
      if (!confirm("Request a separately billed live balance refresh? This can take 30 seconds or more.")) return;
      await api(path + "/action", {action:"balance"}); await refresh(); status("Live balance request completed.");
    });
    button("Renew authorization", async () => { $("bank-key").value = bank.key;$("link-mode").value = "update";$("link-form").scrollIntoView({behavior:"smooth"});status("Existing connection selected. Prepare Link, then open it to renew authorization."); });
    button("Set webhook URL", async () => { await api(path + "/action", {action:"webhook"});status("Webhook URL update requested from Plaid. Check verified receipts for acknowledgement/delivery."); });
    button("Disconnect", async () => {
      if (!confirm("Revoke this bank connection in Plaid and stop importing it? Exported CSV files and downstream records remain.")) return;
      await api(path + "/action", {action:"disconnect"}); await refresh();status("Connection revoked; history retained.");
    }, true);
    $("banks").append(section);
  }
}
function renderHistory() {
  table("runs", ["Run", "Bank", "Trigger", "Started", "Finished", "Status", "Error / request ID"], state.runs.map(r => [r.id,r.bank_key,r.trigger,date(r.started),date(r.finished),r.status,[r.error_code,r.request_id].filter(Boolean).join(" / ")]));
  table("account-runs", ["Run", "Account", "Result", "Added / modified / removed", "Delivered / review", "Output / error"], state.account_runs.map(r => [r.run_id,r.account_id,r.status,`${r.counts.added} / ${r.counts.modified} / ${r.counts.removed}`,`${r.counts.delivered} / ${r.counts.review}`,r.output_path || r.error_code]));
  table("sessions", ["Bank / profile", "Action", "Started", "Result", "Session ID", "Error"], state.link_sessions.map(r => [r.bank_key + " / " + r.profile,r.mode,date(r.created),r.state,r.link_session_id,r.error_code]));
  table("jobs", ["Job", "Bank", "Trigger", "Status", "Attempts", "Available", "Error"], state.jobs.map(r => [r.id,r.bank_key,r.trigger,r.state,r.attempts,date(r.available),r.last_error]));
  table("receipts", ["Received", "Item", "Event", "Outcome"], state.receipts.map(r => [date(r.received),r.item_id,r.webhook_type + " / " + r.webhook_code,r.outcome]));
  table("audit", ["Time", "Action", "Target"], state.audit.map(r => [date(r.at),r.action,r.target]));
  $("reviews").replaceChildren();
  const reviews = state.reconciliation.filter(r => r.status !== "review_acknowledged");
  if (!reviews.length) $("reviews").textContent = "No unresolved review records.";
  for (const record of reviews) {
    const p = document.createElement("p");p.textContent = record.external_id + " · " + record.status + " ";
    const b = document.createElement("button");b.className = "secondary";b.textContent = "Acknowledge reviewed";
    b.onclick = () => action(b, async () => {
      if (!confirm("Have you reviewed and corrected the destination as needed? This only acknowledges the review.")) return;
      await api("/api/reconciliation", {external_id:record.external_id});await refresh();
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
  catch (error) {button.hidden = false;status(error.message + " Retry saving this result before starting a new connection.",true);}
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
    onExit:async (error, metadata) => {await recordLink("EXIT", {...metadata,error_code:error?.error_code});clearLink();await refresh();status(error ? "Link ended with " + (error.display_message || error.error_code) + ". Prepare a new session to retry." : "Link closed. You can prepare another session.", Boolean(error));}
  };
  if (resume) options.receivedRedirectUri = location.href;
  linkHandler = Plaid.create(options);
}
$("login-form").onsubmit = e => {e.preventDefault();action(e.submitter || $("login-form").querySelector("button"),async () => {
  const result = await api("/api/login",{password:$("login-password").value});csrf = result.csrf;$("login-password").value = "";activate();await refresh(true);if (!restoreLink()) status("Signed in. Manage profiles and connections below.");
});};
$("logout").onclick = () => action($("logout"),async () => {if (link) await recordLink("EXIT");await api("/api/logout",{});clearLink();showLogin();status("Signed out.");});
$("refresh").onclick = () => action($("refresh"),async () => {await refresh();status("Status refreshed. Unsaved profile settings have been retained; account mapping rows were reloaded.");});
$("profile-select").onchange = () => {selected = $("profile-select").value;editProfile(selected);renderBanks();};
$("new-profile").onclick = () => {editProfile("");$("profile-editor").open = true;$("profile-id").focus();};
$("add-importer-profile").onclick = () => {
  const list = $("importer-profile-list");
  if (list.querySelector(".error")) { status("Fix the advanced importer profiles JSON before adding a profile.", true); return; }
  const names = new Set(Array.from(list.querySelectorAll("[data-importer-name]"), input => input.value.trim()));
  const base = "importer-profile"; let name = base, suffix = 2;
  while (names.has(name)) name = `${base}-${suffix++}`;
  const card = document.createElement("article");
  importerCard(card, name);
  list.append(card);
  syncImporterJson();
  card.querySelector("[data-importer-name]").focus();
};
$("profile-importers").addEventListener("change", () => { importerBuilderDirty = false; renderImporterProfiles(); });
$("importer-profile-list").addEventListener("input", event => {
  if (!event.target.matches("[data-importer-file]")) syncImporterJson();
});
$("importer-profile-list").addEventListener("change", async event => {
  const input = event.target;
  if (!input.matches("[data-importer-file]") || !input.files.length) return;
  const file = input.files[0], card = input.closest(".importer-card");
  try {
    const config = parseImporterConfig(await file.text());
    if (!Object.keys(config).length) throw Error("Empty configuration.");
    if (!card.isConnected || input.files[0] !== file) return;
    card.querySelector("[data-importer-config]").value = JSON.stringify(config, null, 2);
    syncImporterJson();
    status("Data Importer configuration loaded. Save the profile to keep it.");
  } catch (_) {
    status("Choose a non-empty JSON configuration exported by Firefly III Data Importer.", true);
  } finally {
    if (input.files[0] === file) input.value = "";
  }
});
$("importer-profile-list").addEventListener("click", event => {
  const target = event.target, card = target.closest(".importer-card");
  if (!card) return;
  if (target.closest("[data-add-column]")) { addImporterColumn(card); syncImporterJson(); }
  if (target.closest("[data-remove-column]")) { target.closest("tr").remove(); syncImporterJson(); }
  const download = target.closest("[data-download-mock]");
  if (download) action(download, () => downloadMockCsv(card));
  if (target.closest("[data-remove-importer]")) { card.remove(); syncImporterJson(); }
});
$("profile-form").onsubmit = e => {e.preventDefault();action(e.submitter,async () => {
  const id = $("profile-id").value.trim();
  const importerProfiles = importerBuilderDirty ? readImporterCards() : JSON.parse($("profile-importers").value || "{}");
  await api("/api/profiles",{id,name:$("profile-name").value.trim(),config:{mode:$("profile-mode").value,dry_run:$("profile-dry").value === "true",firefly_url:$("profile-url").value.trim(),firefly_token:$("profile-token").value.trim(),import_start_date:$("profile-start").value,importer_profiles:importerProfiles}});
  selected = id;await refresh(true);status("Profile saved. Live mode enables actual imports; dry run preserves cursors.");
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
$("recover").onclick = () => action($("recover"),async () => {if (!confirm("Queue one recovery sync for each enabled bank?")) return;const result = await api("/api/recover",{});await refresh();status("Queued recovery for " + result.queued + " connection(s).");});
$("import-form").onsubmit = e => {e.preventDefault();action(e.submitter,async () => {
  const result = await api("/api/import",{profile:$("import-profile").value.trim(),document:$("import-document").value,password:$("import-password").value});
  $("import-document").value = "";$("import-password").value = "";selected = $("import-profile").value.trim();await refresh(true);status(`Imported ${result.imported} bank(s). Review profile destination settings and account mappings before enabling live writes.`);
});};
$("export-form").onsubmit = e => {e.preventDefault();action(e.submitter,async () => {
  $("export-document").value = "";const encrypted = $("export-format").value === "encrypted";
  const result = await api("/api/export",{profile:profileValue(),encrypted,password:$("export-password").value});
  $("export-document").value = JSON.stringify(result,null,2);$("export-password").value = "";status(encrypted ? "Encrypted export ready. Keep the password separate." : "Plaintext export ready; it contains access tokens. Keep it private.");
});};
$("copy-export").onclick = () => action($("copy-export"),async () => {if (!$("export-document").value) return;try {await navigator.clipboard.writeText($("export-document").value);status("Export copied.");}catch (_) {$("export-document").select();status("Select and copy the JSON manually.");}});
$("download-export").onclick = () => {if (!$("export-document").value) return;const url = URL.createObjectURL(new Blob([$("export-document").value],{type:"application/json"})),a = document.createElement("a");a.href = url;a.download = "plaid-link-export.json";a.click();setTimeout(() => URL.revokeObjectURL(url),1000);};
$("clear-export").onclick = () => {$("export-document").value = "";$("export-password").value = "";};
$("retention-form").onsubmit = e => {e.preventDefault();action(e.submitter,async () => {if (!confirm("Permanently prune old history? Active state and deduplication ledger will be retained.")) return;await api("/api/maintenance",{history_days:Number($("retention-days").value)});await refresh();status("History pruned; active data retained.");});};
function downloadBlob(blob, name) {const url=URL.createObjectURL(blob),a=document.createElement("a");a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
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
for (const button of document.querySelectorAll("[data-view]")) button.onclick = () => {
  for (const other of document.querySelectorAll("[data-view]")) {$("view-" + other.dataset.view).hidden = other !== button;other.classList.toggle("active",other === button);}
};
(async () => {
  try {
    const boot = await api("/api/bootstrap");csrf = boot.csrf;
    $("sso-login").hidden = !boot.sso_login;
    $("login-form").hidden = boot.local_login === false;
    $("environment").textContent = boot.environment.toUpperCase() + " · private admin";
    if (!boot.authenticated) {showLogin();status("Sign in to manage bank connections.");return;}
    activate();await refresh(true);
    if (!restoreLink()) status(boot.webhook_configured ? "Ready. Select a profile to manage connections." : "Configure the server’s public PLAID_WEBHOOK_URL before linking banks.");
  } catch (error) {status(error.message,true);}
})();
