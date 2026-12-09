import tempfile
import unittest
from pathlib import Path

import pandas as pd

from tests.paths import fixture
from trends.tools.import_csv import read_export

HEADER = '﻿Категорія: Усі категорії\n\nТиждень,vpn: (Увесь світ),proxy: (Увесь світ)\n'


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

    def export(self, body):
        """A synthetic browser export with the Ukrainian header of the real fixture."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / 'export.csv'
        path.write_text(HEADER + body, encoding='utf-8')
        return path

    def test_query_count_must_match(self):
        with self.assertRaises(ValueError):
            read_export(self.export('2025-11-16,55,69\n'), ['vpn'])

    def test_values_below_one_are_rejected_not_guessed(self):
        with self.assertRaises(ValueError):
            read_export(self.export('2025-11-16,55,<1\n2025-11-23,54,2\n'), ['vpn', 'proxy'])

    def test_only_sorted_weekly_indices_from_0_to_100(self):
        for body in (
            '2025-11-16,55,69\n2025-11-17,54,60\n',  # not weekly
            '2025-11-16,155,69\n2025-11-23,54,60\n',  # above 100
            '2025-11-23,55,69\n2025-11-16,54,60\n',
        ):  # not sorted
            with self.subTest(body=body), self.assertRaises(ValueError):
                read_export(self.export(body), ['vpn', 'proxy'])

    def test_current_week_is_marked_partial(self):
        today = pd.Timestamp.now(tz='UTC').tz_localize(None).normalize()
        current = today - pd.Timedelta(days=3)
        previous = current - pd.Timedelta(days=7)
        frame = read_export(self.export(f'{previous.date()},55,69\n{current.date()},54,60\n'), ['vpn', 'proxy'])
        self.assertEqual(list(frame['isPartial']), [False, True])


if __name__ == '__main__':
    unittest.main()
