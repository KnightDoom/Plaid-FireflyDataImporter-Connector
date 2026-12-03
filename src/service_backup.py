"""SQLite snapshots and portable encrypted profile/secret recovery bundles."""
from __future__ import annotations

import base64
import contextlib
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path

from cryptography.fernet import Fernet

from direct_profiles import missing_direct_profiles
from export_format import CONNECTION_EXPORT_FIELDS
from service_migrate import decrypt_export, encrypt_export, import_document
from service_store import Database, identifier
from service_locking import service_lock

MAX_BACKUP_BYTES = 256 * 1024 * 1024
TABLES = {"cursors", "ledger", "balance_snapshots", "service_meta", "profiles", "connections",
    "link_sessions", "jobs", "batches", "runs", "account_runs", "receipts", "audit", "auth_sessions",
    "login_limits", "oidc_states", "service_secrets", "batch_exports", "run_events", "run_pulls", "run_transactions"}
ENCRYPTED_COLUMNS = [("profiles", "id", "config"), ("connections", "key", "token"),
    ("connections", "key", "config"), ("connections", "key", "metadata"),
    ("link_sessions", "id", "token"), ("batches", "id", "payload"), ("run_transactions", "id", "payload"),
    ("oidc_states", "digest", "payload"), ("service_secrets", "name", "value"),
    ("account_runs", "id", "failed_transaction")]


def encrypted_columns(conn, tables):
    for table, primary, column in ENCRYPTED_COLUMNS:
        if table not in tables:
            continue
        if table == "account_runs" and column not in {row[1] for row in conn.execute("PRAGMA table_info(account_runs)")}:
            continue  # Older snapshots predate transaction failure capture.
        yield table, primary, column


