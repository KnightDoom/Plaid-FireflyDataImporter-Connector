"""Durable per-Item jobs, staged sync batches, and observable account delivery."""
from __future__ import annotations

import json
import logging
import os
import random
import sqlite3
import threading
import time
from pathlib import Path

import requests

from plaid_firefly import BalanceHistoryExporter, CsvExporter, Firefly, Store, SyncError, external_id, process_item
from service_api import HOSTS, PlaidClient, PlaidFailure, account_metadata
from service_store import Database, setting, sqlite_error_detail


LOG = logging.getLogger("connector.worker")
HEARTBEAT_INTERVAL = 60


class Worker:
    def __init__(self, database=None, plaid=None, export_root=None):
        self.db = database or Database()
        self.client = plaid or PlaidClient(database=self.db)
        self.root = Path(export_root or os.getenv("EXPORT_ROOT", "/exports")).resolve()

    def stage(self, connection, guard):
        with self.db.connect() as conn:
            row = conn.execute("SELECT cursor FROM cursors WHERE item_key=?", (connection["key"],)).fetchone()
        cursor = row[0] if row else None
        updates = self.client.fetch(connection["access_token"], cursor)
        guard()
        encrypted = self.db.encrypt(updates)
        with self.db.connect(True) as conn:
            # Lease guard immediately before the short commit; no network here.
            conn.execute("INSERT INTO batches(bank_key,cursor,payload,created) VALUES (?,?,?,?)",
                (connection["key"], updates[3], encrypted, time.time()))
            conn.execute("INSERT INTO cursors VALUES (?,?) ON CONFLICT(item_key) DO UPDATE SET cursor=excluded.cursor", (connection["key"], updates[3]))

    def run_once(self):
        job = self.db.claim()
        if not job:
            return False
        lost, stop = threading.Event(), threading.Event()

        def guard():
            if lost.is_set():
                raise RuntimeError("Job lease lost.")
            self.db.lease(job)

        def heartbeat():
            while not stop.wait(30):
                try:
                    self.db.lease(job)
                except Exception:
                    lost.set()
                    return

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        with self.db.connect() as conn:
            run_id = conn.execute("INSERT INTO runs(job_id,bank_key,trigger,started,status) VALUES (?,?,?,?,'running')", (job["id"], job["bank_key"], job["trigger"], time.time())).lastrowid
        LOG.info("Started job %d (run %d).", job["id"], run_id)
        error_code, request_id, retryable, status = "", "", False, "success"
        retry_scheduled = False
        try:
            connection = self.db.connection(job["bank_key"])
            if not connection["enabled"] or connection["status"] == "disconnected":
                raise SyncError("CONNECTION_DISABLED")
            if connection["environment"] != self.client.environment:
                raise SyncError("ENVIRONMENT_MISMATCH")
            profile = self.db.profile(connection["profile"])["config"]
            item = self.client.call("/item/get", {"access_token": connection["access_token"]})["item"]
            if connection["item_id"].startswith("unresolved:"):
                with self.db.connect() as conn:
                    conn.execute("UPDATE connections SET item_id=?,institution_id=? WHERE key=?",
                        (item["item_id"], item.get("institution_id"), connection["key"]))
            if item.get("error"):
                error = item["error"]
                raise PlaidFailure(error.get("error_code", "ITEM_ERROR"))
            metadata = account_metadata(self.client.call("/accounts/get", {"access_token": connection["access_token"]}))
            connection["metadata"] = metadata
            with self.db.connect() as conn:
                conn.execute("UPDATE connections SET metadata=?,status=? WHERE key=?", (self.db.encrypt(metadata),
                    "consent_expires_" + str(item["consent_expiration_time"]) if item.get("consent_expiration_time") else "linked", connection["key"]))
            with self.db.connect() as conn:
                pending = conn.execute("SELECT * FROM batches WHERE bank_key=? AND state='pending' ORDER BY id", (connection["key"],)).fetchall()
            # Drain previously staged changes before fetching more. A partial failure
            # resumes the same batch; a new webhook's changes are fetched afterwards.
            for batch in pending:
                self.deliver(connection, profile, dict(batch), run_id, guard)
            if not profile.get("dry_run", True):
                self.stage(connection, guard)
                with self.db.connect() as conn:
                    batch = dict(conn.execute("SELECT * FROM batches WHERE bank_key=? AND state='pending' ORDER BY id LIMIT 1", (connection["key"],)).fetchone())
                self.deliver(connection, profile, batch, run_id, guard)
            else:
                # Dry run must not advance the authoritative cursor or hide history.
                with self.db.connect() as conn:
                    row = conn.execute("SELECT cursor FROM cursors WHERE item_key=?", (connection["key"],)).fetchone()
                updates = self.client.fetch(connection["access_token"], row[0] if row else None)
                self.deliver(connection, profile, {"id": None, "cursor": updates[3], "payload": self.db.encrypt(updates)}, run_id, guard)
                status = "dry_run"
            if not profile.get("dry_run", True):
                from datetime import datetime, timezone
                pulled_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
                with self.db.connect() as conn:
                    records = conn.execute("SELECT account_id,counts FROM account_runs WHERE run_id=?", (run_id,)).fetchall()
                counts = {}
                for record in records:
                    counts[record["account_id"]] = counts.get(record["account_id"], 0) + json.loads(record["counts"])["delivered"]
                with Store(self.db.path) as store:
                    store.record_balance_snapshots(connection["key"], pulled_at, store.cursor(connection["key"]) or "", metadata)
                destination = self.export_destination(connection, run_id)
                BalanceHistoryExporter({connection["key"]: str(destination)}).write(connection["key"], pulled_at, metadata, counts)
        except PlaidFailure as error:
            error_code, request_id, retryable = error.code, error.request_id, error.retryable
            status = "failed"
            with self.db.connect() as conn:
                conn.execute("UPDATE connections SET status=? WHERE key=? AND status!='disconnected'",
                    ("needs_reauthorization" if error.code in {"ITEM_LOGIN_REQUIRED", "ACCESS_NOT_GRANTED"} else error.code, job["bank_key"]))
        except SyncError as error:
            # Only fixed local messages are persisted. Never include remote bodies.
            message = str(error)
            error_code = message if message in {"MAPPING_REQUIRED", "ENVIRONMENT_MISMATCH", "CONNECTION_DISABLED", "PROFILE_INCOMPLETE"} else "DELIVERY_FAILED"
            retryable = error_code == "DELIVERY_FAILED"
            status = "awaiting_configuration" if error_code in {"MAPPING_REQUIRED", "PROFILE_INCOMPLETE"} else "failed"
        except sqlite3.Error as error:
            LOG.error("Job %d failed while accessing state. %s", job["id"], sqlite_error_detail(error))
            error_code, retryable, status = "LOCAL_PROCESSING_ERROR", True, "failed"
        except Exception:
            error_code, retryable, status = "LOCAL_PROCESSING_ERROR", True, "failed"
        finally:
            stop.set()
            thread.join(timeout=2)
            with self.db.connect(True) as conn:
                conn.execute("UPDATE runs SET finished=?,status=?,error_code=?,request_id=? WHERE id=?", (time.time(), status, error_code, request_id, run_id))
                active = conn.execute("SELECT again FROM jobs WHERE id=? AND state='running' AND lease_token=?", (job["id"], job["lease_token"])).fetchone()
                if active:
                    if retryable and job["attempts"] < 8:
                        delay = min(3600, 15 * 2 ** (job["attempts"] - 1)) + random.uniform(0, 10)
                        conn.execute("UPDATE jobs SET state='queued',available=?,last_error=?,lease_token=NULL WHERE id=?", (time.time() + delay, error_code, job["id"]))
                        retry_scheduled = True
                    else:
                        conn.execute("UPDATE jobs SET state=?,last_error=?,lease_token=NULL WHERE id=?", ("failed" if error_code else "done", error_code, job["id"]))
                        if active["again"] and not error_code:
                            self.db.enqueue(job["bank_key"], "coalesced_webhook", conn)
            level = logging.WARNING if error_code or not active else logging.INFO
            LOG.log(level, "Finished job %d (run %d) with status %s%s. See Activity & results for details.",
                    job["id"], run_id, status if active else "lease_lost", "; retry scheduled" if retry_scheduled else "")
        return True

    def export_destination(self, connection, run_id):
        try:
            destination = Path(connection["config"].get("destination") or self.root / connection["key"]).resolve()
        except (OSError, RuntimeError, ValueError):
            LOG.error("Run %d could not resolve the export directory. Check the configured path and mounted volume.", run_id)
            raise
        if not destination.is_relative_to(self.root) or destination == self.root:
            LOG.error("Run %d cannot export to the configured directory. Choose a subdirectory of EXPORT_ROOT.", run_id)
            raise SyncError("PROFILE_INCOMPLETE")
        return destination

    def deliver(self, connection, profile, batch, run_id, guard):
        added, modified, removed, cursor = self.db.decrypt(batch["payload"])
        mappings = connection["config"].get("accounts", {})
        ignored = set(connection["config"].get("ignore_accounts", []))
        ids = set(mappings) | ignored | {a["account_id"] for a in connection["metadata"]} | {tx["account_id"] for tx in added + modified + removed}
        incomplete, failures = False, False
        mode, dry_run = profile.get("mode", "importer"), profile.get("dry_run", True)
        destination = self.export_destination(connection, run_id)
        # Persist the per-account results in the encrypted batch, so a crash after
        # CSV publication reuses its deterministic filename and original payload.
        for account_id in sorted(ids):
            guard()
            account_status, error, output = "no_updates", "", ""
            local = tuple([tx for tx in rows if tx["account_id"] == account_id] for rows in (added, modified, removed)) + (cursor,)
            counts = {"added": len(local[0]), "modified": len(local[1]), "removed": len(local[2]),
                "pending": sum(bool(tx.get("pending")) for tx in local[0] + local[1]), "delivered": 0, "review": 0}
            transaction_ids = {external_id(connection["key"], tx["transaction_id"]) for tx in local[0] + local[1]}
            with Store(self.db.path) as before_store:
                before = {tx_id: before_store.seen(tx_id) for tx_id in transaction_ids}
            try:
                if account_id in ignored:
                    account_status = "ignored"
                elif account_id not in mappings:
                    account_status, incomplete = "awaiting_mapping", True
                else:
                    exporter = None
                    if mode == "importer":
                        try:
                            exporter = CsvExporter({connection["key"]: str(destination)}, profile.get("importer_profiles", {}))
                            if mappings[account_id].get("importer_profile") not in exporter.profiles:
                                raise ValueError()
                        except (SyncError, ValueError):
                            LOG.warning("Run %d cannot export CSV. Check the assigned importer profile and its configuration.", run_id)
                            raise SyncError("PROFILE_INCOMPLETE") from None
                    elif not profile.get("firefly_url") or not profile.get("firefly_token"):
                        LOG.warning("Run %d cannot deliver to Firefly. Save the Firefly URL and API token in the profile.", run_id)
                        raise SyncError("PROFILE_INCOMPLETE")
                    # CSV ledger marks commit together. A crash after file publication
                    # before this commit replays the identical batch filename/content.
                    store_class = CsvDeliveryStore if mode == "importer" else Store
                    with requests.Session() as session, store_class(self.db.path) as store:
                        firefly = Firefly(session, profile.get("firefly_url", ""), profile.get("firefly_token", ""))
                        item = {"key": connection["key"], "access_token": connection["access_token"], "accounts": {account_id: mappings[account_id]}}
                        delivered, review = process_item(item, store, session, firefly, exporter,
                            "", "", HOSTS[self.client.environment], dry_run, updates=local,
                            advance_cursor=False, start_date=profile.get("import_start_date", ""), lease_guard=guard)
                    counts.update(delivered=delivered, review=review)
                    account_status = "dry_run" if dry_run else "reconciliation_required" if review else "exported_awaiting_importer" if mode == "importer" and delivered else "imported" if delivered else "no_updates"
                    if mode == "importer" and delivered and not dry_run:
                        output = str(destination)
            except SyncError as exc:
                error = "PROFILE_INCOMPLETE" if str(exc) == "PROFILE_INCOMPLETE" else "DELIVERY_FAILED"
                account_status = "awaiting_configuration" if error == "PROFILE_INCOMPLETE" else "failed"
                incomplete |= error == "PROFILE_INCOMPLETE"
                failures |= error != "PROFILE_INCOMPLETE"
                if error == "DELIVERY_FAILED":
                    LOG.error("Run %d had a %s delivery failure for an account. See Account delivery results.",
                              run_id, "CSV" if mode == "importer" else "Firefly API")
                # Direct API delivery may have committed some transactions before
                # a later write failed. Report those successes rather than zero.
                with Store(self.db.path) as after_store:
                    counts["delivered"] = sum(before[tx_id] is None and
                        (after_store.seen(tx_id) or (None, None))[1] in {"imported", "exported"}
                        for tx_id in transaction_ids)
            with self.db.connect() as conn:
                conn.execute("INSERT INTO account_runs(run_id,account_id,status,counts,error_code,output_path) VALUES (?,?,?,?,?,?)",
                    (run_id, account_id, account_status, json.dumps(counts), error, output))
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

    def mark(self, key, fp, status, group_id=None):
        self.pending_marks.append((key, fp, status, group_id))

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is None:
                with self.db:
                    self.db.executemany("""INSERT INTO ledger VALUES (?,?,?,?)
                        ON CONFLICT(external_id) DO UPDATE SET fingerprint=excluded.fingerprint,
                        status=excluded.status,firefly_group_id=COALESCE(excluded.firefly_group_id,ledger.firefly_group_id)""", self.pending_marks)
        finally:
            self.close()
