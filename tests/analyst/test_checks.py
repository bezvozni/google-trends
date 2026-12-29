"""Phrase checks by providers (issue #20): picking, budget, marks; offline, fake provider."""

import io
import json
import sqlite3
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from analyst.checks import providers, run
from trends.db import mark_store, schema


def organic(rank, domain, title):
    return dict(type='organic', rank_group=rank, domain=domain, url=f'https://{domain}/', title=title)


PAGES = {
    'ai video agency': [
        organic(1, 'studio.io', 'AI Video Production Agency'),
        organic(2, 'www.upwork.com', 'Hire'),
        organic(3, 'capcut.com', 'CapCut'),
        organic(4, 'blog.io', 'What is it'),
    ],
    'ai video generator': [organic(1, 'invideo.io', 'AI video'), organic(2, 'x.io', 'Free AI Video Generator')],
}


def answer(items):
    return {
        'tasks': [
            {
                'status_code': 20000,
                'cost': 0.002,
                'result': [{'keyword': 'q', 'item_types': ['organic'], 'items': items}],
            }
        ]
    }


class FakeProvider(providers.Provider):
    name = 'fake'
    can = frozenset({'serp', 'ads'})
    serp_price = 0.01
    ads_price = 0.05

    def __init__(self, fail=(), ads_error=None, told=None):
        self.serp_calls, self.ads_calls, self.fail = [], [], dict(fail)
        self.ads_error, self.told = ads_error, told  # told: the cost the service reports per call

    def serp(self, term):
        self.serp_calls.append(term)
        if term in self.fail:
            raise providers.CheckError('boom', fatal=self.fail[term])
        raw = answer(PAGES.get(term, []))
        if self.told is not None:
            raw['cost'] = self.told
        from analyst.checks import signals

        return signals.serp(raw), raw

    def ads(self, terms):
        self.ads_calls.append(list(terms))
        if self.ads_error is not None:
            raise providers.CheckError('broke off', fatal=self.ads_error)
        return {t: {'cpc': 12.5, 'search_volume': 90} for t in terms if t != 'cheap'}, {'tasks': []}


def database():
    db = sqlite3.connect(':memory:', isolation_level=None)
    db.execute('CREATE TABLE query(term TEXT PRIMARY KEY, parent TEXT, depth INTEGER, state TEXT)')
    db.execute(
        'CREATE TABLE decision(term TEXT, root TEXT, tier TEXT, rule TEXT, decided_at REAL, PRIMARY KEY(term, root))'
    )
    db.execute(
        'CREATE TABLE weight(term TEXT PRIMARY KEY, value REAL, low REAL, high REAL, anchor TEXT, '
        'measured REAL, status TEXT)'
    )
    rows = [
        ('ai video agency', 'ai video', 'main', 0.2),
        ('ai video generator', 'ai video', 'main', 0.9),
        ('cheap', 'ai video', 'main', None),
        ('lidl near me', 'ai video', 'lower', 5.0),
        ('ugc rates', 'ugc creator', 'main', 0.5),
    ]
    for term, root, tier, weight in rows:
        db.execute('INSERT INTO query VALUES(?,?,?,?)', (term, root, 1, 'done'))
        db.execute("INSERT INTO decision VALUES(?,?,?,'t',0)", (term, root, tier))
        if weight is not None:
            db.execute('INSERT INTO weight(term, value) VALUES(?,?)', (term, weight))
    schema.ensure_mark(db)
    # query_mark takes a query's root from its embedding mark.
    mark_store.put(db, [(t, r, 'embed', 0.8, None, None, 'fake', None, 0.0) for t, r, *_ in rows])
    # Jev said yes to the agency; promising queries go first whatever their weight.
    mark_store.put(db, [('ai video agency', 'ai video', 'jev', 0.9, 'yes', None, 'jev', 'q', 0.0)])
    return db


def marks(db, name):
    return {term: row for (term, _), row in mark_store.read(db, name).items()}


