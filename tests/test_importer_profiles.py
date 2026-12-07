import csv
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from plaid_firefly import (BalanceHistoryExporter, CsvExporter, Store, SyncError, check_importer_profile,
                          render_importer_csv, process_item)
from export_format import cursor_hash


CHEQUING = {
    'importer_config': {'test_importer': 'chequing'},
    'csv': {
        'date_format': '%d/%m/%Y',
        'delimiter': ';',
        'decimal_separator': ',',
        'thousands_separator': '.',
        'amount_sign': 'inflow_positive',
        'columns': [
            {'header': 'Date', 'field': 'date'},
            {'header': 'Payee', 'field': 'description'},
            {'header': 'Debit', 'field': 'debit'},
            {'header': 'Credit', 'field': 'credit'},
            {'header': 'Plaid Ref', 'field': 'external_id'},
        ],
    },
}
CARD = {
    'importer_config': {'test_importer': 'credit-card'},
    'csv': {
        'date_format': '%m/%d/%Y',
        'delimiter': ',',
        'include_header': False,
        'amount_sign': 'outflow_positive',
        'columns': [
            {'header': 'Account', 'field': 'account_name'},
            {'header': 'Posted', 'field': 'date'},
            {'header': 'Description', 'field': 'description'},
            {'header': 'Amount', 'field': 'amount'},
            {'header': 'TransactionId', 'field': 'external_id'},
        ],
    },
}


def transaction(amount, txid='x1'):
    return {'date': '2026-11-08', 'amount': amount, 'name': 'Example Shop',
            'account_id': 'checking', 'transaction_id': txid,
            '_external_id': 'plaid:bank:' + txid, '_currency': 'CAD', 'pending': False}


