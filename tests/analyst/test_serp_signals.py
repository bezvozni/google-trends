"""SERP person-vs-tool signals (issue #1): parsing and features, offline."""

import argparse
import csv
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from analyst.experiments.serp import __main__ as cli
from analyst.experiments.serp import signals


def organic(rank, domain, title, description=''):
    return dict(
        type='organic', rank_group=rank, domain=domain, url=f'https://{domain}/x', title=title, description=description
    )


def page(items, types=('organic',), status=20000):
    return {
        'tasks': [
            {
                'status_code': status,
                'status_message': 'Ok.',
                'cost': 0.002,
                'data': {'keyword': 'q'},
                'result': [{'keyword': 'q', 'item_types': list(types), 'items': items}],
            }
        ]
    }


class SignalsTest(unittest.TestCase):
    def test_kind(self):
        self.assertEqual(signals.kind(dict(domain='www.fiverr.com', title='Free AI video')), 'person')
        self.assertEqual(signals.kind(dict(domain='pro.upwork.com', title='')), 'person')
        self.assertEqual(signals.kind(dict(domain='www.capcut.com', title='Video agency')), 'tool')
        self.assertEqual(signals.kind(dict(domain='uk.indeed.com', title='Editor')), 'jobs')
        self.assertEqual(signals.kind(dict(domain='acme.io', title='AI Video Production Agency')), 'person')
        self.assertEqual(signals.kind(dict(domain='acme.io', title='Free AI Video Generator Online')), 'tool')
        self.assertEqual(signals.kind(dict(domain='acme.io', title='Free AI video services')), 'other')
        self.assertEqual(signals.kind(dict(domain='notfiverr.com', title='')), 'other')

    def test_serp_and_features(self):
        items = [
            organic(2, 'www.fiverr.com', 'Hire AI video creators'),
            organic(1, 'studio.io', 'AI video production studio'),
            organic(3, 'capcut.com', 'CapCut'),
            organic(4, 'blog.io', 'What is AI video'),
            dict(
                type='paid',
                rank_group=1,
                domain='agency.co',
                title='AI video agency',
                extra={'description': 'Get a quote'},
            ),
            dict(type='local_pack', rank_group=1, domain=None, title='Studio near you'),
        ]
        p = signals.serp(page(items, types=('organic', 'paid', 'local_pack')))
        self.assertEqual([i['domain'] for i in p['organic']], ['studio.io', 'www.fiverr.com', 'capcut.com', 'blog.io'])
        self.assertEqual(p['ads'][0]['description'], 'Get a quote')
        f = signals.features(p, {'cpc': 4.2, 'search_volume': 90})
        self.assertEqual((f['person_share'], f['tool_share'], f['marketplace']), (0.5, 0.25, 1))
        self.assertEqual((f['ads'], f['ads_person'], f['local_pack'], f['cpc']), (1, 1, 1, 4.2))
        self.assertAlmostEqual(f['score'], 0.35)

    def test_hidden_domain_behind_google_redirect(self):
        hidden = dict(
            type='organic',
            rank_group=1,
            domain='google.com',
            url='https://google.com/goto?url=CAES',
            title='Free AI Video Generator',
        )
        self.assertEqual(signals.site(dict(hidden, breadcrumb='https://creatify.ai › Features')), 'creatify.ai')
        self.assertEqual(
            signals.site(dict(hidden, breadcrumb='55K+ views', website_name='YouTube · Malva AI')), 'youtube.com'
        )
        self.assertEqual(signals.site(dict(hidden, url='https://www.google.com/maps')), 'google.com')
        p = signals.serp(page([dict(hidden, breadcrumb='55K+ views', website_name='YouTube · Malva AI')]))
        self.assertEqual(signals.kind(p['organic'][0]), 'other')

    def test_failed_task_and_empty_page(self):
        with self.assertRaises(ValueError):
            signals.serp(page([], status=40501))
        f = signals.features(signals.serp(page([])))
        self.assertEqual((f['person_share'], f['ads'], f['cpc']), (0.0, 0, None))

    def test_volumes(self):
        answer = {
            'tasks': [
                {
                    'status_code': 20000,
                    'result': [
                        {
                            'keyword': 'ai video agency',
                            'search_volume': 170,
                            'cpc': 12.5,
                            'competition_index': 40,
                            'low_top_of_page_bid': 3.0,
                            'high_top_of_page_bid': 15.0,
                        }
                    ],
                }
            ]
        }
        self.assertEqual(signals.volumes(answer)['ai video agency']['cpc'], 12.5)

    def test_auc(self):
        self.assertEqual(signals.auc([3, 2], [1, 0]), 1.0)
        self.assertEqual(signals.auc([1], [1]), 0.5)
        self.assertIsNone(signals.auc([None], [1]))

    def test_sample_labels(self):
        path = Path(signals.__file__).with_name('sample_v1.csv')
        with open(path, encoding='utf-8', newline='') as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len({r['term'] for r in rows}), len(rows))
        self.assertTrue({r['label'] for r in rows} <= {'person', 'tool', 'unclear', 'info'})
        self.assertTrue(all(len(r['term']) <= 80 for r in rows))


class CliTest(unittest.TestCase):
    def test_jev_labels_from_mark(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'q.sqlite'
            con = sqlite3.connect(db)
            con.execute('CREATE TABLE mark(term, root, name, value, label)')
            con.executemany(
                'INSERT INTO mark VALUES(?,?,?,?,?)',
                [
                    ('a', 'ai video', 'jev', 0.9, 'yes'),
                    ('a', 'ai video', 'jev_neighbour', 0.96, 'no'),
                    ('b', 'ai video', 'jev_neighbour', 0.97, 'adjacent'),
                    ('c', 'other', 'jev', 0.8, 'yes'),
                    ('d', 'ai video', 'embed', 0.7, None),
                ],
            )
            con.commit()
            con.close()
            self.assertEqual(cli.jev(str(db)), {'a': 'yes', 'b': 'adjacent'})

    def test_budget_checked_before_buying_ads(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(cli, 'OUT', Path(tmp)),
            mock.patch.object(cli, 'post') as post,
        ):
            args = argparse.Namespace(sample='v1', limit=2, budget_usd=0.05, no_ads=False)
            self.assertEqual(cli.fetch(args), 0)
            post.assert_not_called()


if __name__ == '__main__':
    unittest.main()
