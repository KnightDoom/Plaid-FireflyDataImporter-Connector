"""Plaid Transactions Sync -> Firefly III (API or Data Importer).

Reference implementation for a single-instance scheduled Kubernetes CronJob.
Secrets are read from environment variables sourced from a SOPS-encrypted
Kubernetes Secret; sqlite on a PVC stores cursors and minimal metadata.
"""
from __future__ import annotations

import csv
import errno
import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import sys
import uuid
from contextlib import suppress
from decimal import Decimal
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import requests
from direct_profiles import OMIT_COUNTERPARTY, check_direct_profiles, direct_payload_overrides, direct_source, direct_tags
from export_format import DEFAULT_FILENAME, cursor_hash, export_filename, path_component, template_values

LOG = logging.getLogger("plaid_firefly")
FIREFLY_LOG = logging.getLogger("connector.firefly")
EXPORT_LOG = logging.getLogger("connector.export")
PLAID_HOSTS = {
    "sandbox": "https://sandbox.plaid.com",
    "development": "https://development.plaid.com",
    "production": "https://production.plaid.com",
}


class SyncError(RuntimeError):
    pass


class DirectSourceError(SyncError):
    def __init__(self, code, external_id):
        super().__init__(code)
        self.external_id = external_id


class DeliveryError(SyncError):
    """A delivery failure with a diagnostic safe to show in admin job history."""

    def __init__(self, message, diagnostic=None, *, external_id=None, firefly_payload=None):
        super().__init__(message)
        self.diagnostic = diagnostic or message
        self.external_id = external_id
        self.firefly_payload = firefly_payload


FIREFLY_FIELDS = {
    "transactions": "transaction payload", "type": "transaction type",
    "source_id": "From account ID", "source_name": "From account name",
    "destination_id": "To account ID", "destination_name": "To account name",
    "currency_id": "currency ID", "currency_code": "currency code",
    "amount": "amount", "description": "description", "date": "transaction date",
    "book_date": "book date", "process_date": "process date", "notes": "notes",
    "category_id": "category ID", "category_name": "category name",
    "tags": "tags", "external_id": "external ID", "internal_reference": "internal reference",
}


def firefly_description_diagnostic(messages):
    if not isinstance(messages, list):
        return ""
    for value in messages:
        if not isinstance(value, str):
            continue
        if duplicate := re.fullmatch(r"Duplicate of transaction #([0-9]{1,19})\.?", value.strip(), re.I):
            group_id = int(duplicate[1])
            conflict = f"Firefly transaction #{group_id}" if group_id else "an existing Firefly transaction"
            return f"Firefly detected a duplicate of {conflict}. Review the matching transaction before retrying."
        if re.search(r"\b(?:is required|must have a value|must not be (?:empty|blank))\.?$", value.strip(), re.I):
            return "Firefly requires a non-empty description. Check the Description sources in the Direct Mode Profile."
        if re.search(r"\b(?:must not be greater than|may not be greater than|must not exceed) [0-9]+ characters\.?$", value.strip(), re.I):
            return "Firefly rejected the description length. Choose a shorter Description source in the Direct Mode Profile."
    return ""


def firefly_write_diagnostic(response):
    status = response.status_code
    message = f"Firefly rejected the transaction (HTTP {status})."
    if status == 422:
        try:
            errors = response.json().get("errors")
        except (AttributeError, ValueError):
            errors = None
        if isinstance(errors, dict):
            fields = {}
            unresolved_accounts = {}
            description_reason = ""
            for key, messages in errors.items():
                # Keep only API field names. Firefly can echo transaction values in its messages.
                field = re.sub(r"^transactions\.\d+\.", "", key) if isinstance(key, str) else ""
                if re.fullmatch(r"tags\.\d+", field):
                    field = "tags"
                if field == "description":
                    description_reason = firefly_description_diagnostic(messages)
                    if description_reason:
                        continue
                if field in FIREFLY_FIELDS:
                    fields[field] = FIREFLY_FIELDS[field]
                account = {"source_id": "From account", "source_name": "From account",
                           "destination_id": "To account", "destination_name": "To account"}.get(field)
                if account and isinstance(messages, list) and any(
                    isinstance(value, str) and re.search(r"could not find a valid|need to get a valid", value, re.I)
                    for value in messages
                ):
                    unresolved_accounts[account] = None
            if description_reason:
                message += " " + description_reason
            if fields:
                if unresolved_accounts:
                    message += " Firefly could not resolve the " + " or ".join(unresolved_accounts) + "."
                return message + " Check " + ", ".join(fields.values()) + " in the account mapping or delivery profile."
            if description_reason:
                return message
        return message + " Firefly reported a validation error. Check the account mapping and delivery profile."
    hint = {
        401: "Check the Firefly API token.",
        403: "Check the Firefly token permissions and account access.",
        404: "Check the Firefly base URL and reverse proxy configuration.",
        409: "Check for a conflicting or duplicate transaction in Firefly.",
        429: "Firefly rate-limited the request.",
    }.get(status, "Check the Firefly server logs for this attempt." if status >= 500 else "")
    return f"{message} {hint}".rstrip()


def required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SyncError(f"Required setting {name} is missing")
    return value


def get_json_env(name: str, default: Any = None) -> Any:
    value = os.environ.get(name, "")
    return json.loads(value) if value.strip() else default


def fingerprint(tx: dict[str, Any]) -> str:
    fields = ("transaction_id", "account_id", "date", "amount", "name", "merchant_name", "iso_currency_code", "pending")
    value = {name: tx.get(name) for name in fields}
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def external_id(item_key: str, transaction_id: str) -> str:
    return f"plaid:{item_key}:{transaction_id}"


def amount_string(value: str | float | int) -> str:
    return format(abs(Decimal(str(value))), "f")


def display_name(tx: dict[str, Any]) -> str:
    return (tx.get("merchant_name") or tx.get("name") or "Unknown counterparty")[:200]