class ChecksTest(unittest.TestCase):
    def test_picks_main_tier_heaviest_first_and_skips_fresh_checks(self):
        db = database()
        self.assertEqual(run.pick(db, 'serp', 'ai video'), ['ai video agency', 'ai video generator', 'cheap'])
        self.assertEqual(run.pick(db, 'serp'), ['ai video agency', 'ai video generator', 'ugc rates', 'cheap'])
        mark_store.put(db, [('ai video agency', '', 'serp_score', 1.0, None, None, 'fake', 'serp-v1', 100.0)])
        self.assertEqual(run.pick(db, 'serp', 'ai video', since=50.0), ['ai video generator', 'cheap'])
        self.assertEqual(run.pick(db, 'serp', 'ai video', since=150.0)[0], 'ai video agency')  # stale
        self.assertEqual(run.pick(db, 'ads', 'ai video', since=50.0)[0], 'ai video agency')

    def test_run_writes_marks_and_keeps_raw_answers(self):
        db = database()
        fake = FakeProvider()
        with tempfile.TemporaryDirectory() as tmp:
            out = run.run(db, fake, 'ai video', budget_usd=1.0, raw_dir=tmp, now=lambda: 86400.0 * 3)
            files = sorted(p.name for p in Path(tmp, 'fake', '1970-01-04').iterdir())
        self.assertEqual((out['serp'], out['ads'], out['failed'], out['stopped']), (3, 3, 0, None))
        self.assertAlmostEqual(out['spent'], 0.08)
        self.assertEqual(fake.ads_calls, [['ai video agency', 'ai video generator', 'cheap']])
        self.assertTrue(any(f.startswith('serp-ai_video_agency-') for f in files))
        self.assertEqual(sum(f.startswith('ads-batch-') for f in files), 1)
        person = marks(db, 'serp_person_share')
        self.assertEqual(person['ai video agency']['value'], 0.5)
        self.assertEqual((person['ai video agency']['root'], person['ai video agency']['source']), ('', 'fake'))
        self.assertEqual(person['ai video agency']['version'], run.METHOD)
        score = marks(db, 'serp_score')
        self.assertLess(score['ai video generator']['value'], 0)
        self.assertGreater(score['ai video agency']['value'], 0)
        self.assertTrue(score['ai video agency']['detail'].startswith('p:studio.io p:www.upwork.com t:capcut.com'))
        cpc = marks(db, 'cpc')
        self.assertEqual(cpc['ai video agency']['value'], 12.5)
        self.assertIsNone(cpc['cheap']['value'])  # checked, Google Ads has no figure
        self.assertEqual(marks(db, 'volume')['ai video agency']['value'], 90)
        view = dict(db.execute("SELECT term, serp_score FROM query_mark WHERE root='ai video'"))
        self.assertAlmostEqual(view['ai video agency'], score['ai video agency']['value'])
        again = run.run(db, fake, 'ai video', budget_usd=1.0, now=lambda: 86400.0 * 4)
        self.assertEqual((again['serp'], again['ads'], again['spent']), (0, 0, 0.0))  # nothing bought twice

    def test_budget_is_never_passed(self):
        db = database()
        fake = FakeProvider()
        out = run.run(db, fake, 'ai video', budget_usd=0.07, now=lambda: 10.0)
        self.assertEqual((out['ads'], out['serp'], out['stopped']), (3, 2, 'budget'))
        self.assertLessEqual(out['spent'], 0.07)
        fake = FakeProvider()
        out = run.run(database(), fake, 'ai video', budget_usd=0.04, now=lambda: 10.0)
        self.assertEqual((fake.ads_calls, out['ads'], out['serp'], out['stopped']), ([], 0, 3, 'budget'))
        self.assertLessEqual(out['spent'], 0.04)

    def test_errors_skip_a_query_and_fatal_ones_stop(self):
        db = database()
        out = run.run(
            db,
            FakeProvider(fail={'ai video generator': False}),
            'ai video',
            budget_usd=1.0,
            now=lambda: 10.0,
            log=lambda _: None,
        )
        self.assertEqual((out['serp'], out['failed']), (2, 1))
        self.assertNotIn('ai video generator', marks(db, 'serp_score'))
        db = database()
        fake = FakeProvider(fail={'ai video agency': True})
        out = run.run(db, fake, 'ai video', budget_usd=1.0, now=lambda: 10.0, log=lambda _: None)
        self.assertEqual((out['serp'], fake.serp_calls, out['stopped']), (0, ['ai video agency'], 'boom'))

    def test_failed_or_dearer_calls_count_against_the_budget(self):
        fake = FakeProvider(ads_error=False)
        out = run.run(database(), fake, 'ai video', budget_usd=0.07, now=lambda: 10.0, log=lambda _: None)
        self.assertEqual((out['ads'], out['failed'], out['serp'], out['stopped']), (0, 1, 2, 'budget'))
        self.assertLessEqual(out['spent'], 0.07)
        out = run.run(database(), FakeProvider(ads_error=True), 'ai video', budget_usd=1, log=lambda _: None)
        self.assertEqual((out['serp'], out['spent'], out['stopped']), (0, 0.05, 'broke off'))
        out = run.run(database(), FakeProvider(told=0.02), 'ai video', budget_usd=0.1, now=lambda: 10.0)
        self.assertEqual((out['serp'], out['stopped']), (2, 'budget'))  # 0.05 + 2 x 0.02 reported
        self.assertAlmostEqual(out['spent'], 0.09)
        self.assertEqual(run.cost({'cost': 0.001}, 0.002), 0.002)  # never below the listed price

    def test_jev_own_no_is_not_lifted_by_a_neighbours_yes(self):
        db = database()
        mark_store.put(
            db,
            [
                ('cheap', 'ai video', 'jev', 0.8, 'no', None, 'jev', 'q', 0.0),
                ('cheap', 'ai video', 'jev_neighbour', 0.97, 'yes', 'ai video agency', 'jev', 'q', 0.0),
                ('ai video generator', 'ai video', 'jev_neighbour', 0.96, 'yes', 'ai video agency', 'jev', 'q', 0.0),
            ],
        )
        db.execute("INSERT INTO weight(term, value) VALUES('cheap', 5.0)")  # heaviest, but Jev itself said no
        self.assertEqual(run.pick(db, 'serp', 'ai video'), ['ai video generator', 'ai video agency', 'cheap'])

    def test_a_second_run_the_same_day_keeps_the_first_raw_answers(self):
        db = database()
        with tempfile.TemporaryDirectory() as tmp:
            for moment in (100.0, 200.0):
                run.run(
                    db,
                    FakeProvider(),
                    'ai video',
                    budget_usd=1.0,
                    fresh_days=0,
                    raw_dir=tmp,
                    now=lambda moment=moment: moment,
                )
            files = [p.name for p in Path(tmp, 'fake', '1970-01-01').iterdir()]
        self.assertEqual(sum(f.startswith('ads-batch-') for f in files), 2)
        self.assertEqual(sum(f.startswith('serp-ai_video_agency-') for f in files), 2)


