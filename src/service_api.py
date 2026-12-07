"""Plaid client and distinct private-admin/public-webhook Flask applications."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import jwt
import requests
from flask import Flask, Response, abort, g, jsonify, request, send_from_directory
from werkzeug.security import check_password_hash

from direct_profiles import DIRECT_FIELDS, DIRECT_REQUIRED_SOURCES, DIRECT_SOURCES, DIRECT_TAG_FIELDS, check_direct_profiles, missing_direct_profiles
from export_format import CONNECTION_EXPORT_FIELDS, validate_template
from notifications import merge_notifications, send_notifications, validate_notifications
from plaid_firefly import Firefly, SyncError, check_importer_profile, render_mock_importer_csv
from service_migrate import MigrationConflict, MigrationError
from service_store import Database, identifier, setting, sqlite_error_detail, token_digest

HOSTS = {"sandbox": "https://sandbox.plaid.com", "production": "https://production.plaid.com"}
STATIC = Path(__file__).with_name("web")
LOG = logging.getLogger("connector.api")


class PlaidFailure(Exception):
    def __init__(self, code, request_id="", retryable=False):
        self.code, self.request_id, self.retryable = code, request_id, retryable
        super().__init__(code)


class LinkPreparationError(ValueError):
    def __init__(self, code, message, status=400):
        self.code, self.status = code, status
        super().__init__(message)


def plaid_error_code(error):
    return error.code if isinstance(error.code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", error.code) else "PLAID_ERROR"


def plaid_request_id(error):
    request_id = error.request_id
    return request_id if isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", request_id) else ""


def plaid_failure_reference(error):
    code = plaid_error_code(error)
    request_id = plaid_request_id(error)
    reference = f" Plaid request ID: {request_id}." if request_id else ""
    return f"({code}).{reference}"


class PlaidClient:
    def __init__(self, environment=None, database=None):
        self.database = database
        self.environment = environment or os.getenv("PLAID_ENV", "sandbox")
        if self.environment not in HOSTS:
            raise ValueError("PLAID_ENV must be sandbox or production.")

    def call(self, path, data=None, timeout=90):
        try:
            credentials = self.database.plaid_credentials(self.environment) if self.database else {"client_id": setting("PLAID_CLIENT_ID"), "secret": setting("PLAID_SECRET")}
        except OSError:
            LOG.error("Cannot read the Plaid credential files. Check the mounted secrets and their permissions.")
            raise
        client_id, secret = credentials.get("client_id"), credentials.get("secret")
        if not client_id or not secret:
            LOG.error("Plaid credentials are missing for the configured environment.")
            raise ValueError("Configure server-side Plaid credentials first.")
        try:
            response = requests.post(HOSTS[self.environment] + path,
                json={**(data or {}), "client_id": client_id, "secret": secret},
                headers={"Plaid-Version": "2020-09-14"}, timeout=timeout)
        except requests.RequestException as error:
            LOG.warning("Plaid request failed (%s). Check outbound connectivity and TLS.", type(error).__name__)
            raise PlaidFailure("PLAID_UNAVAILABLE", retryable=True) from None
        try:
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError
        except ValueError:
            LOG.warning("Plaid returned an unreadable response (HTTP %d).", response.status_code)
            raise PlaidFailure("PLAID_UNAVAILABLE", retryable=True) from None
        if not response.ok:
            LOG.warning("Plaid request returned HTTP %d.", response.status_code)
            code = payload.get("error_code", "PLAID_ERROR")
            raise PlaidFailure(code, payload.get("request_id", ""),
                response.status_code >= 500 or response.status_code == 429 or
                code in {"INSTITUTION_DOWN", "INSTITUTION_NOT_RESPONDING", "PRODUCT_NOT_READY"})
        return payload

    def fetch(self, access_token, cursor, *, report=None):
        start = cursor
        for _ in range(4):
            added, modified, removed = [], [], []
            cursor = start
            pages = 0
            while True:
                payload = {"access_token": access_token, "count": 500}
                if cursor:
                    payload["cursor"] = cursor
                try:
                    result = self.call("/transactions/sync", payload)
                except PlaidFailure as error:
                    if error.code == "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION":
                        if report:
                            report("Plaid changed the results during pagination. The partial pull was discarded.")
                        break
                    raise
                added.extend(result["added"])
                modified.extend(result["modified"])
                removed.extend(result["removed"])
                cursor = result["next_cursor"]
                pages += 1
                if report:
                    report(f"Fetched transaction page {pages} from Plaid: {len(result['added'])} added, "
                           f"{len(result['modified'])} modified, {len(result['removed'])} removed.")
                if not result["has_more"]:
                    return added, modified, removed, cursor
        raise PlaidFailure("PAGINATION_MUTATION", retryable=True)


def public_connection(connection):
    return {k: v for k, v in connection.items() if k != "access_token"}


def account_metadata(payload):
    return [{k: a.get(k) for k in ("account_id", "name", "official_name", "mask", "type", "subtype", "balances")}
            for a in payload["accounts"]]


def validate_profile(config):
    if config.get("mode", "importer") not in {"direct", "importer"}:
        raise ValueError("Mode must be direct or importer.")
    url = config.get("firefly_url", "")
    if url and (urlsplit(url).scheme not in {"http", "https"} or not urlsplit(url).hostname or urlsplit(url).username or urlsplit(url).password):
        raise ValueError("Firefly URL must be http(s), without embedded credentials.")
    profiles = config.get("importer_profiles", {})
    if not isinstance(profiles, dict):
        raise ValueError("Importer profiles must be a JSON object.")
    for name, profile in profiles.items():
        identifier(name)
        check_importer_profile(profile)
    check_direct_profiles(config.get("direct_profiles", {}))
    validate_notifications(config.get("notifications", {}))
    for key in config:
        if key not in {"mode", "firefly_url", "firefly_token", "importer_profiles", "direct_profiles", "dry_run",
                       "import_start_date", "notifications"}:
            raise ValueError("Unknown profile configuration field.")
    if not isinstance(config.get("dry_run", True), bool):
        raise ValueError("dry_run must be true or false.")
    if config.get("import_start_date"):
        from datetime import date
        date.fromisoformat(config["import_start_date"])


def validate_mapping(config, metadata):
    accounts, ignored = config.get("accounts", {}), config.get("ignore_accounts", [])
    known = {a["account_id"] for a in metadata}
    if not isinstance(accounts, dict) or not isinstance(ignored, list) or not set(accounts) <= known or not set(ignored) <= known or set(accounts) & set(ignored):
        raise ValueError("Map or ignore known accounts; an account cannot be both.")
    for mapping in accounts.values():
        if not isinstance(mapping, dict) or not isinstance(mapping.get("firefly_account_id"), int) or mapping["firefly_account_id"] <= 0:
            raise ValueError("Mapped accounts need a positive Firefly account ID.")
        if not re.fullmatch(r"[A-Z]{3}", mapping.get("currency", "")):
            raise ValueError("Mapped accounts need a three-letter ISO currency.")
        name = mapping.get("firefly_account_name", "")
        if not isinstance(name, str) or (name and (len(name) > 255 or not name.isprintable())):
            raise ValueError("Firefly account names must contain up to 255 printable characters.")
        if "csv_custom_tag" in mapping and mapping["csv_custom_tag"] != "":
            validate_template(mapping["csv_custom_tag"], escape_percent=True)
        if mapping.get("importer_profile"):
            identifier(mapping["importer_profile"])
        if "direct_profile" in mapping and mapping["direct_profile"] != "":
            identifier(mapping["direct_profile"])
    aliases = config.get("account_aliases", {})
    if not isinstance(aliases, dict) or not aliases.keys() <= known or any(
        not isinstance(alias, str) or not alias.strip() or len(alias) > 80 or not alias.isprintable() for alias in aliases.values()
    ):
        raise ValueError("Enter an account alias of up to 80 printable characters for a known account.")
    if len({alias.strip().casefold() for alias in aliases.values()}) != len(aliases):
        raise ValueError("Account aliases must be unique within each bank.")
    override = config.get("cursor_hash_override", "")
    if not isinstance(override, str) or (override and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", override)):
        raise ValueError("Use 1–64 letters, digits, underscores or hyphens for the cursor hash override, starting with a letter or digit.")
    if "export_filename_template" in config:
        validate_template(config["export_filename_template"], filename=True)
    tags = config.get("firefly_tag_templates", [])
    if not isinstance(tags, list) or len(tags) > 30:
        raise ValueError("Enter up to 30 Firefly tag templates, one per line.")
    for template in tags:
        validate_template(template)


def create_admin(database=None, plaid=None, origin=None, password_hash=None, oidc_client=None):
    db = database or Database()
    client = plaid or PlaidClient(database=db)
    origin = (origin or os.getenv("ADMIN_ORIGIN", "https://localhost:8080")).rstrip("/")
    parsed = urlsplit(origin)
    insecure = os.getenv("ADMIN_ALLOW_HTTP", "false").lower() == "true"
    if parsed.scheme != "https" and not (insecure and parsed.scheme == "http"):
        raise ValueError("Admin origin requires HTTPS; ADMIN_ALLOW_HTTP=true is for private local testing only.")
    if not parsed.hostname or parsed.path or parsed.query or parsed.fragment or parsed.username:
        raise ValueError("ADMIN_ORIGIN must be a single scheme://host:port origin.")
    auth_mode = os.getenv("ADMIN_AUTH_MODE", "local")
    if auth_mode not in {"local", "authentik", "both"}:
        raise ValueError("ADMIN_AUTH_MODE must be local, authentik or both.")
    password_hash = password_hash or (setting("ADMIN_PASSWORD_HASH") if auth_mode in {"local", "both"} else "")
    if auth_mode in {"local", "both"} and not password_hash:
        raise ValueError("ADMIN_PASSWORD_HASH_FILE is required; run init first.")
    if auth_mode in {"authentik", "both"} and parsed.scheme != "https":
        raise ValueError("Authentik login requires an HTTPS admin origin.")
    app = Flask("connector-admin", static_folder=None)
    app.config.update(MAX_CONTENT_LENGTH=8 * 1024 * 1024, TRUSTED_HOSTS=[parsed.hostname])

    @app.after_request
    def headers(response):
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; script-src 'self' https://cdn.plaid.com; style-src 'self'; frame-src https://*.plaid.com; connect-src 'self' https://*.plaid.com; img-src 'self' data: https://*.plaid.com; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"})
        if reference := g.get("admin_reference"):
            response.headers["X-Request-ID"] = reference
            if operation := g.get("connection_operation"):
                action, key = operation
                failed = response.status_code >= 400
                detail = g.get("connection_detail") or ("Request failed." if failed else "Request completed.")
                LOG.log(logging.WARNING if failed else logging.INFO, "Admin request %s: bank %s, HTTP %d. %s",
                        reference, action, response.status_code, detail)
                if failed or action == "disconnect":
                    event = f"{action}_failed" if failed else action
                    try:
                        db.audit(event, f"{key} · {reference} · HTTP {response.status_code} · {detail}", timeout=1)
                    except sqlite3.Error as error:
                        LOG.warning("Admin request %s: could not save audit entry. %s", reference, sqlite_error_detail(error))
            elif response.status_code >= 400:
                route = request.url_rule.rule if request.url_rule else "unmatched route"
                detail = g.get("link_failure")
                LOG.warning("Admin request %s: %s returned HTTP %d.%s", reference, route, response.status_code,
                            f" {detail}" if detail else "")
                if detail:
                    try:
                        db.audit("link_start_failed", f"{reference} · HTTP {response.status_code} · {detail}", timeout=1)
                    except sqlite3.Error as error:
                        LOG.warning("Admin request %s: could not save audit entry. %s", reference, sqlite_error_detail(error))
        return response

    @app.before_request
    def authenticate():
        request.admin_session = None
        if request.method == "POST" and request.path.startswith("/api/"):
            g.admin_reference = secrets.token_hex(6)
        if request.method not in {"GET", "HEAD"}:
            if request.headers.get("Origin") != origin or not request.is_json:
                abort(403)
        digest = token_digest(request.cookies.get("connector_admin", ""))
        with db.connect() as conn:
            row = conn.execute("SELECT * FROM auth_sessions WHERE digest=? AND expires>?", (digest, time.time())).fetchone()
        if row and ((row["auth_method"] == "local" and auth_mode == "authentik") or
                    (row["auth_method"] == "authentik" and auth_mode == "local")):
            row = None
        if row:
            request.admin_session = dict(row)
        if request.path.startswith("/api/") and request.path not in {"/api/bootstrap", "/api/login"}:
            if not row:
                abort(401)
            if request.method != "GET" and not hmac.compare_digest(request.headers.get("X-CSRF-Token", ""), row["csrf"]):
                abort(403)

    @app.errorhandler(Exception)
    def error_response(error):
        from werkzeug.exceptions import HTTPException
        if isinstance(error, HTTPException):
            return jsonify(error=g.get("connection_detail", error.name)), error.code
        if isinstance(error, LinkPreparationError):
            g.link_failure = f"{error.code}. {error}"
            return jsonify(error=str(error), code=error.code), error.status
        if isinstance(error, PlaidFailure):
            if g.get("connection_operation"):
                g.connection_detail = f"Plaid request failed {plaid_failure_reference(error)}"
            if g.get("preparing_link"):
                g.link_failure = f"Plaid could not prepare Link {plaid_failure_reference(error)}"
                return jsonify(error=g.link_failure, code=plaid_error_code(error), request_id=plaid_request_id(error)), 502
            return jsonify(error=error.code, request_id=error.request_id), 502
        if isinstance(error, MigrationError):
            return jsonify(error=str(error)), 409 if isinstance(error, MigrationConflict) else 400
        if isinstance(error, (ValueError, KeyError, TypeError)):
            return jsonify(error="Invalid input. Check IDs, mappings, importer profile and server configuration."), 400
        if isinstance(error, sqlite3.IntegrityError):
            return jsonify(error="A record with that identifier already exists, or is still in use."), 409
        # Never log the exception or request: either may contain credentials.
        LOG.error("Admin request failed. %s", sqlite_error_detail(error) if isinstance(error, sqlite3.Error)
                  else "Unexpected application error.")
        return jsonify(error=g.get("connection_detail", "Operation failed. Check saved state before retrying; secrets were not logged.")), 500

    def body():
        data = request.get_json()
        if not isinstance(data, dict):
            raise ValueError("Expected object.")
        return data

    @app.get("/")
    def home():
        return send_from_directory(STATIC, "index.html")

    @app.get("/assets/<name>")
    def assets(name):
        if name not in {"admin.js", "admin.css", "theme.js"}:
            abort(404)
        return send_from_directory(STATIC, name)

    @app.get("/health")
    def health():
        return jsonify(status="ok", role="admin")

    @app.get("/api/bootstrap")
    def bootstrap():
        return jsonify(authenticated=bool(request.admin_session), csrf=request.admin_session["csrf"] if request.admin_session else "",
            environment=client.environment, webhook_configured=bool(os.getenv("PLAID_WEBHOOK_URL")),
            local_login=auth_mode in {"local", "both"}, sso_login=auth_mode in {"authentik", "both"},
            direct_fields=DIRECT_FIELDS, direct_sources=DIRECT_SOURCES, direct_tag_fields=DIRECT_TAG_FIELDS,
            direct_required_sources=DIRECT_REQUIRED_SOURCES)

    def issue_session(response, method="local", identity="admin", expires=None, token=None, csrf=None):
        token, csrf = token or secrets.token_urlsafe(32), csrf or secrets.token_urlsafe(32)
        expires = expires or time.time() + 3600
        with db.connect(True) as conn:
            conn.execute("DELETE FROM auth_sessions WHERE expires<?", (time.time(),))
            # Rotate any prior local session when authenticating a new identity.
            conn.execute("DELETE FROM auth_sessions WHERE digest=?", (token_digest(request.cookies.get("connector_admin", "")),))
            conn.execute("INSERT INTO auth_sessions(digest,csrf,expires,auth_method,identity) VALUES (?,?,?,?,?)", (token_digest(token), csrf, expires, method, identity))
        response.set_cookie("connector_admin", token, max_age=max(1, int(expires - time.time())), secure=parsed.scheme == "https", httponly=True, samesite="Lax")
        return response

    if auth_mode in {"authentik", "both"}:
        from service_oidc import Authentik, register_sso
        register_sso(app, db, oidc_client or Authentik(), origin, issue_session)

    @app.post("/api/login")
    def login():
        if auth_mode == "authentik":
            abort(403)
        address = request.remote_addr or "unknown"
        now = time.time()
        with db.connect(True) as conn:
            row = conn.execute("SELECT * FROM login_limits WHERE address=?", (address,)).fetchone()
            if row and row["started"] > now - 900 and row["failures"] >= 5:
                abort(429)
            if not row or row["started"] <= now - 900:
                conn.execute("INSERT OR REPLACE INTO login_limits VALUES (?,?,0)", (address, now))
            conn.execute("UPDATE login_limits SET failures=failures+1 WHERE address=?", (address,))
        password = body().get("password", "")
        if not isinstance(password, str) or len(password) > 1024 or not check_password_hash(password_hash, password):
            abort(401)
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with db.connect(True) as conn:
            conn.execute("DELETE FROM login_limits WHERE address=?", (address,))
        response = issue_session(jsonify(csrf=csrf), token=token, csrf=csrf)
        db.audit("login", "admin")
        return response

    @app.post("/api/logout")
    def logout():
        with db.connect() as conn:
            conn.execute("DELETE FROM auth_sessions WHERE digest=?", (request.admin_session["digest"],))
        response = jsonify(ok=True)
        response.delete_cookie("connector_admin")
        return response

    @app.get("/api/state")
    def state():
        snapshot = db.snapshot()
        export_root = Path(os.getenv("EXPORT_ROOT", "/exports")).resolve()
        for connection in snapshot["connections"]:
            connection["default_export_directory"] = str(export_root / connection["key"])
        return jsonify(snapshot)

    @app.get("/api/runs/<int:run_id>/transactions")
    def pull_run_transactions(run_id):
        if run_id > 2**63 - 1:
            abort(404)
        detail = db.run_transactions(run_id, max(1, request.args.get("page", 1, type=int)))
        if detail is None:
            abort(404)
        return jsonify(detail)

    @app.get("/api/account-results/<int:result_id>/transaction")
    def failed_transaction(result_id):
        detail = db.failed_transaction(result_id) if result_id <= 2**63 - 1 else None
        if detail is None:
            abort(404)
        return jsonify(detail)

    @app.get("/api/jobs/<int:job_id>")
    def job_detail(job_id):
        detail = db.job_detail(job_id, request.args.get("run", type=int))
        if detail is None:
            abort(404)
        return jsonify(detail)

    @app.post("/api/jobs/<int:job_id>/cancel")
    def cancel_job(job_id):
        with db.connect(True) as conn:
            job = conn.execute("SELECT state,cancel_requested FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not job:
                abort(404)
            if job["state"] == "cancelled" or job["cancel_requested"] is not None:
                return jsonify(ok=True)
            if job["state"] not in {"queued", "running"}:
                return jsonify(error="This job has already finished."), 409
            now = time.time()
            state = "cancelled" if job["state"] == "queued" else "running"
            conn.execute("UPDATE jobs SET state=?,cancel_requested=?,again=0 WHERE id=?", (state, now, job_id))
            conn.execute("INSERT INTO audit(at,action,target) VALUES (?,'cancel_job',?)", (now, str(job_id)))
        return jsonify(ok=True)

    @app.post("/api/importer-profiles/check")
    def check_importer_profiles():
        try:
            validate_profile({"importer_profiles": body().get("profiles")})
        except (SyncError, ValueError) as error:
            return jsonify(error=str(error)), 400
        return jsonify(ok=True)

    @app.post("/api/importer-profiles/mock-csv")
    def mock_importer_csv():
        config = body().get("csv")
        try:
            csv = render_mock_importer_csv(config)
        except SyncError as error:
            return jsonify(error=str(error)), 400
        except ValueError:
            return jsonify(error="Invalid CSV date format or delimiter."), 400
        return Response(csv, content_type="text/csv")

    @app.post("/api/profiles")
    def save_profile():
        data = body()
        profile_id = identifier(data["id"])
        name = str(data.get("name", profile_id)).strip()[:120]
        config = data.get("config", {})
        if not isinstance(config, dict):
            raise ValueError("Expected profile settings.")
        renames = data.get("importer_renames", {})
        if not isinstance(renames, dict):
            raise ValueError("Invalid importer profile renames.")
        with db.connect(True) as conn:
            row = conn.execute("SELECT config FROM profiles WHERE id=?", (profile_id,)).fetchone()
            previous = db.decrypt(row["config"]) if row else {}
            try:
                if "notifications" in config:
                    config["notifications"] = merge_notifications(config["notifications"], previous.get("notifications", {}))
                elif "notifications" in previous:
                    config["notifications"] = previous["notifications"]
                validate_profile(config)
            except (SyncError, ValueError) as error:
                return jsonify(error=str(error)), 400
            if row and not config.get("firefly_token"):
                config["firefly_token"] = previous.get("firefly_token", "")
            if "direct_profiles" in previous:
                config.setdefault("direct_profiles", previous["direct_profiles"])
            if previous.get("direct_profiles", {}).keys() - config.get("direct_profiles", {}).keys():
                for bank in conn.execute("SELECT config FROM connections WHERE profile=? AND status!='disconnected'", (profile_id,)):
                    if missing_direct_profiles(config, db.decrypt(bank["config"]).get("accounts", {})):
                        return jsonify(error="Unassign the direct mode profile in Accounts & mappings before removing it."), 409
            if renames:
                old_names = previous.get("importer_profiles", {})
                new_names = config.get("importer_profiles", {})
                if any(old not in old_names or identifier(new) not in new_names for old, new in renames.items()) or len(set(renames.values())) != len(renames):
                    return jsonify(error="The importer profiles changed. Refresh before renaming them."), 409
                updated_banks = []
                for bank in conn.execute("SELECT key,config FROM connections WHERE profile=? AND status!='disconnected'", (profile_id,)):
                    bank_config = db.decrypt(bank["config"])
                    affected = [mapping for mapping in bank_config.get("accounts", {}).values() if mapping.get("importer_profile") in renames]
                    if not affected:
                        continue
                    if conn.execute("SELECT 1 FROM jobs WHERE bank_key=? AND state='running'", (bank["key"],)).fetchone():
                        return jsonify(error="Wait for the running bank job before renaming its importer profile."), 409
                    for mapping in affected:
                        mapping["importer_profile"] = renames[mapping["importer_profile"]]
                    updated_banks.append((db.encrypt(bank_config), bank["key"]))
                conn.executemany("UPDATE connections SET config=? WHERE key=?", updated_banks)
            conn.execute("INSERT INTO profiles VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,config=excluded.config", (profile_id, name, db.encrypt(config)))
        db.audit("save_profile", profile_id)
        return jsonify(ok=True)

    @app.post("/api/profiles/<profile_id>/notifications/test")
    def test_notifications(profile_id):
        settings = db.profile(identifier(profile_id))["config"].get("notifications", {})
        results = send_notifications(settings, "Plaid-Firefly test notification",
                                     "Test message from the Plaid-Firefly connector.")
        if not results:
            return jsonify(error="Save an ntfy or Apprise destination first."), 400
        db.audit("test_notifications", profile_id)
        return jsonify(results=results)

    @app.post("/api/profiles/<profile_id>/firefly-accounts")
    def firefly_accounts(profile_id):
        config = db.profile(identifier(profile_id))["config"]
        if not config.get("firefly_url") or not config.get("firefly_token"):
            return jsonify(error="Save a Firefly URL and API token in this profile first."), 400
        try:
            with requests.Session() as session:
                accounts = Firefly(session, config["firefly_url"], config["firefly_token"]).asset_accounts()
        except SyncError as error:
            return jsonify(error=str(error)), 502
        return jsonify(accounts=accounts)

    @app.post("/api/profiles/<profile_id>/delete")
    def delete_profile(profile_id):
        with db.connect() as conn:
            # Keep disconnected connection history rather than cascade deleting it.
            if conn.execute("SELECT 1 FROM connections WHERE profile=?", (profile_id,)).fetchone():
                raise ValueError("Profiles with connection history cannot be deleted; rename/archive instead.")
            conn.execute("DELETE FROM profiles WHERE id=?", (profile_id,))
        db.audit("delete_profile", profile_id)
        return jsonify(ok=True)

    @app.post("/api/connections/<key>/configure")
    def configure(key):
        connection = db.connection(key)
        if connection["status"] == "disconnected":
            abort(409)
        data = body()
        config = {"accounts": data.get("accounts", {}), "ignore_accounts": data.get("ignore_accounts", [])}
        if data.get("destination"):
            root = Path(os.getenv("EXPORT_ROOT", "/exports")).resolve()
            destination = Path(data["destination"]).resolve()
            if not destination.is_relative_to(root) or destination == root:
                raise ValueError("Export destination must be a subdirectory of EXPORT_ROOT.")
            config["destination"] = str(destination)
        for field in CONNECTION_EXPORT_FIELDS:
            value = data.get(field, connection["config"].get(field))
            if value not in (None, "", {}, []):
                config[field] = value
        try:
            validate_mapping(config, connection["metadata"])
        except ValueError as error:
            return jsonify(error=str(error)), 400
        with db.connect(True) as conn:
            if conn.execute("SELECT 1 FROM jobs WHERE bank_key=? AND state='running'", (key,)).fetchone():
                abort(409)
            current = conn.execute("SELECT config FROM connections WHERE key=?", (key,)).fetchone()
            previous_accounts = db.decrypt(current["config"]).get("accounts", {})
            for account, mapping in config["accounts"].items():
                if "direct_profile" not in mapping and previous_accounts.get(account, {}).get("direct_profile"):
                    mapping["direct_profile"] = previous_accounts[account]["direct_profile"]
                if mapping.get("direct_profile") == "":
                    del mapping["direct_profile"]
            profile = conn.execute("SELECT config FROM profiles WHERE id=?", (connection["profile"],)).fetchone()
            if missing_direct_profiles(db.decrypt(profile["config"]), config["accounts"]):
                return jsonify(error="Select a saved direct mode profile or the built-in mapping."), 400
            conn.execute("UPDATE connections SET config=?,enabled=? WHERE key=?", (db.encrypt(config), int(bool(data.get("enabled", True))), key))
            job = None
            if not data.get("enabled", True):
                conn.execute("UPDATE jobs SET state='cancelled' WHERE bank_key=? AND state='queued'", (key,))
            else:
                job = db.enqueue(key, "configuration", conn)
        db.audit("configure_accounts", key)
        return jsonify(ok=True, job_id=job)

    def connection_rejection(message, status):
        g.connection_detail = message
        return jsonify(error=message), status

    @app.post("/api/connections/<key>/action")
    def connection_action(key):
        data = body()
        action = data.get("action")
        if action in ("sync", "schedule", "replay", "disconnect", "accounts", "balance", "webhook"):
            g.connection_operation = (action, identifier(key))
        connection = db.connection(key)
        if connection["environment"] != client.environment:
            g.connection_detail = "This connection belongs to a different Plaid environment."
            abort(409)
        if connection["status"] == "disconnected":
            g.connection_detail = "This connection is already disconnected."
            if action == "disconnect":
                return jsonify(ok=True, message=g.connection_detail, reference=g.admin_reference)
            abort(409)
        if action == "sync":
            job = db.enqueue(key, "manual")
            if job is None:
                return connection_rejection("Enable this connection before requesting a sync.", 400)
            return jsonify(job_id=job)
        if action == "schedule":
            scheduled = data.get("enabled")
            if type(scheduled) is not bool:
                return connection_rejection("Choose whether to enable scheduled sync for this bank.", 400)
            with db.connect(True) as conn:
                updated = conn.execute("UPDATE connections SET scheduled_sync=? WHERE key=? AND status!='disconnected'",
                                       (int(scheduled), key))
                if not updated.rowcount:
                    return connection_rejection("This connection is already disconnected.", 409)
                conn.execute("INSERT INTO audit(at,action,target) VALUES (?,?,?)",
                             (time.time(), "enable_scheduled_sync" if scheduled else "disable_scheduled_sync", key))
            return jsonify(scheduled_sync=scheduled)
        if action == "replay":
            start = data.get("start_date", "")
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", start) or date.fromisoformat(start) > date.today():
                    raise ValueError
            except (TypeError, ValueError):
                return connection_rejection("Choose a valid recovery start date through today.", 400)
            if db.profile(connection["profile"])["config"].get("dry_run", True):
                return connection_rejection("Set the connector profile to Live before queuing a recovery replay.", 409)
            with db.connect(True) as conn:
                if conn.execute("SELECT 1 FROM jobs WHERE bank_key=? AND state IN ('queued','running')", (key,)).fetchone():
                    return connection_rejection("Wait for this bank’s active job before queuing a recovery replay.", 409)
                job = db.enqueue(key, "replay_from_" + start, conn)
                if job is None:
                    return connection_rejection("Enable this connection before queuing a recovery replay.", 409)
            db.audit("replay", key)
            return jsonify(job_id=job)
        if action == "disconnect":
            LOG.info("Admin request %s: disconnect requested.", g.admin_reference)
            # Do not revoke a token while the worker is using it.
            g.connection_detail = "Could not pause the connection before contacting Plaid."
            with db.connect(True) as conn:
                running = conn.execute("SELECT id FROM jobs WHERE bank_key=? AND state='running'", (key,)).fetchone()
                if running:
                    g.connection_detail = (f"Disconnect is blocked by running job {running['id']}. "
                                           "Wait for it to finish or cancel it in Activity & results, then try again.")
                    return jsonify(error=g.connection_detail), 409
                conn.execute("UPDATE connections SET enabled=0 WHERE key=?", (key,))
                conn.execute("UPDATE jobs SET state='cancelled' WHERE bank_key=? AND state='queued'", (key,))
            g.connection_detail = "Imports are paused. Plaid revocation could not be confirmed. Try Disconnect again."
            try:
                client.call("/item/remove", {"access_token": connection["access_token"]}, timeout=30)
            except PlaidFailure as error:
                g.connection_detail = ("Imports are paused. Plaid revocation could not be confirmed "
                                       f"{plaid_failure_reference(error)} Try Disconnect again.")
                return jsonify(error=g.connection_detail, paused=True), 502
            except (OSError, ValueError):
                g.connection_detail = "Imports are paused. Check the Plaid credentials in server settings, then try Disconnect again."
                return jsonify(error=g.connection_detail, paused=True), 500
            g.connection_detail = "Plaid accepted the disconnect, but the local update failed. Refresh to check the connection."
            with db.connect() as conn:
                conn.execute("UPDATE connections SET status='disconnected',token='',enabled=0 WHERE key=?", (key,))
                conn.execute("UPDATE batches SET state='cancelled' WHERE bank_key=? AND state='pending'", (key,))
            g.connection_detail = "Disconnected in Plaid. Connection history was retained."
            return jsonify(ok=True, message=g.connection_detail, reference=g.admin_reference)
        elif action in {"accounts", "balance", "webhook"}:
            if action == "webhook":
                url = webhook_url()
                client.call("/item/webhook/update", {"access_token": connection["access_token"], "webhook": url})
            else:
                endpoint = "/accounts/balance/get" if action == "balance" else "/accounts/get"
                payload = {"access_token": connection["access_token"]}
                if action == "balance":
                    from datetime import datetime, timezone, timedelta
                    payload["options"] = {"min_last_updated_datetime": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()}
                metadata = account_metadata(client.call(endpoint, payload))
                with db.connect() as conn:
                    conn.execute("UPDATE connections SET metadata=? WHERE key=?", (db.encrypt(metadata), key))
        else:
            raise ValueError("Unknown action.")
        db.audit(action, key)
        return jsonify(ok=True)

    def webhook_url():
        url = os.getenv("PLAID_WEBHOOK_URL", "")
        if urlsplit(url).scheme != "https" or not urlsplit(url).hostname:
            raise ValueError("Configure PLAID_WEBHOOK_URL as a public HTTPS receiver URL.")
        return url

    @app.post("/api/link/start")
    def link_start():
        g.preparing_link = True
        from werkzeug.exceptions import BadRequest
        try:
            data = body()
        except (ValueError, BadRequest):
            raise LinkPreparationError("LINK_INPUT_INVALID", "Prepare Link requires a JSON object. Reload the dashboard and try again.") from None
        try:
            profile_id = identifier(data.get("profile"))
        except ValueError:
            raise LinkPreparationError("LINK_PROFILE_INVALID", "Select a saved connector profile before preparing Link.") from None
        try:
            key = identifier(data.get("key"))
        except ValueError:
            raise LinkPreparationError("LINK_BANK_KEY_INVALID", "Use 1–80 letters, digits, underscores or hyphens for the bank key.") from None
        with db.connect() as conn:
            if not conn.execute("SELECT 1 FROM profiles WHERE id=?", (profile_id,)).fetchone():
                raise LinkPreparationError("LINK_PROFILE_MISSING", "The selected profile no longer exists. Refresh and select a saved profile.")
        update = bool(data.get("update"))
        countries = data.get("countries", ["CA", "US"])
        if not isinstance(countries, list) or not countries or any(country not in ("US", "CA") for country in countries):
            raise LinkPreparationError("LINK_COUNTRY_INVALID", "Select Canada, the United States, or both.")
        try:
            days = int(data.get("days", 90))
        except (TypeError, ValueError, OverflowError):
            days = 0
        if not 1 <= days <= 730:
            raise LinkPreparationError("LINK_HISTORY_INVALID", "Enter a transaction history length from 1 to 730 days.")
        existing = None
        try:
            existing = db.connection(key)
        except ValueError:
            pass
        if update:
            if not existing or existing["profile"] != profile_id or existing["environment"] != client.environment or existing["status"] == "disconnected":
                raise LinkPreparationError("LINK_RENEWAL_UNAVAILABLE",
                                           "To renew access, select Renew authorization on a linked bank in this profile.")
        elif existing:
            message = ("That bank key belongs to a disconnected record. Enter a new bank key to link the bank again."
                       if existing["status"] == "disconnected" else
                       "That bank key is already in use. Enter a unique key, or use Renew authorization on the existing bank.")
            raise LinkPreparationError("LINK_BANK_KEY_IN_USE", message)
        now = time.time()
        try:
            receiver_url = webhook_url()
        except ValueError:
            raise LinkPreparationError("LINK_WEBHOOK_REQUIRED", "Configure PLAID_WEBHOOK_URL with the public HTTPS webhook URL.") from None
        session_id = secrets.token_urlsafe(24)
        with db.connect(True) as conn:
            # One open Link session per profile avoids racing duplicate exchanges.
            conn.execute("UPDATE link_sessions SET state='expired',completed=?,token='' WHERE expires<? AND state IN ('creating','ready','retry','exchanging')", (now, now))
            if conn.execute("SELECT 1 FROM link_sessions WHERE profile=? AND state IN ('creating','ready','exchanging') AND expires>?", (profile_id, now)).fetchone():
                raise LinkPreparationError("LINK_SESSION_OPEN",
                                           "This profile already has a Link session in progress. Close it in the original tab or wait for it to expire.")
            conn.execute("INSERT INTO link_sessions(id,profile,bank_key,mode,state,created,expires,token,allow_duplicate) VALUES (?,?,?,?,?,?,?,?,?)",
                (session_id, profile_id, key, "update" if update else "new", "creating", now, now + (1800 if update else 14400), "", int(bool(data.get("allow_duplicate")))))
        payload = {"user": {"client_user_id": profile_id}, "client_name": "Firefly Connector",
            "language": "en", "country_codes": countries, "products": [] if update else ["transactions"], "webhook": receiver_url}
        if update:
            payload["access_token"] = existing["access_token"]
        else:
            payload["transactions"] = {"days_requested": days}
        for variable, field in (("PLAID_REDIRECT_URI", "redirect_uri"), ("PLAID_LINK_CUSTOMIZATION_NAME", "link_customization_name")):
            if os.getenv(variable):
                payload[field] = os.environ[variable]
        try:
            result = client.call("/link/token/create", payload)
        except Exception as error:
            configuration_error = isinstance(error, (ValueError, OSError))
            code = (plaid_error_code(error) if isinstance(error, PlaidFailure)
                    else "LINK_PLAID_CONFIGURATION" if configuration_error else "LINK_PREPARATION_FAILED")
            with db.connect() as conn:
                conn.execute("UPDATE link_sessions SET state='failed',completed=?,token='',error_code=? WHERE id=?",
                             (time.time(), code, session_id))
            if configuration_error:
                raise LinkPreparationError(code, "Could not read the server’s Plaid configuration. Check the credentials for the selected environment.",
                                           500 if isinstance(error, OSError) else 400) from None
            raise
        with db.connect() as conn:
            conn.execute("UPDATE link_sessions SET state='ready',token=? WHERE id=?", (db.encrypt(result["link_token"]), session_id))
        return jsonify(id=session_id, link_token=result["link_token"], profile=profile_id, key=key)

    @app.post("/api/link/<session_id>/finish")
    def link_finish(session_id):
        data = body()
        with db.connect(True) as conn:
            row = conn.execute("SELECT * FROM link_sessions WHERE id=?", (session_id,)).fetchone()
            if not row or row["expires"] < time.time():
                abort(410)
            row = dict(row)
            if row["state"] == "success":
                return jsonify(ok=True, key=row["bank_key"])
            if row["state"] not in {"ready", "retry"}:
                abort(409)
            conn.execute("UPDATE link_sessions SET state='exchanging' WHERE id=?", (session_id,))
        try:
            if row["mode"] == "new":
                institution = data.get("institution") or {}
                institution_id = institution.get("institution_id")
                with db.connect() as conn:
                    duplicate = conn.execute("SELECT key FROM connections WHERE profile=? AND environment=? AND institution_id=? AND status!='disconnected'", (row["profile"], client.environment, institution_id)).fetchone()
                if duplicate and not row["allow_duplicate"]:
                    raise ValueError("Institution already linked. Use update or explicitly confirm separate login.")
                # Re-exchanging the same public token recovers an uncertain response.
                result = client.call("/item/public_token/exchange", {"public_token": data["public_token"]})
                with db.connect(True) as conn:
                    conn.execute("INSERT INTO connections(key,profile,environment,item_id,institution_id,institution_name,token,config,metadata,created) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (row["bank_key"], row["profile"], client.environment, result["item_id"], institution_id,
                         str(institution.get("name") or "Bank")[:160], db.encrypt(result["access_token"]), db.encrypt({"accounts": {}, "ignore_accounts": []}), db.encrypt([]), time.time()))
                    conn.execute("UPDATE link_sessions SET state='success',completed=?,token='',link_session_id=? WHERE id=?", (time.time(), str(data.get("link_session_id", ""))[:200], session_id))
                    db.enqueue(row["bank_key"], "initial_link", conn)
            else:
                with db.connect(True) as conn:
                    conn.execute("UPDATE connections SET status='linked' WHERE key=?", (row["bank_key"],))
                    conn.execute("UPDATE link_sessions SET state='success',completed=?,token='',link_session_id=? WHERE id=?", (time.time(), str(data.get("link_session_id", ""))[:200], session_id))
                    db.enqueue(row["bank_key"], "reauthorization", conn)
        except Exception:
            with db.connect() as conn:
                conn.execute("UPDATE link_sessions SET state='retry' WHERE id=? AND state!='success'", (session_id,))
            raise
        db.audit("link_" + row["mode"], row["bank_key"])
        return jsonify(ok=True, key=row["bank_key"])

    @app.post("/api/link/<session_id>/event")
    def link_event(session_id):
        data = body()
        terminal = data.get("event") == "EXIT"
        with db.connect() as conn:
            conn.execute("UPDATE link_sessions SET link_session_id=?,error_code=?,state=CASE WHEN ? AND state IN ('creating','ready','retry') THEN 'closed' ELSE state END,completed=CASE WHEN ? THEN ? ELSE completed END,token=CASE WHEN ? THEN '' ELSE token END WHERE id=?",
                (str(data.get("link_session_id", ""))[:200], str(data.get("error_code", ""))[:100], terminal, terminal, time.time(), terminal, session_id))
        return jsonify(ok=True)

    @app.post("/api/recover")
    def recover():
        with db.connect(True) as conn:
            keys = [r[0] for r in conn.execute("SELECT key FROM connections WHERE enabled=1 AND status!='disconnected' AND environment=?", (client.environment,))]
            jobs = [db.enqueue(key, "manual_recovery", conn) for key in keys]
        db.audit("recovery_sync", str(len(keys)))
        return jsonify(queued=len(keys), job_ids=jobs)

    @app.post("/api/export")
    def export():
        data = body()
        profile_id = identifier(data["profile"])
        profile = db.profile(profile_id)
        with db.connect() as conn:
            keys = [r[0] for r in conn.execute("SELECT key FROM connections WHERE profile=? AND environment=? AND status!='disconnected'", (profile_id, client.environment))]
        items = []
        for key in keys:
            c = db.connection(key)
            items.append({"key": key, "access_token": c["access_token"], "item_id": c["item_id"],
                "institution_id": c["institution_id"], "institution_name": c["institution_name"],
                "accounts_metadata": c["metadata"], **c["config"]})
        db.audit("sensitive_export", profile_id)
        document = dict(format="plaid-firefly-link", version=1, environment=client.environment, profile=profile_id, items=items)
        for field in ("importer_profiles", "direct_profiles"):
            if definitions := profile["config"].get(field):
                document[field] = definitions
        if data.get("encrypted", True):
            from service_migrate import encrypt_export
            document = encrypt_export(document, data.get("password", ""))
        return jsonify(document)

    @app.post("/api/import")
    def import_configuration():
        # JSON/password-encrypted JSON and legacy env migration share one server
        # implementation; no browser token export is needed for normal operation.
        from service_migrate import import_document
        data = body()
        result = import_document(db, data, client.environment)
        db.audit("import_configuration", str(result))
        return jsonify(imported=result)

    @app.post("/api/import/preview")
    def preview_import_configuration():
        from service_migrate import import_document
        return jsonify(import_document(db, body(), client.environment, preview=True))

    @app.post("/api/reconciliation")
    def reconcile():
        data = body()
        ext_id = data.get("external_id", "")
        # Acknowledgement is not an automatic financial correction.
        with db.connect() as conn:
            conn.execute("UPDATE ledger SET status='review_acknowledged' WHERE external_id=? AND status IN ('review_modified','review_removed')", (ext_id,))
        db.audit("acknowledge_reconciliation", str(ext_id)[:250])
        return jsonify(ok=True)

    @app.post("/api/settings")
    def save_settings():
        try:
            settings = db.update_settings(body())
        except ValueError as error:
            return jsonify(error=str(error)), 400
        return jsonify(settings=settings)

    @app.post("/api/maintenance")
    def maintenance():
        data = body()
        if "clear_history" in data:
            if data["clear_history"] is not True or "history_days" in data:
                raise ValueError("Select either clear transaction history or a retention period.")
            inactive_runs = """SELECT runs.id FROM runs LEFT JOIN jobs
                ON jobs.id=runs.job_id AND jobs.state='running' AND jobs.attempts=runs.attempt
                WHERE runs.finished IS NOT NULL OR jobs.id IS NULL"""
            with db.connect(True) as conn:
                conn.execute(f"DELETE FROM account_runs WHERE run_id IN ({inactive_runs})")
                conn.execute(f"DELETE FROM runs WHERE id IN ({inactive_runs})")
                # A running or queued replay uses its batch as a checkpoint even after delivery.
                conn.execute("""DELETE FROM batches WHERE state IN ('delivered','cancelled')
                    AND NOT EXISTS (SELECT 1 FROM jobs WHERE jobs.id=batches.replay_job_id
                        AND jobs.state IN ('queued','running'))""")
                conn.execute("""DELETE FROM jobs WHERE state IN ('done','failed','cancelled')
                    AND NOT EXISTS (SELECT 1 FROM batches WHERE replay_job_id=jobs.id)""")
                conn.execute("INSERT INTO audit(at,action,target) VALUES (?,'clear_transaction_history','history')",
                             (time.time(),))
            return jsonify(ok=True)
        with db.connect(True) as conn:
            days = int(data.get("history_days", db.settings(conn)["history_days"]))
            if not 7 <= days <= 3650:
                raise ValueError("Retention must be 7–3650 days.")
            before = time.time() - days * 86400
            conn.execute("DELETE FROM account_runs WHERE run_id IN (SELECT id FROM runs WHERE finished<?)", (before,))
            conn.execute("DELETE FROM runs WHERE finished<?", (before,))
            conn.execute("DELETE FROM link_sessions WHERE expires<?", (before,))
            conn.execute("DELETE FROM receipts WHERE received<?", (before,))
            conn.execute("DELETE FROM audit WHERE at<?", (before,))
            conn.execute("DELETE FROM batches WHERE state IN ('delivered','cancelled') AND created<?", (before,))
        db.audit("prune_history", str(days))
        return jsonify(ok=True)

    @app.post("/api/database/export")
    def export_database():
        import tempfile
        from flask import send_file
        from service_backup import sqlite_snapshot
        directory = tempfile.TemporaryDirectory()
        try:
            path = sqlite_snapshot(db, Path(directory.name) / "connector.sqlite")
            response = send_file(path, as_attachment=True, download_name="connector.sqlite", mimetype="application/vnd.sqlite3")
            response.direct_passthrough = False
            response.call_on_close(directory.cleanup)
            db.audit("export_sqlite", "database")
            return response
        except Exception:
            directory.cleanup()
            raise

    @app.post("/api/recovery/export")
    def export_recovery():
        from service_backup import export_bundle
        data = body()
        result = export_bundle(db, client.environment, data.get("password", ""), data.get("kind", "config"))
        db.audit("export_recovery", str(data.get("kind", "config")))
        return jsonify(result)

    @app.post("/api/recovery/import")
    def import_recovery():
        from service_backup import import_bundle
        data = body()
        document = data["document"]
        if isinstance(document, str):
            document = json.loads(document)
        return jsonify(import_bundle(db, document, data.get("password", ""), client.environment))

    return app


class WebhookVerifier:
    def __init__(self, client):
        self.client, self.keys, self.lock = client, {}, threading.Lock()

    def verify(self, raw, token):
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "ES256" or not isinstance(header.get("kid"), str) or len(header["kid"]) > 200:
            raise ValueError("Invalid signing header.")
        kid, now = header["kid"], time.time()
        with self.lock:
            cached = self.keys.get(kid)
        if not cached or cached[1] <= now:
            # Network I/O outside the cache lock prevents concurrent cache misses
            # from serializing several 5s requests past the webhook deadline.
            key = self.client.call("/webhook_verification_key/get", {"key_id": kid}, timeout=5)["key"]
            if key.get("alg") != "ES256" or key.get("kid") != kid or (key.get("expired_at") is not None and key["expired_at"] <= now):
                raise ValueError("Invalid/expired signing key.")
            with self.lock:
                if len(self.keys) >= 64:
                    self.keys.clear()
                self.keys[kid] = (key, min(now + 60, key.get("expired_at") or now + 60))
        else:
            key = cached[0]
        claims = jwt.decode(token, jwt.PyJWK.from_dict(key).key, algorithms=["ES256"], options={"require": ["iat", "request_body_sha256"], "verify_aud": False}, leeway=30)
        issued = claims["iat"]
        if not isinstance(issued, (int, float)) or not now - 300 <= issued <= now + 30:
            raise ValueError("Invalid webhook age.")
        claimed = claims["request_body_sha256"]
        if not isinstance(claimed, str) or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), claimed):
            raise ValueError("Body hash mismatch.")


def create_webhook(database=None, plaid=None):
    db = database or Database()
    client = plaid or PlaidClient(database=db)
    verifier, slots = WebhookVerifier(client), threading.BoundedSemaphore(4)
    app = Flask("connector-webhook", static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 65536
    rate_lock, timestamps = threading.Lock(), []

    @app.route("/webhooks/plaid", methods=["POST"], provide_automatic_options=False)
    def receive():
        now = time.time()
        with rate_lock:
            timestamps[:] = [t for t in timestamps if t > now - 60]
            if len(timestamps) >= 120:
                return "", 429
            timestamps.append(now)
        if not slots.acquire(blocking=False):
            return "", 503
        try:
            raw = request.get_data()
            token = request.headers.get("Plaid-Verification", "")
            if not token or len(token) > 8192:
                return "", 401
            try:
                verifier.verify(raw, token)
            except (jwt.PyJWTError, ValueError, KeyError, TypeError):
                return "", 401
            data = json.loads(raw)
            if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ("webhook_type", "webhook_code", "item_id")):
                return "", 400
            if data.get("environment", client.environment) != client.environment:
                return "", 400
            # Identical event bodies can represent genuinely different updates.
            # Dedup the signed delivery, not the body alone across all time.
            digest = hashlib.sha256(token.encode() + raw).hexdigest()
            with db.connect(True, timeout=2) as conn:
                # Dedup on signed bytes; jobs additionally coalesce by Item.
                if conn.execute("SELECT 1 FROM receipts WHERE digest=?", (digest,)).fetchone():
                    return "", 200
                connection = conn.execute("SELECT key,enabled,status FROM connections WHERE item_id=? AND environment=?", (data["item_id"], client.environment)).fetchone()
                event_type, code = data["webhook_type"], data["webhook_code"]
                supported = (event_type == "TRANSACTIONS" and code == "SYNC_UPDATES_AVAILABLE") or (event_type == "ITEM" and code in {"ERROR", "PENDING_DISCONNECT", "PENDING_EXPIRATION", "LOGIN_REPAIRED", "USER_PERMISSION_REVOKED", "USER_ACCOUNT_REVOKED"})
                outcome = "unknown_item" if not connection else "disconnected" if connection["status"] == "disconnected" else "ignored"
                if connection and connection["enabled"] and connection["status"] != "disconnected" and supported:
                    db.enqueue(connection["key"], "webhook_" + code, conn)
                    outcome = "queued"
                conn.execute("INSERT INTO receipts VALUES (?,?,?,?,?,?)", (digest, now, data["item_id"], event_type[:80], code[:100], outcome))
            return "", 200
        except PlaidFailure:
            LOG.warning("Webhook temporarily unavailable because Plaid verification failed upstream.")
            return "", 503
        except sqlite3.Error as error:
            LOG.error("Webhook could not persist the delivery. %s", sqlite_error_detail(error))
            return "", 503
        except (ValueError, UnicodeError):
            return "", 400
        finally:
            slots.release()

    @app.errorhandler(Exception)
    def webhook_error(error):
        from werkzeug.exceptions import HTTPException
        if isinstance(error, HTTPException):
            return "", error.code
        LOG.error("Webhook request failed unexpectedly.")
        return "", 503

    return app
