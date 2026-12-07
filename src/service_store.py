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
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterError, croniter
from cryptography.fernet import Fernet
from export_format import cursor_hash
from plaid_firefly import Store

SETTING_LIMITS = {
    "job_retries": (7, 0, 20),
    "retry_delay_seconds": (15, 1, 3600),
    "history_days": (90, 7, 3650),
    "notification_seconds": (8, 0, 120),
}
CRON_DEFAULTS = {"cron_enabled": False, "cron_expression": "0 3 * * *", "cron_timezone": "UTC"}


def next_cron_run(settings, after):
    expression = settings["cron_expression"]
    if (not isinstance(expression, str) or len(expression) > 120 or len(expression.split()) != 5
            or not re.fullmatch(r"[0-9A-Za-z*/,\- ]+", expression)
            or re.search(r"(?<![A-Za-z])[HR](?![A-Za-z])", expression, re.IGNORECASE)):
        raise ValueError("Enter a five-field cron expression such as 0 3 * * *.")
    timezone = settings["cron_timezone"]
    if not isinstance(timezone, str) or not timezone or len(timezone) > 100:
        raise ValueError("Enter an IANA time zone such as UTC or America/New_York.")
    try:
        zone = ZoneInfo(timezone)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("Enter an IANA time zone such as UTC or America/New_York.") from None
    try:
        return croniter(expression, datetime.fromtimestamp(after, zone)).get_next(float)
    except CroniterError:
        raise ValueError("Enter a valid five-field cron expression with a future occurrence.") from None


class DatabaseKeyError(ValueError):
    """The configured SQLite encryption key is missing or malformed."""


