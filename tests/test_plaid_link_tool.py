"""Local Link flow and boundary tests; never contact Plaid or use real credentials."""
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

MODULE_PATH = Path(__file__).resolve().parents[1] / "tools" / "plaid_link_server.py"
spec = importlib.util.spec_from_file_location("plaid_link_server", MODULE_PATH)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


@unittest.skipUnless(os.name == "nt", "Windows DPAPI storage")
class LinkToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.app = tool.App({"PLAID_ENV": "sandbox"}, self.root / "config" / "vault")
        self.calls = []

        def plaid(endpoint, payload):
            self.calls.append((endpoint, payload))
            if endpoint == "/link/token/create":
                return {"link_token": "test-link-token"}
            if endpoint == "/item/public_token/exchange":
                return {"access_token": "test-private-token", "item_id": "test-item"}
            if endpoint == "/accounts/get":
                return {"accounts": [{"account_id": "account-1", "name": "Checking", "balances": {"current": 10, "iso_currency_code": "CAD"}}]}
            if endpoint == "/item/remove":
                return {}
            raise AssertionError(endpoint)
        self.app.plaid = plaid

    def tearDown(self):
        self.temp.cleanup()

    def session(self, **extra):
        return self.app.dispatch("/api/session", {"profile": "person-one", "key": "bank-one", **extra})

    def exchange(self, session):
        return self.app.dispatch("/api/exchange", {"profile": "person-one", "session_id": session["session_id"],
            "public_token": "test-public-token", "metadata": {"institution": {"institution_id": "test-bank", "name": "Test Bank"}, "link_session_id": "test-session"}})

    def test_flow_encrypts_token_and_never_returns_it(self):
        result = self.exchange(self.session())
        self.assertNotIn("test-private-token", json.dumps(result))
        self.assertNotIn(b"test-private-token", self.app.vault_path.read_bytes())
        restored = tool.App({"PLAID_ENV": "sandbox"}, self.app.vault_path)
        self.assertEqual(restored.state["connections"][0]["access_token"], "test-private-token")
        payload = self.calls[0][1]
        self.assertEqual(payload["products"], ["transactions"])
        self.assertEqual(payload["user"]["client_user_id"], "person-one")
        self.assertNotIn("balance", payload["products"])

    def test_exchange_survives_account_fetch_failure_and_retry_is_idempotent(self):
        session = self.session()
        original = self.app.plaid
        self.app.plaid = lambda endpoint, payload: (_ for _ in ()).throw(tool.PlaidError("PRODUCT_NOT_READY")) if endpoint == "/accounts/get" else original(endpoint, payload)
        self.assertTrue(self.exchange(session)["warning"])
        self.exchange(session)
        self.assertEqual(sum(e == "/item/public_token/exchange" for e, _ in self.calls), 1)
        self.assertEqual(len(self.app.state["connections"]), 1)

    def test_duplicate_bank_rejected_before_exchange_and_profile_isolation(self):
        self.exchange(self.session())
        with self.assertRaises(ValueError):
            self.exchange(self.session(key="another-key"))
        self.assertEqual(sum(e == "/item/public_token/exchange" for e, _ in self.calls), 1)
        self.assertEqual(self.app.dispatch("/api/connections", {"profile": "other-person"}), {"connections": []})
        with self.assertRaises(ValueError):
            self.app.dispatch("/api/session", {"profile": "other-person", "key": "bank-one"})

    def test_update_uses_existing_token_and_does_not_exchange(self):
        self.exchange(self.session())
        session = self.session(update=True)
        payload = self.calls[-1][1]
        self.assertEqual(payload["products"], [])
        self.assertEqual(payload["access_token"], "test-private-token")
        self.exchange(session)
        self.assertEqual(sum(e == "/item/public_token/exchange" for e, _ in self.calls), 1)

    def test_second_persona_with_multiple_accounts(self):
        original = self.app.plaid
        def plaid(endpoint, payload):
            if endpoint == "/accounts/get":
                return {"accounts": [{"account_id": "savings", "name": "Savings", "balances": {"current": None, "iso_currency_code": "USD"}},
                                     {"account_id": "card", "name": "Credit card", "balances": {"current": 42, "iso_currency_code": "USD"}}]}
            return original(endpoint, payload)
        self.app.plaid = plaid
        session = self.app.dispatch("/api/session", {"profile": "person-two", "key": "second-bank", "countries": ["US"]})
        result = self.app.dispatch("/api/exchange", {"profile": "person-two", "session_id": session["session_id"], "public_token": "test-public"})
        self.assertEqual(len(result["connection"]["accounts_metadata"]), 2)
        self.assertIsNone(result["connection"]["accounts_metadata"][0]["balances"]["current"])
        with patch.object(tool, "ROOT", self.root):
            response = self.app.dispatch("/api/export", {"profile": "person-two", "key": "second-bank", "accounts": {
                "savings": {"firefly_account_id": 7, "currency": "USD"}, "card": {"ignore": True}}})
        data = Path(response["path"]).read_text()
        self.assertIn('"ignore_accounts":["card"]', data)

    def test_json_export_includes_unmapped_accounts_and_only_selected_profile(self):
        self.exchange(self.session())
        result = self.app.dispatch("/api/export-json", {"profile": "person-one"})
        self.assertEqual(result["format"], "plaid-firefly-link")
        self.assertEqual(result["version"], 1)
        self.assertEqual(result["items"][0]["accounts"], {})
        self.assertEqual(result["items"][0]["accounts_metadata"][0]["account_id"], "account-1")
        self.assertEqual(result["items"][0]["access_token"], "test-private-token")
        self.assertNotIn("secret", result)
        with self.assertRaises(ValueError):
            self.app.dispatch("/api/export-json", {"profile": "other-person"})

    def test_export_is_local_and_requires_complete_mapping(self):
        self.exchange(self.session())
        body = {"profile": "person-one", "key": "bank-one"}
        with self.assertRaises(ValueError):
            self.app.dispatch("/api/export", body)
        with patch.object(tool, "ROOT", self.root):
            response = self.app.dispatch("/api/export", {**body, "accounts": {"account-1": {"firefly_account_id": 12, "currency": "CAD", "importer_profile": "checking"}}})
        self.assertNotIn("test-private-token", json.dumps(response))
        exported = Path(response["path"]).read_text()
        items = json.loads(exported.split("PLAID_ITEMS_JSON=", 1)[1])["items"]
        self.assertEqual(items[0]["accounts"]["account-1"]["firefly_account_id"], 12)
        self.assertNotIn("cursor", exported)

    def test_http_blocks_cross_origin_and_never_serves_vault(self):
        server = tool.ThreadingHTTPServer(("127.0.0.1", 0), tool.Handler)
        server.app = self.app
        server.authority = "localhost:" + str(server.server_port)
        server.cookie, server.csrf = "test-cookie", "test-csrf"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://" + server.authority
        try:
            with urlopen(base + "/plaid-link.html") as response:
                self.assertEqual(response.status, 200)
                self.assertIn("HttpOnly", response.headers["Set-Cookie"])
            with self.assertRaises(HTTPError) as error:
                urlopen(base + "/config/plaid-link.vault")
            self.assertEqual(error.exception.code, 404)
            error.exception.close()
            request = Request(base + "/api/connections", data=b'{"profile":"person-one"}', headers={"Origin": "https://untrusted.example"})
            with self.assertRaises(HTTPError) as error:
                urlopen(request)
            self.assertEqual(error.exception.code, 403)
            error.exception.close()
            request = Request(base + "/api/connections", data=b'{"profile":"person-one"}', headers={"Origin": base, "Cookie": "plaid_admin=test-cookie", "X-CSRF-Token": "test-csrf"})
            with urlopen(request) as response:
                self.assertEqual(json.load(response), {"connections": []})
            with urlopen(base + "/api/config") as response:
                self.assertEqual(json.load(response)["environment"], "sandbox")
            # Exercise every route through the running HTTP handler. Missing-input
            # responses are expected, handled validation errors rather than crashes.
            for route in ("session", "exchange", "event", "refresh", "remove", "export", "export-json"):
                request = Request(base + "/api/" + route, data=b'{"profile":"person-one"}',
                    headers={"Origin": base, "Cookie": "plaid_admin=test-cookie", "X-CSRF-Token": "test-csrf"})
                with self.assertRaises(HTTPError) as error:
                    urlopen(request)
                self.assertEqual(error.exception.code, 400, route)
                error.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