def fetch_updates(session: requests.Session, item: dict[str, Any], client_id: str, secret: str,
                  host: str, cursor: str | None) -> tuple[list[dict], list[dict], list[dict], str]:
    """Fully page from one cursor; restart the whole loop after a Plaid mutation error."""
    for attempt in range(4):
        page_cursor = cursor
        added: list[dict] = []
        modified: list[dict] = []
        removed: list[dict] = []
        while True:
            payload = {"client_id": client_id, "secret": secret,
                       "access_token": item["access_token"], "count": 500}
            if page_cursor:
                payload["cursor"] = page_cursor
            try:
                response = session.post(f"{host}/transactions/sync", json=payload, timeout=45)
            except requests.RequestException as exc:
                raise SyncError("Plaid network request failed") from exc
            if response.status_code != 200:
                try:
                    code = response.json().get("error_code", "UNKNOWN")
                except ValueError:
                    code = "UNKNOWN"
                if code == "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION":
                    LOG.warning("Plaid changed data during pagination; restarting item pagination")
                    break
                raise SyncError(f"Plaid sync request failed with HTTP {response.status_code} ({code})")
            try:
                data = response.json()
                added.extend(data["added"])
                modified.extend(data["modified"])
                removed.extend(data["removed"])
                page_cursor = data["next_cursor"]
                if not data["has_more"]:
                    return added, modified, removed, page_cursor
            except (KeyError, ValueError, TypeError) as exc:
                raise SyncError("Plaid returned an invalid sync response") from exc
        LOG.warning("Pagination retry %s of 4", attempt + 1)
    raise SyncError("Plaid pagination repeatedly mutated; cursor remains unchanged")


def fetch_balances(session: requests.Session, item: dict[str, Any], client_id: str,
                   secret: str, host: str) -> list[dict[str, Any]]:
    """Fetch the current balances for every account on a Plaid Item."""
    payload = {
        "client_id": client_id,
        "secret": secret,
        "access_token": item["access_token"],
    }
    try:
        response = session.post(f"{host}/accounts/balance/get", json=payload, timeout=45)
    except requests.RequestException as exc:
        raise SyncError("Plaid balance request failed") from exc
    if response.status_code != 200:
        try:
            code = response.json().get("error_code", "UNKNOWN")
        except ValueError:
            code = "UNKNOWN"
        raise SyncError(f"Plaid balance request failed with HTTP {response.status_code} ({code})")
    try:
        accounts = response.json()["accounts"]
    except (KeyError, ValueError, TypeError) as exc:
        raise SyncError("Plaid returned an invalid balance response") from exc
    if not isinstance(accounts, list):
        raise SyncError("Plaid returned an invalid balance account list")
    if any(not isinstance(account, dict) or not account.get("account_id") for account in accounts):
        raise SyncError("Plaid returned a balance account without an account ID")
    return accounts


HISTORY_FIELDS = {
    "account_alias": "Account Alias",
    "firefly_balance": "Firefly Balance",
    "firefly_currency_code": "Firefly Currency Code",
    "firefly_balance_fetched_at": "Firefly Balance Fetched At",
}


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, timeout=30)
        try:
            self._initialize_schema()
        except BaseException:
            self.db.close()
            raise

    def _initialize_schema(self):
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.execute("CREATE TABLE IF NOT EXISTS cursors (item_key TEXT PRIMARY KEY, cursor TEXT NOT NULL)")
        self.db.execute("""CREATE TABLE IF NOT EXISTS ledger (
            external_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
            status TEXT NOT NULL, firefly_group_id TEXT)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS balance_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_key TEXT NOT NULL,
            account_id TEXT NOT NULL,
            pulled_at TEXT NOT NULL,
            pull_cursor TEXT NOT NULL,
            account_name TEXT,
            official_name TEXT,
            current_balance TEXT,
            available_balance TEXT,
            balance_limit TEXT,
            currency_code TEXT,
            account_type TEXT,
            account_subtype TEXT,
            cursor_hash TEXT,
            account_alias TEXT,
            firefly_balance TEXT,
            firefly_currency_code TEXT,
            firefly_balance_fetched_at TEXT)""")
        balance_columns = {"account_type", "account_subtype", "cursor_hash", *HISTORY_FIELDS}
        existing = {row[1] for row in self.db.execute("PRAGMA table_info(balance_snapshots)")}
        if balance_columns - existing:
            self.db.execute("BEGIN IMMEDIATE")
            existing = {row[1] for row in self.db.execute("PRAGMA table_info(balance_snapshots)")}
            for column in sorted(balance_columns - existing):
                self.db.execute(f"ALTER TABLE balance_snapshots ADD COLUMN {column} TEXT")
        self.db.execute("""CREATE INDEX IF NOT EXISTS balance_snapshots_lookup
            ON balance_snapshots(item_key, account_id, pulled_at)""")
        self.db.commit()

    def cursor(self, key: str) -> str | None:
        row = self.db.execute("SELECT cursor FROM cursors WHERE item_key=?", (key,)).fetchone()
        return row[0] if row else None

    def seen(self, key: str) -> tuple[str, str] | None:
        row = self.db.execute("SELECT fingerprint, status FROM ledger WHERE external_id=?", (key,)).fetchone()
        return (row[0], row[1]) if row else None

    def mark(self, key: str, fp: str, status: str, group_id: str | None = None) -> None:
        with self.db:
            self.db.execute("""INSERT INTO ledger (external_id, fingerprint, status, firefly_group_id)
                VALUES (?, ?, ?, ?) ON CONFLICT(external_id) DO UPDATE SET
                fingerprint=excluded.fingerprint, status=excluded.status,
                firefly_group_id=COALESCE(excluded.firefly_group_id, ledger.firefly_group_id)""",
                (key, fp, status, group_id))

    def advance(self, item_key: str, cursor: str) -> None:
        with self.db:
            self.db.execute("""INSERT INTO cursors(item_key, cursor) VALUES (?, ?)
                ON CONFLICT(item_key) DO UPDATE SET cursor=excluded.cursor""", (item_key, cursor))

    def record_balance_snapshots(self, item_key: str, pulled_at: str, pull_cursor: str,
                                 accounts: list[dict[str, Any]], *, batch_hash=None) -> None:
        rows = []
        for account in accounts:
            account_id = str(account.get("account_id", ""))
            balances = account.get("balances") or {}
            currency = (balances.get("iso_currency_code")
                        or balances.get("unofficial_currency_code"))
            rows.append((
                item_key,
                account_id,
                pulled_at,
                pull_cursor,
                account.get("name"),
                account.get("official_name"),
                None if balances.get("current") is None else str(balances["current"]),
                None if balances.get("available") is None else str(balances["available"]),
                None if balances.get("limit") is None else str(balances["limit"]),
                currency,
                account.get("type"),
                account.get("subtype"),
                cursor_hash(pull_cursor) if batch_hash is None else batch_hash,
                *(account.get(field) for field in HISTORY_FIELDS),
                batch_hash is None, item_key, account_id, pulled_at,
            ))
        if not rows:
            return
        with self.db:
            self.db.executemany("""INSERT INTO balance_snapshots (
                item_key, account_id, pulled_at, pull_cursor, account_name,
                official_name, current_balance, available_balance, balance_limit,
                currency_code, account_type, account_subtype, cursor_hash,
                account_alias, firefly_balance, firefly_currency_code, firefly_balance_fetched_at)
                SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                WHERE ? OR NOT EXISTS (SELECT 1 FROM balance_snapshots WHERE item_key=? AND account_id=? AND pulled_at=?)""", rows)

    def balance_snapshot_details(self, item_key: str, account_id: str, pulled_at: str) -> dict | None:
        row = self.db.execute("""SELECT account_alias, firefly_balance, firefly_currency_code, firefly_balance_fetched_at
            FROM balance_snapshots WHERE item_key=? AND account_id=? AND pulled_at=? ORDER BY id LIMIT 1""",
            (item_key, account_id, pulled_at)).fetchone()
        return dict(zip(HISTORY_FIELDS, row)) if row is not None else None

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        self.close()


