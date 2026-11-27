"""Windows localhost administration tool for Plaid Link. No third-party packages.

Run from the repository root: python tools/plaid_link_server.py
Keys come from process environment or .env; never from the browser.
"""
import ctypes
import json
import os
import re
import secrets
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
HOSTS = {"sandbox": "https://sandbox.plaid.com", "production": "https://production.plaid.com"}


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def load_settings():
    # Read only simple KEY=value entries; do not execute shell syntax.
    settings = {}
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.strip().startswith("#"):
                settings[key.strip()] = value.strip().strip("\"'")
    settings.update(os.environ)
    return settings


def protect(data: bytes, decrypt=False) -> bytes:
    """Use Windows user-scoped DPAPI; encrypted files require the same OS user."""
    if os.name != "nt":
        raise RuntimeError("This local tool requires Windows for DPAPI encrypted storage.")
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    target = Blob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        ok = crypt32.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target))
    else:
        ok = crypt32.CryptProtectData(ctypes.byref(source), "Plaid Link vault", None, None, None, 1, ctypes.byref(target))
    if not ok:
        raise OSError("Windows could not protect/unprotect the Plaid vault.")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        kernel32.LocalFree(ctypes.cast(target.data, ctypes.c_void_p))


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
        raise ValueError("Profile and bank keys must use 1–80 letters, digits, underscores or hyphens.")
    return value


class PlaidError(Exception):
    def __init__(self, code, request_id=""):
        self.code, self.request_id = code, request_id
        super().__init__(f"Plaid: {code}. Request ID: {request_id or 'unavailable'}")


