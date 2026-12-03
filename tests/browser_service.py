"""Optional headless smoke test. Requires playwright and installed Edge.

Uses only synthetic bank data, temporary storage, and loopback HTTP servers.
Run from root: python tests/browser_service.py
"""
import csv
import io
import json
import os
import sys
import tempfile
import threading
from pathlib import Path
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cryptography.fernet import Fernet
from flask import Flask, request as flask_request
from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server, WSGIRequestHandler
from service_api import create_admin, create_webhook
from service_store import Database
from service_worker import Worker
from service_migrate import encrypt_export
from service_backup import unwrap, wrap
from plaid_firefly import CSV_FIELDS
from test_service import FakePlaid, PASSWORD, PASSWORD_HASH, IMPORTER, TX


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *_args, **_kwargs):
        pass


def main():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        database = Database(root / "state.db", Fernet.generate_key().decode())
        plaid = FakePlaid()
        os.environ["ADMIN_ALLOW_HTTP"] = "true"
        os.environ["PLAID_WEBHOOK_URL"] = "https://hooks.example.com/webhooks/plaid"
        # Reserve the actual port before creating the exact-origin admin app.
        server = make_server("127.0.0.1", 0, lambda e, s: [], threaded=True, request_handler=QuietHandler)
        origin = f"http://localhost:{server.server_port}"
        server.app = create_admin(database, plaid, origin, PASSWORD_HASH)
        webhook = make_server("127.0.0.1", 0, create_webhook(database, plaid), threaded=True, request_handler=QuietHandler)
        firefly = Flask("test-firefly")

        @firefly.get("/api/v1/accounts")
        def asset_accounts():
            assert flask_request.headers["Authorization"] == "Bearer synthetic-firefly-token"
            assert flask_request.args["type"] == "asset"
            accounts = {"1": ("7", "Test Checking", "CAD"), "2": ("9", "Test Savings", "USD")}
            account_id, name, currency = accounts[flask_request.args["page"]]
            return {"data": [{"id": account_id, "attributes": {"name": name, "currency_code": currency, "current_balance": "88.99"}}],
                    "meta": {"pagination": {"total_pages": 2}}}

        firefly_server = make_server("127.0.0.1", 0, firefly, threaded=True, request_handler=QuietHandler)
        firefly_url = f"http://127.0.0.1:{firefly_server.server_port}"
        services = (server, webhook, firefly_server)
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in services]
        for thread in threads:
            thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge", headless=True)
                page = browser.new_page(viewport={"width": 1360, "height": 1000}, color_scheme="dark")
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.route("https://cdn.plaid.com/**", lambda route: route.fulfill(content_type="text/javascript", body="""
                  window.Plaid={create(options){queueMicrotask(()=>options.onLoad());return {
                    open(){options.onSuccess('synthetic-public-token',{institution:{institution_id:'bank-one',name:'Test Bank'},link_session_id:'browser-test'});},destroy(){}};}};
                """))
                page.goto(origin)
                assert page.request.get(origin + "/health").status == 200
                appearance = page.get_by_label("Appearance")
                expect(appearance).to_have_value("system")
                expect(page.locator("#login-panel")).to_have_css("background-color", "rgb(25, 40, 50)")
                page.emulate_media(color_scheme="light")
                expect(page.locator("#login-panel")).to_have_css("background-color", "rgb(255, 255, 255)")
                appearance.select_option("dark")
                page.reload()
                expect(appearance).to_have_value("dark")
                expect(page.locator("#login-panel")).to_have_css("background-color", "rgb(25, 40, 50)")
                page.emulate_media(color_scheme="dark")
                appearance.select_option("light")
                expect(page.locator("#login-panel")).to_have_css("background-color", "rgb(255, 255, 255)")
                appearance.select_option("system")
                page.reload()
                expect(appearance).to_have_value("system")
                expect(page.locator("#login-panel")).to_have_css("background-color", "rgb(25, 40, 50)")
                page.locator("#login-password").fill(PASSWORD)
                page.get_by_role("button", name="Sign in", exact=True).click()
                expect(page.locator("#workspace")).to_be_visible()
                page.locator("#profile-id").fill("person-one")
                page.locator("#profile-name").fill("Browser test profile")
                page.locator("#profile-dry").select_option("false")
                page.locator("#profile-url").fill(firefly_url)
                page.locator("#profile-token").fill("synthetic-firefly-token")
                advanced = page.locator(".advanced-json summary")
                advanced.click()
                page.locator("#profile-importers").fill(json.dumps(IMPORTER))
                page.get_by_role("button", name="Check profiles JSON").click()
                expect(page.locator("#status")).to_contain_text("valid and differs")
                expect(page.locator(".importer-card")).to_have_count(0)
                page.get_by_role("button", name="Load profiles JSON").click()
                expect(page.locator(".importer-card [data-importer-name]")).to_have_value("standard")
                expect(page.locator(".importer-card [data-importer-column]")).to_have_count(5)
                upgraded = json.loads(page.locator(".importer-card [data-importer-config]").input_value())
                assert upgraded["roles"] == ["date_transaction", "amount", "external-id", "account-id", "_ignore"]
                page.get_by_role("button", name="Check profiles JSON").click()
                expect(page.locator("#status")).to_contain_text("matches the profile cards")
                advanced.click()
                expect(page.locator(".importer-card [data-importer-name]")).to_have_value("standard")
                page.locator(".importer-card").get_by_role("button", name="Remove profile").click()
                page.get_by_role("button", name="Add importer profile").click()
                card = page.locator(".importer-card").first
                card.locator("[data-importer-name]").fill("standard")
                card.locator("[data-encoding]").select_option("utf-8-sig")
                expect(card.locator("[data-importer-column]")).to_have_count(len(CSV_FIELDS))
                fields = card.locator("[data-column-field]").evaluate_all("elements => elements.map(element => element.value)")
                assert set(fields) == CSV_FIELDS
                page.get_by_role("button", name="Add importer profile").click()
                page.locator(".importer-card").last.get_by_role("button", name="Remove profile").click()
                expect(card.locator("[data-encoding]")).to_have_value("utf-8-sig")
                with page.expect_download() as mock_download:
                    card.get_by_role("button", name="Download mock CSV").click()
                assert mock_download.value.suggested_filename == "mock-standard.csv"
                mock_bytes = Path(mock_download.value.path()).read_bytes()
                assert mock_bytes.startswith(b"\xef\xbb\xbfDate,Authorized date,Description,")
                headers, outflow, inflow = list(csv.reader(io.StringIO(mock_bytes.decode("utf-8-sig"))))
                assert len(headers) == len(set(headers)) == len(outflow) == len(inflow) == len(CSV_FIELDS)
                assert (outflow[fields.index("amount")], inflow[fields.index("amount")]) == ("-1234.56", "5678.90")
                assert outflow[fields.index("firefly_account_id")] == "1"
                assert outflow[fields.index("firefly_account_name")] == "Example Firefly Checking"
                with page.expect_download() as mock_json:
                    card.get_by_role("button", name="Download mock JSON").click()
                assert mock_json.value.suggested_filename == "mock-standard.json"
                config = json.loads(Path(mock_json.value.path()).read_bytes())
                assert config["version"] == 3 and config["file_name"] == "mock-standard.csv"
                assert config["custom_tag"] == "Example Bank-mock-account-plaid-di-import-%date%@%time%"
                assert len(config["roles"]) == len(config["do_mapping"]) == len(headers)
                assert config["roles"][fields.index("external_id")] == "external-id"
                assert config["roles"][fields.index("firefly_account_id")] == "account-id"
                assert config["roles"][fields.index("amount")] == "amount"
                assert config["roles"][fields.index("debit")] == "_ignore"
                card.locator("[data-amount-sign]").select_option("absolute")
                with page.expect_download() as split_json:
                    card.get_by_role("button", name="Download mock JSON").click()
                split_config = json.loads(Path(split_json.value.path()).read_bytes())
                assert split_config["roles"][fields.index("amount")] == "_ignore"
                assert split_config["roles"][fields.index("debit")] == "amount_debit"
                assert split_config["roles"][fields.index("credit")] == "amount_credit"
                card.locator("[data-amount-sign]").select_option("inflow_positive")
                pasted_config = {**config, "delimiter": "semicolon", "date": "d/m/Y", "headers": False}
                card.locator("[data-importer-file]").set_input_files({
                    "name": "configuration.json", "mimeType": "application/json",
                    "buffer": json.dumps(pasted_config).encode(),
                })
                expect(card.locator("[data-config-result]")).to_contain_text("File ready")
                card.get_by_role("button", name="Check configuration").click()
                expect(card.locator("[data-config-result]")).to_contain_text("Different settings: delimiter, header setting, date format")
                expect(card.locator("[data-delimiter]")).to_have_value(",")
                card.get_by_role("button", name="Load configuration").click()
                expect(card.locator("[data-date-format]")).to_have_value("%d/%m/%Y")
                expect(card.locator("[data-delimiter]")).to_have_value(";")
                expect(card.locator("[data-include-header]")).not_to_be_checked()
                card.locator("[data-importer-config]").fill(json.dumps({**pasted_config, "roles": []}))
                card.get_by_role("button", name="Load configuration").click()
                expect(card.locator("[data-config-result]")).to_contain_text("must specify a role")
                expect(card.locator("[data-delimiter]")).to_have_value(";")
                card.locator("[data-importer-config]").fill(json.dumps(pasted_config))
                card.get_by_role("button", name="Load configuration").click()
                card.get_by_role("button", name="Duplicate profile").click()
                duplicate = page.locator(".importer-card").last
                expect(duplicate.locator("[data-importer-name]")).to_have_value("standard-copy")
                expect(duplicate.locator("[data-importer-config]")).to_have_value(card.locator("[data-importer-config]").input_value())
                first_column = duplicate.locator("[data-importer-column]").first
                first_column.locator("[data-column-field]").select_option("name")
                expect(first_column.locator("[data-column-header]")).to_have_value("Name 2")
                first_column.locator("[data-column-header]").fill("Custom header")
                first_column.locator("[data-column-field]").select_option("date")
                expect(first_column.locator("[data-column-header]")).to_have_value("Custom header")
                duplicate.get_by_role("button", name="Remove profile").click()
                page.get_by_role("button", name="Save profile", exact=True).click()
                expect(page.locator("#status")).to_contain_text("Profile saved")
                page.locator("#bank-key").fill("bank-one")
                page.locator("#prepare-link").click()
                expect(page.locator("#open-link")).to_be_enabled()
                page.locator("#open-link").click()
                expect(page.locator("#status")).to_contain_text("Connection saved")
                worker = Worker(database, plaid, root / "exports")
                worker.run_once()
                page.locator("#refresh").click()
                expect(page.locator("[data-account='checking']")).to_be_visible()
                page.get_by_role("button", name="Load Firefly accounts").click()
                expect(page.locator("#status")).to_contain_text("Loaded 2 Firefly asset account")
                page.get_by_role("combobox", name="Firefly asset account").select_option("7")
                expect(page.locator("[data-firefly]")).to_have_value("7")
                expect(page.locator("[data-firefly-name]")).to_have_value("Test Checking")
                expect(page.get_by_label("Export directory")).to_have_value(str(Path("/exports").resolve() / "bank-one"))
                expect(page.get_by_label("CSV filename format")).to_have_value("plaid-%BANK_KEY%-%ACCOUNT_ID%-%IMPORTER_PROFILE%-%CURSOR_HASH%.csv")
                tag = page.get_by_label("CSV import tag")
                expect(tag).to_have_value("%BANK_NAME%-%ACCOUNT_ALIAS%-plaid-di-import-%%date%%@%%time%%")
                tag.press("End")
                tag.press_sequentially("-test")
                expect(page.locator("[data-currency]")).to_have_value("CAD")
                page.locator("[data-importer]").select_option("standard")
                page.get_by_role("textbox", name="Account alias", exact=True).fill("Everyday")
                page.get_by_text("Export, tags & recovery", exact=True).click()
                override_field = page.locator("[data-cursor-override]")
                expect(override_field).to_be_hidden()
                page.get_by_label("Override cursor hash in exports and tags").check()
                expect(override_field).to_be_visible()
                expect(override_field).to_have_value(database.snapshot()["connections"][0]["cursor_hash"])
                override_field.fill("browser-hash")
                page.locator("[data-filename-template]").fill("%ACCOUNT_ALIAS%-%CURSOR_HASH%.csv")
                page.locator("[data-tag-templates]").fill("plaid-%ACCOUNT_ALIAS%")
                page.get_by_role("button", name="Save mappings", exact=True).click()
                expect(page.locator("#status")).to_contain_text("Mappings saved")
                worker.run_once()
                page.locator("#refresh").click()
                expect(page.locator("#status")).to_contain_text("Status refreshed")
                sync = page.get_by_role("button", name="Sync now", exact=True)
                expect(sync).to_have_accessible_description("Queue a transaction pull for this bank. Live runs save the Plaid cursor when updates are staged. Dry runs preview changes.")
                hint = page.locator("#hover-help")
                sync.hover()
                expect(hint).to_be_visible()
                expect(hint).to_contain_text("Live runs save the Plaid cursor")
                page.keyboard.press("Escape")
                expect(hint).to_be_hidden()
                sync.focus()
                expect(hint).to_contain_text("Queue a transaction pull")
                expect(hint).to_be_visible()
                sync.click()
                expect(hint).to_be_hidden()
                expect(page.locator("#status")).to_contain_text("Queued job")
                notice = page.locator("#run-notice")
                expect(notice).to_be_visible()
                expect(notice).to_contain_text("Queued job")
                worker.run_once()
                expect(notice).to_contain_text("Data sync: Succeeded", timeout=10000)
                expect(notice).to_contain_text("Delivery: Succeeded")
                notice.get_by_role("link", name="Open Activity & results").click()
                expect(page).to_have_url(origin + "/#view-history")
                expect(page.locator("#view-history")).to_be_visible()
                page.get_by_role("button", name="Dismiss run notification").click()
                expect(notice).to_be_hidden()
                page.get_by_role("button", name="Profiles & accounts", exact=True).click()
                card.locator("[data-importer-name]").fill("renamed-standard")
                page.locator("[data-currency]").fill("USD")
                dialogs = []
                def accept_rename(dialog):
                    dialogs.append(dialog.message)
                    dialog.accept()
                page.once("dialog", accept_rename)
                page.get_by_role("button", name="Save profile", exact=True).click()
                expect(page.locator("#status")).to_contain_text("Profile saved")
                assert "1 saved account mapping(s)" in dialogs[0]
                expect(page.locator("[data-importer]")).to_have_value("renamed-standard")
                expect(page.locator("[data-currency]")).to_have_value("USD")
                assert database.connection("bank-one")["config"]["accounts"]["checking"]["importer_profile"] == "renamed-standard"
                page.route("**/api/profiles/person-one/firefly-accounts", lambda route: route.fulfill(
                    status=502, json={"error": "Firefly account lookup failed with HTTP 422."}), times=1)
                page.get_by_role("button", name="Load Firefly accounts").click()
                page.locator("#status .error-code").get_by_text("HTTP 422").hover()
                expect(hint).to_contain_text("Check account mappings")
                database.enqueue("bank-one", "test_activity_refresh")
                page.get_by_role("button", name="Activity & results", exact=True).click()
                jobs_row = page.locator("#jobs").get_by_role("row").filter(has_text="test_activity_refresh")
                expect(jobs_row).to_contain_text("queued")
                expect(page.locator("#account-runs")).to_be_hidden()
                page.get_by_text("Account delivery results", exact=True).click()
                expect(page.locator("#account-runs")).to_be_visible()
                worker.run_once()
                expect(jobs_row).to_contain_text("queued")
                page.get_by_role("button", name="Refresh activity", exact=True).click()
                expect(jobs_row).to_contain_text("done")
                expect(page.locator("#account-runs")).to_be_visible()
                expect(page.locator("#runs")).to_be_hidden()
                expect(page.locator("#account-runs")).to_contain_text("exported_awaiting_importer")
                expect(page.locator("#account-runs").get_by_role("columnheader", name="Time triggered")).to_be_visible()
                triggered_at = database.snapshot()["account_runs"][0]["triggered_at"]
                trigger_time = page.evaluate("value => new Date(value * 1000).toLocaleString()", triggered_at)
                expect(page.locator("#account-runs").get_by_role("cell", name=trigger_time, exact=True).first).to_be_visible()
                assert len(list((root / "exports").rglob("*.csv"))) == 1
                account_dir = root / "exports" / "bank-one" / "account_checking_Everyday"
                assert (account_dir / "Everyday-browser-hash.csv").is_file()
                assert (account_dir / "Everyday-browser-hash.json").is_file()
                exported_config = json.loads((account_dir / "Everyday-browser-hash.json").read_text())
                assert exported_config["default_account"] == 7
                assert exported_config["custom_tag"] == "Test Bank-Everyday-plaid-di-import-%date%@%time%-test"
                with (account_dir / "Everyday-browser-hash.csv").open(newline="", encoding="utf-8-sig") as handle:
                    exported_row = next(csv.reader(handle, delimiter=";"))
                assert exported_row[fields.index("firefly_account_id")] == "7"
                assert exported_row[fields.index("firefly_account_name")] == "Test Checking"
                assert "browser-hash" in (account_dir / "balance-history.txt").read_text(encoding="utf-8")
                page.get_by_text("Debug log & state export", exact=True).click()
                assert "Check configuration: completed" in page.locator("#debug-log").input_value()
                with page.expect_download() as diagnostics:
                    page.get_by_role("button", name="Export state JSON").click()
                diagnostic_text = Path(diagnostics.value.path()).read_text(encoding="utf-8")
                diagnostic_state = json.loads(diagnostic_text)
                assert diagnostic_state["service_counts"]["connections"] == 1
                assert set(diagnostic_state["editor"]["importer_profiles"][0]["fields"]) == CSV_FIELDS
                assert diagnostic_state["editor"]["edited_mapping_fields"] == ["data-currency"]
                assert all(secret not in diagnostic_text for secret in ("synthetic-access-token", "bank-one", "person-one", "default_account"))
                page.get_by_role("button", name="Copy state").click()
                assert json.loads(page.locator("#debug-state").input_value())["service_counts"]["connections"] == 1
                page.get_by_role("button", name="Copy log").click()
                unknown_code = "FUTURE_PROVIDER_CODE <script>"
                with database.connect() as conn:
                    conn.execute("UPDATE runs SET request_id=? WHERE error_code='MAPPING_REQUIRED'", ("synthetic-request-id",))
                    conn.execute("UPDATE account_runs SET error_code='DELIVERY_FAILED', output_path=NULL WHERE id=(SELECT MAX(id) FROM account_runs)")
                    conn.execute("UPDATE link_sessions SET error_code='ITEM_LOGIN_REQUIRED' WHERE bank_key='bank-one'")
                    conn.execute("UPDATE jobs SET last_error=? WHERE id=(SELECT MAX(id) FROM jobs)", (unknown_code,))
                    conn.execute("INSERT INTO receipts VALUES (?,?,?,?,?,?)", ("fixture", 1, "item-one", "ITEM", "ERROR", "queued"))
                page.get_by_role("button", name="Refresh activity", exact=True).click()
                page.get_by_text("Pull runs", exact=True).click()
                run_code = page.locator("#runs .error-code").get_by_text("MAPPING_REQUIRED")
                run_code.hover()
                expect(hint).to_contain_text("Map each account or mark it ignored")
                expect(page.locator("#runs")).to_contain_text("synthetic-request-id")
                expect(page.locator("#runs .error-code")).not_to_contain_text("synthetic-request-id")
                account_code = page.locator("#account-runs .error-code").get_by_text("DELIVERY_FAILED")
                run_code.focus()
                page.keyboard.press("Tab")
                expect(page.locator("summary").get_by_text("Account delivery results", exact=True)).to_be_focused()
                page.keyboard.press("Tab")
                expect(account_code).to_be_focused()
                expect(hint).to_contain_text("Check its logs for the matching run number")
                page.keyboard.press("Escape")
                expect(hint).to_be_hidden()
                page.get_by_text("Link sessions", exact=True).click()
                page.locator("#sessions .error-code").get_by_text("ITEM_LOGIN_REQUIRED").hover()
                expect(hint).to_contain_text("Use Renew authorization")
                page.locator("#jobs .error-code").get_by_text(unknown_code, exact=True).hover()
                expect(hint).to_contain_text("Check the container logs")
                expect(page.locator("#jobs .error-code script")).to_have_count(0)
                page.get_by_text("Verified webhook receipts", exact=True).click()
                page.locator("#receipts .error-code").get_by_text("ERROR", exact=True).hover()
                expect(hint).to_contain_text("Plaid Item error notification")
                page.get_by_role("button", name="Profiles & accounts", exact=True).click()
                page.get_by_text("Export, tags & recovery", exact=True).click()
                page.get_by_label("Recovery start date").fill("2000-01-01")
                page.once("dialog", lambda dialog: dialog.accept())
                page.get_by_role("button", name="Replay from date", exact=True).click()
                expect(page.locator("#status")).to_contain_text("Queued recovery replay")
                expect(notice).to_contain_text("Queued recovery replay")
                plaid.updates.append(([TX], [], [], "synthetic-replay-cursor"))
                live_hash = database.snapshot()["connections"][0]["cursor_hash"]
                assert worker.run_once()
                assert plaid.fetches[-1] is None
                assert database.snapshot()["connections"][0]["cursor_hash"] == live_hash
                assert len(list(account_dir.glob("Everyday-browser-hash-b*.csv"))) == 1
                page.get_by_role("button", name="Import, export & maintenance", exact=True).click()
                with page.expect_download() as sqlite_download:
                    page.locator("#download-sqlite").click()
                assert Path(sqlite_download.value.path()).read_bytes()[:16] == b"SQLite format 3\x00"
                page.locator("#recovery-kind").select_option("database")
                page.locator("#recovery-password").fill("synthetic recovery password")
                with page.expect_download() as recovery_download:
                    page.get_by_role("button", name="Download encrypted recovery bundle", exact=True).click()
                recovery = json.loads(Path(recovery_download.value.path()).read_text())
                assert unwrap(recovery, "synthetic recovery password")["kind"] == "database"
                imported_config = wrap({"format":"plaid-firefly-recovery","version":1,"kind":"config","environment":"sandbox",
                    "profiles":[{"id":"recovery-person","name":"Recovery profile","config":{}}],"connections":[],"plaid_credentials":{}}, "synthetic configuration password")
                page.locator("#recovery-input").fill(json.dumps(imported_config))
                page.locator("#recovery-import-password").fill("synthetic configuration password")
                page.get_by_role("button", name="Import encrypted configuration", exact=True).click()
                expect(page.locator("#status")).to_contain_text("Imported 1 profile")
                page.locator("#export-password").fill("synthetic browser export password")
                page.get_by_role("button", name="Generate export", exact=True).click()
                expect(page.locator("#status")).to_contain_text("Encrypted export ready")
                envelope = json.loads(page.locator("#export-document").input_value())
                assert envelope["format"] == "plaid-firefly-link-encrypted"
                assert "synthetic-access-token" not in json.dumps(envelope)
                second = {"format":"plaid-firefly-link","version":1,"environment":"sandbox","items":[{
                    "key":"second-bank","item_id":"second-item","access_token":"synthetic-second-token",
                    "accounts":{},"accounts_metadata":[{"account_id":"savings","name":"Savings","balances":{"current":None,"iso_currency_code":"USD"}}]}]}
                encrypted = encrypt_export(second, "synthetic second password")
                page.locator("#import-profile").fill("person-two")
                page.locator("#import-document").fill(json.dumps(encrypted))
                page.locator("#import-password").fill("synthetic second password")
                page.get_by_role("button", name="Preview import").click()
                expect(page.locator("#import-review-banks")).to_contain_text("second-bank")
                assert "synthetic-second-token" not in page.locator("#import-review").inner_text()
                page.get_by_role("button", name="Import configuration", exact=True).click()
                expect(page.locator("#status")).to_contain_text("Imported 1 bank")
                page.get_by_role("button", name="Profiles & accounts", exact=True).click()
                expect(page.locator("#banks")).to_contain_text("Savings")
                expect(page.locator("#banks")).to_contain_text("Unavailable")
                page.set_viewport_size({"width":390,"height":844})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                # Exercise every remaining private API against the real HTTP app,
                # not only the Flask in-process test client. All are synthetic.
                boot = page.request.get(origin + "/api/bootstrap").json()
                headers = {"Origin": origin, "X-CSRF-Token": boot["csrf"]}
                def post(path, data, expected=200):
                    response = page.request.post(origin + path, data=data, headers=headers)
                    assert response.status == expected, (path, response.status)
                    return response.json()
                post("/api/recover", {})
                post("/api/reconciliation", {"external_id":"synthetic-review"})
                post("/api/maintenance", {"history_days":90})
                post("/api/profiles", {"id":"empty-profile","name":"Empty","config":{}})
                post("/api/profiles/empty-profile/delete", {})
                for name in ("sync", "accounts", "balance", "webhook"):
                    post("/api/connections/second-bank/action", {"action":name})
                prepared = post("/api/link/start", {"profile":"person-two","key":"second-bank","update":True})
                post("/api/link/" + prepared["id"] + "/event", {"event":"EXIT"})
                post("/api/link/" + prepared["id"] + "/finish", {}, expected=409)
                post("/api/connections/second-bank/action", {"action":"disconnect"})
                page.locator("#logout").click()
                expect(page.locator("#login-panel")).to_be_visible()
                assert page.locator("#banks").inner_text() == ""
                assert page.locator("#profile-importers").input_value() == ""
                assert page.locator(".importer-card").count() == 0
                assert page.locator("#debug-log").input_value() == ""
                assert not errors, errors
                browser.close()
            raw, token = plaid.signed({"item_id":"item-one","webhook_type":"TRANSACTIONS","webhook_code":"SYNC_UPDATES_AVAILABLE"})
            request = Request(f"http://localhost:{webhook.server_port}/webhooks/plaid", data=raw, headers={"Plaid-Verification":token})
            with urlopen(request, timeout=10) as response:
                assert response.status == 200
            print("PASS: real-browser login, profile, Link stub, CSV export/history, encrypted export/import, second persona, mobile layout, logout and real signed HTTP webhook.")
        finally:
            for service in services:
                service.shutdown()
                service.server_close()
            for thread in threads:
                thread.join()


if __name__ == "__main__":
    main()
