from pathlib import Path
import unittest
from import_csv import read_export
from tests.paths import fixture


class ImportTests(unittest.TestCase):
    def test_real_browser_export(self):
        frame = read_export(fixture('collector', 'browser-vpn-proxy-20261121.csv'), ['vpn', 'proxy'])
        self.assertEqual(len(frame), 53)
        self.assertEqual(list(frame.columns), ['vpn', 'proxy', 'isPartial'])
        self.assertEqual(frame.iloc[0]['vpn'], 55)
        self.assertEqual(frame.iloc[0]['proxy'], 69)

    def test_query_order_must_match(self):
        with self.assertRaises(ValueError):
            read_export(fixture('collector', 'browser-vpn-proxy-20261121.csv'), ['proxy', 'vpn'])


if __name__ == '__main__':
    unittest.main()