class Firefly:
    def __init__(self, session: requests.Session, base_url: str, token: str, *, tags=(), direct_profiles=None,
                 direct_tag_values=None, cached_balance_at_import="", lease_guard=None):
        self.session = session
        self.url = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        self.tags = tags
        self.direct_profiles = direct_profiles or {}
        self.direct_tag_values = direct_tag_values
        self.cached_balance_at_import = cached_balance_at_import
        self.lease_guard = lease_guard
        self.known_tags: set[str] | None = None

    def asset_accounts(self) -> list[dict[str, str]]:
        accounts = []
        for page in range(1, 51):
            try:
                response = self.session.get(f"{self.url}/api/v1/accounts", headers=self.headers,
                                            params={"type": "asset", "page": page, "limit": 100},
                                            timeout=10, allow_redirects=False)
            except requests.RequestException as exc:
                FIREFLY_LOG.warning("Firefly account lookup failed (%s). Check the configured URL and connectivity.", type(exc).__name__)
                raise SyncError("Could not reach Firefly to load asset accounts.") from exc
            if response.status_code != 200:
                FIREFLY_LOG.warning("Firefly account lookup returned HTTP %d.", response.status_code)
                raise SyncError(f"Firefly account lookup failed with HTTP {response.status_code}.")
            try:
                payload = response.json()
                for entry in payload["data"]:
                    attributes = entry["attributes"]
                    accounts.append({"id": str(int(entry["id"])), "name": str(attributes["name"]),
                                     "currency": str(attributes.get("currency_code") or "")})
                if page >= int(payload.get("meta", {}).get("pagination", {}).get("total_pages", 1)):
                    return accounts
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                raise SyncError("Firefly returned an invalid asset-account list.") from exc
        raise SyncError("Firefly returned too many asset-account pages. Enter the account ID manually.")

    def balance_snapshot(self, mapping: dict) -> dict[str, str]:
        account_id = str(mapping.get("firefly_account_id", ""))
        if not re.fullmatch(r"[1-9][0-9]*", account_id):
            return {}
        try:
            response = self.session.get(f"{self.url}/api/v1/accounts/{account_id}", headers=self.headers,
                                        timeout=10, allow_redirects=False)
            if response.status_code != 200:
                FIREFLY_LOG.warning("Firefly balance lookup returned HTTP %d.", response.status_code)
                return {}
            attributes = response.json()["data"]["attributes"]
            balance = attributes["current_balance"]
            if balance is None:
                return {}
            if not Decimal(str(balance)).is_finite():
                raise ValueError
            return {
                "firefly_balance": str(balance),
                "firefly_currency_code": str(attributes.get("currency_code") or ""),
                "firefly_balance_fetched_at": datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
            }
        except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
            FIREFLY_LOG.warning("Could not capture the Firefly balance (%s).", type(exc).__name__)
            return {}

    def find(self, ext_id: str) -> str | None:
        # This Firefly search operator is supported: external_id:"..."
        try:
            response = self.session.get(f"{self.url}/api/v1/search/transactions",
                                        headers=self.headers,
                                        params={"query": f'external_id:"{ext_id}"'}, timeout=45)
        except requests.RequestException as exc:
            FIREFLY_LOG.warning("Firefly transaction lookup failed (%s). Check the configured URL and connectivity.", type(exc).__name__)
            raise DeliveryError("Firefly search failed due to a network error",
                                f"Firefly duplicate check failed ({type(exc).__name__}). Check the URL and connectivity.",
                                external_id=ext_id) from exc
        if response.status_code != 200:
            FIREFLY_LOG.warning("Firefly transaction lookup returned HTTP %d.", response.status_code)
            raise DeliveryError(f"Firefly search failed with HTTP {response.status_code}",
                                f"Firefly duplicate check returned HTTP {response.status_code}. Check the URL and API token.",
                                external_id=ext_id)
        try:
            groups = response.json()["data"]
            if not isinstance(groups, list):
                raise ValueError
            for group in groups:
                transactions = group["attributes"]["transactions"]
                if not isinstance(transactions, list):
                    raise ValueError
                for entry in transactions:
                    if entry.get("external_id") == ext_id:
                        return firefly_group_id(group["id"])
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            FIREFLY_LOG.warning("Firefly transaction lookup returned an unreadable or incomplete response. Delivery will wait for a verified lookup.")
            raise DeliveryError("Firefly search response could not be verified",
                                "Firefly returned an unreadable duplicate-check response. Delivery requires a verified lookup.",
                                external_id=ext_id) from exc
        return None

    def transaction_payload(self, tx, mapping, ext_id, *, direct_tag_values=None):
        value = Decimal(str(tx["amount"]))
        if value == 0:
            FIREFLY_LOG.warning("Firefly delivery requires a mapping rule for zero-value transactions.")
            raise DeliveryError("Zero-value transactions require an explicit mapping rule", external_id=ext_id)
        account_id = str(mapping["firefly_account_id"])
        counterparty = (direct_source(tx, "merchant_name", "") or direct_source(tx, "name", "") or "Unknown counterparty")[:200]
        currency = tx.get("iso_currency_code") or mapping.get("currency")
        if not currency:
            FIREFLY_LOG.warning("Firefly delivery requires a supported transaction currency or mapped account currency.")
            raise DeliveryError("Missing supported ISO currency; configure account currency", external_id=ext_id)
        part: dict[str, Any] = {
            "type": "withdrawal" if value > 0 else "deposit",
            "amount": amount_string(tx["amount"]),
            "currency_code": currency, "description": counterparty,
            "external_id": ext_id,
        }
        tags = self.tags
        if profile_name := mapping.get("direct_profile"):
            profile = self.direct_profiles.get(profile_name)
            if profile is None:
                raise DeliveryError("PROFILE_INCOMPLETE", "The assigned Direct Mode Profile does not exist.", external_id=ext_id)
            overrides, missing = direct_payload_overrides(
                tx, profile, counterparty, cached_balance_at_import=self.cached_balance_at_import)
            if missing:
                raise DirectSourceError(missing, ext_id)
            counterparty = (None if profile.get("fields", {}).get("counterparty") == OMIT_COUNTERPARTY
                            else overrides.pop("counterparty", counterparty))
            try:
                custom_tags = direct_tags(profile_name, profile.get("tag_templates", []),
                                          direct_tag_values or self.direct_tag_values, tx)
            except ValueError:
                raise DeliveryError("PROFILE_INCOMPLETE", "An expanded Direct Mode Profile tag exceeds 255 characters. Shorten the template.",
                                    external_id=ext_id) from None
            if tag := overrides.pop("tags", ""):
                custom_tags.append(tag)
            tags = list(dict.fromkeys([*tags, *custom_tags]))
            part.update(overrides)
        if "date" not in part:
            part["date"] = tx["date"]
        if tags:
            part["tags"] = tags
        if value > 0:
            part["source_id"] = account_id
            if counterparty:
                part["destination_name"] = counterparty
        else:
            part["destination_id"] = account_id
            if counterparty:
                part["source_name"] = counterparty
        return part

    def _load_tags(self, ext_id: str) -> set[str]:
        tags: set[str] = set()
        page = 1
        while True:
            try:
                response = self.session.get(f"{self.url}/api/v1/tags", headers=self.headers,
                                            params={"page": page, "limit": 100}, timeout=10, allow_redirects=False)
            except requests.RequestException as exc:
                raise DeliveryError("Could not reach Firefly to look up import tags.", external_id=ext_id) from exc
            if response.status_code != 200:
                raise DeliveryError(f"Firefly tag lookup returned HTTP {response.status_code}.", external_id=ext_id)
            try:
                payload = response.json()
                entries = payload["data"]
                if not isinstance(entries, list):
                    raise ValueError
                for entry in entries:
                    name = entry["attributes"]["tag"]
                    if not isinstance(name, str):
                        raise ValueError
                    tags.add(name)
                if page >= int(payload.get("meta", {}).get("pagination", {}).get("total_pages", 1)):
                    return tags
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                raise DeliveryError("Firefly returned an unreadable tag list.", external_id=ext_id) from exc
            page += 1

    def _ensure_tags(self, tags: list[str], ext_id: str) -> None:
        if self.known_tags is None:
            self.known_tags = self._load_tags(ext_id)
        for tag in tags:
            if tag in self.known_tags:
                continue
            if self.lease_guard:
                self.lease_guard()
            try:
                response = self.session.post(f"{self.url}/api/v1/tags", headers=self.headers,
                                             json={"tag": tag, "date": datetime.now(timezone.utc).date().isoformat()},
                                             timeout=10, allow_redirects=False)
            except requests.RequestException as exc:
                raise DeliveryError("Could not reach Firefly to create an import tag.", external_id=ext_id) from exc
            if 200 <= response.status_code < 300:
                self.known_tags.add(tag)
                continue
            if response.status_code in (409, 422):
                # Another delivery may have created the tag after the lookup.
                self.known_tags = self._load_tags(ext_id)
                if tag in self.known_tags:
                    continue
            raise DeliveryError(f"Firefly could not create an import tag (HTTP {response.status_code}).", external_id=ext_id)

    def store(self, tx: dict[str, Any], mapping: dict[str, Any], ext_id: str, *, direct_tag_values=None) -> str:
        part = self.transaction_payload(tx, mapping, ext_id, direct_tag_values=direct_tag_values)
        if part.get("tags"):
            self._ensure_tags(part["tags"], ext_id)
            if self.lease_guard:
                self.lease_guard()
        payload = {"transactions": [part], "apply_rules": True, "error_if_duplicate_hash": True}
        try:
            response = self.session.post(f"{self.url}/api/v1/transactions", headers=self.headers,
                                         json=payload, timeout=45)
        except requests.RequestException as exc:
            # The write might already have reached Firefly. Caller must re-check by external_id.
            FIREFLY_LOG.warning("Firefly write failed (%s). The write outcome is uncertain.", type(exc).__name__)
            raise DeliveryError("Firefly write outcome uncertain; inspect/reconcile before retry",
                                f"Firefly write failed ({type(exc).__name__}). The transaction may already exist in Firefly.",
                                external_id=ext_id, firefly_payload=payload) from exc
        if not response.ok:
            FIREFLY_LOG.warning("Firefly write returned HTTP %d.", response.status_code)
            raise DeliveryError(f"Firefly rejected a transaction with HTTP {response.status_code}",
                                firefly_write_diagnostic(response), external_id=ext_id, firefly_payload=payload)
        try:
            return firefly_group_id(response.json()["data"]["id"])
        except (KeyError, ValueError, TypeError) as exc:
            FIREFLY_LOG.warning("Firefly write returned an unreadable or incomplete response. The write outcome is uncertain.")
            raise DeliveryError("Firefly write response could not be verified",
                                "Firefly returned an unreadable write response. The transaction may already exist in Firefly.",
                                external_id=ext_id, firefly_payload=payload) from exc


