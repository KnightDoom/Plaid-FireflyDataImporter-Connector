"""Service entry point for network roles, background work, and console tasks."""
from __future__ import annotations

import argparse
import errno
import getpass
import json
import logging
import os
import sqlite3
import sys
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from werkzeug.security import generate_password_hash
from portalocker.exceptions import LockException


LOG = logging.getLogger("connector")
SERVICE_ROLES = {"admin", "webhook", "worker"}


def configure_service_logging(role):
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(f"%(asctime)s %(levelname)s {role}: %(message)s"))
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)
    # Keep service status separate from legacy transaction and balance logs.
    LOG.propagate = False
    return handler


class CommandError(ValueError):
    """An operator-facing error raised in this module with a fixed message."""


def safe_error_detail(error):
    if type(error) is CommandError:
        return str(error)
    # Filesystem, configuration and provider errors can contain raw inputs.
    if isinstance(error, FileNotFoundError):
        return "A required file or directory was not found. Check the configured paths and mounted secrets."
    if isinstance(error, FileExistsError):
        return "The output file already exists. Choose a new path."
    if isinstance(error, PermissionError):
        return "Permission denied. Check access to the configured files and directories."
    if isinstance(error, json.JSONDecodeError):
        return "Invalid JSON. Check the input file or JSON environment settings."
    if isinstance(error, sqlite3.Error):
        from service_store import sqlite_error_detail
        return sqlite_error_detail(error)
    if isinstance(error, InvalidToken):
        return "Stored data could not be decrypted. Check that the connector key matches this database."
    if isinstance(error, ValueError):
        return "Invalid configuration or input. Check the supplied settings and files."
    return "Check the configuration, input files and database permissions."


