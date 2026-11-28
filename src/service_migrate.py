"""Explicit migration from worker env JSON or the portable Link export format."""
from __future__ import annotations

import base64
import json
import time

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from service_store import identifier


def encrypt_export(document, password):
    import os
    if not isinstance(password, str) or not 12 <= len(password) <= 1024:
        raise ValueError("Export password must have 12–1024 characters.")
    salt, iv = os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=310000).derive(password.encode())
    ciphertext = AESGCM(key).encrypt(iv, json.dumps(document).encode(), None)
    return {"format": "plaid-firefly-link-encrypted", "version": 1,
        "cipher": "AES-256-GCM", "kdf": "PBKDF2-SHA256", "iterations": 310000,
        "salt": base64.b64encode(salt).decode(), "iv": base64.b64encode(iv).decode(),
        "ciphertext": base64.b64encode(ciphertext).decode()}


def decrypt_export(document, password):
    if document.get("format") != "plaid-firefly-link-encrypted":
        return document
    if document.get("version") != 1 or document.get("iterations") != 310000 or document.get("cipher") != "AES-256-GCM" or document.get("kdf") != "PBKDF2-SHA256":
        raise ValueError("Unsupported encrypted export.")
    try:
        salt = base64.b64decode(document["salt"], validate=True)
        iv = base64.b64decode(document["iv"], validate=True)
        if len(salt) != 16 or len(iv) != 12 or not isinstance(password, str) or len(password) > 1024:
            raise ValueError()
        key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=310000).derive(password.encode())
        return json.loads(AESGCM(key).decrypt(iv, base64.b64decode(document["ciphertext"], validate=True), None))
    except Exception:
        raise ValueError("Cannot decrypt export.") from None


def import_document(db, data, environment):
    from service_api import validate_profile, validate_mapping
    profile_id = identifier(data.get("profile", "default"))
    document = data.get("document", {})
    if isinstance(document, str):
        document = json.loads(document)
    document = decrypt_export(document, data.get("password", ""))
    config = data.get("config", {})
    validate_profile(config)
    if "PLAID_ITEMS_JSON" in document:
        items = document["PLAID_ITEMS_JSON"]
        if isinstance(items, str):
            items = json.loads(items)
        items = items["items"]
        env = document.get("PLAID_ENV", environment)
    else:
        if document.get("format") != "plaid-firefly-link" or document.get("version") != 1:
            raise ValueError("Use a Link export or an object containing PLAID_ITEMS_JSON.")
        items, env = document.get("items", []), document.get("environment")
    if env != environment or not isinstance(items, list) or not items:
        raise ValueError("Environment mismatch or empty export.")
    prepared, seen = [], set()
    for item in items:
        key = identifier(item["key"])
        if key in seen or not isinstance(item.get("access_token"), str) or not item["access_token"]:
            raise ValueError("Duplicate key or missing token.")
        seen.add(key)
        metadata = item.get("accounts_metadata", [])
        mappings = item.get("accounts", {})
        if not isinstance(metadata, list) or not isinstance(mappings, dict):
            raise ValueError("Invalid accounts.")
        # Legacy worker configuration has no metadata or item_id. Worker fetches
        # metadata/health, and can resolve the real Item ID before webhook setup.
        known_ids = {a["account_id"] for a in metadata}
        for account_id, mapping in mappings.items():
            if account_id not in known_ids:
                metadata.append({"account_id": account_id, "name": account_id, "balances": {"iso_currency_code": mapping.get("currency")}})
        valid_mappings = {k: v for k, v in mappings.items() if v.get("firefly_account_id")}
        connection_config = {"accounts": valid_mappings, "ignore_accounts": item.get("ignore_accounts", [])}
        destinations = document.get("IMPORTER_DESTINATIONS_JSON", {})
        if isinstance(destinations, str):
            destinations = json.loads(destinations)
        destination = item.get("destination") or destinations.get(key)
        if destination:
            from pathlib import Path
            import os
            root = Path(os.getenv("EXPORT_ROOT", "/exports")).resolve()
            resolved = Path(destination).resolve()
            if not resolved.is_relative_to(root) or resolved == root:
                raise ValueError("Migrated export directories must be beneath EXPORT_ROOT.")
            connection_config["destination"] = str(resolved)
        for account_id in connection_config["ignore_accounts"]:
            if account_id not in {a["account_id"] for a in metadata}:
                metadata.append({"account_id": account_id})
        validate_mapping(connection_config, metadata)
        prepared.append((key, item, metadata, connection_config))
    with db.connect(True) as conn:
        existing = conn.execute("SELECT 1 FROM profiles WHERE id=?", (profile_id,)).fetchone()
        if existing and config:
            raise ValueError("Import into a new profile or omit config to retain its settings.")
        if not existing:
            conn.execute("INSERT INTO profiles VALUES (?,?,?)", (profile_id, str(data.get("name", profile_id))[:120], db.encrypt(config)))
        for key, item, metadata, connection_config in prepared:
            # Fail atomically if any key exists; no silent overwrite of ownership,
            # cursor or active jobs. Existing ledger/cursors are never deleted.
            conn.execute("INSERT INTO connections(key,profile,environment,item_id,institution_id,institution_name,token,config,metadata,created) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (key, profile_id, env, item.get("item_id") or "unresolved:" + key, item.get("institution_id"),
                 str(item.get("institution_name") or "Imported bank")[:160], db.encrypt(item["access_token"]),
                 db.encrypt(connection_config), db.encrypt(metadata), time.time()))
            db.enqueue(key, "migration", conn)
    return len(prepared)
