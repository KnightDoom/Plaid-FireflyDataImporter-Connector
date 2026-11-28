"use strict";
const $ = id => document.getElementById(id);
const escape = value => String(value == null ? "" : value).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const date = value => value ? new Date(value * 1000).toLocaleString() : "—";
let csrf = "", state = null, selected = "", link = null, linkHandler = null, pendingFinish = null;
let refreshing = false;
function status(text, error = false) { $("status").textContent = text; $("status").classList.toggle("error", error); }
async function api(path, data) {
  const options = data === undefined ? {} : {method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":csrf},body:JSON.stringify(data)};
  const response = await fetch(path, options);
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
  for (const id of ["banks","runs","account-runs","sessions","jobs","receipts","audit","reviews","profile-select"]) $(id).replaceChildren();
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
function editProfile(id) {
  const profile = state.profiles.find(p => p.id === id), config = profile ? profile.config : {};
  $("profile-id").value = profile ? profile.id : ""; $("profile-id").readOnly = Boolean(profile);
  $("profile-name").value = profile ? profile.name : ""; $("profile-mode").value = config.mode || "importer";
  $("profile-dry").value = String(config.dry_run !== false); $("profile-url").value = config.firefly_url || "";
  $("profile-token").value = ""; $("profile-token").placeholder = profile && profile.has_firefly_token ? "Token saved; leave blank to retain" : "Firefly API token";
  $("profile-start").value = config.import_start_date || "";
  $("profile-importers").value = JSON.stringify(config.importer_profiles || {}, null, 2);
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
$("profile-form").onsubmit = e => {e.preventDefault();action(e.submitter,async () => {
  const id = $("profile-id").value.trim();
  await api("/api/profiles",{id,name:$("profile-name").value.trim(),config:{mode:$("profile-mode").value,dry_run:$("profile-dry").value === "true",firefly_url:$("profile-url").value.trim(),firefly_token:$("profile-token").value.trim(),import_start_date:$("profile-start").value,importer_profiles:JSON.parse($("profile-importers").value)}});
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
