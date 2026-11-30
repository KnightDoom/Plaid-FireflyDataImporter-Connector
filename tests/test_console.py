"""The maintenance menu selects one-shot roles without changing Compose services."""
import argparse
import io
import os
import runpy
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cryptography.fernet import Fernet
import connector_service
from portalocker.exceptions import LockException
from service_locking import service_lock
from service_store import setting


class ConsoleTests(unittest.TestCase):
    def test_console_dispatch_and_offline_confirmation(self):
        answers = ["2", "/config/backups/state.sqlite", "6", "/config/backups/full.json", "cancel", "q"]
        with patch("builtins.input", side_effect=answers), patch.object(connector_service, "perform") as perform:
            connector_service.console()
        self.assertEqual(perform.call_count, 1)
        self.assertEqual(perform.call_args.args[0].role, "backup")
        self.assertEqual(perform.call_args.args[0].output, "/config/backups/state.sqlite")

    def test_restore_menu_sets_explicit_confirmation(self):
        answers = ["6", "/config/backups/full.json", "OFFLINE", "q"]
        with patch("builtins.input", side_effect=answers), patch.object(connector_service, "perform") as perform:
            connector_service.console()
        args = perform.call_args.args[0]
        self.assertEqual(args.role, "restore")
        self.assertTrue(args.confirm_restore)
        self.assertEqual(args.input, "/config/backups/full.json")

    def test_legacy_cannot_run_while_service_lock_is_held(self):
        with tempfile.TemporaryDirectory() as directory:
            state = str(Path(directory) / "state.sqlite")
            with patch.dict(os.environ, {"STATE_DB": state}), service_lock(state):
                with self.assertRaises(LockException):
                    connector_service.perform(argparse.Namespace(role="legacy"))

    def test_console_uses_safe_hint_for_unexpected_errors(self):
        output = io.StringIO()
        credential = "mock-unlabelled-credential"
        answers = ["2", "/config/backups/state.sqlite", "q"]
        with patch("builtins.input", side_effect=answers), redirect_stdout(output), patch.object(
                connector_service, "perform", side_effect=PermissionError(f"Cannot open {credential}")):
            connector_service.console()
        self.assertIn("Action failed. Permission denied.", output.getvalue())
        self.assertNotIn(credential, output.getvalue())

    def test_startup_does_not_print_exception_detail_from_secret_file(self):
        output = io.StringIO()
        credential = "mock-file-credential"
        script = connector_service.__file__

        def reject_key():
            raise ValueError(f"Could not load {setting('CONNECTOR_KEY')}")

        with tempfile.TemporaryDirectory() as directory:
            secret_file = Path(directory) / "key"
            secret_file.write_text(credential, encoding="utf-8")
            settings = {"STATE_DB": str(Path(directory) / "state.sqlite"), "CONNECTOR_KEY_FILE": str(secret_file)}
            with patch.dict(os.environ, settings), patch.object(sys, "argv", [script, "admin"]), redirect_stderr(output), patch(
                    "service_store.Database", side_effect=reject_key):
                with self.assertRaises(SystemExit) as exit_error:
                    runpy.run_path(script, run_name="__main__")
        self.assertEqual(exit_error.exception.code, 1)
        self.assertIn("Service could not start/complete. Invalid configuration or input.", output.getvalue())
        self.assertNotIn(credential, output.getvalue())

    def test_startup_reports_invalid_sqlite_without_file_contents(self):
        output = io.StringIO()
        script = connector_service.__file__
        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "state.sqlite"
            state_file.write_bytes(b"synthetic-private-file-data")
            settings = {"STATE_DB": str(state_file), "CONNECTOR_KEY_FILE": "", "CONNECTOR_KEY": Fernet.generate_key().decode()}
            with patch.dict(os.environ, settings), patch.object(sys, "argv", [script, "worker"]), redirect_stderr(output):
                with self.assertRaises(SystemExit) as exit_error:
                    runpy.run_path(script, run_name="__main__")
        self.assertEqual(exit_error.exception.code, 1)
        self.assertIn("ERROR worker: Service could not start/complete. SQLite file is corrupt or invalid", output.getvalue())
        self.assertNotIn("synthetic-private-file-data", output.getvalue())


if __name__ == "__main__":
    unittest.main()
