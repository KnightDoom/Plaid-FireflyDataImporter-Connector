"""Optional headless smoke test. Requires playwright and installed Edge.

Uses only synthetic bank data, temporary storage, and loopback HTTP servers.
Run from root: python tests/browser_service.py
"""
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
from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server, WSGIRequestHandler
from service_api import create_admin, create_webhook
from service_store import Database
from service_worker import Worker
from service_migrate import encrypt_export
from service_backup import unwrap, wrap
from test_service import FakePlaid, PASSWORD, PASSWORD_HASH, IMPORTER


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
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (server, webhook)]
        for thread in threads:
            thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge", headless=True)
                page = browser.new_page(viewport={"width": 1360, "height": 1000})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.route("https://cdn.plaid.com/**", lambda route: route.fulfill(content_type="text/javascript", body="""
                  window.Plaid={create(options){queueMicrotask(()=>options.onLoad());return {
                    open(){options.onSuccess('synthetic-public-token',{institution:{institution_id:'bank-one',name:'Test Bank'},link_session_id:'browser-test'});},destroy(){}};}};
                """))
                page.goto(origin)
                assert page.request.get(origin + "/health").status == 200
                page.locator("#login-password").fill(PASSWORD)
                page.get_by_role("button", name="Sign in", exact=True).click()
                expect(page.locator("#workspace")).to_be_visible()
                page.locator("#profile-id").fill("person-one")
                page.locator("#profile-name").fill("Browser test profile")
                page.locator("#profile-dry").select_option("false")
                advanced = page.locator(".advanced-json summary")
                advanced.click()
                page.locator("#profile-importers").fill(json.dumps(IMPORTER))
                advanced.click()
                expect(page.locator(".importer-card [data-importer-name]")).to_have_value("standard")
                page.locator(".importer-card").get_by_role("button", name="Remove profile").click()
                page.get_by_role("button", name="Add importer profile").click()
                card = page.locator(".importer-card").first
                card.locator("[data-importer-name]").fill("standard")
                card.locator("[data-encoding]").select_option("utf-8-sig")
                page.get_by_role("button", name="Add importer profile").click()
                page.locator(".importer-card").last.get_by_role("button", name="Remove profile").click()
                expect(card.locator("[data-encoding]")).to_have_value("utf-8-sig")
                with page.expect_download() as mock_download:
                    card.get_by_role("button", name="Download mock CSV").click()
                assert mock_download.value.suggested_filename == "mock-standard.csv"
                mock_bytes = Path(mock_download.value.path()).read_bytes()
                assert mock_bytes.startswith(b"\xef\xbb\xbfDate,Description,Amount,External ID\r\n")
                assert b"-1234.56,plaid:mock:transaction-1\r\n" in mock_bytes
                card.locator("[data-importer-file]").set_input_files({
                    "name": "configuration.json", "mimeType": "application/json",
                    "buffer": json.dumps(IMPORTER["standard"]["importer_config"]).encode(),
                })
                expect(page.locator("#status")).to_contain_text("Data Importer configuration loaded")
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
                page.locator("[data-firefly]").fill("7")
                page.locator("[data-importer]").select_option("standard")
                page.get_by_role("button", name="Save mappings", exact=True).click()
                expect(page.locator("#status")).to_contain_text("Mappings saved")
                worker.run_once()
                page.locator("#refresh").click()
                page.get_by_role("button", name="Activity & results", exact=True).click()
                expect(page.locator("#account-runs")).to_contain_text("exported_awaiting_importer")
                assert len(list((root / "exports").rglob("*.csv"))) == 1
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
                assert not errors, errors
                browser.close()
            raw, token = plaid.signed({"item_id":"item-one","webhook_type":"TRANSACTIONS","webhook_code":"SYNC_UPDATES_AVAILABLE"})
            request = Request(f"http://localhost:{webhook.server_port}/webhooks/plaid", data=raw, headers={"Plaid-Verification":token})
            with urlopen(request, timeout=10) as response:
                assert response.status == 200
            print("PASS: real-browser login, profile, Link stub, CSV export/history, encrypted export/import, second persona, mobile layout, logout and real signed HTTP webhook.")
        finally:
            for service in (server, webhook):
                service.shutdown()
                service.server_close()
            for thread in threads:
                thread.join()


if __name__ == "__main__":
    main()