def initialize(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    password = getpass.getpass("Choose the admin password (at least 12 characters): ")
    if len(password) < 12 or password != getpass.getpass("Confirm password: "):
        raise CommandError("Passwords must match and have at least 12 characters.")
    files = {"connector_key": Fernet.generate_key(), "admin_password_hash": generate_password_hash(password).encode()}
    for name in files:
        if (directory / name).exists():
            raise CommandError("Secret files already exist. Choose a new directory.")
    for name, content in files.items():
        fd = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
    print("Secret files created. Keep connector_key separate from database backups.")


def console():
    """Run one-shot maintenance actions in an interactive sidecar container."""
    choices = {
        "1": ("Import legacy .env configuration", "migrate-env"),
        "2": ("Back up SQLite", "backup"),
        "3": ("Export encrypted configuration", "export-recovery"),
        "4": ("Export encrypted full recovery bundle", "export-recovery"),
        "5": ("Import encrypted configuration", "import-recovery"),
        "6": ("Restore database offline", "restore"),
        "7": ("Run legacy one-shot sync offline", "legacy"),
    }
    while True:
        print("\nPlaid-Firefly console")
        for key, (label, _) in choices.items():
            print(f"  {key}. {label}")
        print("  q. Quit")
        choice = input("Select an action: ").strip().lower()
        if choice in ("q", "quit", "exit"):
            return
        if choice not in choices:
            print("Choose one of the listed actions.")
            continue
        role = choices[choice][1]
        args = argparse.Namespace(role=role, profile="default", output=None, input=None,
                                  source_key_file=None, confirm_restore=False,
                                  kind="database" if choice == "4" else "config")
        if role == "migrate-env":
            args.profile = input("Destination profile ID [default]: ").strip() or "default"
        elif role in ("backup", "export-recovery"):
            suffix = "state.sqlite" if role == "backup" else "recovery.json"
            args.output = input(f"New output path inside /config (for example /config/backups/{suffix}): ").strip()
            if not args.output:
                print("No path entered; action cancelled.")
                continue
        elif role in ("import-recovery", "restore"):
            args.input = input("Input path inside the container: ").strip()
            if not args.input:
                print("No path entered; action cancelled.")
                continue
        if role in ("restore", "legacy"):
            print("Stop admin, webhook, worker and any old sync container before this action.")
            if input("Type OFFLINE to continue: ").strip() != "OFFLINE":
                print("Action cancelled.")
                continue
            args.confirm_restore = role == "restore"
        try:
            perform(args)
        except LockException:
            print("Database is in use. Stop all running roles before an offline action.")
        except Exception as error:
            print(f"Action failed. {safe_error_detail(error)}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=["admin", "webhook", "worker", "console", "legacy", "init", "migrate-env", "backup", "restore", "export-recovery", "import-recovery"])
    parser.add_argument("--directory", default="config/secrets")
    parser.add_argument("--profile", default="default")
    parser.add_argument("--output")
    parser.add_argument("--input")
    parser.add_argument("--source-key-file")
    parser.add_argument("--confirm-restore", action="store_true")
    parser.add_argument("--kind", choices=["config", "database"], default="config")
    args = parser.parse_args()
    if args.role in SERVICE_ROLES:
        handler = configure_service_logging(args.role)
        try:
            perform(args)
        except LockException:
            LOG.error("Service could not start. The state database is locked by an offline action.")
            raise SystemExit(1) from None
        except Exception as error:
            LOG.error("Service could not start/complete. %s", safe_error_detail(error))
            raise SystemExit(1) from None
        finally:
            LOG.removeHandler(handler)
            handler.close()
        return
    if args.role == "console":
        console()
        return
    perform(args)


def perform(args):
    if args.role == "init":
        initialize(args.directory)
        return
    if args.role == "legacy":
        from plaid_firefly import main as legacy_main
        from service_locking import service_lock
        with service_lock(os.getenv("STATE_DB", "/config/state.sqlite"), exclusive=True):
            legacy_main()
        return
    from service_backup import restore_database, service_lock
    from service_store import setting
    if args.role == "restore":
        if not args.input or not args.confirm_restore:
            raise CommandError("Stop all service roles and supply --input plus --confirm-restore.")
        with Path(args.input).open("rb") as handle:
            is_sqlite = handle.read(16) == b"SQLite format 3\x00"
        password = None if is_sqlite else getpass.getpass("Recovery bundle password: ")
        source_key = Path(args.source_key_file).read_text().strip() if args.source_key_file else None
        safety = restore_database(os.getenv("STATE_DB", "/config/state.sqlite"), setting("CONNECTOR_KEY"), args.input,
            source_key=source_key, password=password, environment=os.getenv("PLAID_ENV", "sandbox"))
        print("Database restored; prior sessions revoked. A pre-restore snapshot was retained." if safety else "Database restored; prior sessions revoked.")
        return
    with service_lock(os.getenv("STATE_DB", "/config/state.sqlite")):
        run_role(args)


def run_role(args):
    from service_store import Database, DatabaseKeyError, setting
    if args.role in SERVICE_ROLES and not Path(os.getenv("STATE_DB", "/config/state.sqlite")).exists():
        LOG.warning("SQLite file missing at STATE_DB. Initializing a new database. Check the volume if state was expected.")
    try:
        database = Database()
    except DatabaseKeyError as error:
        raise CommandError(str(error)) from None
    if args.role == "worker":
        from service_worker import Worker
        try:
            worker = Worker(database)
        except ValueError:
            raise CommandError("Invalid worker configuration. Check PLAID_ENV and EXPORT_ROOT.") from None
        worker.serve()
    elif args.role == "migrate-env":
        from service_migrate import import_document
        from service_api import PlaidClient
        config = {"mode": os.getenv("MODE", "direct"), "dry_run": os.getenv("DRY_RUN", "true").lower() == "true",
            "firefly_url": os.getenv("FIREFLY_URL", ""), "firefly_token": setting("FIREFLY_TOKEN"),
            "importer_profiles": json.loads(os.getenv("IMPORTER_PROFILES_JSON", "{}")),
            "direct_profiles": json.loads(os.getenv("DIRECT_PROFILES_JSON", "{}")),
            "import_start_date": os.getenv("IMPORT_START_DATE", "")}
        count = import_document(database, {"profile": args.profile, "config": config,
            "document": {"PLAID_ENV": os.getenv("PLAID_ENV", "sandbox"), "PLAID_ITEMS_JSON": os.getenv("PLAID_ITEMS_JSON", "{}"),
                "IMPORTER_DESTINATIONS_JSON": os.getenv("IMPORTER_DESTINATIONS_JSON", "{}")}}, PlaidClient().environment)
        print(f"Imported {count} connection(s); existing ledger and cursors preserved. Configure webhook URLs after Item IDs resolve.")
    elif args.role == "backup":
        from service_backup import sqlite_snapshot
        if not args.output:
            raise CommandError("Specify --output to a protected backup path outside the public web root.")
        path = Path(args.output)
        if path.exists():
            raise CommandError("Backup target already exists. Choose a new output path.")
        sqlite_snapshot(database, path)
        print("Database backup completed. Back up the encryption key separately.")
    elif args.role == "export-recovery":
        from service_backup import export_bundle, private_file
        if not args.output:
            raise CommandError("Specify --output for the encrypted recovery JSON.")
        password = getpass.getpass("Recovery password (12+ characters): ")
        if password != getpass.getpass("Confirm recovery password: "):
            raise CommandError("Passwords do not match.")
        document = export_bundle(database, os.getenv("PLAID_ENV", "sandbox"), password, args.kind)
        private_file(args.output).write_text(json.dumps(document), encoding="utf-8")
        print("Encrypted recovery bundle exported. Protect its password separately.")
    elif args.role == "import-recovery":
        from service_backup import import_bundle
        if not args.input:
            raise CommandError("Specify --input for the configuration recovery JSON.")
        document = json.loads(Path(args.input).read_text(encoding="utf-8"))
        password = getpass.getpass("Recovery password: ")
        result = import_bundle(database, document, password, os.getenv("PLAID_ENV", "sandbox"))
        print(f"Imported {result['profiles']} profile(s); connections are paused pending review.")
    else:
        from waitress import create_server
        from service_api import create_admin, create_webhook
        try:
            app = create_admin(database) if args.role == "admin" else create_webhook(database)
        except ValueError:
            hint = "Check ADMIN_ORIGIN, ADMIN_AUTH_MODE, and sign-in secrets." if args.role == "admin" else "Check PLAID_ENV."
            raise CommandError(f"Invalid service startup configuration. {hint}") from None
        port = 8080 if args.role == "admin" else 8081
        # Waitress binds inside its container. Compose host publication controls
        # which interface is reachable; admin defaults to host loopback only.
        try:
            server = create_server(app, host=os.getenv("SERVICE_BIND", "0.0.0.0"), port=port, threads=4,
                                   channel_timeout=30, max_request_body_size=8 * 1024 * 1024 if args.role == "admin" else 65536,
                                   clear_untrusted_proxy_headers=True, expose_tracebacks=False)
        except (OSError, ValueError) as error:
            hint = "The port is already in use." if getattr(error, "errno", None) == errno.EADDRINUSE else "Check SERVICE_BIND and port availability."
            raise CommandError(f"Could not bind the HTTP listener on port {port}. {hint}") from None
        LOG.info("Ready. Listening on port %d with the state database open.", port)
        server.run()


if __name__ == "__main__":
    try:
        main()
    except LockException:
        raise SystemExit("Database is in use. Stop service roles and legacy workers before an offline restore.") from None
    except Exception as error:
        print(f"Service could not start/complete. {safe_error_detail(error)}", file=sys.stderr)
        raise SystemExit(1) from None
