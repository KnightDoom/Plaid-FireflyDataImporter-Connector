"""Synthetic recovery and signed Authentik/OIDC security integration tests."""
import base64
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import jwt
import portalocker
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.asymmetric import rsa

from service_api import create_admin, PlaidClient
from service_backup import export_bundle, import_bundle, restore_database, service_lock, sqlite_snapshot, unwrap
from service_oidc import Authentik, OIDCError
from service_store import Database
import test_service as fixture
from test_service import FakePlaid, PASSWORD_HASH, BASE


class RecoveryTests(unittest.TestCase):
    setUp = fixture.ServiceTests.setUp
    tearDown = fixture.ServiceTests.tearDown
    post = fixture.ServiceTests.post
    setup_bank = fixture.ServiceTests.setup_bank
    configure = fixture.ServiceTests.configure

    def test_sqlite_snapshot_and_restore_rekeys_and_revokes_sessions(self):
        self.setup_bank()
        with self.db.connect(True) as conn:
            run_id = conn.execute("INSERT INTO runs(bank_key,trigger,started,status) VALUES ('bank-one','test',1,'success')").lastrowid
            transactions = self.db.encrypt_run_transactions(([{"transaction_id": "backup-test"}], [], [], "private-cursor"))
            self.db.record_run_pull(conn, run_id, "sync", 1, transactions)
            failed = {"plaid": {"transaction_id": "backup-test"}, "firefly": None}
            result_id = conn.execute("""INSERT INTO account_runs(run_id,account_id,status,counts,failed_transaction)
                VALUES (?,'checking','failed','{}',?)""", (run_id, self.db.encrypt(failed))).lastrowid
        snapshot = sqlite_snapshot(self.db, self.root / "export.sqlite")
        with sqlite3.connect(snapshot) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM auth_sessions").fetchone()[0], 0)
        conn.close()
        key = Fernet.generate_key().decode()
        target = Database(self.root / "target.db", key)
        with target.connect() as conn:
            conn.execute("INSERT INTO profiles VALUES ('old','Old',?)", (target.encrypt({}),))
        safety = restore_database(target.path, key, snapshot, source_key=self.db.key.decode())
        self.assertTrue(Path(safety).exists())
        restored = Database(target.path, key)
        self.assertEqual(restored.connection("bank-one")["access_token"], "synthetic-access-token")
        self.assertEqual(restored.run_transactions(run_id, 1)["transactions"][0]["details"], {"transaction_id": "backup-test"})
        self.assertEqual(restored.failed_transaction(result_id), failed)
        with restored.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM auth_sessions").fetchone()[0], 0)
            self.assertFalse(conn.execute("SELECT 1 FROM profiles WHERE id='old'").fetchone())

    def test_restore_refuses_live_service_lock_and_wrong_key(self):
        self.setup_bank()
        source = sqlite_snapshot(self.db, self.root / "source.sqlite")
        target = self.root / "target.db"
        with service_lock(target):
            with self.assertRaises(portalocker.exceptions.LockException):
                restore_database(target, self.db.key.decode(), source)
        self.assertFalse(target.exists())
        with self.assertRaises(InvalidToken):
            restore_database(target, Fernet.generate_key().decode(), source)
        self.assertFalse(target.exists())

    def test_complete_encrypted_database_bundle_restores_api_secrets(self):
        self.setup_bank()
        with patch.dict(os.environ, {"PLAID_CLIENT_ID": "synthetic-client", "PLAID_SECRET": "synthetic-api-secret"}):
            bundle = export_bundle(self.db, "sandbox", "synthetic recovery password", "database")
        self.assertNotIn("synthetic-api-secret", json.dumps(bundle))
        self.assertNotIn(self.db.key.decode(), json.dumps(bundle))
        input_path = self.root / "bundle.json"
        input_path.write_text(json.dumps(bundle))
        key = Fernet.generate_key().decode()
        path = self.root / "restored.db"
        restore_database(path, key, input_path, password="synthetic recovery password")
        restored = Database(path, key)
        self.assertEqual(restored.plaid_credentials("sandbox")["secret"], "synthetic-api-secret")
        self.assertEqual(restored.profile("person-one")["name"], "Test profile")

    def test_config_bundle_imports_profiles_firefly_and_plaid_secrets_paused(self):
        self.setup_bank()
        bank_settings = {"account_aliases": {"checking": "Daily"},
                         "cursor_hash_override": "fixed-hash",
                         "export_filename_template": "%ACCOUNT_ALIAS%-%CURSOR_HASH%.csv",
                         "firefly_tag_templates": ["%ACCOUNT_ALIAS%", "batch-%BATCH_ID%"]}
        mapping = self.db.connection("bank-one")["config"]
        self.assertEqual(self.post("/api/connections/bank-one/configure", {**mapping, **bank_settings}).status_code, 200)
        profile = self.db.profile("person-one")
        profile["config"]["firefly_token"] = "synthetic-firefly-secret"
        with self.db.connect() as conn:
            conn.execute("UPDATE profiles SET config=? WHERE id=?", (self.db.encrypt(profile["config"]), profile["id"]))
        with patch.dict(os.environ, {"PLAID_CLIENT_ID": "synthetic-client", "PLAID_SECRET": "synthetic-api-secret"}):
            bundle = export_bundle(self.db, "sandbox", "synthetic bundle password")
        target = Database(self.root / "target.db", Fernet.generate_key().decode())
        result = import_bundle(target, bundle, "synthetic bundle password", "sandbox")
        self.assertEqual(result["profiles"], 1)
        self.assertFalse(target.connection("bank-one")["enabled"])
        restored_config = target.connection("bank-one")["config"]
        self.assertEqual({field: restored_config[field] for field in bank_settings}, bank_settings)
        self.assertEqual(target.profile("person-one")["config"]["firefly_token"], "synthetic-firefly-secret")
        self.assertEqual(target.plaid_credentials("sandbox")["secret"], "synthetic-api-secret")
        with self.assertRaises(sqlite3.IntegrityError):
            import_bundle(target, bundle, "synthetic bundle password", "sandbox")
        with self.assertRaises(ValueError):
            import_bundle(target, bundle, "wrong password", "sandbox")

    def test_recovery_routes_protected_and_database_import_is_offline_only(self):
        self.setup_bank()
        self.assertEqual(self.app.test_client().post("/api/database/export", json={}, base_url=BASE, headers={"Origin": BASE}).status_code, 401)
        response = self.post("/api/database/export", {})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data[:16], b"SQLite format 3\x00")
        response.close()
        exported = self.post("/api/recovery/export", {"kind": "database", "password": "synthetic recovery password"})
        self.assertEqual(exported.status_code, 200)
        result = self.post("/api/recovery/import", {"document": exported.json, "password": "synthetic recovery password"})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(self.db.connection("bank-one")["access_token"], "synthetic-access-token")

    def test_restore_rejects_damaged_snapshot_without_replacing_target(self):
        target = Database(self.root / "target.db", Fernet.generate_key().decode())
        damaged = self.root / "damaged.sqlite"
        damaged.write_bytes(b"not a SQLite database")
        with self.assertRaises(ValueError):
            restore_database(target.path, target.key.decode(), damaged)
        self.assertTrue(Database(target.path, target.key.decode()))


class OIDCTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(cls.private.public_key()))
        cls.jwk.update(kid="authentik-key", alg="RS256", use="sig")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "sso.db", Fernet.generate_key().decode())
        self.environment = patch.dict(os.environ, {"ADMIN_AUTH_MODE": "authentik",
            "AUTHENTIK_ISSUER": "https://sso.example.com/application/o/firefly/",
            "AUTHENTIK_CLIENT_ID": "synthetic-oidc-client", "AUTHENTIK_CLIENT_SECRET": "synthetic-oidc-secret",
            "AUTHENTIK_ADMIN_GROUPS": "firefly-admin", "AUTHENTIK_ADMIN_SUBJECTS": ""})
        self.environment.start()
        self.oidc = Authentik()
        self.oidc.metadata = {"issuer": self.oidc.issuer,
            "authorization_endpoint": "https://sso.example.com/application/o/authorize/",
            "token_endpoint": "https://sso.example.com/application/o/token/",
            "jwks_uri": "https://sso.example.com/application/o/firefly/jwks/"}
        self.app = create_admin(self.db, FakePlaid(), BASE, oidc_client=self.oidc)
        self.browser = self.app.test_client()

    def tearDown(self):
        self.environment.stop()
        self.temp.cleanup()

    def token(self, nonce_value, **changes):
        claims = {"iss": self.oidc.issuer, "aud": self.oidc.client_id, "sub": "synthetic-admin",
            "iat": time.time(), "exp": time.time() + 300, "nonce": nonce_value, "groups": ["firefly-admin"], **changes}
        return jwt.encode(claims, self.private, algorithm="RS256", headers={"kid": "authentik-key"})

    def start(self):
        response = self.browser.get("/auth/oidc/login", base_url=BASE)
        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlsplit(response.location).query)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["redirect_uri"], [BASE + "/auth/oidc/callback"])
        return query

    def test_signed_oidc_login_creates_admin_session_and_rejects_callback_replay(self):
        query = self.start()
        claims = self.oidc.validate(self.token(query["nonce"][0]), query["nonce"][0], {"keys": [self.jwk]})
        with patch.object(self.oidc, "complete", return_value=claims):
            response = self.browser.get("/auth/oidc/callback", query_string={"state": query["state"][0], "code": "synthetic-code"}, base_url=BASE)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.browser.get("/api/state", base_url=BASE).status_code, 200)
        replay = self.browser.get("/auth/oidc/callback", query_string={"state": query["state"][0], "code": "synthetic-code"}, base_url=BASE)
        self.assertEqual(replay.status_code, 403)
        self.assertEqual(self.browser.post("/api/login", json={"password": "anything"}, headers={"Origin": BASE}, base_url=BASE).status_code, 403)

    def test_state_binding_and_missing_state_cannot_login(self):
        query = self.start()
        other = self.app.test_client()
        response = other.get("/auth/oidc/callback", query_string={"state": query["state"][0], "code": "synthetic"}, base_url=BASE)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(other.get("/api/state", base_url=BASE).status_code, 401)

    def test_code_exchange_uses_pkce_and_validates_provider_token(self):
        query = self.start()
        with self.db.connect() as conn:
            row = conn.execute("SELECT payload FROM oidc_states").fetchone()
        pending = self.db.decrypt(row[0])
        challenge = base64.urlsafe_b64encode(hashlib.sha256(pending["verifier"].encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(query["code_challenge"], [challenge])
        id_token = self.token(pending["nonce"])
        class Response:
            status_code = 200
            def __init__(self, data): self.data = data
            def json(self): return self.data
        with patch("service_oidc.requests.post", return_value=Response({"id_token":id_token})) as post, patch("service_oidc.requests.get", return_value=Response({"keys":[self.jwk]})):
            response = self.browser.get("/auth/oidc/callback", query_string={"state":query["state"][0],"code":"synthetic-code"}, base_url=BASE)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(post.call_args.kwargs["data"]["code_verifier"], pending["verifier"])
        self.assertEqual(post.call_args.kwargs["data"]["redirect_uri"], BASE + "/auth/oidc/callback")

    def test_unauthorized_provider_identity_cannot_create_session(self):
        query = self.start()
        with patch.object(self.oidc, "complete", side_effect=OIDCError("not an admin")):
            response = self.browser.get("/auth/oidc/callback", query_string={"state":query["state"][0],"code":"synthetic-code"}, base_url=BASE)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.browser.get("/api/state", base_url=BASE).status_code, 401)

    def test_oidc_validation_rejects_wrong_group_nonce_issuer_audience_expiry_and_algorithm(self):
        cases = [{"groups": ["ordinary-user"]}, {"nonce": "other-nonce"}, {"iss": "https://attacker.example"},
            {"aud": "another-client"}, {"exp": time.time() - 100}, {"aud": [self.oidc.client_id, "other"]}]
        for changes in cases:
            with self.subTest(changes=changes), self.assertRaises((ValueError, jwt.PyJWTError)):
                self.oidc.validate(self.token("nonce", **changes), "nonce", {"keys": [self.jwk]})
        wrong = jwt.encode({"nonce": "nonce"}, "synthetic symmetric secret" * 3, algorithm="HS256", headers={"kid": "authentik-key"})
        with self.assertRaises(OIDCError):
            self.oidc.validate(wrong, "nonce", {"keys": [self.jwk]})

    def test_local_session_does_not_bypass_sso_only_mode(self):
        with patch.dict(os.environ, {"ADMIN_AUTH_MODE": "local"}):
            local = create_admin(self.db, FakePlaid(), BASE, PASSWORD_HASH).test_client()
        response = local.post("/api/login", json={"password": "synthetic admin password only"}, headers={"Origin": BASE}, base_url=BASE)
        self.assertEqual(response.status_code, 200)
        cookie = local.get_cookie("connector_admin")
        self.browser.set_cookie("connector_admin", cookie.value)
        self.assertFalse(self.browser.get("/api/bootstrap", base_url=BASE).json["authenticated"])
        self.assertEqual(self.browser.get("/api/state", base_url=BASE).status_code, 401)

    def test_sso_only_does_not_require_a_local_password_hash_file(self):
        with patch.dict(os.environ, {"ADMIN_PASSWORD_HASH_FILE": str(Path(self.temp.name) / "missing-hash")}):
            app = create_admin(self.db, FakePlaid(), BASE, oidc_client=self.oidc)
        boot = app.test_client().get("/api/bootstrap", base_url=BASE)
        self.assertEqual(boot.status_code, 200)
        self.assertTrue(boot.json["sso_login"])
        self.assertFalse(boot.json["local_login"])

    def test_discovery_issuer_and_endpoint_origin_are_strict(self):
        self.oidc.metadata = None
        class Response:
            status_code = 200
            def json(_self):
                return {"issuer": "https://wrong.example"}
        with patch("service_oidc.requests.get", return_value=Response()), self.assertRaises(OIDCError):
            self.oidc.discovery()
        with self.assertRaises(OIDCError):
            self.oidc.endpoint("http://sso.example.com/token")

    def test_global_issuer_can_use_explicit_application_discovery(self):
        discovery = "https://sso.example.com/application/o/firefly/.well-known/openid-configuration"
        with patch.dict(os.environ, {"AUTHENTIK_ISSUER":"https://sso.example.com/","AUTHENTIK_DISCOVERY_URL":discovery}):
            provider = Authentik()
        class Response:
            status_code = 200
            def json(_self):
                return {"issuer":provider.issuer,"authorization_endpoint":"https://sso.example.com/application/o/authorize/",
                    "token_endpoint":"https://sso.example.com/application/o/token/","jwks_uri":"https://sso.example.com/application/o/firefly/jwks/"}
        with patch("service_oidc.requests.get", return_value=Response()) as get:
            self.assertEqual(provider.discovery()["issuer"], provider.issuer)
            self.assertEqual(get.call_args.args[0], discovery)

    def test_discovery_url_alone_derives_and_validates_exact_issuer(self):
        discovery = "https://sso.example.com/application/o/firefly/.well-known/openid-configuration"
        with patch.dict(os.environ, {"AUTHENTIK_ISSUER":"", "AUTHENTIK_DISCOVERY_URL":discovery}):
            provider = Authentik()
        class Response:
            status_code = 200
            def json(_self):
                return {"issuer":"https://sso.example.com/", "authorization_endpoint":"https://sso.example.com/application/o/authorize/",
                    "token_endpoint":"https://sso.example.com/application/o/token/", "jwks_uri":"https://sso.example.com/application/o/firefly/jwks/"}
        with patch("service_oidc.requests.get", return_value=Response()):
            provider.discovery()
        self.assertEqual(provider.issuer, "https://sso.example.com/")
        claims = provider.validate(self.token("nonce", iss=provider.issuer), "nonce", {"keys":[self.jwk]})
        self.assertEqual(claims["sub"], "synthetic-admin")
        with self.assertRaises(jwt.InvalidIssuerError):
            provider.validate(self.token("nonce", iss="https://sso.example.com/another/"), "nonce", {"keys":[self.jwk]})

    def test_discovered_issuer_cannot_change_the_trusted_origin(self):
        with patch.dict(os.environ, {"AUTHENTIK_ISSUER":"", "AUTHENTIK_DISCOVERY_URL":"https://sso.example.com/.well-known/openid-configuration"}):
            provider = Authentik()
        class Response:
            status_code = 200
            def json(_self): return {"issuer":"https://untrusted.example/"}
        with patch("service_oidc.requests.get", return_value=Response()), self.assertRaises(OIDCError):
            provider.discovery()

    def test_env_client_secret_overrides_optional_missing_file(self):
        with patch.dict(os.environ, {"AUTHENTIK_CLIENT_SECRET":"synthetic-env-secret", "AUTHENTIK_CLIENT_SECRET_FILE":str(Path(self.temp.name) / "missing-secret")}):
            provider = Authentik()
        self.assertEqual(provider.client_secret, "synthetic-env-secret")

    def test_client_secret_file_remains_supported_without_env_value(self):
        path = Path(self.temp.name) / "client-secret"
        path.write_text("synthetic-file-secret")
        with patch.dict(os.environ, {"AUTHENTIK_CLIENT_SECRET":"", "AUTHENTIK_CLIENT_SECRET_FILE":str(path)}):
            provider = Authentik()
        self.assertEqual(provider.client_secret, "synthetic-file-secret")


if __name__ == "__main__":
    unittest.main()
