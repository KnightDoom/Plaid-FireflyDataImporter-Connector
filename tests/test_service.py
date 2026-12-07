"""Service integration tests with synthetic Plaid data and real signatures/SQLite."""
import csv
import errno
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import jwt
import requests
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.asymmetric import ec
from werkzeug.security import generate_password_hash

from plaid_firefly import Firefly, Store, SyncError
from export_format import cursor_hash
from service_api import create_admin, create_webhook, WebhookVerifier, PlaidClient, PlaidFailure
from service_migrate import import_document, encrypt_export, decrypt_export
from service_store import Database
from service_worker import Worker, CsvDeliveryStore

BASE = "https://localhost"
PASSWORD = "synthetic admin password only"
PASSWORD_HASH = generate_password_hash(PASSWORD)
IMPORTER = {"standard": {"importer_config": {"version": 3, "flow": "file", "content_type": "csv",
    "default_account": 99, "roles": ["date_transaction", "amount", "external-id"], "do_mapping": [False] * 3},
    "csv": {"columns": [{"header": "Date", "field": "date"}, {"header": "Amount", "field": "amount"}, {"header": "ID", "field": "external_id"}]}}}
TX = {"transaction_id": "tx-1", "account_id": "checking", "date": "2026-11-01", "amount": 12.50,
    "name": "Test merchant", "merchant_name": "Test merchant", "pending": False, "iso_currency_code": "CAD"}