def firefly_group_id(value) -> str:
    if type(value) not in (str, int) or not str(value).strip():
        raise ValueError("Missing Firefly transaction group ID.")
    return str(value)


# Strict field allow-list avoids accidental attempts to read arbitrary private Plaid data.
CSV_FIELDS = {
    "date", "authorized_date", "description", "name", "merchant_name", "original_description",
    "amount", "amount_absolute", "debit", "credit", "external_id", "currency_code",
    "account_id", "account_name", "transaction_id", "payment_channel", "check_number",
    "firefly_account_id", "firefly_account_name",
    "constant", "blank",
}


def check_importer_profile(profile: dict[str, Any]) -> None:
    """Fail closed on invalid/incomplete bank-specific CSV settings."""
    if (not isinstance(profile, dict) or
            not isinstance(profile.get("importer_config"), dict) or
            not profile["importer_config"]):
        raise SyncError("Each importer profile needs a full exported importer_config JSON")
    check_csv_settings(profile.get("csv"))


def check_csv_settings(config: dict[str, Any]) -> None:
    if not isinstance(config, dict):
        raise SyncError("Each importer profile must contain csv settings")
    columns = config.get("columns")
    if not isinstance(columns, list) or not columns:
        raise SyncError("Each CSV profile needs a nonempty ordered columns array")
    if any(not isinstance(col, dict) or not isinstance(col.get("field"), str) or col["field"] not in CSV_FIELDS or
           not isinstance(col.get("header"), str) or not col["header"] for col in columns):
        raise SyncError("CSV columns must have a nonempty header and an allowed field")
    if sum(col["field"] == "external_id" for col in columns) != 1:
        raise SyncError("CSV profile must have exactly one external_id column for safe verification")
    if len({col["header"] for col in columns}) != len(columns):
        raise SyncError("CSV headers must be unique")
    if any(col["field"] == "constant" and not isinstance(col.get("value"), str) for col in columns):
        raise SyncError("CSV constant fields need a string value")
    if config.get("amount_sign", "inflow_positive") not in ("inflow_positive", "outflow_positive", "absolute"):
        raise SyncError("CSV amount_sign must be inflow_positive, outflow_positive, or absolute")
    if config.get("encoding", "utf-8") not in ("utf-8", "utf-8-sig", "cp1252", "iso-8859-1"):
        raise SyncError("CSV encoding must be utf-8, utf-8-sig, cp1252 or iso-8859-1")
    delimiter = config.get("delimiter", ",")
    if not isinstance(delimiter, str) or len(delimiter) != 1 or delimiter in ('\r', '\n', '"'):
        raise SyncError("CSV delimiter must be one valid character")
    if config.get("decimal_separator", ".") not in (".", ","):
        raise SyncError("CSV decimal_separator must be '.' or ','")
    if config.get("thousands_separator", "") not in ("", ".", ",", " "):
        raise SyncError("CSV thousands_separator must be blank, '.', ',' or space")
    if config.get("thousands_separator", "") and config.get("thousands_separator") == config.get("decimal_separator", "."):
        raise SyncError("Thousands and decimal separators cannot be the same")
    if not isinstance(config.get("date_format", "%Y-%m-%d"), str):
        raise SyncError("CSV date_format must be a Python strftime format")
    if not isinstance(config.get("include_header", True), bool):
        raise SyncError("CSV include_header must be boolean")
    if config.get("line_ending", "crlf") not in ("crlf", "lf"):
        raise SyncError("CSV line_ending must be 'crlf' or 'lf'")