class ProfileTests(unittest.TestCase):
    def test_chequing_split_columns_and_locale(self):
        csv_bytes = render_importer_csv([transaction('1234.50'), transaction('-42.10', 'x2')], {}, CHEQUING)
        rows = list(csv.reader(io.StringIO(csv_bytes.decode('utf-8')), delimiter=';'))
        self.assertEqual(rows[0], ['Date', 'Payee', 'Debit', 'Credit', 'Plaid Ref'])
        self.assertEqual(rows[1], ['08/11/2026', 'Example Shop', '1.234,50', '', 'plaid:bank:x1'])
        self.assertEqual(rows[2], ['08/11/2026', 'Example Shop', '', '42,10', 'plaid:bank:x2'])

    def test_card_no_header_and_positive_outflows(self):
        value = render_importer_csv([transaction('19.99'), transaction('-30.22', 'x2')],
                                    {'name': 'Visa Account'}, CARD)
        rows = list(csv.reader(io.StringIO(value.decode('utf-8'))))
        self.assertEqual(rows[0], ['Visa Account', '11/08/2026', 'Example Shop', '19.99', 'plaid:bank:x1'])
        self.assertEqual(rows[1][-2], '-30.22')

    def test_writes_csv_to_bank_destination(self):
        with tempfile.TemporaryDirectory() as tmp, patch('plaid_firefly.datetime', wraps=datetime) as clock:
            exporter = CsvExporter({'plaid-card': tmp}, {'visa-card': CARD})
            account = {'importer_profile': 'visa-card', 'name': 'Visa'}
            account_id = 'checking-1234567890'
            clock.now.return_value = datetime(2026, 12, 5, tzinfo=timezone.utc)
            output = exporter.write('plaid-card', account_id, [transaction('22.95')], account, 'cursor-1')
            self.assertEqual(output.parent, Path(tmp))
            self.assertEqual(output.name,
                             f'plaid-2026-12-05-plaid-card-1234567890-visa-card-{cursor_hash("cursor-1")}-{cursor_hash(account_id)}.csv')
            self.assertIn(b'11/08/2026', output.read_bytes())
            self.assertNotIn(b'Posted', output.read_bytes())
            config = output.with_suffix('.json')
            self.assertEqual(config.read_text(), '{"test_importer": "credit-card"}')
            clock.now.return_value = datetime(2026, 12, 6, tzinfo=timezone.utc)
            same_output = exporter.write('plaid-card', account_id, [transaction('22.95')], account, 'cursor-1')
            self.assertEqual(output, same_output)
            self.assertEqual(len(list(Path(tmp).glob('*.csv'))), 1)
            self.assertEqual(len(list(Path(tmp).glob('*.json'))), 1)
            same_suffix = exporter.write('plaid-card', 'savings-1234567890', [transaction('22.95')], account, 'cursor-1')
            self.assertNotEqual(same_suffix, output)
            aliased = exporter.write('plaid-card', account_id, [transaction('22.95')], account, 'cursor-2', account_alias='Daily Card')
            self.assertIn('plaid-2026-12-06-plaid-card-Daily_Card-visa-card-', aliased.name)
            self.assertTrue(aliased.with_suffix('.json').is_file())

    def test_mapped_account_preserves_legacy_csv_order_and_disables_old_account_mapping(self):
        profile = {**CHEQUING, 'importer_config': {
            'version': 1, 'import-account': 9,
            'column-roles': {'0': 'date_transaction', '1': 'account-id', '4': 'external-id'},
            'column-do-mapping': {'1': True, '4': False},
            'column-mapping-config': {'1': {'Example Shop': 9}},
        }}
        with tempfile.TemporaryDirectory() as tmp:
            exporter = CsvExporter({'bank': tmp}, {'chequing': profile})
            output = exporter.write('bank', 'checking', [transaction('22.95')],
                                    {'importer_profile': 'chequing', 'firefly_account_id': 7,
                                     'firefly_account_name': 'Checking; Household'}, 'cursor-1')
            sidecar = json.loads(output.with_suffix('.json').read_text())
            self.assertEqual(sidecar['import-account'], 7)
            self.assertEqual(sidecar['column-roles'],
                             ['date_transaction', '_ignore', '_ignore', '_ignore', 'external-id', 'account-id', '_ignore'])
            self.assertEqual(sidecar['column-do-mapping'], [False] * 7)
            self.assertEqual(sidecar['column-mapping-config'], {})
            with output.open(newline='', encoding='utf-8') as handle:
                row = next(csv.DictReader(handle, delimiter=';'))
            self.assertEqual(row['Plaid Ref'], 'plaid:bank:x1')
            self.assertEqual(row['Firefly account ID'], '7')
            self.assertEqual(row['Firefly account name'], 'Checking; Household')

    def test_balance_history_logs_when_destination_cannot_be_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Balance History").write_text("blocked directory", encoding="utf-8")
            exporter = BalanceHistoryExporter({"private-bank-key": tmp})
            with self.assertLogs("connector.export", level="ERROR") as logs, self.assertRaises(SyncError):
                exporter.write("private-bank-key", "2026-11-08T00:00:00Z", [], {})
            self.assertIn("Balance history export failed while creating the balance history directory", logs.output[0])
            self.assertNotIn(tmp, logs.output[0])
            self.assertNotIn("private-bank-key", logs.output[0])

    def test_unknown_profile_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            exporter = CsvExporter({'bank-chequing': tmp}, {'bank-chequing': CHEQUING})
            with self.assertRaises(SyncError):
                exporter.write('bank-chequing', 'id', [transaction('1.00')],
                               {'importer_profile': 'does-not-exist'}, 'cursor-1')
            self.assertFalse(list(Path(tmp).glob('*.csv')))

    def test_destination_is_required_for_each_bank(self):
        with tempfile.TemporaryDirectory() as tmp:
            exporter = CsvExporter({'other-bank': tmp}, {'bank-chequing': CHEQUING})
            with self.assertRaises(SyncError):
                exporter.write('bank-chequing', 'id', [transaction('1.00')],
                               {'importer_profile': 'bank-chequing'}, 'cursor-1')

    def test_importer_json_is_required(self):
        profile = dict(CARD)
        profile.pop('importer_config')
        with self.assertRaises(SyncError):
            check_importer_profile(profile)

    def test_invalid_relative_destination(self):
        with self.assertRaises(SyncError):
            CsvExporter({'bank-chequing': 'relative/path'}, {'bank-chequing': CHEQUING})

    def test_external_id_required(self):
        invalid = {'importer_config': {'x': 'y'}, 'csv': {'columns': [{'field': 'date', 'header': 'Date'}]}}
        with self.assertRaises(SyncError):
            check_importer_profile(invalid)

    def test_missing_profile_preserves_cursor(self):
        class NoMatches:
            def find(self, ext):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            with Store(str(Path(tmp) / 's.db')) as store:
                exporter = CsvExporter({'bank': tmp}, {'bank-chequing': CHEQUING})
                item = {'key': 'bank', 'access_token': 'token',
                        'accounts': {'checking': {'currency': 'CAD', 'firefly_account_id': 4,
                                                  'importer_profile': 'not-configured'}}}
                with patch('plaid_firefly.fetch_updates', return_value=([transaction('22.01')], [], [], 'newcursor')):
                    with self.assertRaises(SyncError):
                        process_item(item, store, None, NoMatches(), exporter, 'client', 'secret', 'host', False)
                self.assertIsNone(store.cursor('bank'))
                self.assertFalse(list(Path(tmp).glob('*.csv')))

    def test_export_marks_rows_and_advances_cursor_after_write(self):
        class NoMatches:
            def find(self, ext):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            with Store(str(Path(tmp) / 's.db')) as store:
                exporter = CsvExporter({'bank': tmp}, {'bank-chequing': CHEQUING})
                item = {'key': 'bank', 'access_token': 'token',
                        'accounts': {'checking': {'currency': 'CAD', 'firefly_account_id': 4,
                                                  'importer_profile': 'bank-chequing'}}}
                with patch('plaid_firefly.fetch_updates',
                           return_value=([transaction('22.01')], [], [], 'newcursor')):
                    process_item(item, store, None, NoMatches(), exporter,
                                 'client', 'secret', 'host', False)
                self.assertEqual(store.cursor('bank'), 'newcursor')
                self.assertEqual(store.seen('plaid:bank:x1')[1], 'exported')
                self.assertEqual(len(list(Path(tmp).glob('*.csv'))), 1)

    def test_encoding_excel_bom(self):
        bom = dict(CARD)
        bom['csv'] = dict(CARD['csv'], encoding='utf-8-sig')
        self.assertTrue(render_importer_csv([transaction('1.00')], {}, bom).startswith(b'\xef\xbb\xbf'))


if __name__ == '__main__':
    unittest.main()