class App:
    def __init__(self, settings, vault_path=None):
        self.settings = settings
        self.environment = settings.get("PLAID_ENV", "sandbox")
        if self.environment not in HOSTS:
            raise ValueError("PLAID_ENV must be sandbox or production.")
        self.vault_path = vault_path or ROOT / "config" / "plaid-link.vault"
        self.state = json.loads(protect(self.vault_path.read_bytes(), True)) if self.vault_path.exists() else {"connections": []}
        self.sessions = {}
        self.lock = threading.RLock()

    def save(self):
        self.vault_path.parent.mkdir(parents=True, exist_ok=True)
        data = protect(json.dumps(self.state).encode())
        temporary = self.vault_path.with_suffix(".tmp")
        temporary.write_bytes(data)
        temporary.replace(self.vault_path)

    def plaid(self, endpoint, payload):
        client_id, secret = (self.settings.get(key, "") for key in ("PLAID_CLIENT_ID", "PLAID_SECRET"))
        if not client_id or not secret or client_id == "replace-me" or secret == "replace-me":
            raise ValueError("Set PLAID_CLIENT_ID and PLAID_SECRET in .env or the server environment, then restart.")
        request = Request(HOSTS[self.environment] + endpoint,
                          data=json.dumps({**payload, "client_id": client_id, "secret": secret}).encode(),
                          headers={"Content-Type": "application/json", "Plaid-Version": "2020-09-14"})
        try:
            with urlopen(request, timeout=60) as response:
                return json.load(response)
        except HTTPError as error:
            try:
                body = json.load(error)
            except (ValueError, UnicodeError):
                body = {}
            raise PlaidError(body.get("error_code", "HTTP_ERROR"), body.get("request_id", "")) from None
        except (URLError, TimeoutError):
            raise ValueError("Could not reach Plaid. Retry when connectivity is restored.") from None

    def connections(self, profile):
        return [c for c in self.state["connections"] if c["profile"] == profile and c["environment"] == self.environment]

    def connection(self, profile, key):
        return next((c for c in self.connections(profile) if c["key"] == key), None)

    @staticmethod
    def public(connection):
        return {k: v for k, v in connection.items() if k != "access_token"}

    def accounts(self, connection):
        data = self.plaid("/accounts/get", {"access_token": connection["access_token"]})
        connection["accounts_metadata"] = [{k: a.get(k) for k in
            ("account_id", "name", "mask", "type", "subtype", "balances")} for a in data["accounts"]]
        self.save()

    def dispatch(self, route, body):
        with self.lock:
            profile = identifier(body.get("profile"))
            if route == "/api/connections":
                return {"connections": [self.public(c) for c in self.connections(profile)]}
            if route == "/api/export-json":
                # Explicit administrator export: contains secrets for the local
                # configurator, unlike normal connection/API responses.
                connections = self.connections(profile)
                if not connections:
                    raise ValueError("No connections to export for this profile.")
                return {"format": "plaid-firefly-link", "version": 1,
                        "profile": profile, "environment": self.environment,
                        "items": [{k: c[k] for k in ("key", "item_id", "institution_id",
                            "institution_name", "access_token", "accounts", "ignore_accounts", "accounts_metadata") if k in c}
                            for c in connections]}
            if route == "/api/session":
                key = identifier(body.get("key"))
                existing = self.connection(profile, key)
                if any(c["key"] == key and c["profile"] != profile and c["environment"] == self.environment
                       for c in self.state["connections"]):
                    raise ValueError("Bank keys must be unique across profiles sharing the worker database.")
                if existing and not body.get("update"):
                    raise ValueError("This bank key already exists. Choose reconnect/update or a different key.")
                if body.get("update") and not existing:
                    raise ValueError("No existing connection for this profile and bank key.")
                countries = body.get("countries", ["CA", "US"])
                if not isinstance(countries, list) or not countries or not set(countries) <= {"US", "CA"}:
                    raise ValueError("This tool supports US and Canadian banks only.")
                days = int(body.get("days", 90))
                if not 1 <= days <= 730:
                    raise ValueError("History must be between 1 and 730 days.")
                payload = {"user": {"client_user_id": profile}, "client_name": "Firefly Bank Importer",
                           "language": "en", "country_codes": countries, "products": [] if existing else ["transactions"]}
                if existing:
                    payload["access_token"] = existing["access_token"]
                else:
                    payload["transactions"] = {"days_requested": days}
                for setting, field in (("PLAID_REDIRECT_URI", "redirect_uri"),
                                       ("PLAID_LINK_CUSTOMIZATION_NAME", "link_customization_name")):
                    if self.settings.get(setting):
                        payload[field] = self.settings[setting]
                result = self.plaid("/link/token/create", payload)
                session_id = secrets.token_urlsafe(24)
                self.sessions = {k: v for k, v in self.sessions.items() if v["expires"] > time.time()}
                self.sessions[session_id] = {"profile": profile, "key": key, "update": bool(existing),
                    "expires": time.time() + (1800 if existing else 14400), "completed": False}
                return {"session_id": session_id, "link_token": result["link_token"], "expiration": result.get("expiration")}
            if route in ("/api/exchange", "/api/event"):
                session = self.sessions.get(body.get("session_id"))
                if not session or session["profile"] != profile or session["expires"] < time.time():
                    raise ValueError("Link session expired. Prepare a new session.")
                if route == "/api/event":
                    # Retain diagnostic IDs only; never persist raw event/token payloads.
                    self.state["last_link_event"] = {"profile": profile, "event": str(body.get("event", ""))[:80],
                        "link_session_id": str(body.get("link_session_id", ""))[:200],
                        "error_code": str(body.get("error_code", ""))[:100]}
                    self.save()
                    return {"ok": True}
                if session["completed"]:
                    connection = self.connection(profile, session["key"])
                    self.save()
                    return {"connection": self.public(connection)}
                metadata = body.get("metadata") or {}
                institution = metadata.get("institution") or {}
                connection = self.connection(profile, session["key"])
                if connection and not session["update"] and not session.get("exchanged"):
                    raise ValueError("This bank key was saved by another session. Load existing connections.")
                if not session["update"] and not session.get("exchanged"):
                    institution_id = institution.get("institution_id")
                    if institution_id and any(c.get("institution_id") == institution_id for c in self.connections(profile)):
                        raise ValueError("This institution is already linked for this profile. Reconnect the existing bank instead.")
                    if not body.get("public_token"):
                        raise ValueError("Missing public token. Prepare a new session.")
                    result = self.plaid("/item/public_token/exchange", {"public_token": body["public_token"]})
                    connection = {"profile": profile, "key": session["key"], "environment": self.environment,
                        "item_id": result["item_id"], "access_token": result["access_token"],
                        "institution_id": institution_id, "institution_name": institution.get("name", "Bank"),
                        "accounts": {}, "accounts_metadata": []}
                    self.state["connections"].append(connection)
                    session["exchanged"] = True
                connection["link_session_id"] = metadata.get("link_session_id")
                self.save()  # Save the exchange BEFORE any product fetch can fail.
                session["completed"] = True
                try:
                    self.accounts(connection)
                    warning = ""
                except (PlaidError, ValueError):
                    warning = "Connection saved. Account retrieval is not ready; use Refresh accounts to retry."
                return {"connection": self.public(connection), "warning": warning}
            key = identifier(body.get("key"))
            connection = self.connection(profile, key)
            if not connection:
                raise ValueError("Connection not found for this profile and environment.")
            if route == "/api/refresh":
                self.accounts(connection)
                return {"connection": self.public(connection)}
            if route == "/api/remove":
                self.plaid("/item/remove", {"access_token": connection["access_token"]})
                self.state["connections"].remove(connection)
                self.save()
                return {"ok": True}
            if route == "/api/export":
                mappings, ignored = {}, []
                provided = body.get("accounts", {})
                known = {a["account_id"] for a in connection["accounts_metadata"]}
                if not known or set(provided) != known:
                    raise ValueError("Refresh accounts and map or ignore every account before exporting.")
                for account_id, mapping in provided.items():
                    if mapping.get("ignore"):
                        ignored.append(account_id)
                        continue
                    account_number = int(mapping.get("firefly_account_id", 0))
                    currency = str(mapping.get("currency", "")).upper()
                    if account_number <= 0 or not re.fullmatch(r"[A-Z]{3}", currency):
                        raise ValueError("Each included account needs a positive Firefly ID and a three-letter currency.")
                    mappings[account_id] = {"firefly_account_id": account_number, "currency": currency}
                    if mapping.get("importer_profile"):
                        mappings[account_id]["importer_profile"] = identifier(mapping["importer_profile"])
                if not mappings:
                    raise ValueError("Include at least one account.")
                connection["accounts"], connection["ignore_accounts"] = mappings, ignored
                self.save()
                items = [{k: c[k] for k in ("key", "access_token", "accounts", "ignore_accounts") if k in c}
                         for c in self.connections(profile) if c.get("accounts")]
                # Explicit local export for the existing environment-based worker. Never sent to browser.
                path = ROOT / "config" / f"plaid-link-{profile}-{self.environment}.env"
                temporary = path.with_suffix(".tmp")
                temporary.write_text("PLAID_ENV=" + self.environment + "\nPLAID_ITEMS_JSON=" + json.dumps({"items": items}, separators=(",", ":")) + "\n", encoding="utf-8")
                temporary.replace(path)
                return {"path": str(path), "items": len(items)}
            raise ValueError("Unknown endpoint.")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass  # OAuth query strings and request bodies must never be logged.

    def send_data(self, status, body, content_type="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if getattr(self, "set_cookie", False):
            self.send_header("Set-Cookie", f"plaid_admin={self.server.cookie}; HttpOnly; SameSite=Strict; Path=/")
        self.end_headers()
        self.wfile.write(body)

    def host_ok(self):
        return self.headers.get("Host") == self.server.authority

    def do_GET(self):
        if not self.host_ok():
            self.send_data(403, {"error": "Invalid host."})
            return
        if urlsplit(self.path).path in ("/", "/plaid-link.html"):
            self.set_cookie = True
            self.send_data(200, (ROOT / "tools" / "plaid-link.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/config":
            self.send_data(200, {"environment": self.server.app.environment,
                "redirect_uri": self.server.app.settings.get("PLAID_REDIRECT_URI", ""),
                "customization": self.server.app.settings.get("PLAID_LINK_CUSTOMIZATION_NAME", "default"),
                "csrf": self.server.csrf})
        else:
            self.send_data(404, {"error": "Not found."})

    def do_POST(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            if (not self.host_ok() or self.headers.get("Origin") != "http://" + self.server.authority
                    or not cookie.get("plaid_admin") or not secrets.compare_digest(cookie["plaid_admin"].value, self.server.cookie)
                    or not secrets.compare_digest(self.headers.get("X-CSRF-Token", ""), self.server.csrf)):
                self.send_data(403, {"error": "Open the page from this server and retry."})
                return
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536:
                raise ValueError("Invalid request size.")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("Expected a JSON object.")
            result = self.server.app.dispatch(self.path, body)
            self.send_data(200, result)
        except PlaidError as error:
            self.send_data(502, {"error": str(error), "error_code": error.code, "request_id": error.request_id})
        except (ValueError, TypeError, KeyError):
            self.send_data(400, {"error": "Request could not be completed. Check profile/key, account mappings, server credentials and Link session. Existing institutions must use reconnect."})
        except Exception:
            self.send_data(500, {"error": "Local storage or processing failed. Do not relink; restart and check saved connections first."})


def main():
    if os.name != "nt":
        raise SystemExit("This local administration tool requires Windows DPAPI.")
    settings = load_settings()
    port = int(settings.get("PLAID_LINK_PORT", "8766"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.app = App(settings)
    server.authority = f"localhost:{port}"
    server.cookie, server.csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    print(f"Open http://{server.authority}/plaid-link.html ({server.app.environment}). Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