def private_file(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    return path


def scrub_sessions(conn):
    present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ("auth_sessions", "oidc_states", "login_limits"):
        if table in present:
            conn.execute(f"DELETE FROM {table}")


def sqlite_snapshot(database, output):
    """Online SQLite backup API includes committed WAL state, not a file copy."""
    output = private_file(output)
    try:
        with database.connect() as source, contextlib.closing(sqlite3.connect(output)) as target:
            source.backup(target)
            scrub_sessions(target)
            target.commit()
            target.execute("PRAGMA journal_mode=DELETE")
            target.execute("VACUUM")  # Remove discarded session secrets from free pages.
        return output
    except Exception:
        output.unlink(missing_ok=True)
        raise


def wrap(document, password):
    result = encrypt_export(document, password)
    result["format"] = "plaid-firefly-recovery-encrypted"
    return result


def unwrap(document, password):
    if not isinstance(document, dict) or document.get("format") != "plaid-firefly-recovery-encrypted":
        raise ValueError("A password-encrypted connector recovery bundle is required.")
    return decrypt_export({**document, "format": "plaid-firefly-link-encrypted"}, password)


def export_bundle(database, environment, password, kind="config"):
    if kind not in {"config", "database"}:
        raise ValueError("Choose config or database recovery.")
    document = {"format": "plaid-firefly-recovery", "version": 1, "kind": kind,
        "environment": environment, "plaid_credentials": database.plaid_credentials(environment)}
    if kind == "database":
        with tempfile.TemporaryDirectory() as directory:
            path = sqlite_snapshot(database, Path(directory) / "snapshot.sqlite")
            if path.stat().st_size > MAX_BACKUP_BYTES:
                raise ValueError("Snapshot too large; use the raw SQLite backup command.")
            document["sqlite"] = base64.b64encode(path.read_bytes()).decode()
        # The master key is never exposed alone: the complete recovery payload
        # is password-encrypted before it is returned or written.
        document["source_key"] = database.key.decode()
    else:
        with database.connect() as conn:
            profiles = [dict(r) for r in conn.execute("SELECT * FROM profiles ORDER BY id")]
            connections = [dict(r) for r in conn.execute("SELECT * FROM connections WHERE environment=? AND status!='disconnected'", (environment,))]
        document["profiles"] = [{"id": p["id"], "name": p["name"], "config": database.decrypt(p["config"])} for p in profiles]
        document["connections"] = [{"key": c["key"], "profile": c["profile"], "item_id": c["item_id"],
            "institution_id": c["institution_id"], "institution_name": c["institution_name"],
            "access_token": database.decrypt(c["token"]), "accounts_metadata": database.decrypt(c["metadata"]),
            **database.decrypt(c["config"])} for c in connections]
    return wrap(document, password)


def import_bundle(database, document, password, environment):
    from service_api import validate_profile, validate_mapping
    payload = unwrap(document, password)
    if payload.get("format") != "plaid-firefly-recovery" or payload.get("version") != 1 or payload.get("environment") != environment:
        raise ValueError("Invalid recovery format or environment mismatch.")
    if payload.get("kind") != "config":
        raise ValueError("Database restore requires the offline restore command.")
    profiles, connections = payload["profiles"], payload["connections"]
    if not isinstance(profiles, list) or not isinstance(connections, list):
        raise ValueError("Invalid configuration bundle.")
    profile_configs, bank_keys = {}, set()
    for profile in profiles:
        identifier(profile["id"])
        if profile["id"] in profile_configs:
            raise ValueError("Duplicate profile.")
        validate_profile(profile["config"])
        profile_configs[profile["id"]] = profile["config"]
    for connection in connections:
        identifier(connection["key"])
        if connection["key"] in bank_keys or connection["profile"] not in profile_configs or not connection.get("access_token"):
            raise ValueError("Invalid connection ownership/key/token.")
        bank_keys.add(connection["key"])
        validate_mapping(connection, connection["accounts_metadata"])
        if missing_direct_profiles(profile_configs[connection["profile"]], connection.get("accounts", {})):
            raise ValueError("A restored account references an unavailable direct mode profile.")
        if connection.get("destination"):
            root = Path(os.getenv("EXPORT_ROOT", "/exports")).resolve()
            destination = Path(connection["destination"]).resolve()
            if destination == root or not destination.is_relative_to(root):
                raise ValueError("Export directory is outside EXPORT_ROOT.")
    credentials = payload.get("plaid_credentials", {})
    if not isinstance(credentials, dict) or not all(isinstance(credentials.get(k, ""), str) for k in ("client_id", "secret")):
        raise ValueError("Invalid Plaid credentials.")
    if bool(credentials.get("client_id")) != bool(credentials.get("secret")):
        raise ValueError("Incomplete Plaid credentials.")
    with database.connect(True) as conn:
        current_credentials = database.plaid_credentials(environment)
        if (credentials.get("client_id") and current_credentials.get("client_id") not in {None, "", "replace-me", credentials["client_id"]}
                and conn.execute("SELECT 1 FROM connections WHERE environment=? AND status!='disconnected'", (environment,)).fetchone()):
            raise ValueError("Cannot replace the Plaid client for existing active connections.")
        for profile in profiles:
            conn.execute("INSERT INTO profiles VALUES (?,?,?)", (profile["id"], str(profile["name"])[:120], database.encrypt(profile["config"])))
        for c in connections:
            config = {k: c[k] for k in ("accounts", "ignore_accounts", "destination", *CONNECTION_EXPORT_FIELDS) if k in c}
            conn.execute("INSERT INTO connections(key,profile,environment,item_id,institution_id,institution_name,token,config,metadata,enabled,created) VALUES (?,?,?,?,?,?,?,?,?,0,?)",
                (c["key"], c["profile"], environment, c["item_id"], c.get("institution_id"), str(c.get("institution_name") or "Imported bank")[:160],
                 database.encrypt(c["access_token"]), database.encrypt(config), database.encrypt(c["accounts_metadata"]), time.time()))
        if credentials.get("client_id"):
            conn.execute("INSERT INTO service_secrets VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                ("plaid:" + environment, database.encrypt(credentials)))
    database.audit("import_recovery_config", str(len(profiles)))
    return {"profiles": len(profiles), "connections": len(connections), "connections_enabled": False}


def validate_snapshot(path, key):
    path = Path(path)
    with path.open("rb") as handle:
        header = handle.read(16)
    if not 16 <= path.stat().st_size <= MAX_BACKUP_BYTES or header != b"SQLite format 3\x00":
        raise ValueError("Expected a supported SQLite snapshot.")
    wal = Path(str(path) + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise ValueError("Use a standalone SQLite snapshot, not a live database with WAL.")
    cipher = Fernet(key.encode() if isinstance(key, str) else key)
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        objects = conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
        for kind, name, sql in objects:
            if kind not in {"table", "index"} or (kind == "table" and name not in TABLES) or "VIRTUAL TABLE" in (sql or "").upper():
                raise ValueError("Unsupported SQLite schema objects.")
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed.")
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("SQLite ownership/reference check failed.")
        check = conn.execute("SELECT value FROM service_meta WHERE key='key_check'").fetchone()
        if not check or json.loads(cipher.decrypt(check[0].encode())) != {"valid": True}:
            raise ValueError("The source key does not match this database.")
        present = {name for kind, name, _ in objects if kind == "table"}
        for table, _, column in encrypted_columns(conn, present):
            for row in conn.execute(f"SELECT {column} FROM {table}"):
                if row[0]:
                    json.loads(cipher.decrypt(row[0].encode()))


def restore_database(path, key, input_path, source_key=None, password=None, environment="sandbox"):
    """Exclusive offline restore, validated/rekeyed before replacing live state."""
    path, input_path = Path(path).resolve(), Path(input_path).resolve()
    if path == input_path:
        raise ValueError("Restore source and target must differ.")
    Fernet(key.encode() if isinstance(key, str) else key)
    with service_lock(path, exclusive=True), tempfile.TemporaryDirectory(dir=path.parent) as directory:
        source = input_path
        credentials = None
        if input_path.stat().st_size > MAX_BACKUP_BYTES * 2:
            raise ValueError("Recovery input too large.")
        with input_path.open("rb") as handle:
            is_sqlite = handle.read(16) == b"SQLite format 3\x00"
        if not is_sqlite:
            payload = unwrap(json.loads(input_path.read_text(encoding="utf-8")), password)
            if payload.get("format") != "plaid-firefly-recovery" or payload.get("version") != 1 or payload.get("kind") != "database" or payload.get("environment") != environment:
                raise ValueError("Expected a database recovery bundle for this environment.")
            source = Path(directory) / "source.sqlite"
            source.write_bytes(base64.b64decode(payload["sqlite"], validate=True))
            source_key, credentials = payload["source_key"], payload.get("plaid_credentials")
        source_key = source_key or key
        validate_snapshot(source, source_key)
        restored = Path(directory) / "restored.sqlite"
        with contextlib.closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as old, contextlib.closing(sqlite3.connect(restored)) as new:
            old.backup(new)
        old_cipher, new_cipher = Fernet(source_key.encode() if isinstance(source_key, str) else source_key), Fernet(key.encode() if isinstance(key, str) else key)
        with contextlib.closing(sqlite3.connect(restored)) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table, primary, column in encrypted_columns(conn, present):
                for record_id, value in conn.execute(f"SELECT {primary},{column} FROM {table}").fetchall():
                    if value:
                        conn.execute(f"UPDATE {table} SET {column}=? WHERE {primary}=?", (new_cipher.encrypt(old_cipher.decrypt(value.encode())).decode(), record_id))
            conn.execute("UPDATE service_meta SET value=? WHERE key='key_check'", (new_cipher.encrypt(b'{"valid":true}').decode(),))
            scrub_sessions(conn)
            conn.execute("UPDATE jobs SET state='queued',lease_token=NULL,lease_until=NULL,available=? WHERE state='running'", (time.time(),))
            conn.execute("UPDATE runs SET status='interrupted_restore',finished=? WHERE status='running'", (time.time(),))
            if credentials and credentials.get("client_id") and credentials.get("secret"):
                conn.execute("CREATE TABLE IF NOT EXISTS service_secrets (name TEXT PRIMARY KEY,value TEXT NOT NULL)")
                conn.execute("INSERT INTO service_secrets VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", ("plaid:" + environment, new_cipher.encrypt(json.dumps(credentials).encode()).decode()))
            conn.commit()
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("VACUUM")
        validate_snapshot(restored, key)
        # Preserve a consistent pre-restore snapshot, including any committed WAL.
        safety = None
        if path.exists():
            safety = path.with_name(path.name + f".pre-restore-{time.time_ns()}.sqlite")
            private_file(safety)
            with contextlib.closing(sqlite3.connect(path)) as current, contextlib.closing(sqlite3.connect(safety)) as backup:
                current.backup(backup)
                current.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                scrub_sessions(backup)
                backup.commit()
                backup.execute("PRAGMA journal_mode=DELETE")
                backup.execute("VACUUM")
        for suffix in ("-wal", "-shm"):
            Path(str(path) + suffix).unlink(missing_ok=True)
        os.chmod(restored, 0o600)
        os.replace(restored, path)
        return str(safety) if safety else None