class JobCancelled(RuntimeError):
    """The administrator requested cancellation at a worker checkpoint."""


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
                    scheduled_sync INTEGER NOT NULL DEFAULT 0,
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
                    last_error TEXT, cancel_requested REAL);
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
                    sync_status TEXT, delivery_status TEXT, attempt INTEGER);
                CREATE INDEX IF NOT EXISTS runs_by_job ON runs(job_id);
                CREATE TABLE IF NOT EXISTS run_pulls (
                    id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL, fetched_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS run_pulls_by_run ON run_pulls(run_id);
                CREATE TABLE IF NOT EXISTS run_transactions (
                    id INTEGER PRIMARY KEY, pull_id INTEGER NOT NULL REFERENCES run_pulls(id) ON DELETE CASCADE,
                    change TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS run_transactions_by_pull ON run_transactions(pull_id);
                CREATE TABLE IF NOT EXISTS run_events (
                    id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    at REAL NOT NULL, message TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS run_events_by_run ON run_events(run_id);
                CREATE TABLE IF NOT EXISTS account_runs (
                    id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id),
                    account_id TEXT NOT NULL, status TEXT NOT NULL, counts TEXT NOT NULL,
                    error_code TEXT, output_path TEXT, review_external_id TEXT, diagnostic TEXT, failed_transaction TEXT);
                CREATE INDEX IF NOT EXISTS account_runs_by_run ON account_runs(run_id);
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
            for table, columns in (("connections", {"scheduled_sync": "INTEGER NOT NULL DEFAULT 0"}),
                                   ("jobs", {"triggered_at": "REAL", "cancel_requested": "REAL"}),
                                   ("runs", {"sync_status": "TEXT", "delivery_status": "TEXT", "attempt": "INTEGER"}),
                                   ("account_runs", {"review_external_id": "TEXT", "diagnostic": "TEXT", "failed_transaction": "TEXT"})):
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

    def audit(self, action, target, *, timeout=30):
        with self.connect(timeout=timeout) as db:
            db.execute("INSERT INTO audit(at,action,target) VALUES (?,?,?)", (time.time(), action, target))

    def settings(self, conn):
        row = conn.execute("SELECT value FROM service_meta WHERE key='settings'").fetchone()
        defaults = {key: limits[0] for key, limits in SETTING_LIMITS.items()}
        return {**defaults, **CRON_DEFAULTS, "cron_next_run": None, **(json.loads(row["value"]) if row else {})}

    @staticmethod
    def _write_settings(conn, settings):
        conn.execute("""INSERT INTO service_meta(key,value) VALUES ('settings',?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (json.dumps(settings),))

    def update_settings(self, changes):
        if not isinstance(changes, dict) or not changes or changes.keys() - (SETTING_LIMITS.keys() | CRON_DEFAULTS.keys()):
            raise ValueError("Choose supported service settings.")
        for key in changes.keys() & SETTING_LIMITS.keys():
            value = changes[key]
            _, minimum, maximum = SETTING_LIMITS[key]
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"{key.replace('_', ' ').capitalize()} must be an integer from {minimum} to {maximum}.")
        if "cron_enabled" in changes and type(changes["cron_enabled"]) is not bool:
            raise ValueError("Choose whether to enable scheduled sync.")
        with self.connect(True) as conn:
            previous = self.settings(conn)
            settings = {**previous, **changes}
            if isinstance(settings["cron_expression"], str):
                settings["cron_expression"] = " ".join(settings["cron_expression"].split())
            if isinstance(settings["cron_timezone"], str):
                settings["cron_timezone"] = settings["cron_timezone"].strip()
            if any(settings[key] != previous[key] for key in CRON_DEFAULTS):
                next_run = next_cron_run(settings, time.time())
                settings["cron_next_run"] = next_run if settings["cron_enabled"] else None
            self._write_settings(conn, settings)
            conn.execute("INSERT INTO audit(at,action,target) VALUES (?,'save_settings',?)",
                         (time.time(), ", ".join(sorted(changes))))
        return settings

    def _queue_scheduled_syncs(self, conn, now):
        settings = self.settings(conn)
        due = settings["cron_next_run"]
        if not settings["cron_enabled"] or due is None or due > now:
            return
        conn.execute("""INSERT INTO jobs(bank_key,trigger,available,triggered_at)
            SELECT key,'scheduled_sync',?,? FROM connections
            WHERE enabled=1 AND scheduled_sync=1 AND status!='disconnected'
            AND NOT EXISTS (SELECT 1 FROM jobs WHERE bank_key=connections.key AND state IN ('queued','running'))
            ORDER BY key""", (now, due))
        settings["cron_next_run"] = next_cron_run(settings, now)
        self._write_settings(conn, settings)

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
        active = db.execute("SELECT id,state,trigger,cancel_requested FROM jobs WHERE bank_key=? AND state IN ('queued','running')", (bank_key,)).fetchone()
        if active:
            if active["state"] == "running" or active["cancel_requested"] or active["trigger"].startswith("replay_from_"):
                db.execute("UPDATE jobs SET again=1 WHERE id=?", (active["id"],))
            return active["id"]
        now = time.time()
        return db.execute("INSERT INTO jobs(bank_key,trigger,available,triggered_at) VALUES (?,?,?,?)",
                          (bank_key, trigger, now, now)).lastrowid

    def claim(self):
        now = time.time()
        with self.connect(True) as db:
            abandoned = db.execute("""SELECT id,bank_key,again,attempts FROM jobs WHERE cancel_requested IS NOT NULL
                AND state IN ('queued','running') AND (state='queued' OR lease_until<?)""", (now,)).fetchall()
            for job in abandoned:
                db.execute("""UPDATE runs SET status='cancelled',finished=? WHERE job_id=? AND attempt=?
                    AND status IN ('running','interrupted_restore')""", (now, job["id"], job["attempts"]))
                self.finish_cancelled_job(db, job)
            db.execute("UPDATE jobs SET state='queued',lease_token=NULL WHERE state='running' AND lease_until<?", (now,))
            self._queue_scheduled_syncs(db, now)
            row = db.execute("""SELECT jobs.* FROM jobs JOIN connections ON connections.key=jobs.bank_key
                WHERE jobs.state='queued' AND available<=? AND connections.enabled=1
                AND connections.status!='disconnected' ORDER BY available,id LIMIT 1""", (now,)).fetchone()
            if not row:
                return None
            token = secrets.token_urlsafe(24)
            db.execute("UPDATE jobs SET state='running',attempts=attempts+1,lease_until=?,lease_token=? WHERE id=?", (now + 180, token, row["id"]))
            return {**dict(row), "lease_token": token, "attempts": row["attempts"] + 1}

    def lease(self, job, *, check_cancel=False):
        with self.connect(True) as db:
            now = time.time()
            active = db.execute("""SELECT cancel_requested FROM jobs WHERE id=? AND lease_token=?
                AND state='running' AND lease_until>?""", (job["id"], job["lease_token"], now)).fetchone()
            if not active:
                raise RuntimeError("Job lease lost.")
            if check_cancel and active["cancel_requested"] is not None:
                raise JobCancelled()
            db.execute("UPDATE jobs SET lease_until=? WHERE id=?", (now + 180, job["id"]))

    def finish_cancelled_job(self, db, job):
        db.execute("UPDATE jobs SET state='cancelled',last_error=NULL,lease_token=NULL,lease_until=NULL WHERE id=?", (job["id"],))
        if job["again"]:
            self.enqueue(job["bank_key"], "coalesced_webhook", db)

    def encrypt_run_transactions(self, updates):
        return [(change, self.encrypt(tx))
                for change, rows in zip(("added", "modified", "removed"), updates[:3])
                for tx in rows]

    def record_run_pull(self, db, run_id, kind, fetched_at, transactions):
        pull_id = db.execute("INSERT INTO run_pulls(run_id,kind,fetched_at) VALUES (?,?,?)",
                             (run_id, kind, fetched_at)).lastrowid
        db.executemany("INSERT INTO run_transactions(pull_id,change,payload) VALUES (?,?,?)",
                       ((pull_id, change, payload) for change, payload in transactions))

    def run_transactions(self, run_id, page):
        page_size = 50
        with self.connect() as db:
            db.execute("BEGIN")
            run = db.execute("SELECT id,bank_key,trigger,started,status FROM runs WHERE id=?", (run_id,)).fetchone()
            if run is None:
                return None
            pulls = [dict(row) for row in db.execute("""SELECT run_pulls.id,kind,fetched_at,count(run_transactions.id) AS total
                FROM run_pulls LEFT JOIN run_transactions ON run_transactions.pull_id=run_pulls.id
                WHERE run_pulls.run_id=? GROUP BY run_pulls.id ORDER BY run_pulls.id""", (run_id,))]
            total = sum(pull["total"] for pull in pulls)
            page = min(page, max(1, (total + page_size - 1) // page_size))
            rows = db.execute("""SELECT run_transactions.id,pull_id,change,payload
                FROM run_pulls JOIN run_transactions ON run_transactions.pull_id=run_pulls.id
                WHERE run_pulls.run_id=? ORDER BY run_pulls.id,run_transactions.id LIMIT ? OFFSET ?""",
                (run_id, page_size, (page - 1) * page_size)).fetchall()
        return {"run": dict(run), "pulls": pulls, "page": page, "page_size": page_size, "total": total,
                "transactions": [{"id": row["id"], "pull_id": row["pull_id"], "change": row["change"],
                                  "details": self.decrypt(row["payload"])} for row in rows]}

    def failed_transaction(self, account_result_id):
        with self.connect() as db:
            row = db.execute("SELECT failed_transaction FROM account_runs WHERE id=?", (account_result_id,)).fetchone()
        return self.decrypt(row["failed_transaction"]) if row and row["failed_transaction"] else None

    def job_detail(self, job_id, run_id=None):
        with self.connect() as db:
            db.execute("BEGIN")
            job = db.execute("""SELECT id,bank_key,trigger,state,attempts,available,last_error,cancel_requested
                FROM jobs WHERE id=?""", (job_id,)).fetchone()
            if not job:
                return None
            runs = db.execute("""SELECT id,attempt,started,finished,status,error_code,request_id,sync_status,delivery_status
                FROM runs WHERE job_id=? ORDER BY id DESC""", (job_id,)).fetchall()
            run = runs[0] if runs else None
            # A newly claimed attempt may not have inserted its run yet.
            if job["state"] == "running" and run and run["attempt"] != job["attempts"]:
                run = None
            if run_id is not None:
                run = next((row for row in runs if row["id"] == run_id), None)
                if run is None:
                    return None
            events = []
            account_results = []
            if run:
                events = [dict(row) for row in db.execute("""SELECT at,message FROM run_events
                    WHERE run_id=? ORDER BY id""", (run["id"],))]
                account_results = [dict(row) for row in db.execute("""SELECT id,account_id,status,counts,error_code,
                    output_path,review_external_id,diagnostic,failed_transaction IS NOT NULL AS has_failed_transaction
                    FROM account_runs WHERE run_id=? ORDER BY id""", (run["id"],))]
                for row in account_results:
                    row["counts"] = json.loads(row["counts"])
        return {
            "job": dict(job),
            "run": dict(run) if run else None,
            "attempts": [{key: row[key] for key in ("id", "attempt", "status", "finished")} for row in runs],
            "events": events,
            "account_results": account_results,
        }

    def snapshot(self):
        with self.connect() as db:
            db.execute("BEGIN")
            settings = self.settings(db)
            profiles = [dict(row) for row in db.execute("SELECT * FROM profiles ORDER BY id")]
            connections = [dict(row) for row in db.execute("SELECT * FROM connections ORDER BY profile,key")]
            hashes = {row["item_key"]: cursor_hash(row["cursor"]) for row in db.execute("SELECT item_key,cursor FROM cursors")}
            history = {}
            for table in ("runs", "link_sessions", "receipts", "audit"):
                columns = {"link_sessions": "id,profile,bank_key,mode,state,created,expires,link_session_id,error_code,completed"}.get(table, "*")
                order = "received" if table == "receipts" else "created" if table == "link_sessions" else "id"
                history[table] = [dict(row) for row in db.execute(f"SELECT {columns} FROM {table} ORDER BY {order} DESC LIMIT 200")]
            # Include older running jobs even when more than 200 newer jobs have been queued.
            running_jobs = db.execute("""SELECT * FROM jobs WHERE state IN ('queued','running') AND state='running'
                ORDER BY id DESC LIMIT 200""").fetchall()
            running_ids = {row["id"] for row in running_jobs}
            recent_jobs = db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 200")
            jobs = running_jobs + [row for row in recent_jobs if row["id"] not in running_ids]
            history["jobs"] = [dict(row) for row in jobs[:200]]
            history["account_runs"] = [dict(row) for row in db.execute("""
                SELECT account_runs.id,run_id,account_id,account_runs.status,counts,account_runs.error_code,
                    output_path,review_external_id,diagnostic,failed_transaction IS NOT NULL AS has_failed_transaction,
                    jobs.triggered_at FROM account_runs
                JOIN runs ON runs.id = account_runs.run_id
                LEFT JOIN jobs ON jobs.id = runs.job_id
                ORDER BY account_runs.id DESC LIMIT 200
            """)]
        for row in profiles:
            row["config"] = self.decrypt(row["config"])
            row["has_firefly_token"] = bool(row["config"].pop("firefly_token", ""))
            if notifications := row["config"].pop("notifications", {}):
                row["notifications"] = {event: notifications.get(event, False) for event in ("success", "failure")}
                row["notifications"]["providers"] = [provider for provider in ("ntfy", "apprise") if provider in notifications]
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
        return {"profiles": profiles, "connections": connections, "settings": settings, **history}


def token_digest(value):
    return hashlib.sha256(value.encode()).hexdigest()