class FakePlaid:
    environment = "sandbox"

    def __init__(self):
        self.calls, self.fetches = [], []
        self.updates = [([TX], [], [], "cursor-1")]
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        self.jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(self.private_key.public_key()))
        self.jwk.update(kid="test-key", alg="ES256", expired_at=None)

    def call(self, path, data=None, **kwargs):
        data = data or {}
        self.calls.append((path, data))
        if path == "/link/token/create":
            return {"link_token": "synthetic-link-token"}
        if path == "/item/public_token/exchange":
            return {"access_token": "synthetic-access-token", "item_id": "item-one"}
        if path == "/item/get":
            return {"item": {"item_id": "item-one", "institution_id": "bank-one", "error": None}}
        if path in {"/accounts/get", "/accounts/balance/get"}:
            return {"accounts": [{"account_id": "checking", "name": "Checking", "mask": "1234", "type": "depository", "subtype": "checking", "balances": {"current": 100, "iso_currency_code": "CAD"}}]}
        if path == "/webhook_verification_key/get":
            return {"key": self.jwk}
        if path in {"/item/remove", "/item/webhook/update"}:
            return {}
        raise AssertionError(path)

    def fetch(self, token, cursor, *, report=None):
        self.fetches.append(cursor)
        return self.updates.pop(0) if self.updates else ([], [], [], cursor or "cursor-1")

    def signed(self, payload, issued=None, **claims):
        raw = json.dumps(payload).encode()
        token = jwt.encode({"iat": time.time() if issued is None else issued,
            "request_body_sha256": hashlib.sha256(raw).hexdigest(), **claims}, self.private_key,
            algorithm="ES256", headers={"kid": "test-key"})
        return raw, token


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = Database(self.root / "state.db", Fernet.generate_key().decode())
        self.plaid = FakePlaid()
        self.environment = patch.dict(os.environ, {"PLAID_WEBHOOK_URL": "https://hooks.example.com/webhooks/plaid"})
        self.environment.start()
        self.app = create_admin(self.db, self.plaid, BASE, PASSWORD_HASH)
        self.admin = self.app.test_client()
        self.webhook = create_webhook(self.db, self.plaid).test_client()
        response = self.admin.post("/api/login", json={"password": PASSWORD}, headers={"Origin": BASE}, base_url=BASE)
        self.assertEqual(response.status_code, 200)
        self.csrf = response.json["csrf"]

    def tearDown(self):
        self.environment.stop()
        self.temp.cleanup()

    def post(self, path, data):
        return self.admin.post(path, json=data, base_url=BASE, headers={"Origin": BASE, "X-CSRF-Token": self.csrf})

    def setup_bank(self, mapped=True, dry_run=False):
        response = self.post("/api/profiles", {"id": "person-one", "name": "Test profile", "config": {"mode": "importer", "dry_run": dry_run, "importer_profiles": IMPORTER}})
        self.assertEqual(response.status_code, 200)
        response = self.post("/api/link/start", {"profile": "person-one", "key": "bank-one"})
        self.assertEqual(response.status_code, 200, response.json)
        session_id = response.json["id"]
        response = self.post(f"/api/link/{session_id}/finish", {"public_token": "synthetic-public-token", "institution": {"institution_id": "bank-one", "name": "Test Bank"}, "link_session_id": "synthetic-session"})
        self.assertEqual(response.status_code, 200, response.json)
        self.post("/api/connections/bank-one/action", {"action": "accounts"})
        if mapped:
            self.configure()
        return session_id

    def configure(self):
        return self.post("/api/connections/bank-one/configure", {"accounts": {"checking": {"firefly_account_id": 7, "currency": "CAD", "importer_profile": "standard"}}, "ignore_accounts": []})

    def test_login_csrf_and_public_route_isolation(self):
        outsider = self.app.test_client()
        self.assertEqual(outsider.get("/api/state", base_url=BASE).status_code, 401)
        self.assertEqual(self.admin.post("/api/profiles", json={}, base_url=BASE).status_code, 403)
        for path in ("/", "/health", "/api/state", "/api/login", "/assets/admin.js", "/config/state.sqlite", "/openapi.json"):
            self.assertEqual(self.webhook.get(path).status_code, 404, path)
        self.assertEqual(self.webhook.get("/webhooks/plaid").status_code, 405)
        self.assertEqual(self.webhook.options("/webhooks/plaid").status_code, 405)
        response = self.admin.get("/", base_url=BASE)
        self.assertEqual(response.status_code, 200)
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        response.close()
        response = self.admin.get("/assets/admin.js", base_url=BASE)
        self.assertEqual(response.status_code, 200)
        response.close()
        self.post("/api/logout", {})
        self.assertEqual(self.admin.get("/api/state", base_url=BASE).status_code, 401)

    def test_provider_network_failures_keep_private_details_out_of_logs(self):
        with patch("service_api.setting", return_value="synthetic-credential"), patch(
                "service_api.requests.post", side_effect=requests.exceptions.SSLError("synthetic-private-detail")), self.assertLogs(
                    "connector.api", level="WARNING") as logs:
            with self.assertRaises(PlaidFailure) as failure:
                PlaidClient("sandbox").call("/item/get")
        self.assertTrue(failure.exception.retryable)
        self.assertIn("Plaid request failed (SSLError)", logs.output[0])
        self.assertNotIn("synthetic-", logs.output[0])
        with requests.Session() as session, patch.object(session, "get", side_effect=requests.Timeout("another-private-detail")), self.assertLogs(
                "connector.firefly", level="WARNING") as logs:
            with self.assertRaises(SyncError):
                Firefly(session, "http://firefly.test", "synthetic-credential").asset_accounts()
        self.assertIn("Firefly account lookup failed (Timeout)", logs.output[0])
        self.assertNotIn("private-detail", logs.output[0])

    def test_notification_destinations_are_private_and_test_sends_to_both_providers(self):
        profile = "person-one"
        path = f"/api/profiles/{profile}/notifications/test"
        settings = {
            "success": False, "failure": True,
            "ntfy": {"url": "https://ntfy.test/private-topic", "token": "private-token"},
            "apprise": {"url": "http://apprise:8000/notify/private-config",
                        "username": "private-user", "password": "private-password"},
        }
        self.assertEqual(self.post("/api/profiles", {"id": profile, "config": {"notifications": settings}}).status_code, 200)
        response = self.admin.get("/api/state", base_url=BASE)
        state = response.json["profiles"][0]
        self.assertEqual(state["notifications"], {"success": False, "failure": True, "providers": ["ntfy", "apprise"]})
        self.assertNotIn("private-", response.get_data(as_text=True))
        self.assertEqual(self.app.test_client().post(path, json={}, base_url=BASE, headers={"Origin": BASE}).status_code, 401)

        retained = {"success": False, "failure": True, "ntfy": {}, "apprise": {}}
        self.assertEqual(self.post("/api/profiles", {"id": profile, "config": {"notifications": retained}}).status_code, 200)
        self.assertEqual(self.db.profile(profile)["config"]["notifications"], settings)
        self.assertEqual(self.post("/api/profiles", {"id": profile, "config": {"mode": "direct"}}).status_code, 200)
        self.assertEqual(self.db.profile(profile)["config"]["notifications"], settings)

        replies = [requests.Timeout("private-endpoint"), nullcontext(Mock(status_code=200))]
        with patch("notifications.requests.post", side_effect=replies) as send:
            result = self.post(path, {})
        self.assertEqual(result.json, {"results": {"ntfy": "request failed (Timeout)", "apprise": "sent"}})
        ntfy, apprise = send.call_args_list
        self.assertEqual(ntfy.args, (settings["ntfy"]["url"],))
        self.assertEqual(ntfy.kwargs["headers"]["Authorization"], "Bearer private-token")
        self.assertIn(b"Test message", ntfy.kwargs["data"])
        self.assertEqual(apprise.args, (settings["apprise"]["url"],))
        self.assertEqual(apprise.kwargs["auth"], ("private-user", "private-password"))
        self.assertEqual(apprise.kwargs["json"]["type"], "success")
        self.assertFalse(ntfy.kwargs["allow_redirects"])
        self.assertFalse(apprise.kwargs["allow_redirects"])
        self.assertEqual(self.post("/api/profiles", {"id": profile, "config": {"notifications": {}}}).status_code, 200)
        self.assertEqual(self.post(path, {}).status_code, 400)

    def test_worker_notifies_live_success_and_terminal_failure(self):
        self.setup_bank()
        profile_id = "person-one"
        config = self.db.profile(profile_id)["config"]
        config["notifications"] = {"success": True, "failure": True,
                                   "apprise": {"url": "http://apprise:8000/notify/private-config"}}
        self.assertEqual(self.post("/api/profiles", {"id": profile_id, "config": config}).status_code, 200)
        worker = Worker(self.db, self.plaid, self.root / "exports")
        with patch("notifications.requests.post", return_value=nullcontext(Mock(status_code=503))) as send:
            self.assertTrue(worker.run_once())
            send.assert_called_once()
            payload = send.call_args.kwargs["json"]
            self.assertEqual(payload["type"], "success")
            self.assertIn("Delivery: success", payload["body"])
            self.assertNotIn("Test merchant", payload["body"])
            job = self.db.snapshot()["jobs"][0]
            self.assertEqual(job["state"], "done")
            detail = self.db.job_detail(job["id"])
            self.assertTrue(any("apprise notification: HTTP 503" in event["message"] for event in detail["events"]))
            send.reset_mock()
            next_job = self.db.enqueue("bank-one", "test_sync_failure")
            with patch.object(self.plaid, "fetch", side_effect=PlaidFailure("PLAID_UNAVAILABLE", retryable=True)):
                self.assertTrue(worker.run_once())
                send.assert_not_called()
                with self.db.connect(True) as conn:
                    conn.execute("UPDATE jobs SET available=0, attempts=7 WHERE id=?", (next_job,))
                self.assertTrue(worker.run_once())
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs["json"]["type"], "failure")
            self.assertEqual(self.db.job_detail(next_job)["job"]["state"], "failed")

    def test_service_settings_control_worker_retries_and_delay(self):
        self.setup_bank()
        self.assertEqual(self.db.snapshot()["settings"]["job_retries"], 7)
        self.assertEqual(self.post("/api/settings", {"job_retries": True}).status_code, 400)
        self.assertEqual(self.post("/api/settings", {"job_retries": 1, "retry_delay_seconds": 42}).status_code, 200)
        worker = Worker(self.db, self.plaid, self.root / "exports")
        with patch.object(self.plaid, "fetch", side_effect=PlaidFailure("PLAID_UNAVAILABLE", retryable=True)), \
                patch("service_worker.random.uniform", return_value=0):
            started = time.time()
            self.assertTrue(worker.run_once())
            job = self.db.snapshot()["jobs"][0]
            self.assertEqual((job["state"], job["attempts"]), ("queued", 1))
            self.assertGreaterEqual(job["available"], started + 42)
            self.assertLessEqual(job["available"], time.time() + 42)
            with self.db.connect(True) as conn:
                conn.execute("UPDATE jobs SET available=0 WHERE id=?", (job["id"],))
            self.assertTrue(worker.run_once())
            job = self.db.job_detail(job["id"])["job"]
            self.assertEqual((job["state"], job["attempts"]), ("failed", 2))
            self.assertEqual(self.post("/api/settings", {"job_retries": 0}).json["settings"]["retry_delay_seconds"], 42)
            next_job = self.db.enqueue("bank-one", "manual_sync")
            self.assertTrue(worker.run_once())
            job = self.db.job_detail(next_job)["job"]
            self.assertEqual((job["state"], job["attempts"]), ("failed", 1))

    def test_cron_schedules_only_opted_in_banks_without_existing_jobs(self):
        self.setup_bank()
        worker = Worker(self.db, self.plaid, self.root / "exports")
        self.assertTrue(worker.run_once())
        schedule = "/api/connections/bank-one/action"
        self.assertFalse(self.db.connection("bank-one")["scheduled_sync"])
        self.assertEqual(self.post(schedule, {"action": "schedule", "enabled": "true"}).status_code, 400)
        self.assertTrue(self.post(schedule, {"action": "schedule", "enabled": True}).json["scheduled_sync"])
        with self.db.connect(True) as conn:
            conn.executemany("""INSERT INTO connections(key,profile,environment,item_id,institution_name,token,config,metadata,enabled,scheduled_sync,created)
                SELECT ?,profile,environment,?,institution_name,token,config,metadata,?,?,created FROM connections WHERE key='bank-one'""",
                [("opted-out", "item-2", 1, 0), ("paused", "item-3", 0, 1), ("busy", "item-4", 1, 1)])
            busy_job = self.db.enqueue("busy", "manual", conn)
            conn.execute("UPDATE jobs SET available=available+864000 WHERE id=?", (busy_job,))
        for invalid in ({"cron_expression": "* * * * * *"}, {"cron_expression": "0 0 31 2 *"},
                        {"cron_timezone": "invalid"}, {"cron_enabled": 1}):
            self.assertEqual(self.post("/api/settings", invalid).status_code, 400)
        settings = self.post("/api/settings", {"cron_enabled": True, "cron_expression": "0 3 * * *",
                                             "cron_timezone": "America/New_York"}).json["settings"]
        first = settings["cron_next_run"]
        self.assertEqual(datetime.fromtimestamp(first, ZoneInfo("America/New_York")).hour, 3)
        self.assertEqual(self.post("/api/settings", {"history_days": 30}).json["settings"]["cron_next_run"], first)
        with patch("service_store.time.time", return_value=first - 1):
            self.assertFalse(worker.run_once())
        resumed = first + 2 * 86400
        with patch("service_store.time.time", return_value=resumed):
            self.assertTrue(Worker(self.db, self.plaid, self.root / "exports").run_once())
            self.assertFalse(worker.run_once())
        snapshot = self.db.snapshot()
        scheduled = [job for job in snapshot["jobs"] if job["trigger"] == "scheduled_sync"]
        self.assertEqual([(job["bank_key"], job["state"]) for job in scheduled], [("bank-one", "done")])
        self.assertGreater(snapshot["settings"]["cron_next_run"], resumed)
        self.assertFalse(self.post(schedule, {"action": "schedule", "enabled": False}).json["scheduled_sync"])
        with patch("service_store.time.time", return_value=snapshot["settings"]["cron_next_run"]):
            self.assertFalse(worker.run_once())
        self.assertEqual(self.post(schedule, {"action": "sync"}).status_code, 200)
        self.assertIsNone(self.post("/api/settings", {"cron_enabled": False}).json["settings"]["cron_next_run"])

    def test_unverified_firefly_response_logs_failure_without_response_values(self):
        session = Mock()
        session.get.return_value = Mock(status_code=200)
        session.get.return_value.json.return_value = {"error": "synthetic-private-search-detail"}
        session.post.return_value = Mock(ok=True)
        session.post.return_value.json.return_value = {"data": {"id": None}, "detail": "synthetic-private-write-detail"}
        firefly = Firefly(session, "http://firefly.test", "synthetic-credential")
        with self.assertLogs("connector.firefly", level="WARNING") as logs:
            with self.assertRaises(SyncError):
                firefly.find("synthetic-private-reference")
            session.post.assert_not_called()
            with self.assertRaises(SyncError):
                firefly.store(TX, {"firefly_account_id": 7}, "synthetic-private-reference")
            session.post.side_effect = requests.ConnectionError("synthetic-private-connection-detail")
            with self.assertRaises(SyncError):
                firefly.store(TX, {"firefly_account_id": 7}, "synthetic-private-reference")
            session.post.side_effect = None
            session.post.return_value = Mock(ok=False, status_code=422)
            with self.assertRaises(SyncError):
                firefly.store(TX, {"firefly_account_id": 7}, "synthetic-private-reference")
        self.assertTrue(any("transaction lookup returned an unreadable or incomplete response" in line for line in logs.output))
        self.assertTrue(any("write outcome is uncertain" in line for line in logs.output))
        self.assertTrue(any("Firefly write failed (ConnectionError)" in line for line in logs.output))
        self.assertTrue(any("Firefly write returned HTTP 422" in line for line in logs.output))
        self.assertTrue(all("synthetic-" not in line for line in logs.output))
        session.get.return_value.json.return_value = {"data": []}
        self.assertIsNone(firefly.find("synthetic-private-reference"))

    def test_verified_webhook_logs_database_failure_without_private_detail(self):
        payload, token = self.plaid.signed({"item_id": "synthetic-item", "webhook_type": "TRANSACTIONS", "webhook_code": "SYNC_UPDATES_AVAILABLE"})
        with patch.object(self.db, "connect", side_effect=sqlite3.OperationalError("synthetic-private-database-detail")), self.assertLogs(
                "connector.api", level="ERROR") as logs:
            response = self.webhook.post("/webhooks/plaid", data=payload, headers={"Plaid-Verification": token})
        self.assertEqual(response.status_code, 503)
        self.assertIn("Webhook could not persist the delivery. SQLite operation failed", logs.output[0])
        self.assertNotIn("synthetic-", logs.output[0])

    def test_login_rate_limit_and_wrong_origin(self):
        outsider = self.app.test_client()
        for _ in range(5):
            self.assertEqual(outsider.post("/api/login", json={"password": "wrong"}, base_url=BASE, headers={"Origin": BASE}).status_code, 401)
        self.assertEqual(outsider.post("/api/login", json={"password": PASSWORD}, base_url=BASE, headers={"Origin": BASE}).status_code, 429)
        self.assertEqual(outsider.post("/api/login", json={}, base_url=BASE, headers={"Origin": "https://evil.example"}).status_code, 403)

    def test_mock_csv_without_exported_configuration(self):
        url = "/api/importer-profiles/mock-csv"
        csv = {"columns": [*IMPORTER["standard"]["csv"]["columns"],
                          {"header": "Label", "field": "constant", "value": "Café"}],
               "date_format": "%d/%m/%Y", "amount_sign": "outflow_positive", "include_header": False,
               "delimiter": ";", "decimal_separator": ",", "thousands_separator": ".",
               "encoding": "cp1252", "line_ending": "lf"}
        request = {"csv": csv}
        self.assertEqual(self.admin.post(url, json=request, base_url=BASE, headers={"Origin": BASE}).status_code, 403)
        response = self.post(url, request)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.mimetype, "text/csv")
        self.assertEqual(response.data.decode("cp1252"),
                         "15/01/2026;1.234,56;plaid:mock:transaction-1;Café\n"
                         "15/01/2026;-5.678,90;plaid:mock:transaction-2;Café\n")
        response = self.post(url, {"csv": {**csv, "columns": csv["columns"][:2]}})
        self.assertEqual(response.status_code, 400)
        self.assertIn("external_id", response.json["error"])
        self.assertEqual(self.plaid.calls, [])

    def test_prepare_link_validation_reports_safe_reason_and_audit_reference(self):
        self.setup_bank()
        path = "/api/link/start"
        request = {"profile": "person-one", "key": "new-bank"}
        fixtures = [
            ({**request, "profile": "missing"}, "LINK_PROFILE_MISSING", "selected profile no longer exists"),
            ({**request, "key": "private/invalid-key"}, "LINK_BANK_KEY_INVALID", "for the bank key"),
            ({**request, "countries": ["CA", {}]}, "LINK_COUNTRY_INVALID", "Canada, the United States"),
            ({**request, "days": 731}, "LINK_HISTORY_INVALID", "from 1 to 730 days"),
            ({**request, "key": "bank-one"}, "LINK_BANK_KEY_IN_USE", "already in use"),
            ({**request, "update": True}, "LINK_RENEWAL_UNAVAILABLE", "Renew authorization"),
        ]
        with patch.dict(os.environ, {"PLAID_WEBHOOK_URL": "invalid"}):
            response = self.post(path, request)
        self.assertEqual(response.json["code"], "LINK_WEBHOOK_REQUIRED")
        prepared = self.post(path, request)
        self.assertEqual(prepared.status_code, 200)
        fixtures.append(({**request, "key": "another-bank"}, "LINK_SESSION_OPEN", "original tab"))
        with self.assertLogs("connector.api", level="WARNING") as logs:
            for data, code, message in fixtures:
                with self.subTest(code=code):
                    response = self.post(path, data)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json["code"], code)
                    self.assertIn(message, response.json["error"])
                    reference = response.headers["X-Request-ID"]
                    self.assertIn(reference, logs.output[-1])
                    self.assertIn(code, logs.output[-1])
                    event = self.db.snapshot()["audit"][0]
                    self.assertEqual(event["action"], "link_start_failed")
                    self.assertIn(reference, event["target"])
        self.assertNotIn("private/invalid-key", "\n".join(logs.output))
        self.assertEqual(self.post(f"/api/link/{prepared.json['id']}/event", {"event": "EXIT"}).status_code, 200)
        with patch.object(self.plaid, "call", side_effect=PlaidFailure("INVALID_LINK_CUSTOMIZATION", "synthetic-request")):
            response = self.post(path, request)
        self.assertEqual(response.status_code, 502)
        self.assertIn("synthetic-request", response.json["error"])
        self.assertEqual(self.db.snapshot()["link_sessions"][0]["error_code"], "INVALID_LINK_CUSTOMIZATION")

    def test_link_exchange_update_and_token_boundaries(self):
        session_id = self.setup_bank()
        snapshot = self.admin.get("/api/state", base_url=BASE).get_data(as_text=True)
        self.assertNotIn("synthetic-access-token", snapshot)
        self.assertNotIn("synthetic-link-token", snapshot)
        self.assertNotIn(b"synthetic-access-token", (self.root / "state.db").read_bytes())
        request = next(p for path, p in self.plaid.calls if path == "/link/token/create")
        self.assertEqual(request["products"], ["transactions"])
        self.assertEqual(request["webhook"], "https://hooks.example.com/webhooks/plaid")
        self.assertEqual(self.post(f"/api/link/{session_id}/finish", {}).status_code, 200)
        updated = self.post("/api/link/start", {"profile": "person-one", "key": "bank-one", "update": True})
        self.assertEqual(updated.status_code, 200)
        payload = self.plaid.calls[-1][1]
        self.assertEqual(payload["products"], [])
        self.assertEqual(payload["access_token"], "synthetic-access-token")
        self.assertEqual(self.post(f"/api/link/{updated.json['id']}/finish", {}).status_code, 200)
        self.assertEqual(sum(path == "/item/public_token/exchange" for path, _ in self.plaid.calls), 1)

    def test_webhook_signatures_tampering_replay_unknown_and_identical_new_events(self):
        self.setup_bank()
        payload = {"item_id": "item-one", "webhook_type": "TRANSACTIONS", "webhook_code": "SYNC_UPDATES_AVAILABLE", "environment": "sandbox"}
        raw, token = self.plaid.signed(payload)
        self.assertEqual(self.webhook.post("/webhooks/plaid", data=raw).status_code, 401)
        self.assertEqual(self.webhook.post("/webhooks/plaid", data=raw + b" ", headers={"Plaid-Verification": token}).status_code, 401)
        old_raw, old_token = self.plaid.signed(payload, issued=time.time() - 301)
        self.assertEqual(self.webhook.post("/webhooks/plaid", data=old_raw, headers={"Plaid-Verification": old_token}).status_code, 401)
        for _ in range(2):
            self.assertEqual(self.webhook.post("/webhooks/plaid", data=raw, headers={"Plaid-Verification": token}).status_code, 200)
        raw2, token2 = self.plaid.signed(payload, issued=time.time() + 1)
        self.assertEqual(self.webhook.post("/webhooks/plaid", data=raw2, headers={"Plaid-Verification": token2}).status_code, 200)
        raw3, token3 = self.plaid.signed({**payload, "item_id": "unknown"})
        self.assertEqual(self.webhook.post("/webhooks/plaid", data=raw3, headers={"Plaid-Verification": token3}).status_code, 200)
        snapshot = self.db.snapshot()
        self.assertEqual(len(snapshot["receipts"]), 3)
        self.assertEqual(sum(r["state"] == "queued" for r in snapshot["jobs"]), 1)
        self.assertEqual(snapshot["receipts"][0]["outcome"], "unknown_item")

    def test_verification_expired_key_and_rotation(self):
        verifier = WebhookVerifier(self.plaid)
        raw, token = self.plaid.signed({})
        verifier.verify(raw, token)
        self.plaid.jwk["expired_at"] = time.time() - 1
        verifier.keys.clear()
        with self.assertRaises(ValueError):
            verifier.verify(raw, token)

    def test_staging_survives_mapping_failure_then_exports_csv_and_sidecar(self):
        self.setup_bank(mapped=False)
        worker = Worker(self.db, self.plaid, self.root / "exports")
        worker.run_once()
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT cursor FROM cursors WHERE item_key='bank-one'").fetchone()[0], "cursor-1")
            self.assertEqual(conn.execute("SELECT count(*) FROM batches WHERE state='pending'").fetchone()[0], 1)
            batch_created = conn.execute("SELECT created FROM batches WHERE state='pending'").fetchone()[0]
        self.assertEqual(self.db.snapshot()["runs"][0]["status"], "awaiting_configuration")
        self.assertEqual(self.post("/api/connections/bank-one/configure", {"accounts": {
            "checking": {"firefly_account_id": 7, "currency": "CAD", "importer_profile": "standard"}},
            "account_aliases": {"checking": "Everyday"}}).status_code, 200)
        # Restart objects against the same encrypted database.
        worker = Worker(Database(self.db.path, self.db.key.decode()), self.plaid, self.root / "exports")
        export_time = datetime.fromtimestamp(batch_created, timezone.utc) + timedelta(days=1)
        with patch("export_format.datetime", wraps=datetime) as clock:
            clock.now.return_value = export_time
            worker.run_once()
        files = list((self.root / "exports").rglob("*.csv"))
        self.assertEqual(len(files), 1)
        export_date = export_time.date().isoformat()
        self.assertEqual(files[0].name, f"plaid-{export_date}-bank-one-Everyday-standard-{cursor_hash('cursor-1')}.csv")
        sidecar = json.loads(files[0].with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["default_account"], 7)
        self.assertEqual(sidecar["roles"], ["date_transaction", "amount", "external-id", "account-id", "_ignore"])
        self.assertEqual(sidecar["do_mapping"], [False] * 5)
        self.assertTrue(sidecar["add_import_tag"])
        self.assertEqual(sidecar["custom_tag"], "Test Bank-Everyday-plaid-di-import-%date%@%time%")
        self.assertEqual(self.db.profile("person-one")["config"]["importer_profiles"], IMPORTER)
        with files[0].open(newline="", encoding="utf-8") as handle:
            row = next(csv.DictReader(handle))
        self.assertEqual(row["ID"], "plaid:bank-one:tx-1")
        self.assertEqual(row["Firefly account ID"], "7")
        self.assertEqual(row["Firefly account name"], "")
        snapshot = self.db.snapshot()
        self.assertTrue(any(row["status"] == "exported_awaiting_importer" for row in snapshot["account_runs"]))
        with Store(self.db.path) as store:
            self.assertEqual(store.seen("plaid:bank-one:tx-1")[1], "exported")

    def test_csv_fills_firefly_name_by_id_and_renders_account_tag(self):
        self.setup_bank()
        self.assertEqual(self.post("/api/profiles", {"id": "person-one", "config": {
            "mode": "importer", "dry_run": False, "importer_profiles": IMPORTER,
            "firefly_url": "http://firefly.test", "firefly_token": "synthetic-token",
        }}).status_code, 200)
        account = {"firefly_account_id": 7, "currency": "CAD", "importer_profile": "standard"}
        configure = "/api/connections/bank-one/configure"
        self.assertEqual(self.post(configure, {"accounts": {"checking": {
            **account, "csv_custom_tag": "%NO_SUCH_FIELD%",
        }}}).status_code, 400)
        self.assertEqual(self.post(configure, {"accounts": {"checking": {
            **account, "csv_custom_tag": "%BANK_NAME% / %ACCOUNT_NAME% / %ACCOUNT_ID% @ %TIME% / %%date%% / %%importer_field%% / 100%%",
        }}}).status_code, 200)
        response = Mock(status_code=200)
        response.json.return_value = {"data": [{"id": "7", "attributes": {
            "name": "Firefly Household", "currency_code": "CAD",
        }}]}
        with patch("requests.Session.get", side_effect=[response, Mock(status_code=503)]) as get:
            Worker(self.db, self.plaid, self.root / "exports").run_once()
        self.assertEqual([call.args[0] for call in get.call_args_list],
                         ["http://firefly.test/api/v1/accounts", "http://firefly.test/api/v1/accounts/7"])
        export, = (self.root / "exports").rglob("*.csv")
        with export.open(newline="", encoding="utf-8") as handle:
            row = next(csv.DictReader(handle))
        self.assertEqual(row["Firefly account ID"], "7")
        self.assertEqual(row["Firefly account name"], "Firefly Household")
        sidecar = json.loads(export.with_suffix(".json").read_text())
        self.assertTrue(sidecar["add_import_tag"])
        self.assertRegex(sidecar["custom_tag"],
                         r"^Test Bank / Firefly Household / checking @ \d{2}:\d{2}:\d{2} / %date% / %importer_field% / 100%$")

    def test_delivery_failure_preserves_staged_batch_for_retry(self):
        self.setup_bank()
        worker = Worker(self.db, self.plaid, self.root / "exports")
        with self.assertLogs("connector", level="INFO") as logs:
            with patch("plaid_firefly.os.replace", side_effect=PermissionError(errno.EACCES, "test failure detail")):
                worker.run_once()
        self.assertTrue(any("Started job" in entry for entry in logs.output))
        self.assertTrue(any("CSV export failed while publishing the Firefly configuration JSON (EACCES)" in entry for entry in logs.output))
        self.assertTrue(any("Run 1: Account 1 of 1: CSV export failed while publishing" in entry for entry in logs.output))
        self.assertTrue(any("Sync: success. Delivery: failed. Error: DELIVERY_FAILED. Retry scheduled" in entry
                            for entry in logs.output))
        self.assertTrue(all("test failure detail" not in entry and "bank-one" not in entry for entry in logs.output))
        snapshot = self.db.snapshot()
        self.assertEqual(snapshot["jobs"][0]["state"], "queued")
        self.assertEqual(snapshot["account_runs"][0]["status"], "failed")
        detail = self.admin.get(f"/api/jobs/{snapshot['jobs'][0]['id']}", base_url=BASE).json
        self.assertIn("publishing the Firefly configuration JSON (EACCES)", detail["account_results"][0]["diagnostic"])
        self.assertTrue(any("EACCES" in event["message"] for event in detail["events"]))
        self.assertNotIn("test failure detail", json.dumps(detail))
        self.assertEqual(snapshot["runs"][0]["sync_status"], "success")
        self.assertEqual(snapshot["runs"][0]["delivery_status"], "failed")
        triggered_at = snapshot["jobs"][0]["triggered_at"]
        self.assertLess(triggered_at, snapshot["jobs"][0]["available"])
        self.assertEqual(snapshot["account_runs"][0]["triggered_at"], triggered_at)
        with self.db.connect() as conn:
            conn.execute("UPDATE jobs SET available=0")
        worker.run_once()
        self.assertEqual(len(list((self.root / "exports").rglob("*.csv"))), 1)
        snapshot = self.db.snapshot()
        self.assertEqual(snapshot["account_runs"][0]["triggered_at"], triggered_at)
        self.assertEqual(snapshot["runs"][0]["delivery_status"], "success")
        latest = self.admin.get(f"/api/jobs/{detail['job']['id']}", base_url=BASE).json
        previous = self.admin.get(f"/api/jobs/{detail['job']['id']}?run={detail['run']['id']}", base_url=BASE).json
        self.assertIsNone(latest["account_results"][0]["diagnostic"])
        self.assertEqual(previous["account_results"], detail["account_results"])

    def test_sync_failure_reports_delivery_not_run(self):
        self.setup_bank()
        worker = Worker(self.db, self.plaid, self.root / "exports")
        with patch.object(self.plaid, "fetch", side_effect=PlaidFailure("ITEM_LOGIN_REQUIRED")):
            worker.run_once()
        snapshot = self.db.snapshot()
        self.assertEqual(snapshot["runs"][0]["sync_status"], "failed")
        self.assertEqual(snapshot["runs"][0]["delivery_status"], "not_run")
        self.assertEqual(snapshot["account_runs"], [])

    def test_job_detail_explains_firefly_rejection_without_response_values(self):
        self.setup_bank()
        self.post("/api/profiles", {"id": "person-one", "config": {"mode": "direct", "dry_run": False,
            "firefly_url": "http://firefly.test", "firefly_token": "synthetic-token"}})
        lookup, rejected = Mock(status_code=200), Mock(ok=False, status_code=422)
        lookup.json.return_value = {"data": []}
        rejected.json.return_value = {"message": "private-response-value", "errors": {
            "transactions.0.destination_name": ["Could not find a valid destination account named private-response-value"],
            "transactions.0.tags.0": ["private-tag"],
            "transactions.0.private-key": ["private-key"],
        }}
        job_id = self.db.snapshot()["jobs"][0]["id"]
        with self.assertLogs("connector.worker", level="ERROR") as logs, \
                patch("requests.Session.get", return_value=lookup), patch("requests.Session.post", return_value=rejected) as write:
            self.assertTrue(Worker(self.db, self.plaid, self.root / "exports").run_once())
        response = self.admin.get(f"/api/jobs/{job_id}", base_url=BASE)
        self.assertEqual(response.status_code, 200)
        detail = response.json
        self.assertEqual(detail["run"]["delivery_status"], "failed")
        result = detail["account_results"][0]
        self.assertEqual(result["review_external_id"], "plaid:bank-one:tx-1")
        self.assertEqual(result["error_code"], "DELIVERY_FAILED")
        self.assertIn("HTTP 422", result["diagnostic"])
        self.assertIn("could not resolve the To account", result["diagnostic"])
        self.assertIn("To account name, tags", result["diagnostic"])
        self.assertTrue(any("HTTP 422" in entry["message"] for entry in detail["events"]))
        self.assertTrue(any(f"Run {detail['run']['id']}: Account 1 of 1: {result['diagnostic']}" in entry
                            for entry in logs.output))
        for secret in ("private-response-value", "private-tag", "private-key", "synthetic-token"):
            self.assertNotIn(secret, response.get_data(as_text=True))
            self.assertNotIn(secret, "\n".join(logs.output))
        self.assertTrue(result["has_failed_transaction"])
        transaction_path = f"/api/account-results/{result['id']}/transaction"
        self.assertEqual(self.app.test_client().get(transaction_path, base_url=BASE).status_code, 401)
        self.assertEqual(self.webhook.get(transaction_path).status_code, 404)
        payload = self.admin.get(transaction_path, base_url=BASE).json
        self.assertEqual(payload, {"plaid": TX, "firefly": write.call_args.kwargs["json"]})
        self.assertNotIn("synthetic-token", json.dumps(payload))
        self.assertNotIn("failed_transaction", self.db.snapshot()["account_runs"][0])

    def test_job_detail_distinguishes_duplicate_from_empty_description(self):
        self.setup_bank()
        self.post("/api/profiles", {"id": "person-one", "config": {"mode": "direct", "dry_run": False,
            "firefly_url": "http://firefly.test", "firefly_token": "synthetic-token"}})
        self.plaid.updates = [([{**TX, "merchant_name": "  ", "name": "Statement"}], [], [], "cursor-1")]
        lookup, rejected = Mock(status_code=200), Mock(ok=False, status_code=422)
        lookup.json.return_value = {"data": []}
        job_id = self.db.snapshot()["jobs"][0]["id"]
        worker = Worker(self.db, self.plaid, self.root / "exports")
        for rejection, expected in [
            ("Duplicate of transaction #185.", "detected a duplicate of Firefly transaction #185"),
            ("The description field must have a value.", "requires a non-empty description"),
            ("The description must not be greater than 1000 characters.", "rejected the description length"),
        ]:
            with self.subTest(rejection=rejection):
                rejected.json.return_value = {"errors": {"transactions.0.description": [rejection]}}
                with self.db.connect() as conn:
                    conn.execute("UPDATE jobs SET available=0 WHERE id=?", (job_id,))
                with patch("requests.Session.get", return_value=lookup), patch("requests.Session.post", return_value=rejected) as post:
                    self.assertTrue(worker.run_once())
                submitted = post.call_args.kwargs["json"]
                self.assertEqual(submitted["transactions"][0]["description"], "Statement")
                self.assertTrue(submitted["error_if_duplicate_hash"])
                detail = self.admin.get(f"/api/jobs/{job_id}", base_url=BASE).json
                outcome = detail["account_results"][0]
                self.assertIn(expected, outcome["diagnostic"])
                self.assertNotIn("Check description in the account mapping", outcome["diagnostic"])
                self.assertEqual(outcome["counts"]["delivered"], 0)
                self.assertTrue(any(expected in event["message"] for event in detail["events"]))
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT state FROM batches").fetchone()[0], "pending")

    def test_dry_run_does_not_advance_or_deliver(self):
        self.setup_bank(dry_run=True)
        Worker(self.db, self.plaid, self.root / "exports").run_once()
        with Store(self.db.path) as store:
            self.assertIsNone(store.cursor("bank-one"))
            self.assertIsNone(store.seen("plaid:bank-one:tx-1"))
        self.assertEqual(self.db.snapshot()["runs"][0]["status"], "dry_run")
        self.assertFalse((self.root / "exports").exists())

    def test_pull_run_transactions_are_private_paginated_and_pruned_with_run(self):
        self.setup_bank(dry_run=True)
        added = [{**TX, "transaction_id": f"tx-{i}", "name": "Synthetic statement entry"} for i in range(51)]
        modified = {**TX, "transaction_id": "modified-fixture", "merchant_name": "Updated merchant"}
        removed = {"transaction_id": "removed-fixture", "account_id": "checking"}
        self.plaid.updates = [(added, [modified], [removed], "private-cursor-fixture")]
        self.assertTrue(Worker(self.db, self.plaid, self.root / "exports").run_once())
        run_id = self.db.snapshot()["runs"][0]["id"]
        path = f"/api/runs/{run_id}/transactions"
        self.assertEqual(self.app.test_client().get(path, base_url=BASE).status_code, 401)
        self.assertEqual(self.webhook.get(path).status_code, 404)
        response = self.admin.get(path, base_url=BASE)
        first = response.json
        self.assertEqual(first["pulls"][0]["kind"], "dry_run")
        self.assertEqual(first["total"], 53)
        self.assertEqual(len(first["transactions"]), 50)
        self.assertEqual(first["transactions"][0]["details"], added[0])
        self.assertNotIn("private-cursor-fixture", response.get_data(as_text=True))
        self.assertNotIn("Synthetic statement entry", json.dumps(self.db.snapshot()))
        last = self.admin.get(path + "?page=2", base_url=BASE).json
        self.assertEqual([(row["change"], row["details"]) for row in last["transactions"]],
                         [("added", added[-1]), ("modified", modified), ("removed", removed)])
        with self.db.connect() as conn:
            self.assertNotIn("Synthetic statement entry", conn.execute("SELECT payload FROM run_transactions").fetchone()[0])
            self.assertEqual(conn.execute("SELECT count(*) FROM batches").fetchone()[0], 0)
            conn.execute("UPDATE runs SET finished=1 WHERE id=?", (run_id,))
        self.assertEqual(self.post("/api/maintenance", {"history_days": 7}).status_code, 200)
        self.assertEqual(self.admin.get(path, base_url=BASE).status_code, 404)
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM run_transactions").fetchone()[0], 0)

    def test_clear_transaction_history_preserves_active_work_and_credentials(self):
        self.setup_bank()
        self.assertTrue(Worker(self.db, self.plaid, self.root / "exports").run_once())
        history = self.db.snapshot()
        old_run = history["runs"][0]["id"]
        old_result = history["account_runs"][0]["id"]
        old_job = history["jobs"][0]["id"]
        self.db.enqueue("bank-one", "replay_from_2026-01-01")
        active_job = self.db.claim()
        with self.db.connect(True) as conn:
            conn.execute("UPDATE account_runs SET failed_transaction=? WHERE id=?", (self.db.encrypt({"plaid": TX}), old_result))
            conn.execute("INSERT INTO service_secrets VALUES (?,?)",
                         ("plaid:sandbox", self.db.encrypt({"client_id": "test-id", "secret": "test-secret"})))
            conn.execute("INSERT INTO oidc_states VALUES (?,?,?,?)",
                         ("oidc-state", "test-binding", time.time() + 300, self.db.encrypt({"nonce": "test-nonce"})))
            active_run = conn.execute("""INSERT INTO runs(job_id,bank_key,trigger,started,status,attempt)
                VALUES (?,'bank-one','replay_from_2026-01-01',?,'running',?)""",
                (active_job["id"], time.time(), active_job["attempts"])).lastrowid
            updates = ([TX], [], [], "pending-cursor")
            self.db.record_run_pull(conn, active_run, "sync", time.time(), self.db.encrypt_run_transactions(updates))
            conn.execute("INSERT INTO batches(bank_key,cursor,payload,created) VALUES ('bank-one',?,?,?)",
                         (updates[-1], self.db.encrypt(updates), time.time()))
            conn.execute("""INSERT INTO batches(bank_key,cursor,payload,created,state,replay_job_id)
                VALUES ('bank-one',?,?,?,'delivered',?)""",
                (updates[-1], self.db.encrypt(updates), time.time(), active_job["id"]))
        preserved_tables = ("auth_sessions", "oidc_states", "link_sessions", "service_secrets", "connections", "profiles", "cursors", "ledger")
        with self.db.connect() as conn:
            before = {table: conn.execute(f"SELECT * FROM {table}").fetchall() for table in preserved_tables}
        path = "/api/maintenance"
        self.assertEqual(self.app.test_client().post(path, json={"clear_history": True}, base_url=BASE,
                                                     headers={"Origin": BASE}).status_code, 401)
        self.assertEqual(self.post(path, {"clear_history": True, "history_days": 7}).status_code, 400)
        self.assertEqual(self.post(path, {"clear_history": True}).status_code, 200)
        self.assertEqual(self.admin.get(f"/api/runs/{old_run}/transactions", base_url=BASE).status_code, 404)
        self.assertEqual(self.admin.get(f"/api/account-results/{old_result}/transaction", base_url=BASE).status_code, 404)
        self.assertEqual(self.admin.get(f"/api/jobs/{old_job}", base_url=BASE).status_code, 404)
        self.assertEqual(self.db.run_transactions(active_run, 1)["transactions"][0]["details"], TX)
        self.db.lease(active_job)
        with self.db.connect() as conn:
            remaining_batches = conn.execute("SELECT state,replay_job_id FROM batches ORDER BY id").fetchall()
            self.assertEqual([tuple(row) for row in remaining_batches], [("pending", None), ("delivered", active_job["id"])])
            self.assertEqual(conn.execute("SELECT count(*) FROM run_events WHERE run_id=?", (old_run,)).fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM batch_exports").fetchone()[0], 0)
            for table in preserved_tables:
                self.assertEqual(conn.execute(f"SELECT * FROM {table}").fetchall(), before[table], table)
        self.assertEqual(len(list((self.root / "exports").rglob("*.csv"))), 1)

    def test_custom_csv_replay_preserves_cursor_and_records_each_batch_hash(self):
        self.setup_bank()
        worker = Worker(self.db, self.plaid, self.root / "exports")
        mapping = {"checking": {"firefly_account_id": 7, "currency": "CAD", "importer_profile": "standard"}}
        options = {"accounts": mapping, "account_aliases": {"checking": "Everyday"},
                   "cursor_hash_override": "recovered-hash", "export_filename_template": "%ACCOUNT_ALIAS%-%ACCOUNT_ID%-%CURSOR_HASH%.csv"}
        configure = "/api/connections/bank-one/configure"
        self.assertEqual(self.post(configure, {**options, "export_filename_template": "../%ACCOUNT_ALIAS%"}).status_code, 400)
        with self.db.connect() as conn:
            conn.execute("UPDATE connections SET metadata=? WHERE key='bank-one'", (self.db.encrypt([
                {"account_id": "checking"}, {"account_id": "savings"}]),))
        duplicate = self.post(configure, {**options, "account_aliases": {"checking": "Everyday", "savings": "everyday"}})
        self.assertEqual(duplicate.status_code, 400)
        with self.assertLogs("connector.export", level="ERROR"):
            with patch("plaid_firefly.Path.write_text", side_effect=PermissionError(errno.EACCES, "synthetic fs denial")):
                worker.run_once()
        self.assertEqual(self.post(configure, options).status_code, 200)
        with self.db.connect() as conn:
            conn.execute("UPDATE jobs SET available=0")
        worker.run_once()
        folder = self.root / "exports" / "bank-one" / "account_checking_Everyday"
        csv_file = folder / "Everyday-checking-recovered-hash.csv"
        self.assertTrue(csv_file.exists())
        self.assertTrue(csv_file.with_suffix(".json").exists())
        self.assertEqual(self.db.snapshot()["connections"][0]["cursor_hash"], cursor_hash("cursor-1"))

        older = {**TX, "transaction_id": "older", "date": "1999-12-31"}
        removed = {**TX, "transaction_id": "removed"}
        self.plaid.updates = [([TX, older, removed], [], [{"transaction_id": "removed"}], "replay-cursor")]
        replay = self.post("/api/connections/bank-one/action", {"action": "replay", "start_date": "2000-01-01"})
        self.assertEqual(replay.status_code, 200, replay.json)
        self.db.enqueue("bank-one", "webhook_SYNC_UPDATES_AVAILABLE")
        worker.run_once()
        self.assertIsNone(self.plaid.fetches[-1])
        self.assertEqual(self.db.snapshot()["jobs"][0]["trigger"], "coalesced_webhook")
        with Store(self.db.path) as store:
            self.assertEqual(store.cursor("bank-one"), "cursor-1")
            hashes = store.db.execute("SELECT cursor_hash FROM balance_snapshots WHERE account_id='checking' AND cursor_hash=?", ("recovered-hash",)).fetchall()
            self.assertGreaterEqual(len(hashes), 2)
        replay_file, = folder.glob("Everyday-checking-recovered-hash-b*.csv")
        with replay_file.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual([row["ID"] for row in rows], ["plaid:bank-one:tx-1"])
        with (folder / "balance-history.txt").open(newline="", encoding="utf-8") as handle:
            balance_rows = list(csv.DictReader(handle))
        self.assertEqual(sum(row["Cursor Hash"] == "recovered-hash" and row["New Transactions"] == "1" for row in balance_rows), 2)

    def test_direct_firefly_receives_expanded_tag_array(self):
        self.setup_bank()
        self.post("/api/profiles", {"id": "person-one", "config": {"mode": "direct", "dry_run": False,
                                                                 "firefly_url": "http://firefly.test", "firefly_token": "synthetic-token"}})
        self.assertEqual(self.post("/api/connections/bank-one/configure", {"accounts": {"checking": {"firefly_account_id": 7, "currency": "CAD"}},
            "account_aliases": {"checking": "Checking account"}, "cursor_hash_override": "tag-hash",
            "firefly_tag_templates": ["bank-%ACCOUNT_ALIAS%", "batch-%CURSOR_HASH%", "%DATE%_%TIME%", "batch-%CURSOR_HASH%"]}).status_code, 200)
        lookup = Mock(status_code=200)
        lookup.json.return_value = {"data": []}
        written = Mock(ok=True, status_code=200)
        written.json.return_value = {"data": {"id": "1"}}
        started = time.time()
        with self.assertLogs("connector.worker", level="INFO") as logs, \
                patch("requests.Session.get", return_value=lookup), patch("requests.Session.post", return_value=written) as post:
            Worker(self.db, self.plaid, self.root / "exports").run_once()
        payload = post.call_args.kwargs["json"]["transactions"][0]
        self.assertEqual(payload["source_id"], "7")
        tags = payload["tags"]
        self.assertEqual(tags[:2], ["bank-Checking account", "batch-tag-hash"])
        self.assertEqual(len(tags), 3)
        self.assertRegex(tags[2], r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$")
        tag_calls = post.call_args_list[:-1]
        self.assertEqual([call.kwargs["json"]["tag"] for call in tag_calls], tags)
        for call in tag_calls:
            self.assertTrue(call.args[0].endswith("/api/v1/tags"))
            self.assertIn(call.kwargs["json"]["date"],
                          {time.strftime("%Y-%m-%d", time.gmtime(t)) for t in (started, time.time())})
        worker_log = "\n".join(logs.output)
        self.assertIn("Checking bank authorization with Plaid", worker_log)
        self.assertIn("Plaid changes: 1 added, 0 modified, 0 removed", worker_log)
        self.assertIn("Checking changes against the ledger and Firefly (1 of 1)", worker_log)
        self.assertIn("Delivering transactions to Firefly (1 of 1)", worker_log)
        self.assertIn("1 delivered, 0 need review", worker_log)
        for private_value in ("synthetic-token", "tx-1", "Checking account", "Test merchant"):
            self.assertNotIn(private_value, worker_log)

    def test_direct_profile_maps_firefly_payload_and_renders_per_transaction_tags(self):
        self.setup_bank()
        direct = {"everyday": {
            "fields": {"description": "name", "counterparty": "merchant_name", "date": "authorized_date",
                       "book_date": "date", "category_name": "personal_finance_category.primary",
                       "notes": "original_description", "internal_reference": "transaction_id", "tags": "payment_channel"},
            "tag_templates": ["%ACCOUNT_ALIAS%", "%ACCOUNT_NAME%", "batch-%BATCH_ID%", "%DATE%",
                              "posted-%TRANSACTION_DATE%", "%AUTHORIZED_DATE%", "%TRANSACTION_ID%"],
        }}
        config = {"mode": "direct", "dry_run": False, "firefly_url": "http://firefly.test",
                  "firefly_token": "synthetic-token", "importer_profiles": IMPORTER, "direct_profiles": direct}
        profile = {"id": "person-one", "config": config}
        self.assertEqual(self.post("/api/profiles", {**profile, "config": {**config,
            "direct_profiles": {"bad": {"fields": {"amount": "name"}}}}}).status_code, 400)
        self.assertEqual(self.post("/api/profiles", {**profile, "config": {**config,
            "direct_profiles": {"bad": {"tag_templates": ["%NOT_A_FIELD%"]}}}}).status_code, 400)
        self.assertEqual(self.post("/api/profiles", profile).status_code, 200)
        path = "/api/connections/bank-one/configure"
        account = {"firefly_account_id": 7, "currency": "CAD", "direct_profile": "everyday"}
        self.assertEqual(self.post(path, {"accounts": {"checking": {**account, "direct_profile": "missing"}}}).status_code, 400)
        self.assertEqual(self.post(path, {"accounts": {"checking": account}, "account_aliases": {"checking": "Daily"},
                                         "firefly_tag_templates": ["Daily", "bank-tag"]}).status_code, 200)
        self.assertEqual(self.post("/api/profiles", {**profile, "config": {**config, "direct_profiles": {}}}).status_code, 409)
        self.assertEqual(self.post("/api/profiles", {**profile, "config": {"mode": "direct"}}).status_code, 200)
        self.assertEqual(self.db.profile("person-one")["config"]["direct_profiles"], direct)
        self.assertEqual(self.post("/api/profiles", profile).status_code, 200)

        purchase = {**TX, "name": "Statement name", "merchant_name": "Store", "authorized_date": "2026-10-31",
                    "personal_finance_category": {"primary": "FOOD"}, "original_description": "Bank memo", "payment_channel": "online"}
        refund = {**TX, "transaction_id": "refund", "name": "Refund", "merchant_name": None, "amount": -5}
        self.plaid.updates = [([purchase, refund], [], [], "cursor-direct")]
        lookup, tags_page, next_tags_page = (Mock(status_code=200) for _ in range(3))
        written = Mock(ok=True, status_code=200)
        lookup.json.return_value = {"data": []}
        tags_page.json.return_value = {"data": [], "meta": {"pagination": {"total_pages": 2}}}
        next_tags_page.json.return_value = {"data": [{"attributes": {"tag": "Daily", "date": "2020-01-01"}}]}
        written.json.return_value = {"data": {"id": "1"}}
        def firefly_get(url, *, params=None, **kwargs):
            if url.endswith("/api/v1/tags"):
                return {1: tags_page, 2: next_tags_page}[params["page"]]
            return lookup

        with patch("requests.Session.get", side_effect=firefly_get) as get, \
                patch("requests.Session.post", return_value=written) as post:
            self.assertTrue(Worker(self.db, self.plaid, self.root / "exports").run_once())
        tag_reads = [call for call in get.call_args_list if call.args[0].endswith("/api/v1/tags")]
        self.assertEqual([call.kwargs["params"]["page"] for call in tag_reads], [1, 2])
        first, second = [call.kwargs["json"]["transactions"][0] for call in post.call_args_list
                         if call.args[0].endswith("/api/v1/transactions")]
        new_tags = [call.kwargs["json"]["tag"] for call in post.call_args_list if call.args[0].endswith("/api/v1/tags")]
        self.assertEqual(new_tags, list(dict.fromkeys(first["tags"][1:] + second["tags"][1:])))
        with self.db.connect() as conn:
            batch = conn.execute("SELECT id,created FROM batches").fetchone()
        batch_date = time.strftime("%Y-%m-%d", time.gmtime(batch["created"]))
        self.assertEqual(first, {"date": "2026-10-31", "book_date": TX["date"], "amount": "12.5",
            "type": "withdrawal", "description": "Statement name", "source_id": "7", "destination_name": "Store",
            "currency_code": "CAD", "external_id": "plaid:bank-one:tx-1", "notes": "Bank memo",
            "category_name": "FOOD", "internal_reference": "tx-1",
            "tags": ["Daily", "bank-tag", "Checking", f"batch-{batch['id']}", batch_date,
                     f"posted-{TX['date']}", "2026-10-31", "tx-1", "online"]})
        self.assertEqual((second["type"], second["date"], second["destination_id"], second["source_name"]),
                         ("deposit", TX["date"], "7", "Refund"))
        self.assertNotIn("notes", second)
        self.assertNotIn("2026-10-31", second["tags"])
        self.assertIn("refund", second["tags"])
        document = self.post("/api/export", {"profile": "person-one", "encrypted": False}).json
        other = Database(self.root / "direct-transfer.db", Fernet.generate_key().decode())
        request = {"profile": "restored", "document": document}
        preview = import_document(other, request, "sandbox", preview=True)
        self.assertEqual(preview["importer_profiles"], ["standard"])
        self.assertEqual(preview["direct_profiles"], ["everyday"])
        self.assertEqual(preview["banks"][0]["account_mappings"][0]["direct_profile"], "everyday")
        self.assertEqual(import_document(other, request, "sandbox"), 1)
        self.assertEqual(other.profile("restored")["config"]["direct_profiles"], direct)
        self.assertEqual(other.profile("restored")["config"]["importer_profiles"], IMPORTER)
        self.assertEqual(other.connection("bank-one")["config"]["accounts"]["checking"], account)

    def test_direct_profile_requires_ordered_sources_and_keeps_incomplete_batch_for_retry(self):
        self.setup_bank()
        fields = {"description": ["name", "merchant_name"], "date": ["authorized_date", "date"],
                  "counterparty": "omit", "notes": ["original_description", "payment_channel"]}
        profile = {"version": 2, "fields": fields}
        config = {"mode": "direct", "dry_run": False, "firefly_url": "http://firefly.test",
                  "firefly_token": "synthetic-token", "direct_profiles": {"daily": profile}}
        for invalid in ({"date": ["date"]}, {**fields, "description": []},
                        {**fields, "date": ["date", "date"]}, {**fields, "description": ["description"]}):
            response = self.post("/api/profiles", {"id": "person-one", "config": {
                **config, "direct_profiles": {"daily": {**profile, "fields": invalid}}}})
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.post("/api/profiles", {"id": "person-one", "config": config}).status_code, 200)
        account = {"firefly_account_id": 7, "currency": "CAD", "direct_profile": "daily"}
        path = "/api/connections/bank-one/configure"
        self.assertEqual(self.post(path, {"accounts": {"checking": account}}).status_code, 200)

        purchase = {**TX, "name": "Statement", "original_description": "POS PURCHASE", "payment_channel": "in store"}
        refund = {**TX, "transaction_id": "refund", "amount": -5, "name": None, "merchant_name": "Store",
                  "authorized_date": "2026-10-31"}
        incomplete = {**TX, "transaction_id": "incomplete", "name": " ", "merchant_name": None}
        self.plaid.updates = [([purchase, refund, incomplete], [], [], "cursor-required")]
        lookup, written = Mock(status_code=200), Mock(ok=True)
        lookup.json.return_value = {"data": []}
        written.json.return_value = {"data": {"id": "1"}}
        worker = Worker(self.db, self.plaid, self.root / "exports")
        self.assertEqual(self.post("/api/profiles", {"id": "person-one", "config": {**config, "dry_run": True}}).status_code, 200)
        with patch("requests.Session.get") as read, patch("requests.Session.post") as write:
            self.assertTrue(worker.run_once())
        read.assert_not_called()
        write.assert_not_called()
        self.assertEqual(self.db.snapshot()["runs"][0]["error_code"], "DIRECT_DESCRIPTION_MISSING")
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM batches").fetchone()[0], 0)
        self.assertEqual(self.post("/api/profiles", {"id": "person-one", "config": config}).status_code, 200)
        self.db.enqueue("bank-one", "live_required_sources")
        self.plaid.updates = [([purchase, refund, incomplete], [], [], "cursor-required")]
        with patch("requests.Session.get", return_value=lookup), patch("requests.Session.post", return_value=written) as post:
            self.assertTrue(worker.run_once())
            first, second = [call.kwargs["json"]["transactions"][0] for call in post.call_args_list]
            self.assertEqual(first["description"], "Statement")
            self.assertEqual(first["date"], TX["date"])
            self.assertEqual(first["source_id"], "7")
            self.assertNotIn("destination_name", first)
            self.assertEqual(first["notes"], "Original bank description: POS PURCHASE\nPayment channel: in store")
            self.assertEqual(second["description"], "Store")
            self.assertEqual(second["date"], "2026-10-31")
            self.assertEqual(second["destination_id"], "7")
            self.assertNotIn("source_name", second)
            self.assertNotIn("notes", second)
            snapshot = self.db.snapshot()
            self.assertEqual(snapshot["runs"][0]["status"], "awaiting_configuration")
            self.assertEqual(snapshot["runs"][0]["error_code"], "DIRECT_DESCRIPTION_MISSING")
            self.assertEqual(snapshot["account_runs"][0]["counts"]["delivered"], 2)
            self.assertEqual(snapshot["account_runs"][0]["review_external_id"], "plaid:bank-one:incomplete")
            result_id = snapshot["account_runs"][0]["id"]
            self.assertEqual(self.db.failed_transaction(result_id), {"plaid": incomplete, "firefly": None})
            with self.db.connect() as conn:
                self.assertEqual(conn.execute("SELECT state FROM batches").fetchone()[0], "pending")

            fields["description"].append("transaction_id")
            self.assertEqual(self.post("/api/profiles", {"id": "person-one", "config": config}).status_code, 200)
            self.db.enqueue("bank-one", "retry_missing_source")
            self.assertTrue(worker.run_once())
            self.assertEqual(post.call_count, 3)
            self.assertEqual(post.call_args.kwargs["json"]["transactions"][0]["description"], "incomplete")
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT state FROM batches ORDER BY id LIMIT 1").fetchone()[0], "delivered")
        firefly = Firefly(Mock(), "http://firefly.test", "synthetic", direct_profiles={"daily": profile})
        with self.assertRaisesRegex(SyncError, "DIRECT_DATE_MISSING"):
            firefly.transaction_payload({**TX, "date": ""}, account, "synthetic")

    def test_direct_balance_note_uses_the_cached_account_snapshot(self):
        self.setup_bank()
        direct = {"daily": {"version": 2, "fields": {"description": ["name"], "date": ["date"],
                                                   "notes": ["payment_channel", "cached_balance_at_import"]}}}
        self.assertEqual(self.post("/api/profiles", {"id": "person-one", "config": {
            "mode": "direct", "dry_run": False, "firefly_url": "http://firefly.test",
            "firefly_token": "synthetic-token", "direct_profiles": direct}}).status_code, 200)
        self.plaid.updates = [([
            {**TX, "payment_channel": "in store"}, {**TX, "transaction_id": "second"},
            {**TX, "transaction_id": "third", "account_id": "savings"},
        ], [], [], "cursor-balance")]
        original_call = self.plaid.call

        def plaid_call(path, data):
            if path == "/accounts/get":
                return {"accounts": [
                    {"account_id": "checking", "balances": {"current": 0, "iso_currency_code": "CAD"}},
                    {"account_id": "savings", "balances": {"current": None, "iso_currency_code": "CAD"}},
                ]}
            return original_call(path, data)

        lookup, written = Mock(status_code=200), Mock(ok=True)
        lookup.json.return_value = {"data": []}
        written.json.return_value = {"data": {"id": "1"}}
        with patch.object(self.plaid, "call", side_effect=plaid_call) as plaid:
            self.assertEqual(self.post("/api/connections/bank-one/action", {"action": "accounts"}).status_code, 200)
            account = {"firefly_account_id": 7, "currency": "CAD", "direct_profile": "daily"}
            self.assertEqual(self.post("/api/connections/bank-one/configure", {"accounts": {
                "checking": account, "savings": {**account, "firefly_account_id": 8}}}).status_code, 200)
            plaid.reset_mock()
            with patch("requests.Session.get", return_value=lookup), patch("requests.Session.post", return_value=written) as post:
                self.assertTrue(Worker(self.db, self.plaid, self.root / "exports").run_once())
        self.assertEqual([call.args[0] for call in plaid.call_args_list], ["/item/get", "/accounts/get"])
        first, second, third = [call.kwargs["json"]["transactions"][0] for call in post.call_args_list]
        self.assertRegex(second["notes"], r"^Cached balance at import: 0 CAD \(fetched \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\)$")
        self.assertEqual(first["notes"], f"Payment channel: in store\n{second['notes']}")
        self.assertNotIn("notes", third)

    def test_atomic_csv_marks_rollback_before_commit(self):
        with self.assertRaises(RuntimeError):
            with CsvDeliveryStore(self.db.path) as store:
                store.mark("fake-id", "fingerprint", "exported")
                raise RuntimeError("synthetic interruption")
        with Store(self.db.path) as store:
            self.assertIsNone(store.seen("fake-id"))

    def test_direct_replay_restores_missing_firefly_records_and_catches_up_cursor(self):
        self.setup_bank()
        self.post("/api/profiles", {"id": "person-one", "config": {
            "mode": "direct", "dry_run": False, "firefly_url": "http://firefly.test",
            "firefly_token": "synthetic-token",
        }})
        retained = {**TX, "transaction_id": "retained"}
        older = {**TX, "transaction_id": "older", "date": "2000-01-01"}
        removed = {**TX, "transaction_id": "removed"}
        self.plaid.updates = [([TX, retained, older, removed], [], [], "live-before")]
        firefly_ids, created = {}, []

        def create(tx, mapping, ext_id):
            firefly_ids[ext_id] = str(len(created) + 1)
            created.append(ext_id)
            return firefly_ids[ext_id]

        destination = Mock()
        destination.find.side_effect = firefly_ids.get
        destination.store.side_effect = create
        destination.balance_snapshot.return_value = {}
        worker = Worker(self.db, self.plaid, self.root / "exports")
        missing = "plaid:bank-one:tx-1"
        removal = {"transaction_id": "removed", "account_id": "checking"}
        old_update = {**older, "transaction_id": "late-old"}
        with patch("service_worker.Firefly", return_value=destination):
            worker.run_once()
            del firefly_ids[missing]
            del firefly_ids["plaid:bank-one:older"]
            created.clear()
            self.plaid.updates = [
                ([TX, retained, older], [], [], "replay-snapshot"),
                ([old_update], [], [removal], "live-after"),
            ]
            reply = self.post("/api/connections/bank-one/action", {"action": "replay", "start_date": "2001-01-01"})
            self.assertEqual(reply.status_code, 200, reply.json)
            destination.store.side_effect = SyncError("synthetic Firefly failure")
            worker.run_once()
            self.assertEqual(self.plaid.fetches, [None, None])
            replay_run = self.db.snapshot()["runs"][0]["id"]
            replay_history = self.db.run_transactions(replay_run, 1)
            self.assertEqual([pull["kind"] for pull in replay_history["pulls"]], ["replay"])
            self.assertEqual([row["details"]["transaction_id"] for row in replay_history["transactions"]],
                             ["tx-1", "retained", "older"])
            with self.db.connect() as conn:
                self.assertEqual(conn.execute("SELECT cursor FROM cursors").fetchone()[0], "live-before")
                conn.execute("UPDATE jobs SET available=0")
            destination.store.side_effect = create
            worker.run_once()

        self.assertEqual(created, [missing, "plaid:bank-one:late-old"])
        self.assertEqual(self.plaid.fetches, [None, None, "live-before"])
        catchup_run = self.db.snapshot()["runs"][0]["id"]
        catchup_history = self.db.run_transactions(catchup_run, 1)
        self.assertEqual([pull["kind"] for pull in catchup_history["pulls"]], ["sync"])
        self.assertEqual([(row["change"], row["details"]["transaction_id"]) for row in catchup_history["transactions"]],
                         [("added", "late-old"), ("removed", "removed")])
        with Store(self.db.path) as store:
            self.assertEqual(store.cursor("bank-one"), "live-after")
            self.assertEqual(store.seen("plaid:bank-one:removed")[1], "review_removed")
        self.assertEqual(self.db.snapshot()["runs"][0]["status"], "success")

    def test_direct_partial_failure_records_success_and_recovers_without_duplicates(self):
        self.setup_bank()
        self.post("/api/profiles", {"id": "person-one", "name": "Direct", "config": {"mode": "direct", "dry_run": False,
            "firefly_url": "http://firefly.internal", "firefly_token": "synthetic-firefly-token"}})
        second = {**TX, "transaction_id": "tx-2"}
        self.plaid.updates = [([TX, second], [], [], "cursor-1")]
        class Destination:
            def __init__(self):
                self.ids, self.created, self.fail = {}, [], True
            def find(self, ext_id):
                return self.ids.get(ext_id)
            def balance_snapshot(self, mapping):
                return {}
            def store(self, tx, mapping, ext_id):
                if tx["transaction_id"] == "tx-2" and self.fail:
                    raise SyncError("synthetic failure")
                self.created.append(ext_id)
                self.ids[ext_id] = str(len(self.created))
                return self.ids[ext_id]
        destination = Destination()
        worker = Worker(self.db, self.plaid, self.root / "exports")
        with patch("service_worker.Firefly", return_value=destination):
            worker.run_once()
            failed = self.db.snapshot()["account_runs"][0]
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["counts"]["delivered"], 1)
            destination.fail = False
            with self.db.connect() as conn:
                conn.execute("UPDATE jobs SET available=0")
            worker.run_once()
        self.assertEqual(destination.created, ["plaid:bank-one:tx-1", "plaid:bank-one:tx-2"])
        self.assertEqual(self.db.snapshot()["runs"][0]["status"], "success")

    def test_csv_retry_keeps_successful_accounts_and_reconciles_modified_removed(self):
        self.setup_bank()
        worker = Worker(self.db, self.plaid, self.root / "exports")
        worker.run_once()
        self.plaid.updates = [([], [{**TX, "amount": 99}], [], "cursor-2")]
        self.db.enqueue("bank-one", "test_modified")
        worker.run_once()
        self.assertTrue(any(r["status"] == "review_modified" for r in self.db.snapshot()["reconciliation"]))
        self.post("/api/reconciliation", {"external_id": "plaid:bank-one:tx-1"})
        self.assertFalse(self.db.snapshot()["reconciliation"])
        self.plaid.updates = [([], [{**TX, "amount": 101}], [], "cursor-next")]
        self.db.enqueue("bank-one", "test_modified_again")
        worker.run_once()
        self.assertEqual(self.db.snapshot()["reconciliation"][0]["status"], "review_modified")
        self.plaid.updates = [([], [], [{"transaction_id": "tx-1", "account_id": "checking"}], "cursor-3")]
        self.db.enqueue("bank-one", "test_removed")
        worker.run_once()
        self.assertEqual(self.db.snapshot()["reconciliation"][0]["status"], "review_removed")
        self.assertEqual(len(list((self.root / "exports").rglob("*.csv"))), 1)

    def test_job_lease_coalescing_expiry_and_fencing(self):
        self.setup_bank()
        job = self.db.claim()
        path = f"/api/jobs/{job['id']}"
        self.assertEqual(self.app.test_client().get(path, base_url=BASE).status_code, 401)
        self.assertEqual(self.webhook.get(path).status_code, 404)
        self.assertEqual(self.admin.get("/api/jobs/0", base_url=BASE).status_code, 404)
        self.assertIsNone(self.db.claim())
        self.db.enqueue("bank-one", "another_event")
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT again FROM jobs WHERE id=?", (job["id"],)).fetchone()[0], 1)
            run_id = conn.execute("""INSERT INTO runs(job_id,bank_key,trigger,started,status,attempt)
                VALUES (?,?,?,?,?,?)""", (job["id"], job["bank_key"], job["trigger"], time.time(), "running", 1)).lastrowid
            conn.executemany("INSERT INTO jobs(bank_key,trigger,state,available) VALUES (?,'past_job','done',0)",
                             [(job["bank_key"],)] * 200)
        self.assertEqual(self.db.snapshot()["jobs"][0]["id"], job["id"])
        Worker(self.db, self.plaid, self.root / "exports").record_progress(run_id, "Test progress.")
        current = self.admin.get(path, base_url=BASE).json
        self.assertNotIn("lease_token", current["job"])
        self.assertEqual([event["message"] for event in current["events"]], ["Test progress."])
        with self.db.connect() as conn:
            conn.execute("UPDATE jobs SET lease_until=0")
        recovered = self.db.claim()
        self.assertEqual(job["id"], recovered["id"])
        current = self.admin.get(path, base_url=BASE).json
        self.assertEqual(current["job"]["attempts"], 2)
        self.assertIsNone(current["run"])
        self.assertEqual(current["events"], [])
        previous = self.admin.get(f"{path}?run={run_id}", base_url=BASE).json
        self.assertEqual(previous["events"][0]["message"], "Test progress.")
        self.assertEqual(self.admin.get(f"{path}?run=0", base_url=BASE).status_code, 404)
        with self.assertRaises(RuntimeError):
            self.db.lease(job)
        self.db.lease(recovered)

    def test_running_job_cancellation_keeps_staged_work_and_releases_the_bank(self):
        self.setup_bank()
        worker = Worker(self.db, self.plaid, self.root / "exports")
        job_id = self.db.snapshot()["jobs"][0]["id"]
        path = f"/api/jobs/{job_id}"
        self.assertEqual(self.admin.post(path + "/cancel", json={}, headers={"Origin": BASE}, base_url=BASE).status_code, 403)
        stage = worker.stage

        def cancel_after_staging(*args, **kwargs):
            batch = stage(*args, **kwargs)
            self.assertEqual(self.post(path + "/cancel", {}).status_code, 200)
            self.assertEqual(self.post(path + "/cancel", {}).status_code, 200)
            pending = self.admin.get(path, base_url=BASE).json["job"]
            self.assertEqual(pending["state"], "running")
            self.assertIsNotNone(pending["cancel_requested"])
            self.assertIsNone(self.db.claim())
            # New webhooks can still request a follow-up while this lease is held.
            self.assertEqual(self.db.enqueue("bank-one", "new_webhook"), job_id)
            return batch

        with patch.object(worker, "stage", side_effect=cancel_after_staging):
            self.assertTrue(worker.run_once())
        detail = self.admin.get(path, base_url=BASE).json
        self.assertEqual(detail["job"]["state"], "cancelled")
        self.assertEqual(detail["run"]["status"], "cancelled")
        self.assertEqual(detail["run"]["delivery_status"], "cancelled")
        self.assertEqual(list((self.root / "exports").rglob("*.csv")), [])
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT state FROM batches").fetchone()[0], "pending")
        follow_up = self.db.snapshot()["jobs"][0]
        self.assertNotEqual(follow_up["id"], job_id)
        self.assertEqual(follow_up["trigger"], "coalesced_webhook")
        self.assertTrue(worker.run_once())
        self.assertEqual(len(list((self.root / "exports").rglob("*.csv"))), 1)

    def test_cancelled_job_with_expired_lease_is_not_retried(self):
        self.setup_bank()
        queued_id = self.db.snapshot()["jobs"][0]["id"]
        self.assertEqual(self.post(f"/api/jobs/{queued_id}/cancel", {}).status_code, 200)
        self.assertIsNone(self.db.claim())
        self.db.enqueue("bank-one", "new_sync")
        job = self.db.claim()
        path = f"/api/jobs/{job['id']}"
        self.assertEqual(self.post(path + "/cancel", {}).status_code, 200)
        with self.db.connect() as conn:
            conn.execute("UPDATE jobs SET lease_until=0 WHERE id=?", (job["id"],))
        self.assertIsNone(self.db.claim())
        detail = self.admin.get(path, base_url=BASE).json
        self.assertEqual(detail["job"]["state"], "cancelled")
        self.assertEqual(detail["job"]["attempts"], 1)

    def test_encrypted_export_import_and_migration_preserves_legacy_cursor(self):
        self.setup_bank()
        exported = self.post("/api/export", {"profile": "person-one", "password": "synthetic export password"})
        self.assertEqual(exported.status_code, 200)
        self.assertNotIn("synthetic-access-token", exported.get_data(as_text=True))
        document = decrypt_export(exported.json, "synthetic export password")
        self.assertEqual(document["items"][0]["access_token"], "synthetic-access-token")
        self.assertEqual(document["importer_profiles"], IMPORTER)
        with self.assertRaises(ValueError):
            decrypt_export(exported.json, "wrong")
        other = Database(self.root / "other.db", Fernet.generate_key().decode())
        with Store(other.path) as store:
            store.advance("bank-one", "saved-legacy-cursor")
            store.mark("plaid:bank-one:historic", "fp", "imported")
        self.assertEqual(import_document(other, {"profile": "person-two", "document": exported.json, "password": "synthetic export password"}, "sandbox"), 1)
        with Store(other.path) as store:
            self.assertEqual(store.cursor("bank-one"), "saved-legacy-cursor")
            self.assertEqual(store.seen("plaid:bank-one:historic")[1], "imported")
        self.assertEqual(other.connection("bank-one")["profile"], "person-two")
        self.assertEqual(other.profile("person-two")["config"]["importer_profiles"], IMPORTER)
        with self.assertRaises(InvalidToken):
            Database(other.path, Fernet.generate_key().decode())

    def test_selected_profile_without_banks_merges_importer_definitions_and_rejects_conflicts(self):
        self.assertEqual(self.post("/api/profiles", {"id": "layouts", "config": {"importer_profiles": IMPORTER}}).status_code, 200)
        export = self.post("/api/export", {"profile": "layouts", "encrypted": False})
        self.assertEqual(export.status_code, 200)
        self.assertEqual(export.json["items"], [])
        other = {"existing": IMPORTER["standard"]}
        profile = {"id": "target", "config": {"importer_profiles": other, "dry_run": False}}
        self.assertEqual(self.post("/api/profiles", profile).status_code, 200)
        request = {"profile": "target", "document": export.json}
        self.assertEqual(self.post("/api/import/preview", request).json["importer_profiles"], ["standard"])
        self.assertEqual(self.post("/api/import", request).json, {"imported": 0})
        expected = {"importer_profiles": {**other, **IMPORTER}, "dry_run": False}
        self.assertEqual(self.db.profile("target")["config"], expected)
        conflicting = dict(IMPORTER["standard"], csv={**IMPORTER["standard"]["csv"], "delimiter": ";"})
        request["document"] = {**export.json, "importer_profiles": {"standard": conflicting}}
        preview = self.post("/api/import/preview", request)
        self.assertEqual(preview.json["conflicts"], ["Importer profile already exists with different settings: standard."])
        self.assertEqual(self.post("/api/import", request).status_code, 409)
        self.assertEqual(self.db.profile("target")["config"], expected)

    def test_selected_profile_can_import_definitions_without_conflicting_bank_connections(self):
        self.setup_bank()
        path = "/api/import"
        direct = {"everyday": {"fields": {"description": "name"}}}
        config = dict(self.db.profile("person-one")["config"], direct_profiles=direct)
        self.assertEqual(self.post("/api/profiles", {"id": "person-one", "config": config}).status_code, 200)
        export = self.post("/api/export", {"profile": "person-one", "encrypted": False}).json
        target = {"mode": "direct", "dry_run": False}
        self.assertEqual(self.post("/api/profiles", {"id": "target", "config": target}).status_code, 200)
        request = {"profile": "target", "document": export}
        self.assertEqual(self.post(path + "/preview", request).json["conflicts"], ["Bank key already exists: bank-one."])
        request["profiles_only"] = True
        before = self.db.connection("bank-one")
        preview = self.post(path + "/preview", request).json
        self.assertEqual((preview["banks"], preview["conflicts"]), ([], []))
        self.assertEqual(self.post(path, request).json, {"imported": 0})
        self.assertEqual(self.db.profile("target")["config"],
                         {**target, "importer_profiles": IMPORTER, "direct_profiles": direct})
        self.assertEqual(self.db.connection("bank-one"), before)

    def test_env_import_preview_redacts_credentials_and_rechecks_conflicts(self):
        export_root = self.root / "exports"
        destination = export_root / "migration"
        items = {"items": [{"key": "env-bank", "access_token": "synthetic-env-token", "accounts": {
            "account-1": {"firefly_account_id": 9, "currency": "USD", "importer_profile": "standard"}}}]}
        source = "\n".join(("PLAID_ENV=sandbox", "DRY_RUN=true", "PLAID_SECRET=not-imported-secret",
                            "FIREFLY_TOKEN='synthetic-quoted-token'", f"PLAID_ITEMS_JSON={json.dumps(items)} # bank mappings",
                            f"IMPORTER_DESTINATIONS_JSON={json.dumps({'env-bank': str(destination)})}",
                            f"IMPORTER_PROFILES_JSON={json.dumps(json.dumps(IMPORTER))}"))
        request = {"profile": "env-person", "document": source}
        with patch.dict(os.environ, {"EXPORT_ROOT": str(export_root)}):
            result = self.post("/api/import/preview", request)
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json["importer_profiles"], ["standard"])
            self.assertEqual(result.json["banks"], [{"key": "env-bank", "mappings": 1, "ignored": 0,
                                                     "account_mappings": [{"account": "account-1", "firefly_account_id": 9,
                                                                           "currency": "USD", "importer_profile": "standard"}],
                                                     "destination": str(destination.resolve()), "action": "Import bank"}])
            self.assertNotIn("synthetic-", result.get_data(as_text=True))
            self.assertNotIn("not-imported-secret", result.get_data(as_text=True))
            self.assertEqual(self.db.snapshot()["connections"], [])
            self.assertEqual(self.post("/api/import", request).json, {"imported": 1})
            self.assertEqual(self.post("/api/import/preview", request).json["conflicts"], ["Bank key already exists: env-bank."])
            self.assertEqual(self.post("/api/import", request).status_code, 409)
            update = {"profile": "env-person", "document": f"IMPORTER_DESTINATIONS_JSON={json.dumps({'env-bank': str(export_root / 'new')})}"}
            self.assertEqual(self.post("/api/import/preview", update).json["banks"][0]["action"], "Update destination")
            self.assertEqual(self.post("/api/import", update).status_code, 200)
            self.assertEqual(self.db.connection("env-bank")["config"]["destination"], str((export_root / "new").resolve()))
        self.assertEqual(self.db.profile("env-person")["config"]["importer_profiles"], IMPORTER)
        self.assertEqual(self.db.profile("env-person")["config"]["firefly_token"], "synthetic-quoted-token")
        self.assertEqual(self.plaid.calls, [])

    def test_importer_rename_waits_for_running_bank_job(self):
        self.setup_bank()
        self.assertIsNotNone(self.db.claim())
        response = self.post("/api/profiles", {"id": "person-one", "importer_renames": {"standard": "renamed"},
                             "config": {"importer_profiles": {"renamed": IMPORTER["standard"]}}})
        self.assertEqual(response.status_code, 409)
        self.assertIn("running bank job", response.json["error"])
        self.assertEqual(self.db.profile("person-one")["config"]["importer_profiles"], IMPORTER)
        self.assertEqual(self.db.connection("bank-one")["config"]["accounts"]["checking"]["importer_profile"], "standard")

    def test_second_persona_partial_account_configuration(self):
        self.setup_bank()
        worker = Worker(self.db, self.plaid, self.root / "exports")
        worker.run_once()
        # A second profile has USD savings plus an ignored card, different from
        # persona one's CAD checking. No shared connection keys or ownership.
        document = {"format": "plaid-firefly-link", "version": 1, "environment": "sandbox", "items": [{
            "key": "second-bank", "item_id": "item-two", "access_token": "synthetic-second-token", "accounts": {},
            "ignore_accounts": ["card"], "accounts_metadata": [{"account_id": "savings", "name": "Savings", "balances": {"current": None, "iso_currency_code": "USD"}}, {"account_id": "card", "name": "Card"}]}]}
        response = self.post("/api/import", {"profile": "person-two", "document": document})
        self.assertEqual(response.status_code, 200)
        second = self.db.connection("second-bank")
        self.assertEqual(second["config"]["ignore_accounts"], ["card"])
        self.assertIsNone(second["metadata"][0]["balances"]["current"])
        self.assertEqual(second["profile"], "person-two")
        self.assertEqual(self.db.connection("bank-one")["profile"], "person-one")
        self.assertEqual(self.post("/api/profiles", {"id": "person-two", "config": {
            "mode": "importer", "dry_run": False, "importer_profiles": IMPORTER,
            "firefly_url": "http://firefly.test", "firefly_token": "synthetic-token",
        }}).status_code, 200)
        self.assertEqual(self.post("/api/connections/second-bank/configure", {
            "accounts": {"savings": {"firefly_account_id": 12, "firefly_account_name": "USD Savings",
                                    "currency": "USD", "importer_profile": "standard"}},
            "ignore_accounts": ["card"], "account_aliases": {"savings": "Reserve", "card": "Credit"},
            "export_filename_template": "%ACCOUNT_ALIAS%-%IMPORTER_PROFILE%-%CURSOR_HASH%",
        }).status_code, 200)
        savings = {**TX, "transaction_id": "savings-tx", "account_id": "savings", "iso_currency_code": "USD"}
        self.plaid.updates = [([savings], [], [], "second-cursor")]
        firefly = Mock(status_code=200)
        firefly.json.return_value = {"data": {"attributes": {"current_balance": "450.25", "currency_code": "USD"}}}
        with patch.object(self.plaid, "call", side_effect=[
            {"item": {"item_id": "item-two", "error": None}}, {"accounts": second["metadata"]},
        ]), patch("requests.Session.get", return_value=firefly) as get:
            worker.run_once()
        self.assertEqual([call.args[0] for call in get.call_args_list], ["http://firefly.test/api/v1/accounts/12"])
        folder = self.root / "exports" / "second-bank"
        balance = folder / "account_savings_Reserve" / "balance-history.txt"
        export = balance.parent / f"Reserve-standard-{cursor_hash('second-cursor')}.csv"
        with export.open(newline="", encoding="utf-8") as handle:
            row = next(csv.DictReader(handle))
        self.assertEqual(row["ID"], "plaid:second-bank:savings-tx")
        self.assertEqual(row["Firefly account ID"], "12")
        self.assertEqual(row["Firefly account name"], "USD Savings")
        self.assertEqual(json.loads(export.with_suffix(".json").read_text())["default_account"], 12)
        with balance.open(newline="", encoding="utf-8") as handle:
            snapshot = next(csv.DictReader(handle))
        self.assertEqual(snapshot["Cursor Hash"], cursor_hash("second-cursor"))
        self.assertEqual(snapshot["Account Alias"], "Reserve")
        self.assertEqual(snapshot["Firefly Balance"], "450.25")
        self.assertEqual(snapshot["Firefly Currency Code"], "USD")
        self.assertGreaterEqual(snapshot["Firefly Balance Fetched At"], snapshot["Pull Time"])
        with Store(self.db.path) as store:
            self.assertEqual(store.db.execute("""SELECT account_alias, firefly_balance, firefly_currency_code, firefly_balance_fetched_at
                FROM balance_snapshots WHERE item_key='second-bank' AND account_id='savings'""").fetchone(),
                ("Reserve", "450.25", "USD", snapshot["Firefly Balance Fetched At"]))
        self.assertFalse(list((folder / "account_card_Credit").glob("*.csv")))

    def test_disconnect_revokes_and_cancels_without_removing_history(self):
        self.setup_bank()
        path = "/api/connections/bank-one/action"
        response = self.post(path, {"action": "disconnect"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["reference"], response.headers["X-Request-ID"])
        self.assertEqual(self.db.connection("bank-one")["status"], "disconnected")
        self.assertEqual(self.db.connection("bank-one")["access_token"], "")
        self.assertEqual(self.db.snapshot()["jobs"][0]["state"], "cancelled")
        self.assertTrue(any(path == "/item/remove" for path, _ in self.plaid.calls))
        count = len(self.plaid.calls)
        self.assertIn("already disconnected", self.post(path, {"action": "disconnect"}).json["message"])
        self.assertEqual(len(self.plaid.calls), count)

    def test_disconnect_reports_running_job_and_unconfirmed_plaid_revocation(self):
        self.setup_bank()
        job = self.db.claim()
        path = "/api/connections/bank-one/action"
        with self.assertLogs("connector.api", level="WARNING") as blocked_logs:
            blocked = self.post(path, {"action": "disconnect"})
        self.assertEqual(blocked.status_code, 409)
        self.assertIn(f"running job {job['id']}", blocked.json["error"])
        self.assertIn(blocked.headers["X-Request-ID"], blocked_logs.output[0])
        self.assertTrue(self.db.connection("bank-one")["enabled"])
        self.assertFalse(any(path == "/item/remove" for path, _ in self.plaid.calls))
        with self.db.connect(True) as conn:
            conn.execute("UPDATE jobs SET state='done' WHERE id=?", (job["id"],))
        with patch.object(self.plaid, "call", side_effect=PlaidFailure("PLAID_UNAVAILABLE", "plaid-request-test")), \
                self.assertLogs("connector.api", level="WARNING") as plaid_logs:
            failed = self.post(path, {"action": "disconnect"})
        self.assertEqual(failed.status_code, 502)
        self.assertTrue(failed.json["paused"])
        self.assertIn("Plaid request ID: plaid-request-test", failed.json["error"])
        self.assertFalse(self.db.connection("bank-one")["enabled"])
        self.assertEqual(self.db.connection("bank-one")["access_token"], "synthetic-access-token")
        self.assertIn(failed.headers["X-Request-ID"], plaid_logs.output[0])
        self.assertNotIn("synthetic-access-token", "".join(plaid_logs.output))
        failed_entries = [row["target"] for row in self.db.snapshot()["audit"] if row["action"] == "disconnect_failed"]
        self.assertEqual(len(failed_entries), 2)
        self.assertIn(failed.headers["X-Request-ID"], failed_entries[0])
        self.assertIn(blocked.headers["X-Request-ID"], failed_entries[1])


class PaginationTests(unittest.TestCase):
    def test_mutation_restarts_entire_stream(self):
        client = PlaidClient("sandbox")
        pages = [{"added": [TX], "modified": [], "removed": [], "next_cursor": "page", "has_more": True},
            PlaidFailure("TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"),
            {"added": [], "modified": [], "removed": [], "next_cursor": "done", "has_more": False}]
        cursors = []
        def call(_path, data):
            cursors.append(data.get("cursor"))
            page = pages.pop(0)
            if isinstance(page, Exception):
                raise page
            return page
        client.call = call
        progress = []
        self.assertEqual(client.fetch("synthetic", "initial", report=progress.append), ([], [], [], "done"))
        self.assertEqual(cursors, ["initial", "page", "initial"])
        self.assertEqual(progress, ["Fetched transaction page 1 from Plaid: 1 added, 0 modified, 0 removed.",
            "Plaid changed the results during pagination. The partial pull was discarded.",
            "Fetched transaction page 1 from Plaid: 0 added, 0 modified, 0 removed."])


if __name__ == "__main__":
    unittest.main()