def format_csv_number(amount: Decimal, config: dict[str, Any]) -> str:
    # Use Decimal all the way through to preserve the bank's exact money values.
    raw = format(amount, "f")
    negative = raw.startswith("-")
    integral, dot, fractional = raw.lstrip("-").partition(".")
    separator = config.get("thousands_separator", "")
    if separator:
        integral = separator.join(reversed([integral[max(i - 3, 0):i]
                                              for i in range(len(integral), 0, -3)]))
    formatted = integral + (config.get("decimal_separator", ".") + fractional if dot else "")
    return ("-" if negative else "") + formatted


def csv_cell(field: dict[str, str], tx: dict[str, Any], account: dict[str, Any],
             config: dict[str, Any]) -> str:
    key = field["field"]
    value = Decimal(str(tx["amount"]))  # Plaid: positive = funds leaving account.
    if key in ("date", "authorized_date"):
        raw = tx.get(key) or tx.get("date")
        return date.fromisoformat(str(raw)[:10]).strftime(config.get("date_format", "%Y-%m-%d"))
    if key in ("amount", "amount_absolute", "debit", "credit"):
        if key == "debit" and value <= 0:
            return ""
        if key == "credit" and value >= 0:
            return ""
        if key == "debit" or key == "credit" or key == "amount_absolute":
            converted = abs(value)
        elif config.get("amount_sign", "inflow_positive") == "inflow_positive":
            converted = -value
        elif config.get("amount_sign") == "absolute":
            converted = abs(value)
        else:
            converted = value
        return format_csv_number(converted, config)
    if key == "description":
        return display_name(tx)
    if key == "original_description":
        return str(tx.get("original_description") or tx.get("name") or "")
    if key == "external_id":
        return str(tx["_external_id"])
    if key == "currency_code":
        return str(tx.get("iso_currency_code") or tx.get("_currency") or "")
    if key == "account_name":
        return str(account.get("name") or "")
    if key in ("firefly_account_id", "firefly_account_name"):
        return str(account.get(key) or "")
    if key == "constant":
        return field["value"]
    if key == "blank":
        return ""
    return str(tx.get(key) or "")


def render_importer_csv(rows: list[dict[str, Any]], account: dict[str, Any],
                        profile: dict[str, Any]) -> bytes:
    check_importer_profile(profile)
    return render_csv(rows, account, profile["csv"])


def render_mock_importer_csv(config: dict[str, Any]) -> bytes:
    check_csv_settings(config)
    rows = [
        {"date": "2026-01-15", "authorized_date": "2026-01-14", "amount": amount,
         "name": description, "merchant_name": description, "original_description": description,
         "transaction_id": f"mock-transaction-{index}", "_external_id": f"plaid:mock:transaction-{index}",
         "account_id": "mock-account", "iso_currency_code": "CAD", "payment_channel": channel,
         "check_number": check_number}
        for index, (amount, description, channel, check_number) in enumerate([
            ("1234.56", "Example purchase", "in store", "1234"),
            ("-5678.90", "Example deposit", "other", ""),
        ], start=1)
    ]
    return render_csv(rows, {"name": "Mock Checking", "firefly_account_id": 1,
                             "firefly_account_name": "Example Firefly Checking"}, config)


def render_csv(rows: list[dict[str, Any]], account: dict[str, Any], config: dict[str, Any]) -> bytes:
    csv_buffer = io.StringIO(newline="")
    writer = csv.writer(csv_buffer, delimiter=config.get("delimiter", ","),
                        lineterminator="\r\n" if config.get("line_ending", "crlf") == "crlf" else "\n")
    if config.get("include_header", True):
        writer.writerow([col["header"] for col in config["columns"]])
    for tx in rows:
        writer.writerow([csv_cell(col, tx, account, config) for col in config["columns"]])
    try:
        return csv_buffer.getvalue().encode(config.get("encoding", "utf-8"))
    except UnicodeEncodeError as exc:
        raise SyncError("CSV contains data not supported by the selected bank encoding") from exc


def log_export_error(output, stage, error):
    error_name = errno.errorcode.get(error.errno, type(error).__name__)
    message = f"{output} failed while {stage} ({error_name}). Check the configured export directory, volume permissions and disk space."
    EXPORT_LOG.error("%s", message)
    return message