class DataForSEOTest(unittest.TestCase):
    def opener(self, body, status=200):
        calls = []

        def open_(req, timeout):
            calls.append(json.loads(req.data))
            if status != 200:
                raise urllib.error.HTTPError(req.full_url, status, 'x', {}, io.BytesIO(json.dumps(body).encode()))
            return io.BytesIO(json.dumps(body).encode())

        return open_, calls

    def test_serp_request_and_parse(self):
        open_, calls = self.opener(answer(PAGES['ai video agency']))
        page, raw = providers.DataForSEO('l', 'p', opener=open_).serp('ai video agency')
        self.assertEqual(calls[0][0]['keyword'], 'ai video agency')
        self.assertEqual((calls[0][0]['location_code'], calls[0][0]['device']), (2840, 'desktop'))
        self.assertEqual(page['organic'][0]['domain'], 'studio.io')
        self.assertEqual(raw['tasks'][0]['status_code'], 20000)

    def test_unverified_account_is_fatal(self):
        open_, _ = self.opener({'status_code': 40104, 'status_message': 'Please verify your account'}, status=403)
        with self.assertRaises(providers.CheckError) as caught:
            providers.DataForSEO('l', 'p', opener=open_).ads(['a'])
        self.assertTrue(caught.exception.fatal)
        self.assertIn('40104', str(caught.exception))

    def test_keys_from_environment_only(self):
        with mock.patch.dict('os.environ', {}, clear=True), self.assertRaises(providers.CheckError):
            providers.DataForSEO.from_environment()


if __name__ == '__main__':
    unittest.main()
