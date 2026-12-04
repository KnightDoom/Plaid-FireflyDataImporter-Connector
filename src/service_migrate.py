"""Explicit migration from worker env JSON or the portable Link export format."""
from __future__ import annotations

import base64
import json
import os
import re
import time
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from direct_profiles import missing_direct_profiles
from export_format import CONNECTION_EXPORT_FIELDS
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


ENV_PROFILE_FIELDS = {"MODE": "mode", "DRY_RUN": "dry_run", "FIREFLY_URL": "firefly_url",
                      "FIREFLY_TOKEN": "firefly_token", "IMPORT_START_DATE": "import_start_date",
                      "IMPORTER_PROFILES_JSON": "importer_profiles", "DIRECT_PROFILES_JSON": "direct_profiles"}
ENV_JSON_FIELDS = {"PLAID_ITEMS_JSON", "IMPORTER_DESTINATIONS_JSON", "IMPORTER_PROFILES_JSON", "DIRECT_PROFILES_JSON"}
ENV_FIELDS = ENV_PROFILE_FIELDS.keys() | ENV_JSON_FIELDS | {"PLAID_ENV"}
PROFILE_DEFINITIONS = {"importer_profiles": "Importer profile", "direct_profiles": "Direct mode profile"}


class MigrationError(ValueError):
    """A migration error with a message suitable for the admin portal."""


class MigrationConflict(MigrationError):
    pass


def export_directory(value):
    root = Path(os.getenv("EXPORT_ROOT", "/exports")).resolve()
    destination = Path(value).resolve()
    if not destination.is_relative_to(root) or destination == root:
        raise MigrationError("CSV destinations must be in a subdirectory of the server’s export root.")
    return str(destination)