def importer_profile_for_account(profile, account):
    account_id = account.get("firefly_account_id")
    if not account_id:
        return profile
    columns = list(profile["csv"]["columns"])
    fields = ("firefly_account_id", "firefly_account_name")
    headers = {column["header"] for column in columns}
    for field, label in zip(fields, ("Firefly account ID", "Firefly account name")):
        if any(column["field"] == field for column in columns):
            continue
        header, suffix = label, 2
        while header in headers:
            header = f"{label} ({suffix})"
            suffix += 1
        headers.add(header)
        columns.append({"field": field, "header": header})

    config = dict(profile["importer_config"])
    legacy = config.get("version") == 1
    account_key, roles_key, flags_key, mapping_key = (
        ("import-account", "column-roles", "column-do-mapping", "column-mapping-config") if legacy
        else ("default_account", "roles", "do_mapping", "mapping")
    )
    config[account_key] = int(account_id)

    def indexed(key):
        values = config.get(key, {})
        if isinstance(values, list):
            return dict(enumerate(values))
        if isinstance(values, dict) and all(str(index).isdecimal() for index in values):
            return {int(index): value for index, value in values.items()}
        raise SyncError(f"Invalid indexed Firefly configuration field: {key}")

    roles, flags, mappings = (indexed(key) for key in (roles_key, flags_key, mapping_key))
    id_index = next(i for i, column in enumerate(columns) if column["field"] == fields[0])
    for index, column in enumerate(columns):
        role = roles.get(index, "_ignore")
        if column["field"] in fields or role == "account-id":
            role = "account-id" if index == id_index else "_ignore"
            flags[index] = False
            mappings.pop(index, None)
        roles[index] = role
    config[roles_key] = [roles[index] for index in range(len(columns))]
    config[flags_key] = [flags.get(index, False) for index in range(len(columns))]
    if mapping_key in config:
        config[mapping_key] = mappings
    return {"csv": {**profile["csv"], "columns": columns}, "importer_config": config}


class CsvExporter:
    def __init__(self, destinations: dict[str, str], profiles: dict[str, dict], *, reserve_output=None, before_publish=None,
                 custom_tag=None):
        if not isinstance(destinations, dict) or not destinations:
            raise SyncError("IMPORTER_DESTINATIONS_JSON must be a nonempty bank-to-directory mapping")
        self.destinations: dict[str, Path] = {}
        for bank_key, destination in destinations.items():
            if not isinstance(bank_key, str) or not bank_key:
                raise SyncError("CSV destination bank keys must be nonempty strings")
            if not isinstance(destination, str) or not destination.strip() or not os.path.isabs(destination):
                raise SyncError(f"CSV destination for bank {bank_key!r} must be an absolute path")
            self.destinations[bank_key] = Path(destination)
        if not isinstance(profiles, dict) or not profiles:
            raise SyncError("IMPORTER_PROFILES_JSON must be a nonempty profile mapping")
        for profile_name, profile in profiles.items():
            try:
                check_importer_profile(profile)
            except SyncError as exc:
                raise SyncError(f"Invalid importer profile {profile_name!r}: {exc}") from exc
        self.profiles = profiles
        self.reserve_output = reserve_output
        self.before_publish = before_publish
        self.custom_tag = custom_tag
        self.last_output = None
        self.row_count = 0

    def write(self, bank_key: str, account_id: str, rows: list[dict[str, Any]],
              account: dict[str, Any], batch_cursor: str, *, account_alias=None) -> Path:
        destination = self.destinations.get(bank_key)
        if destination is None:
            raise SyncError(f"No CSV destination configured for bank {bank_key!r}")
        profile_name = account.get("importer_profile")
        if not profile_name or profile_name not in self.profiles:
            raise SyncError("A mapped Plaid account lacks a valid importer_profile; nothing exported")
        try:
            profile = importer_profile_for_account(self.profiles[profile_name], account)
            csv_bytes = render_importer_csv(rows, account, profile)
        except (SyncError, ValueError) as exc:
            message = "CSV export could not format the batch. Check the profile’s encoding, date format and columns."
            EXPORT_LOG.error("%s", message)
            raise DeliveryError(message) from exc
        if self.reserve_output:
            output_path = self.reserve_output()
            destination = output_path.parent
        else:
            export_date = datetime.now(timezone.utc).date().isoformat()
            batch_hash = cursor_hash(batch_cursor)
            if account_alias or len(account_id) > 10:
                # Legacy exports share a directory across accounts.
                batch_hash = f"{batch_hash}-{cursor_hash(account_id)}"
            file_name = export_filename(DEFAULT_FILENAME, {
                "BANK_KEY": bank_key, "ACCOUNT_ID": account_id,
                "IMPORTER_PROFILE": profile_name, "CURSOR_HASH": batch_hash,
            }, account_alias=account_alias, export_date=export_date)
            # Keep the first filename when retrying a partially published batch after midnight.
            previous = Path(file_name).stem.replace(export_date, "????-??-??", 1)
            existing = sorted(path for path in destination.glob(f"{previous}.*")
                              if path.suffix in {".csv", ".json"} and path.is_file())
            output_path = existing[0].with_suffix(".csv") if existing else destination / file_name
        config_path = output_path.with_suffix(".json")
        nonce = uuid.uuid4().hex
        temporary_csv = destination / f".plaid.csv.{nonce}.tmp"
        temporary_config = destination / f".plaid.json.{nonce}.tmp"
        stage = "creating the destination directory"
        try:
            destination.mkdir(parents=True, exist_ok=True)
            stage = "writing the Firefly configuration JSON"
            importer_config = profile["importer_config"]
            if self.custom_tag:
                importer_config = {**importer_config, "custom_tag": self.custom_tag, "add_import_tag": True}
            temporary_config.write_text(
                json.dumps(importer_config, sort_keys=True),
                encoding="utf-8",
            )
            stage = "writing the temporary CSV"
            temporary_csv.write_bytes(csv_bytes)
            # Publish the config first, then the CSV. A directory watcher will
            # never see a CSV without its matching importer configuration.
            if self.before_publish:
                self.before_publish()
            stage = "publishing the Firefly configuration JSON"
            os.replace(temporary_config, config_path)
            stage = "publishing the CSV"
            os.replace(temporary_csv, output_path)
        except OSError as exc:
            diagnostic = log_export_error("CSV export", stage, exc)
            raise DeliveryError(f"Could not write CSV output for bank {bank_key!r}", diagnostic) from exc
        finally:
            for temporary in (temporary_config, temporary_csv):
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
        LOG.info("Wrote %d transactions for bank %s to %s and %s",
                 len(rows), bank_key, output_path, config_path)
        self.last_output, self.row_count = output_path, len(rows)
        return output_path


