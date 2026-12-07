"""Durable per-Item jobs, staged sync batches, and observable account delivery."""
from __future__ import annotations

import json
import logging
import os
import random
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

from direct_profiles import DIRECT_SOURCE_ERRORS
from export_format import DEFAULT_FILENAME, account_folder, csv_import_tag, export_filename, firefly_tags, template_values
from notifications import send_notifications
from plaid_firefly import BalanceHistoryExporter, CsvExporter, DeliveryError, DirectSourceError, Firefly, Store, SyncError, external_id, process_item
from service_api import HOSTS, PlaidClient, PlaidFailure, account_metadata
from service_store import Database, JobCancelled, setting, sqlite_error_detail


LOG = logging.getLogger("connector.worker")
HEARTBEAT_INTERVAL = 60
DELIVERY_PROGRESS_INTERVAL = 10
MISSING_DIRECT_FIELDS = set(DIRECT_SOURCE_ERRORS.values())
CONFIGURATION_ERRORS = {"MAPPING_REQUIRED", "PROFILE_INCOMPLETE"} | MISSING_DIRECT_FIELDS


class Worker:
    def __init__(self, database=None, plaid=None, export_root=None):
        self.db = database or Database()
        self.client = plaid or PlaidClient(database=self.db)
        self.root = Path(export_root or os.getenv("EXPORT_ROOT", "/exports")).resolve()

    def stage(self, connection, guard, *, run_id, report=None, replay_job_id=None, replay_start=None):
        cursor = None
        if not replay_start:
            with self.db.connect() as conn:
                row = conn.execute("SELECT cursor FROM cursors WHERE item_key=?", (connection["key"],)).fetchone()
            cursor = row[0] if row else None
        guard()
        updates = self.client.fetch(connection["access_token"], cursor, report=report)
        fetched_at = time.time()
        transactions = self.db.encrypt_run_transactions(updates)
        if replay_start:
            added, modified, removed, snapshot_cursor = updates
            snapshot = {tx["transaction_id"]: tx for tx in added + modified}
            for tx in removed:
                snapshot.pop(tx["transaction_id"], None)
            updates = (list(snapshot.values()), [], [], snapshot_cursor)
        guard()
        encrypted = self.db.encrypt(updates)
        with self.db.connect(True) as conn:
            self.db.record_run_pull(conn, run_id, "replay" if replay_start else "sync", fetched_at, transactions)
            batch_id = conn.execute("INSERT INTO batches(bank_key,cursor,payload,created,replay_job_id,replay_start) VALUES (?,?,?,?,?,?)",
                (connection["key"], updates[3], encrypted, time.time(), replay_job_id, replay_start)).lastrowid
            if not replay_start:
                conn.execute("INSERT INTO cursors VALUES (?,?) ON CONFLICT(item_key) DO UPDATE SET cursor=excluded.cursor", (connection["key"], updates[3]))
            return dict(conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone())

    def record_progress(self, run_id, message, *, level=logging.INFO):
        LOG.log(level, "Run %d: %s", run_id, message)
        try:
            with self.db.connect(timeout=1) as conn:
                conn.execute("INSERT INTO run_events(run_id,at,message) VALUES (?,?,?)", (run_id, time.time(), message))
        except sqlite3.Error as error:
            LOG.warning("Could not record progress for run %d. %s", run_id, sqlite_error_detail(error))

    def run_once(self):
        job = self.db.claim()
        if not job:
            return False
        lost, stop = threading.Event(), threading.Event()

        def guard():
            if lost.is_set():
                raise RuntimeError("Job lease lost.")
            self.db.lease(job, check_cancel=True)

        def heartbeat():
            while not stop.wait(30):
                try:
                    self.db.lease(job)
                except Exception:
                    lost.set()
                    return

        with self.db.connect(True) as conn:
            started = time.time()
            inserted = conn.execute("""INSERT INTO runs(job_id,bank_key,trigger,started,status,attempt)
                SELECT id,bank_key,trigger,?,'running',attempts FROM jobs
                WHERE id=? AND lease_token=? AND state='running' AND lease_until>?""",
                (started, job["id"], job["lease_token"], started))
            if not inserted.rowcount:
                return True
            run_id = inserted.lastrowid
        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        LOG.info("Started job %d (run %d), attempt %d.", job["id"], run_id, job["attempts"])
        error_code, request_id, retryable, status = "", "", False, "success"
        sync_status = delivery_status = "not_run"
        retry_scheduled = False
        profile = {}

        def report(message, *, level=logging.INFO):
            self.record_progress(run_id, message, level=level)

        def report_fetch(message):
            guard()
            report(message)

        def deliver_batch(batch):
            nonlocal delivery_status
            delivery_status = "failed"
            self.deliver(connection, profile, batch, run_id, guard, balances_fetched_at=balances_fetched_at)
            delivery_status = "dry_run" if profile.get("dry_run", True) else "success"

        try:
            guard()
            report("Checking the bank connection and profile.")
            connection = self.db.connection(job["bank_key"])
            if not connection["enabled"] or connection["status"] == "disconnected":
                raise SyncError("CONNECTION_DISABLED")
            if connection["environment"] != self.client.environment:
                raise SyncError("ENVIRONMENT_MISMATCH")
            profile = self.db.profile(connection["profile"])["config"]
            replay = job["trigger"].startswith("replay_from_")
            if replay and profile.get("dry_run", True):
                raise SyncError("PROFILE_INCOMPLETE")
            sync_status = "failed"
            report("Checking bank authorization with Plaid.")
            guard()
            item = self.client.call("/item/get", {"access_token": connection["access_token"]})["item"]
            guard()
            if connection["item_id"].startswith("unresolved:"):
                with self.db.connect() as conn:
                    conn.execute("UPDATE connections SET item_id=?,institution_id=? WHERE key=?",
                        (item["item_id"], item.get("institution_id"), connection["key"]))
            if item.get("error"):
                error = item["error"]
                raise PlaidFailure(error.get("error_code", "ITEM_ERROR"))
            report("Refreshing account metadata from Plaid.")
            guard()
            metadata = account_metadata(self.client.call("/accounts/get", {"access_token": connection["access_token"]}))
            balances_fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            guard()
            connection["metadata"] = metadata
            with self.db.connect() as conn:
                conn.execute("UPDATE connections SET metadata=?,status=? WHERE key=?", (self.db.encrypt(metadata),
                    "consent_expires_" + str(item["consent_expiration_time"]) if item.get("consent_expiration_time") else "linked", connection["key"]))
            with self.db.connect() as conn:
                pending = conn.execute("SELECT * FROM batches WHERE bank_key=? AND state='pending' ORDER BY id", (connection["key"],)).fetchall()
            sync_status = "not_run"
            # Drain previously staged changes before fetching more. A partial failure
            # resumes the same batch; a new webhook's changes are fetched afterwards.
            for index, batch in enumerate(pending, 1):
                report(f"Resuming staged batch {index} of {len(pending)}.")
                deliver_batch(dict(batch))
            if not profile.get("dry_run", True):
                replay_staged = False
                if replay:
                    # A retry can reach here after the staged replay was delivered.
                    with self.db.connect() as conn:
                        replay_staged = conn.execute("SELECT 1 FROM batches WHERE bank_key=? AND replay_job_id=?", (connection["key"], job["id"])).fetchone() is not None
                if not replay_staged:
                    sync_status = "failed"
                    report("Fetching transaction history from Plaid." if replay else "Fetching transaction updates from Plaid.")
                    batch = self.stage(connection, guard, run_id=run_id, report=report_fetch, replay_job_id=job["id"] if replay else None,
                                       replay_start=job["trigger"].removeprefix("replay_from_") if replay else None)
                    sync_status = "success"
                    deliver_batch(batch)
                else:
                    sync_status = "already_staged"
                if replay and profile.get("mode") == "direct":
                    # Catch up from the saved cursor so changes outside the replay
                    # date range and removal events still go through normal sync.
                    sync_status = "failed"
                    report("Fetching updates from the saved sync cursor.")
                    batch = self.stage(connection, guard, run_id=run_id, report=report_fetch)
                    sync_status = "success"
                    deliver_batch(batch)
            else:
                # Dry run must not advance the authoritative cursor or hide history.
                with self.db.connect() as conn:
                    row = conn.execute("SELECT cursor FROM cursors WHERE item_key=?", (connection["key"],)).fetchone()
                sync_status = "failed"
                report("Fetching transaction updates for a dry run.")
                guard()
                updates = self.client.fetch(connection["access_token"], row[0] if row else None, report=report_fetch)
                fetched_at = time.time()
                transactions = self.db.encrypt_run_transactions(updates)
                guard()
                with self.db.connect(True) as conn:
                    self.db.record_run_pull(conn, run_id, "dry_run", fetched_at, transactions)
                sync_status = "success"
                deliver_batch({"id": None, "created": fetched_at, "payload": self.db.encrypt(updates)})
                status = "dry_run"
        except JobCancelled:
            status = "cancelled"
            if sync_status == "failed":
                sync_status = "cancelled"
            if delivery_status == "failed":
                delivery_status = "cancelled"
        except PlaidFailure as error:
            error_code, request_id, retryable = error.code, error.request_id, error.retryable
            status = "failed"
            with self.db.connect() as conn:
                conn.execute("UPDATE connections SET status=? WHERE key=? AND status!='disconnected'",
                    ("needs_reauthorization" if error.code in {"ITEM_LOGIN_REQUIRED", "ACCESS_NOT_GRANTED"} else error.code, job["bank_key"]))
        except SyncError as error:
            # Only fixed local messages are persisted. Never include remote bodies.
            if isinstance(error, DeliveryError):
                report(error.diagnostic, level=logging.ERROR)
            message = str(error)
            error_code = message if message in CONFIGURATION_ERRORS | {"ENVIRONMENT_MISMATCH", "CONNECTION_DISABLED"} else "DELIVERY_FAILED"
            retryable = error_code == "DELIVERY_FAILED"
            status = "awaiting_configuration" if error_code in CONFIGURATION_ERRORS else "failed"
            if delivery_status == "failed" and status == "awaiting_configuration":
                delivery_status = status
        except sqlite3.Error as error:
            detail = sqlite_error_detail(error)
            report(detail, level=logging.ERROR)
            error_code, retryable, status = "LOCAL_PROCESSING_ERROR", True, "failed"
        except Exception as error:
            phase = "delivery" if delivery_status == "failed" else "sync"
            detail = f"Unexpected local error during {phase} ({type(error).__name__})."
            report(detail, level=logging.ERROR)
            error_code, retryable, status = "LOCAL_PROCESSING_ERROR", True, "failed"
        finally:
            stop.set()
            thread.join(timeout=2)
            with self.db.connect(True) as conn:
                active = conn.execute("""SELECT id,bank_key,again,cancel_requested FROM jobs
                    WHERE id=? AND state='running' AND lease_token=?""", (job["id"], job["lease_token"])).fetchone()
                if active and active["cancel_requested"] is not None and status not in {"success", "dry_run"}:
                    status = "cancelled"
                conn.execute("""UPDATE runs SET finished=?,status=?,error_code=?,request_id=?,sync_status=?,delivery_status=?
                    WHERE id=? AND status='running'""", (time.time(), status, error_code, request_id, sync_status, delivery_status, run_id))
                if active:
                    settings = self.db.settings(conn) if retryable else {}
                    if status == "cancelled":
                        self.db.finish_cancelled_job(conn, active)
                    elif retryable and job["attempts"] <= settings["job_retries"]:
                        delay = min(3600, settings["retry_delay_seconds"] * 2 ** (job["attempts"] - 1)) + random.uniform(0, 10)
                        conn.execute("UPDATE jobs SET state='queued',available=?,last_error=?,lease_token=NULL WHERE id=?", (time.time() + delay, error_code, job["id"]))
                        retry_scheduled = True
                    else:
                        conn.execute("UPDATE jobs SET state=?,last_error=?,lease_token=NULL WHERE id=?", ("failed" if error_code else "done", error_code, job["id"]))
                        if active["again"] and not error_code:
                            self.db.enqueue(job["bank_key"], "coalesced_webhook", conn)
            level = logging.WARNING if error_code or not active else logging.INFO
            safe_code = isinstance(error_code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", error_code)
            code = f" Error: {error_code}." if safe_code else ""
            retry = f" Retry scheduled in about {delay:.0f}s." if retry_scheduled else ""
            LOG.log(level, "Finished job %d (run %d) with status %s in %.1fs. Sync: %s. Delivery: %s.%s%s",
                    job["id"], run_id, status if active else "lease_lost",
                    time.time() - started, sync_status, delivery_status, code, retry)
        if active and not retry_scheduled and not profile.get("dry_run", True):
            settings = profile.get("notifications", {})
            success = status == "success"
            failure = status in {"failed", "awaiting_configuration"}
            if (success and settings.get("success")) or (failure and settings.get("failure")):
                title = "Plaid-Firefly job succeeded" if success else "Plaid-Firefly job needs attention"
                message = (f"Job {job['id']} (run {run_id}): {status.replace('_', ' ')}. "
                           f"Sync: {sync_status.replace('_', ' ')}. Delivery: {delivery_status.replace('_', ' ')}.")
                for provider, outcome in send_notifications(settings, title, message, success=success).items():
                    report(f"{provider} notification: {outcome}.",
                           level=logging.INFO if outcome == "sent" else logging.WARNING)
        return True

    def export_destination(self, connection, run_id):
        try:
            destination = Path(connection["config"].get("destination") or self.root / connection["key"]).resolve()
        except (OSError, RuntimeError, ValueError):
            detail = "Could not resolve the export directory. Check the configured path and mounted volume."
            self.record_progress(run_id, detail, level=logging.ERROR)
            raise
        if not destination.is_relative_to(self.root) or destination == self.root:
            LOG.error("Run %d cannot export to the configured directory. Choose a subdirectory of EXPORT_ROOT.", run_id)
            raise DeliveryError("PROFILE_INCOMPLETE", "Choose an export directory beneath EXPORT_ROOT.")
        return destination

    def reserve_export(self, batch_id, account_id, destination, filename, batch_hash):
        with self.db.connect(True) as conn:
            reservation = conn.execute("SELECT output_path,publishing FROM batch_exports WHERE batch_id=? AND account_id=?",
                                       (batch_id, account_id)).fetchone()
            if reservation:
                if reservation["publishing"]:
                    return self.checked_export_path(Path(reservation["output_path"]))
                conn.execute("DELETE FROM batch_exports WHERE batch_id=? AND account_id=?", (batch_id, account_id))
            path = self.checked_export_path(destination / filename)
            attempt = 0
            while path.exists() or path.is_symlink() or path.with_suffix(".json").exists() or path.with_suffix(".json").is_symlink() or conn.execute(
                "SELECT 1 FROM batch_exports WHERE output_path=?", (str(path),)
            ).fetchone():
                attempt += 1
                suffix = f"-b{batch_id}" + (f"-{attempt}" if attempt > 1 else "")
                path = destination / (Path(filename).stem + suffix + ".csv")
            conn.execute("INSERT INTO batch_exports(batch_id,account_id,output_path,cursor_hash) VALUES (?,?,?,?)",
                         (batch_id, account_id, str(path), batch_hash))
            return path

    def mark_export_publishing(self, batch_id, account_id):
        with self.db.connect(True) as conn:
            conn.execute("UPDATE batch_exports SET publishing=1 WHERE batch_id=? AND account_id=?", (batch_id, account_id))

    def checked_export_path(self, path):
        if path.parent.is_symlink() or not path.parent.resolve().is_relative_to(self.root):
            LOG.error("Account export directory must be a real directory inside EXPORT_ROOT.")
            raise DeliveryError("PROFILE_INCOMPLETE", "The account export directory must be a real directory inside EXPORT_ROOT.")
        return path

    def deliver(self, connection, profile, batch, run_id, guard, *, balances_fetched_at=None):
        guard()
        added, modified, removed, cursor = self.db.decrypt(batch["payload"])
        mappings = connection["config"].get("accounts", {})
        ignored = set(connection["config"].get("ignore_accounts", []))
        ids = set(mappings) | ignored | {a["account_id"] for a in connection["metadata"]} | {tx["account_id"] for tx in added + modified + removed}
        incomplete, failures = False, False
        missing_direct_field = ""
        mode, dry_run = profile.get("mode", "importer"), profile.get("dry_run", True)
        delivery_mode = "direct Firefly delivery" if mode == "direct" else "CSV export"
        batch_label = f"Batch {batch['id']}" if batch["id"] else "Dry run"
        self.record_progress(run_id, f"{batch_label}: {delivery_mode} for {len(ids)} accounts. "
                             f"Plaid changes: {len(added)} added, {len(modified)} modified, {len(removed)} removed.")
        destination = self.export_destination(connection, run_id)
        account_metadata_by_id = {account["account_id"]: account for account in connection["metadata"]}
        aliases = connection["config"].get("account_aliases", {})
        firefly_account_names = None
        pulled_at = datetime.fromtimestamp(batch["created"], timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        with self.db.connect() as conn:
            artifacts = {row["account_id"]: row for row in conn.execute("SELECT * FROM batch_exports WHERE batch_id=?", (batch["id"],))}
        # Keep the reserved path and delivery result alongside the staged payload
        # so a restarted worker can resume publishing the same CSV/JSON pair.
        if not ids:
            self.record_progress(run_id, "No accounts to process in this batch.")
        for index, account_id in enumerate(sorted(ids), 1):
            guard()
            account_label = f"Account {index} of {len(ids)}"
            account_started = time.monotonic()
            account_status, error, output = "no_updates", "", ""
            review_external_id = None
            diagnostic = None
            failed_transaction = None
            mapping = mappings.get(account_id, {})
            values = template_values(connection, account_id, mapping, batch, cursor)
            artifact = artifacts.get(account_id)
            account_dir = destination / account_folder(account_id, aliases.get(account_id, ""))
            if artifact and artifact["publishing"]:
                values["CURSOR_HASH"] = artifact["cursor_hash"]
                account_dir = self.checked_export_path(Path(artifact["output_path"])).parent
            local = tuple([tx for tx in rows if tx["account_id"] == account_id] for rows in (added, modified, removed)) + (cursor,)
            counts = {"added": len(local[0]), "modified": len(local[1]), "removed": len(local[2]),
                "pending": sum(bool(tx.get("pending")) for tx in local[0] + local[1]), "delivered": 0, "review": 0}
            self.record_progress(run_id, f"{account_label}: {counts['added']} added, {counts['modified']} modified, "
                                 f"{counts['removed']} removed, {counts['pending']} pending.")

            next_report = 0.0

            def report_delivery(phase, position, total):
                nonlocal next_report
                now = time.monotonic()
                if position == 1 or now >= next_report:
                    self.record_progress(run_id, f"{account_label}: {phase} ({position} of {total}).")
                    next_report = now + DELIVERY_PROGRESS_INTERVAL

            transaction_ids = {external_id(connection["key"], tx["transaction_id"]) for tx in local[0] + local[1]}
            with Store(self.db.path) as before_store:
                before = {tx_id: before_store.seen(tx_id) for tx_id in transaction_ids}
            try:
                if account_id in ignored:
                    account_status = "ignored"
                elif account_id not in mappings:
                    account_status, incomplete = "awaiting_mapping", True
                    diagnostic = "Map this account to Firefly or mark it ignored."
                elif mode == "importer" and not dry_run and artifact and artifact["delivered"] is not None:
                    output = artifact["output_path"]
                    counts["delivered"] = artifact["delivered"]
                    account_status = "exported_awaiting_importer"
                else:
                    exporter = None
                    if mode == "importer":
                        try:
                            if (not dry_run and not mapping.get("firefly_account_name") and (local[0] or local[1])
                                    and profile.get("firefly_url") and profile.get("firefly_token")):
                                if firefly_account_names is None:
                                    firefly_account_names = {}
                                    with requests.Session() as session:
                                        try:
                                            accounts = Firefly(session, profile["firefly_url"], profile["firefly_token"]).asset_accounts()
                                            firefly_account_names = {account["id"]: account["name"] for account in accounts}
                                        except SyncError:
                                            LOG.warning("Run %d could not look up the Firefly account names for CSV export.", run_id)
                                name = firefly_account_names.get(str(mapping.get("firefly_account_id")))
                                if name:
                                    mapping = {**mapping, "firefly_account_name": name}
                            values["ACCOUNT_NAME"] = (mapping.get("firefly_account_name")
                                or account_metadata_by_id.get(account_id, {}).get("name")
                                or aliases.get(account_id) or account_id)
                            filename = export_filename(connection["config"].get("export_filename_template", DEFAULT_FILENAME),
                                                       values, account_alias=aliases.get(account_id))
                            custom_tag = csv_import_tag(mapping.get("csv_custom_tag"), values)
                            def reserve_output():
                                return self.reserve_export(batch["id"], account_id, account_dir, filename, values["CURSOR_HASH"])
                            def before_publish():
                                guard()
                                self.mark_export_publishing(batch["id"], account_id)
                            exporter = CsvExporter({connection["key"]: str(destination)}, profile.get("importer_profiles", {}),
                                                   reserve_output=reserve_output, before_publish=before_publish,
                                                   custom_tag=custom_tag)
                            if mapping.get("importer_profile") not in exporter.profiles:
                                raise ValueError()
                        except (SyncError, ValueError):
                            LOG.warning("Run %d cannot export CSV. Check the importer profile, filename and CSV import tag.", run_id)
                            raise DeliveryError("PROFILE_INCOMPLETE", "Check the assigned CSV importer profile, filename and CSV import tag.") from None
                    elif not profile.get("firefly_url") or not profile.get("firefly_token"):
                        LOG.warning("Run %d cannot deliver to Firefly. Save the Firefly URL and API token in the profile.", run_id)
                        raise DeliveryError("PROFILE_INCOMPLETE", "Save the Firefly URL and API token in the profile.")
                    tags = []
                    cached_balance = ""
                    if mode == "direct":
                        try:
                            tags = firefly_tags(connection["config"].get("firefly_tag_templates", []), values)
                        except ValueError:
                            LOG.warning("Run %d cannot render the Firefly tags. Check the configured templates.", run_id)
                            raise DeliveryError("PROFILE_INCOMPLETE", "Check the bank’s Firefly tag templates and expanded tag length.") from None
                        values["ACCOUNT_NAME"] = (mapping.get("firefly_account_name")
                            or account_metadata_by_id.get(account_id, {}).get("name")
                            or aliases.get(account_id) or account_id)
                        balances = account_metadata_by_id.get(account_id, {}).get("balances") or {}
                        if balances_fetched_at and (current_balance := balances.get("current")) is not None:
                            currency = balances.get("iso_currency_code") or balances.get("unofficial_currency_code")
                            amount = f"{current_balance} {currency}" if currency else str(current_balance)
                            cached_balance = f"{amount} (fetched {balances_fetched_at})"
                    # CSV ledger marks commit together. A crash after file publication
                    # before this commit replays the identical batch filename/content.
                    store_class = CsvDeliveryStore if mode == "importer" else Store
                    with requests.Session() as session, store_class(self.db.path) as store:
                        firefly = Firefly(session, profile.get("firefly_url", ""), profile.get("firefly_token", ""),
                                          tags=tags, direct_profiles=profile.get("direct_profiles"), direct_tag_values=values,
                                          cached_balance_at_import=cached_balance, lease_guard=guard)
                        item = {"key": connection["key"], "access_token": connection["access_token"], "accounts": {account_id: mapping}}
                        delivered, review = process_item(item, store, session, firefly, exporter,
                            "", "", HOSTS[self.client.environment], dry_run, updates=local,
                            advance_cursor=False, start_date=batch.get("replay_start") or profile.get("import_start_date", ""),
                            lease_guard=guard, reexport_csv=bool(batch.get("replay_start")),
                            restore_missing=mode == "direct" and bool(batch.get("replay_start")),
                            report_delivery=report_delivery)
                        if exporter and exporter.last_output:
                            store.completed_export = (exporter.row_count, batch["id"], account_id)
                    counts.update(delivered=delivered, review=review)
                    account_status = "dry_run" if dry_run else "reconciliation_required" if review else "exported_awaiting_importer" if mode == "importer" and delivered else "imported" if delivered else "no_updates"
                    if exporter and exporter.last_output:
                        output = str(exporter.last_output)
                        account_dir = exporter.last_output.parent
            except SyncError as exc:
                message = str(exc)
                error = message if message in CONFIGURATION_ERRORS else "DELIVERY_FAILED"
                account_status = "awaiting_configuration" if error in CONFIGURATION_ERRORS else "failed"
                incomplete |= error in CONFIGURATION_ERRORS
                failures |= error == "DELIVERY_FAILED"
                if error in MISSING_DIRECT_FIELDS and not missing_direct_field:
                    missing_direct_field = error
                if isinstance(exc, (DirectSourceError, DeliveryError)):
                    review_external_id = exc.external_id
                if review_external_id:
                    # Resolve the final version of the transaction, preferring Plaid's modified entry.
                    tx = next((tx for rows in (local[1], local[0]) for tx in reversed(rows)
                               if external_id(connection["key"], tx["transaction_id"]) == review_external_id), None)
                    if tx is not None:
                        failed_transaction = self.db.encrypt({
                            "plaid": tx,
                            "firefly": exc.firefly_payload if isinstance(exc, DeliveryError) else None,
                        })
                if isinstance(exc, DeliveryError):
                    diagnostic = exc.diagnostic
                elif isinstance(exc, DirectSourceError):
                    field = "description" if error == DIRECT_SOURCE_ERRORS["description"] else "transaction date"
                    diagnostic = f"None of the selected Plaid sources supplied a valid {field}. Review the Direct Mode Profile."
                if error == "DELIVERY_FAILED":
                    diagnostic = diagnostic or "Delivery stopped before this account finished. No specific reason was recorded."
                # Direct API delivery may have committed some transactions before
                # a later write failed. Report those successes rather than zero.
                with Store(self.db.path) as after_store:
                    counts["delivered"] = sum(before[tx_id] is None and
                        (after_store.seen(tx_id) or (None, None))[1] in {"imported", "exported"}
                        for tx_id in transaction_ids)
            with self.db.connect() as conn:
                conn.execute("""INSERT INTO account_runs(run_id,account_id,status,counts,error_code,output_path,
                    review_external_id,diagnostic,failed_transaction) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (run_id, account_id, account_status, json.dumps(counts), error, output, review_external_id, diagnostic, failed_transaction))
            if diagnostic:
                level = logging.ERROR if error == "DELIVERY_FAILED" else logging.WARNING
                self.record_progress(run_id, f"{account_label}: {diagnostic}", level=level)
            if not dry_run and account_id in account_metadata_by_id and not error and account_status != "awaiting_mapping":
                guard()
                self.checked_export_path(account_dir / "balance-history.txt")
                batch_hash = values["CURSOR_HASH"]
                balance = dict(account_metadata_by_id[account_id])
                with Store(self.db.path) as store:
                    details = store.balance_snapshot_details(connection["key"], account_id, pulled_at)
                    if details is None:
                        details = {"account_alias": aliases.get(account_id)}
                        if account_id not in ignored and profile.get("firefly_url") and profile.get("firefly_token"):
                            with requests.Session() as session:
                                firefly = Firefly(session, profile["firefly_url"], profile["firefly_token"])
                                details.update(firefly.balance_snapshot(mapping))
                        guard()
                        balance.update(details)
                        store.record_balance_snapshots(connection["key"], pulled_at, cursor, [balance], batch_hash=batch_hash)
                    else:
                        balance.update(details)
                BalanceHistoryExporter({connection["key"]: str(destination)}).write(
                    connection["key"], pulled_at, [balance], {account_id: counts["delivered"]},
                    batch_hash=batch_hash, account_directories={account_id: account_dir})
            count_label = "would deliver" if dry_run else "delivered"
            self.record_progress(run_id, f"{account_label}: {account_status.replace('_', ' ')} in "
                                 f"{time.monotonic() - account_started:.1f}s. {counts['delivered']} {count_label}, "
                                 f"{counts['review']} need review.")
        if missing_direct_field:
            raise SyncError(missing_direct_field)
        if incomplete:
            raise SyncError("MAPPING_REQUIRED")
        if failures:
            raise SyncError("DELIVERY_FAILED")
        if batch["id"] and not dry_run:
            with self.db.connect() as conn:
                conn.execute("UPDATE batches SET state='delivered' WHERE id=?", (batch["id"],))

    def serve(self):
        stopping = threading.Event()
        import signal
        signal.signal(signal.SIGTERM, lambda *_: stopping.set())
        signal.signal(signal.SIGINT, lambda *_: stopping.set())
        LOG.info("Ready. Checking the state database for queued jobs.")
        next_heartbeat = time.monotonic()
        while not stopping.is_set():
            processed = self.run_once()
            now = time.monotonic()
            if now >= next_heartbeat:
                LOG.info("Heartbeat. Database reachable. %s", "Worker checked the queue and handled a job." if processed
                         else "No job ready. Waiting for work.")
                next_heartbeat = now + HEARTBEAT_INTERVAL
            if not processed:
                stopping.wait(2)
        LOG.info("Stopped.")


class CsvDeliveryStore(Store):
    def __init__(self, path):
        super().__init__(path)
        self.pending_marks = []
        self.completed_export = None

    def mark(self, key, fp, status, group_id=None):
        self.pending_marks.append((key, fp, status, group_id))

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is None:
                with self.db:
                    self.db.executemany("""INSERT INTO ledger VALUES (?,?,?,?)
                        ON CONFLICT(external_id) DO UPDATE SET fingerprint=excluded.fingerprint,
                        status=excluded.status,firefly_group_id=COALESCE(excluded.firefly_group_id,ledger.firefly_group_id)""", self.pending_marks)
                    if self.completed_export:
                        self.db.execute("UPDATE batch_exports SET delivered=? WHERE batch_id=? AND account_id=?", self.completed_export)
        finally:
            self.close()
