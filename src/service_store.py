"""Persistent service state. Shares the worker's existing cursor/ledger database."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path

from cryptography.fernet import Fernet
from export_format import cursor_hash
from plaid_firefly import Store


class DatabaseKeyError(ValueError):
    """The configured SQLite encryption key is missing or malformed."""


def sqlite_error_detail(error):
    # Extended SQLite codes retain the primary code in the low byte.
    code = getattr(error, "sqlite_errorcode", 0) & 0xff
    if code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM):
        return "Cannot open or write SQLite. Check STATE_DB, the mounted volume, and write permissions."
    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return "SQLite file is corrupt or invalid. Check the mounted file and backup."
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return "SQLite is busy or locked. Check other processes using the database."
    if code in (sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL):
        return "SQLite storage I/O failed. Check the volume and available disk space."
    return "SQLite operation failed. Check the database path, permissions and integrity."


def setting(name, default=""):
    path = os.getenv(name + "_FILE")
    return Path(path).read_text(encoding="utf-8").strip() if path else os.getenv(name, default)


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
        raise ValueError("Use 1–80 letters, digits, underscores or hyphens for IDs.")
    return value


class Database:
    def __init__(self, path=None, key=None):
        self.path = str(path or os.getenv("STATE_DB", "/config/state.sqlite"))
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.key = (key or setting("CONNECTOR_KEY")).encode()
        if not self.key:
            raise DatabaseKeyError("CONNECTOR_KEY_FILE (or CONNECTOR_KEY) is required. Use the init command.")
        try:
            self.cipher = Fernet(self.key)
        except ValueError:
            raise DatabaseKeyError("The configured SQLite encryption key is invalid. Check the connector key secret.") from None
        with Store(self.path):
            pass
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS service_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS profiles (id TEXT PRIMARY KEY, name TEXT NOT NULL, config TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS connections (
                    key TEXT PRIMARY KEY, profile TEXT NOT NULL REFERENCES profiles(id),
                    environment TEXT NOT NULL, item_id TEXT NOT NULL, institution_id TEXT,
                    institution_name TEXT NOT NULL, token TEXT NOT NULL, config TEXT NOT NULL,
                    metadata TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'linked', created REAL NOT NULL,
                    UNIQUE(environment, item_id));
                CREATE TABLE IF NOT EXISTS link_sessions (
                    id TEXT PRIMARY KEY, profile TEXT NOT NULL, bank_key TEXT NOT NULL,
                    mode TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
                    expires REAL NOT NULL, token TEXT NOT NULL, link_session_id TEXT,
                    error_code TEXT, completed REAL, allow_duplicate INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY, bank_key TEXT NOT NULL REFERENCES connections(key),
                    trigger TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0, available REAL NOT NULL, triggered_at REAL,
                    lease_until REAL, lease_token TEXT, again INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT);
                CREATE UNIQUE INDEX IF NOT EXISTS active_job ON jobs(bank_key)
                    WHERE state IN ('queued','running');
                CREATE TABLE IF NOT EXISTS batches (
                    id INTEGER PRIMARY KEY, bank_key TEXT NOT NULL, cursor TEXT NOT NULL,
                    payload TEXT NOT NULL, created REAL NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending');
                CREATE TABLE IF NOT EXISTS batch_exports (
                    batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
                    account_id TEXT NOT NULL, output_path TEXT NOT NULL UNIQUE,
                    cursor_hash TEXT NOT NULL, publishing INTEGER NOT NULL DEFAULT 0, delivered INTEGER,
                    PRIMARY KEY(batch_id, account_id));
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY, job_id INTEGER, bank_key TEXT NOT NULL,
                    trigger TEXT NOT NULL, started REAL NOT NULL, finished REAL,
                    status TEXT NOT NULL, error_code TEXT, request_id TEXT,
                    sync_status TEXT, delivery_status TEXT);
                CREATE TABLE IF NOT EXISTS account_runs (
                    id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id),
                    account_id TEXT NOT NULL, status TEXT NOT NULL, counts TEXT NOT NULL,
                    error_code TEXT, output_path TEXT);
                CREATE TABLE IF NOT EXISTS receipts (
                    digest TEXT PRIMARY KEY, received REAL NOT NULL, item_id TEXT,
                    webhook_type TEXT, webhook_code TEXT, outcome TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY, at REAL NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS auth_sessions (
                    digest TEXT PRIMARY KEY, csrf TEXT NOT NULL, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS login_limits (
                    address TEXT PRIMARY KEY, started REAL NOT NULL, failures INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS oidc_states (
                    digest TEXT PRIMARY KEY, binding TEXT NOT NULL,
                    expires REAL NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS service_secrets (
                    name TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            session_columns = {r[1] for r in db.execute("PRAGMA table_info(auth_sessions)")}
            for column, default in (("auth_method", "local"), ("identity", "admin")):
                if column not in session_columns:
                    db.execute(f"ALTER TABLE auth_sessions ADD COLUMN {column} TEXT NOT NULL DEFAULT '{default}'")
            db.execute("BEGIN IMMEDIATE")
            batch_columns = {r[1] for r in db.execute("PRAGMA table_info(batches)")}
            for column, declaration in (("replay_job_id", "INTEGER"), ("replay_start", "TEXT")):
                if column not in batch_columns:
                    db.execute(f"ALTER TABLE batches ADD COLUMN {column} {declaration}")
            for table, columns in (("jobs", {"triggered_at": "REAL"}),
                                   ("runs", {"sync_status": "TEXT", "delivery_status": "TEXT"})):
                existing = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                for column, declaration in columns.items():
                    if column not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
            check = db.execute("SELECT value FROM service_meta WHERE key='key_check'").fetchone()
            if check:
                if self.decrypt(check[0]) != {"valid": True}:
                    raise ValueError("Encryption key does not match database.")
            else:
                db.execute("INSERT INTO service_meta VALUES ('key_check',?)", (self.encrypt({"valid": True}),))
            db.execute("INSERT OR IGNORE INTO service_meta VALUES ('schema_version','1')")

    @contextlib.contextmanager
    def connect(self, immediate=False, timeout=30):
        db = sqlite3.connect(self.path, timeout=timeout)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
        try:
            if immediate:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def encrypt(self, value):
        return self.cipher.encrypt(json.dumps(value, separators=(",", ":")).encode()).decode()

    def decrypt(self, value):
        return json.loads(self.cipher.decrypt(value.encode()))

    def plaid_credentials(self, environment):
        with self.connect() as db:
            row = db.execute("SELECT value FROM service_secrets WHERE name=?", ("plaid:" + environment,)).fetchone()
        return self.decrypt(row[0]) if row else {"client_id": setting("PLAID_CLIENT_ID"), "secret": setting("PLAID_SECRET")}

    def audit(self, action, target):
        with self.connect() as db:
            db.execute("INSERT INTO audit(at,action,target) VALUES (?,?,?)", (time.time(), action, target))

    def profile(self, profile_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM profiles WHERE id=?", (profile_id,)).fetchone()
        if not row:
            raise ValueError("Profile not found.")
        return {"id": row["id"], "name": row["name"], "config": self.decrypt(row["config"])}

    def connection(self, bank_key):
        with self.connect() as db:
            row = db.execute("SELECT * FROM connections WHERE key=?", (bank_key,)).fetchone()
        if not row:
            raise ValueError("Bank connection not found.")
        result = dict(row)
        for name in ("config", "metadata"):
            result[name] = self.decrypt(result[name])
        result["access_token"] = self.decrypt(result.pop("token")) if result["token"] else ""
        return result

    def enqueue(self, bank_key, trigger, db=None):
        if db is None:
            with self.connect(True) as owned:
                return self.enqueue(bank_key, trigger, owned)
        row = db.execute("SELECT enabled,status FROM connections WHERE key=?", (bank_key,)).fetchone()
        if not row or not row["enabled"] or row["status"] == "disconnected":
            return None
        active = db.execute("SELECT id,state,trigger FROM jobs WHERE bank_key=? AND state IN ('queued','running')", (bank_key,)).fetchone()
        if active:
            if active["state"] == "running" or active["trigger"].startswith("replay_from_"):
                db.execute("UPDATE jobs SET again=1 WHERE id=?", (active["id"],))
            return active["id"]
        now = time.time()
        return db.execute("INSERT INTO jobs(bank_key,trigger,available,triggered_at) VALUES (?,?,?,?)",
                          (bank_key, trigger, now, now)).lastrowid

    def claim(self):
        now = time.time()
        with self.connect(True) as db:
            db.execute("UPDATE jobs SET state='queued',lease_token=NULL WHERE state='running' AND lease_until<?", (now,))
            row = db.execute("""SELECT jobs.* FROM jobs JOIN connections ON connections.key=jobs.bank_key
                WHERE jobs.state='queued' AND available<=? AND connections.enabled=1
                AND connections.status!='disconnected' ORDER BY available,id LIMIT 1""", (now,)).fetchone()
            if not row:
                return None
            token = secrets.token_urlsafe(24)
            db.execute("UPDATE jobs SET state='running',attempts=attempts+1,lease_until=?,lease_token=? WHERE id=?", (now + 180, token, row["id"]))
            return {**dict(row), "lease_token": token, "attempts": row["attempts"] + 1}

    def lease(self, job):
        with self.connect(True) as db:
            updated = db.execute("UPDATE jobs SET lease_until=? WHERE id=? AND lease_token=? AND state='running' AND lease_until>?", (time.time() + 180, job["id"], job["lease_token"], time.time())).rowcount
        if not updated:
            raise RuntimeError("Job lease lost.")

    def snapshot(self):
        with self.connect() as db:
            db.execute("BEGIN")
            profiles = [dict(row) for row in db.execute("SELECT * FROM profiles ORDER BY id")]
            connections = [dict(row) for row in db.execute("SELECT * FROM connections ORDER BY profile,key")]
            hashes = {row["item_key"]: cursor_hash(row["cursor"]) for row in db.execute("SELECT item_key,cursor FROM cursors")}
            history = {}
            for table in ("runs", "jobs", "link_sessions", "receipts", "audit"):
                columns = {"link_sessions": "id,profile,bank_key,mode,state,created,expires,link_session_id,error_code,completed"}.get(table, "*")
                order = "received" if table == "receipts" else "created" if table == "link_sessions" else "id"
                history[table] = [dict(row) for row in db.execute(f"SELECT {columns} FROM {table} ORDER BY {order} DESC LIMIT 200")]
            history["account_runs"] = [dict(row) for row in db.execute("""
                SELECT account_runs.*, jobs.triggered_at FROM account_runs
                JOIN runs ON runs.id = account_runs.run_id
                LEFT JOIN jobs ON jobs.id = runs.job_id
                ORDER BY account_runs.id DESC LIMIT 200
            """)]
        for row in profiles:
            row["config"] = self.decrypt(row["config"])
            row["has_firefly_token"] = bool(row["config"].pop("firefly_token", ""))
        for row in connections:
            row.pop("token")
            row["cursor_hash"] = hashes.get(row["key"], "")
            for key in ("config", "metadata"):
                row[key] = self.decrypt(row[key])
        for row in history["jobs"]:
            row.pop("lease_token", None)
        for row in history["account_runs"]:
            row["counts"] = json.loads(row["counts"])
        with self.connect() as db:
            history["reconciliation"] = [dict(r) for r in db.execute("SELECT * FROM ledger WHERE status IN ('review_modified','review_removed') ORDER BY external_id LIMIT 200")]
        return {"profiles": profiles, "connections": connections, **history}


def token_digest(value):
    return hashlib.sha256(value.encode()).hexdigest()