class BalanceHistoryExporter:
    """Write one balance history row per account and pull."""

    def __init__(self, destinations: dict[str, str]):
        if not isinstance(destinations, dict):
            raise SyncError("IMPORTER_DESTINATIONS_JSON must be a bank-to-directory mapping")
        self.destinations: dict[str, Path] = {}
        for bank_key, destination in destinations.items():
            if not isinstance(bank_key, str) or not bank_key:
                raise SyncError("Balance history bank keys must be nonempty strings")
            if not isinstance(destination, str) or not destination.strip() or not os.path.isabs(destination):
                raise SyncError(f"Balance history destination for bank {bank_key!r} must be an absolute path")
            self.destinations[bank_key] = Path(destination)

    def write(self, bank_key: str, pulled_at: str, accounts: list[dict[str, Any]],
              new_transactions: dict[str, int], *, batch_hash=None, account_directories=None) -> None:
        destination = self.destinations.get(bank_key)
        if destination is None:
            raise SyncError(f"No export destination configured for bank {bank_key!r}; cannot write balance history")
        history_dir = destination / "Balance History"
        stage = "creating the balance history directory"
        try:
            if account_directories is None:
                history_dir.mkdir(parents=True, exist_ok=True)
            stage = "appending a balance history row"
            for account in accounts:
                account_id = str(account["account_id"])
                balances = account.get("balances") or {}
                if account_directories is None:
                    output_path = history_dir / f"account-{path_component(account_id)}.txt"
                else:
                    account_dir = account_directories[account_id]
                    account_dir.mkdir(parents=True, exist_ok=True)
                    output_path = account_dir / "balance-history.txt"
                    if output_path.is_symlink():
                        raise DeliveryError("Balance history requires a regular file in the account directory.")
                row = {
                    "Pull Time": pulled_at,
                    "Balance": balances.get("current"),
                    "Currency Code": balances.get("iso_currency_code") or balances.get("unofficial_currency_code"),
                    "Account Type": account.get("type"),
                    "Account Subtype": account.get("subtype"),
                    "New Transactions": new_transactions.get(account_id, 0),
                }
                if batch_hash is not None:
                    row["Cursor Hash"] = batch_hash
                row.update({column: account.get(field) for field, column in HISTORY_FIELDS.items()})
                self.append_row(output_path, row)
        except OSError as exc:
            diagnostic = log_export_error("Balance history export", stage, exc)
            raise DeliveryError(f"Could not write balance history for bank {bank_key!r}", diagnostic) from exc
        LOG.info("Updated balance history for %d accounts in bank %s", len(accounts), bank_key)

    @staticmethod
    def append_row(path: Path, row: dict) -> None:
        existing_fields = []
        if path.exists() and path.stat().st_size:
            with path.open(newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                existing_fields = reader.fieldnames or []
                if "Cursor Hash" in row and any(
                    old.get("Pull Time") == row["Pull Time"] and old.get("Cursor Hash") == row["Cursor Hash"]
                    for old in reader
                ):
                    return
        fields = list(dict.fromkeys([*existing_fields, *row]))
        if not existing_fields or fields == existing_fields:
            with path.open("a", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fields, lineterminator="\n")
                if not existing_fields:
                    writer.writeheader()
                writer.writerow(row)
            return
        # Publish the expanded header and the original rows together.
        temporary = path.with_name(f".balance-history.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("x", newline="", encoding="utf-8") as target, path.open(newline="", encoding="utf-8") as source:
                writer = csv.DictWriter(target, fields, lineterminator="\n")
                writer.writeheader()
                writer.writerows(csv.DictReader(source))
                writer.writerow(row)
            temporary.replace(path)
        finally:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def process_item(item: dict[str, Any], store: Store, session: requests.Session,
                 firefly: Firefly, exporter: CsvExporter | None, client_id: str,
                 secret: str, host: str, dry_run: bool,
                 record_balances: bool = False,
                 balance_history: BalanceHistoryExporter | None = None,
                 updates: tuple | None = None, advance_cursor: bool = True,
                 start_date: str | None = None, lease_guard=None, reexport_csv: bool = False,
                 restore_missing: bool = False, report_delivery=None) -> tuple[int, int]:
    item_key = item["key"]
    if not item_key.replace("-", "").replace("_", "").isalnum():
        raise DeliveryError("Item key should contain only letters, numbers, '_' or '-'")
    old_cursor = store.cursor(item_key)
    added, modified, removed, new_cursor = (updates if updates is not None else
        fetch_updates(session, item, client_id, secret, host, old_cursor))
    if lease_guard:
        lease_guard()
    LOG.info("Item %s: %d added, %d modified, %d removed events", item_key,
             len(added), len(modified), len(removed))
    accounts = item.get("accounts", {})
    ignored = set(item.get("ignore_accounts", []))
    # Detect final posted state for each ID. Added and modified may overlap pages.
    cutoff = (os.getenv("IMPORT_START_DATE", "") if start_date is None else start_date).strip()
    if cutoff:
        try:
            date.fromisoformat(cutoff)
        except ValueError as exc:
            raise DeliveryError("IMPORT_START_DATE must be YYYY-MM-DD") from exc
    current = {tx["transaction_id"]: tx for tx in added}
    current.update({tx["transaction_id"]: tx for tx in modified})
    removed_ids = {r["transaction_id"] for r in removed}
    for tx_id in removed_ids:
        current.pop(tx_id, None)
    candidate: dict[str, list[dict]] = {}
    review = 0
    verify_destination = restore_missing and not dry_run and exporter is None
    for position, tx in enumerate(current.values(), 1):
        if report_delivery and not dry_run and exporter is None:
            report_delivery("Checking changes against the ledger and Firefly", position, len(current))
        if tx.get("pending") or (cutoff and tx["date"] < cutoff):
            continue
        a_id = tx["account_id"]
        if a_id in ignored:
            continue
        if a_id not in accounts:
            raise DeliveryError("Plaid returned a posted transaction from an unmapped account. Check the account mapping.",
                                external_id=external_id(item_key, tx["transaction_id"]))
        if tx.get("unofficial_currency_code"):
            raise DeliveryError("Unofficial currency requires an explicit conversion rule",
                                external_id=external_id(item_key, tx["transaction_id"]))
        ext_id = external_id(item_key, tx["transaction_id"])
        fp = fingerprint(tx)
        known = store.seen(ext_id)
        found = None
        if verify_destination:
            if lease_guard:
                lease_guard()
            found = firefly.find(ext_id)
        if known and (not verify_destination or found):
            if known[0] != fp and known[1] in ("imported", "exported", "review_modified", "review_removed", "review_acknowledged"):
                LOG.warning("An already-imported transaction changed; manual reconciliation required")
                review += 1
                if not dry_run:
                    store.mark(ext_id, fp, "review_modified")
            if not (reexport_csv and exporter is not None and known == (fp, "exported")):
                continue
        # Authoritative search makes recovery safe when an earlier POST succeeded but sqlite did not update.
        if not verify_destination and not dry_run and exporter is None:
            if lease_guard:
                lease_guard()
            found = firefly.find(ext_id)
        if found:
            if not dry_run:
                store.mark(ext_id, fp, "imported", found)
            continue
        tx_copy = dict(tx, _external_id=ext_id, _currency=accounts[a_id].get("currency"))
        candidate.setdefault(a_id, []).append(tx_copy)

    imported = 0
    for account_id, txs in candidate.items():
        if lease_guard:
            lease_guard()
        mapping = accounts[account_id]
        direct_profile = mapping.get("direct_profile") if exporter is None else None
        tag_options = {}
        if direct_profile and firefly.direct_tag_values is None:
            bank = {"key": item_key, "institution_name": item.get("institution_name"), "config": item}
            batch = {"id": "legacy", "created": datetime.now(timezone.utc).timestamp()}
            tag_options["direct_tag_values"] = template_values(bank, account_id, mapping, batch, new_cursor)
        if dry_run:
            if direct_profile and firefly.direct_profiles.get(direct_profile, {}).get("version") == 2:
                for tx in txs:
                    firefly.transaction_payload(tx, mapping, tx["_external_id"], **tag_options)
            LOG.info("DRY RUN: would import %d transactions into mapped account", len(txs))
            imported += len(txs)
            continue
        if exporter is None:
            for position, tx in enumerate(txs, 1):
                if lease_guard:
                    lease_guard()
                if report_delivery:
                    report_delivery("Delivering transactions to Firefly", position, len(txs))
                ext_id = tx["_external_id"]
                # Check again when doing writes to survive partial previous attempts.
                existing = firefly.find(ext_id)
                if lease_guard and not existing:
                    lease_guard()
                group = existing if existing else firefly.store(tx, mapping, ext_id, **tag_options)
                store.mark(ext_id, fingerprint(tx), "imported", group)
                imported += 1
        else:
            exporter.write(item_key, account_id, txs, accounts[account_id], new_cursor,
                           account_alias=item.get("account_aliases", {}).get(account_id))
            for tx in txs:
                store.mark(tx["_external_id"], fingerprint(tx), "exported")
                imported += 1

    for r in removed:
        if r["account_id"] in ignored:
            continue
        ext_id = external_id(item_key, r["transaction_id"])
        known = store.seen(ext_id)
        if known and known[1] != "review_removed":
            review += 1
            if not dry_run:
                store.mark(ext_id, known[0], "review_removed")
    if record_balances:
        pulled_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        balance_accounts = fetch_balances(session, item, client_id, secret, host)
        if dry_run:
            LOG.info("DRY RUN: fetched %d account balances for item %s at %s",
                     len(balance_accounts), item_key, pulled_at)
        else:
            aliases = item.get("account_aliases", {})
            for account in balance_accounts:
                account_id = str(account["account_id"])
                account["account_alias"] = aliases.get(account_id)
                if account_id not in ignored and account_id in accounts:
                    account.update(firefly.balance_snapshot(accounts[account_id]))
            store.record_balance_snapshots(item_key, pulled_at, new_cursor, balance_accounts)
            if balance_history is not None:
                balance_history.write(
                    item_key,
                    pulled_at,
                    balance_accounts,
                    {account_id: len(txs) for account_id, txs in candidate.items()},
                )
            for account in balance_accounts:
                balances = account.get("balances") or {}
                currency = (balances.get("iso_currency_code")
                            or balances.get("unofficial_currency_code") or "")
                LOG.info("Item %s balance snapshot at %s: account %s current=%s %s",
                         item_key, pulled_at, account.get("account_id", ""),
                         balances.get("current"), currency)
    if not dry_run and advance_cursor:
        store.advance(item_key, new_cursor)
    LOG.info("Item %s finished: %d imported, %d review flags, cursor %s",
             item_key, imported, review, "preserved (dry-run)" if dry_run else "advanced")
    return imported, review


def main() -> int:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    plaid_env = os.getenv("PLAID_ENV", "production")
    if plaid_env not in PLAID_HOSTS:
        raise SyncError("PLAID_ENV must be sandbox, development, or production")
    mode = os.getenv("MODE", "direct")
    if mode not in ("direct", "importer"):
        raise SyncError("MODE must be direct or importer")
    dry_run = os.getenv("DRY_RUN", "true").lower() in ("1", "true", "yes")
    record_balances = os.getenv("RECORD_ACCOUNT_BALANCES", "true").lower() in ("1", "true", "yes")
    items = get_json_env("PLAID_ITEMS_JSON", {}).get("items", [])
    if not items:
        raise SyncError("PLAID_ITEMS_JSON must define at least one linked Item")
    keys = [item["key"] for item in items]
    if len(set(keys)) != len(keys):
        raise SyncError("Item keys must be unique")
    direct_profiles = get_json_env("DIRECT_PROFILES_JSON", {}) if mode == "direct" else {}
    check_direct_profiles(direct_profiles)
    with requests.Session() as session:
        firefly = Firefly(session, required("FIREFLY_URL"), required("FIREFLY_TOKEN"), direct_profiles=direct_profiles)
        destinations = get_json_env("IMPORTER_DESTINATIONS_JSON", {})
        balance_history = BalanceHistoryExporter(destinations) if record_balances and destinations else None
        if record_balances and balance_history is None:
            LOG.warning("IMPORTER_DESTINATIONS_JSON is empty; balance history files will not be written")
        exporter = None
        if mode == "importer":
            exporter = CsvExporter(destinations,
                                   get_json_env("IMPORTER_PROFILES_JSON", {}))
        store = Store(os.getenv("STATE_DB", "/config/state.sqlite"))
        for item in items:
            process_item(item, store, session, firefly, exporter,
                         required("PLAID_CLIENT_ID"), required("PLAID_SECRET"),
                         PLAID_HOSTS[plaid_env], dry_run, record_balances, balance_history)
    return 0


if __name__ == "__main__":
    try:
        from service_locking import service_lock
        with service_lock(os.getenv("STATE_DB", "/config/state.sqlite")):
            sys.exit(main())
    except (SyncError, KeyError, ValueError, sqlite3.Error) as exc:
        # Do not log HTTP bodies, credentials, or full Plaid transactions.
        LOG.error("Sync aborted: %s", exc)
        sys.exit(1)