def parse_import_source(source):
    if not isinstance(source, str):
        return source, False
    source = source.lstrip("\ufeff").strip()
    if source.startswith("{"):
        document = json.loads(source)
        if "format" not in document and "items" in document:
            document = {"PLAID_ITEMS_JSON": document}
        if document and all(isinstance(value, dict) and "csv" in value for value in document.values()):
            document = {"IMPORTER_PROFILES_JSON": document}
        return document, "IMPORTER_PROFILES_JSON" in document

    document = {}
    for line in source.splitlines():
        match = re.fullmatch(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*", line)
        if not match or match[1] not in ENV_FIELDS:
            continue
        name, value = match.groups()
        if value.startswith(("'", '"')):
            end = value.rfind(value[0])
            if end == 0 or not re.fullmatch(r"\s*(?:#.*)?", value[end + 1:]):
                raise MigrationError(f"Invalid quoting for {name}.")
            value = value[1:end] if value[0] == "'" else json.loads(value[:end + 1])
        elif name not in ENV_JSON_FIELDS:
            value = re.split(r"\s+#", value, maxsplit=1)[0]
        if name in ENV_JSON_FIELDS and isinstance(value, str):
            raw = value.strip()
            value, end = json.JSONDecoder().raw_decode(raw)
            if not re.fullmatch(r"\s*(?:#.*)?", raw[end:]):
                raise MigrationError(f"Unexpected text after {name}.")
        document[name] = value
    if not document:
        raise MigrationError("Use a Link export or paste supported .env settings or JSON.")
    return document, True


def import_document(db, data, environment, *, preview=False):
    from service_api import validate_profile, validate_mapping
    profile_id = identifier(data.get("profile", "default"))
    profiles_only = data.get("profiles_only", False)
    if type(profiles_only) is not bool:
        raise ValueError("Choose whether to import delivery profiles only.")
    document, guided = parse_import_source(data.get("document", {}))
    if not isinstance(document, dict):
        raise ValueError("Expected a configuration object.")
    guided = guided or bool(ENV_PROFILE_FIELDS.keys() & document.keys()) or "IMPORTER_DESTINATIONS_JSON" in document
    document = decrypt_export(document, data.get("password", ""))
    config = dict(data.get("config", {}))
    config.update({field: document[field] for field in PROFILE_DEFINITIONS if field in document})
    if guided:
        config.update({field: document[key] for key, field in ENV_PROFILE_FIELDS.items() if key in document})
        for field in PROFILE_DEFINITIONS:
            if isinstance(config.get(field), str):
                config[field] = json.loads(config[field])
        if not profiles_only and isinstance(config.get("dry_run"), str):
            if config["dry_run"].lower() not in {"true", "false"}:
                raise ValueError("DRY_RUN must be true or false.")
            config["dry_run"] = config["dry_run"].lower() == "true"
    if profiles_only:
        config = {field: config[field] for field in PROFILE_DEFINITIONS if field in config}
        if not any(config.values()):
            raise MigrationError("This file has no Data Importer or Direct Mode Profiles to import.")
    validate_profile(config)
    if "PLAID_ITEMS_JSON" in document or guided:
        items = []
        if not profiles_only:
            bank_data = document.get("PLAID_ITEMS_JSON", {"items": []})
            if isinstance(bank_data, str):
                bank_data = json.loads(bank_data)
            items = bank_data["items"]
        env = document.get("PLAID_ENV", environment)
    else:
        if document.get("format") != "plaid-firefly-link" or document.get("version") != 1:
            raise ValueError("Use a Link export or an object containing PLAID_ITEMS_JSON.")
        items, env = ([] if profiles_only else document.get("items", [])), document.get("environment")
    if env != environment:
        raise MigrationError("The configuration targets a different Plaid environment.")
    destinations = {} if profiles_only else document.get("IMPORTER_DESTINATIONS_JSON", {})
    if isinstance(destinations, str):
        destinations = json.loads(destinations)
    has_profiles = any(config.get(field) for field in PROFILE_DEFINITIONS)
    if not isinstance(destinations, dict) or not isinstance(items, list) or not (items or has_profiles or guided and (config or destinations)):
        raise MigrationError("No banks, destinations or profile settings found.")
    destinations = {identifier(key): export_directory(value) for key, value in destinations.items()}
    prepared, seen, item_ids = [], set(), set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Expected each bank to be a JSON object.")
        key = identifier(item["key"])
        if key in seen or not isinstance(item.get("access_token"), str) or not item["access_token"]:
            raise ValueError("Duplicate key or missing token.")
        item_id = item.get("item_id")
        if item_id and (not isinstance(item_id, str) or item_id in item_ids):
            raise ValueError("Duplicate or invalid Item ID.")
        if item_id:
            item_ids.add(item_id)
        seen.add(key)
        metadata = item.get("accounts_metadata", [])
        mappings = item.get("accounts", {})
        if (not isinstance(metadata, list) or any(not isinstance(account, dict) for account in metadata) or
                not isinstance(mappings, dict) or any(not isinstance(mapping, dict) for mapping in mappings.values())):
            raise ValueError("Invalid accounts.")
        metadata = metadata.copy()
        # Legacy worker configuration has no metadata or item_id. Worker fetches
        # metadata/health, and can resolve the real Item ID before webhook setup.
        known_ids = {a["account_id"] for a in metadata}
        for account_id, mapping in mappings.items():
            if account_id not in known_ids:
                metadata.append({"account_id": account_id, "name": account_id, "balances": {"iso_currency_code": mapping.get("currency")}})
        valid_mappings = {k: v for k, v in mappings.items() if v.get("firefly_account_id")}
        connection_config = {"accounts": valid_mappings, "ignore_accounts": item.get("ignore_accounts", []),
                             **{key: item[key] for key in CONNECTION_EXPORT_FIELDS if key in item}}
        destination = export_directory(item["destination"]) if item.get("destination") else destinations.get(key)
        if destination:
            connection_config["destination"] = destination
        for account_id in connection_config["ignore_accounts"]:
            if account_id not in {a["account_id"] for a in metadata}:
                metadata.append({"account_id": account_id})
        validate_mapping(connection_config, metadata)
        prepared.append((key, item, metadata, connection_config))
    with db.connect(not preview) as conn:
        if preview:
            conn.execute("BEGIN")
        existing = conn.execute("SELECT config FROM profiles WHERE id=?", (profile_id,)).fetchone()
        conflicts = []
        merged_config = config
        if existing:
            previous = db.decrypt(existing["config"])
            merged_config = dict(previous)
            settings = {key: value for key, value in config.items() if key not in PROFILE_DEFINITIONS}
            if guided:
                for key, value in sorted(settings.items()):
                    if (value or isinstance(value, bool)) and key in previous and previous[key] not in (None, "") and previous[key] != value:
                        conflicts.append(f"The destination profile already has a different {key} setting.")
                merged_config.update({key: value for key, value in settings.items() if value != ""})
            elif settings:
                conflicts.append("Import into a new profile or omit config to retain its settings.")
            for field, label in PROFILE_DEFINITIONS.items():
                current = previous.get(field, {})
                incoming = config.get(field, {})
                conflicts.extend(f"{label} already exists with different settings: {name}."
                                 for name in sorted(incoming.keys() & current.keys()) if incoming[name] != current[name])
                if incoming or (guided and field in config):
                    merged_config[field] = {**current, **incoming}
        for key, item, _, _ in prepared:
            if conn.execute("SELECT 1 FROM connections WHERE key=?", (key,)).fetchone():
                conflicts.append(f"Bank key already exists: {key}.")
            elif item.get("item_id") and conn.execute("SELECT 1 FROM connections WHERE environment=? AND item_id=?", (env, item["item_id"])).fetchone():
                conflicts.append(f"Bank {key} already has connection history in this environment.")
        destination_updates = {}
        for key in destinations.keys() - seen:
            row = conn.execute("SELECT config FROM connections WHERE key=? AND profile=? AND environment=? AND status!='disconnected'", (key, profile_id, env)).fetchone()
            if not row:
                conflicts.append(f"CSV destination has no matching bank in this profile: {key}.")
            elif conn.execute("SELECT 1 FROM jobs WHERE bank_key=? AND state='running'", (key,)).fetchone():
                conflicts.append(f"Wait for the running job before changing the CSV destination for {key}.")
            else:
                destination_updates[key] = {**db.decrypt(row["config"]), "destination": destinations[key]}
        banks = [(key, bank) for key, _, _, bank in prepared] + list(destination_updates.items())
        for key, bank in banks:
            missing_direct = missing_direct_profiles(merged_config, bank.get("accounts", {}))
            conflicts.extend(f"Bank {key} uses an unavailable direct mode profile: {name}." for name in sorted(missing_direct))
        used_profiles = {mapping["importer_profile"] for _, bank in banks for mapping in bank.get("accounts", {}).values() if mapping.get("importer_profile")}
        missing = used_profiles - merged_config.get("importer_profiles", {}).keys()
        if preview:
            direct_names = sorted(config.get("direct_profiles", {}))
            return {"profile": profile_id, "new_profile": not existing, "environment": env,
                    "importer_profiles": sorted(config.get("importer_profiles", {})),
                    **({"direct_profiles": direct_names} if direct_names else {}), "conflicts": conflicts,
                    "mode": merged_config.get("mode", "importer"), "dry_run": merged_config.get("dry_run", True),
                    "warnings": [f"Configure the importer profile {name} before delivering CSVs." for name in sorted(missing)],
                    "banks": [{"key": key, "mappings": len(bank.get("accounts", {})), "ignored": len(bank.get("ignore_accounts", [])),
                               "account_mappings": [{"account": account, "firefly_account_id": mapping["firefly_account_id"],
                                                     "currency": mapping["currency"], "importer_profile": mapping.get("importer_profile", ""),
                                                     **({"direct_profile": mapping["direct_profile"]} if mapping.get("direct_profile") else {})}
                                                    for account, mapping in bank.get("accounts", {}).items()],
                               "destination": bank.get("destination", "Default export directory"),
                               "action": "Update destination" if key in destination_updates else "Import bank"}
                              for key, bank in banks]}
        if conflicts:
            raise MigrationConflict(conflicts[0])
        if not existing:
            conn.execute("INSERT INTO profiles VALUES (?,?,?)", (profile_id, str(data.get("name", profile_id))[:120], db.encrypt(merged_config)))
        elif merged_config != previous:
            conn.execute("UPDATE profiles SET config=? WHERE id=?", (db.encrypt(merged_config), profile_id))
        for key, bank_config in destination_updates.items():
            conn.execute("UPDATE connections SET config=? WHERE key=?", (db.encrypt(bank_config), key))
        for key, item, metadata, connection_config in prepared:
            # Fail atomically if any key exists; no silent overwrite of ownership,
            # cursor or active jobs. Existing ledger/cursors are never deleted.
            conn.execute("INSERT INTO connections(key,profile,environment,item_id,institution_id,institution_name,token,config,metadata,created) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (key, profile_id, env, item.get("item_id") or "unresolved:" + key, item.get("institution_id"),
                 str(item.get("institution_name") or "Imported bank")[:160], db.encrypt(item["access_token"]),
                 db.encrypt(connection_config), db.encrypt(metadata), time.time()))
            db.enqueue(key, "migration", conn)
    return len(prepared)
