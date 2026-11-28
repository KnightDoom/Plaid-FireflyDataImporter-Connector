"""The maintenance menu selects one-shot roles without changing Compose services."""
import argparse
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import connector_service
from portalocker.exceptions import LockException
from service_locking import service_lock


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


if __name__ == "__main__":
    unittest.main()
