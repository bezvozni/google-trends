import copy
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from trends.collector import graph_queue, queue_worker, related_queue
from trends.db import serp_store
from trends.panel import branch_delete
from trends.tools import serp_worker

NOW = datetime(2026, 11, 25, 18, tzinfo=UTC).timestamp()
DAY = 86400
FOOTER = '<div id="sfooter"><div id="fbar">Results are <span>not personalized</span><br>Austin, Texas</div></div>'
PAYLOAD = {
    'search_metadata': {'id': 'eead', 'status': 'Success', 'created_at': '2026-11-25 18:00:00 UTC'},
    'search_parameters': {
        'q': 'ugc',
        'engine': 'google',
        'google_domain': 'google.com',
        'location_used': 'Austin,Texas,United States',
        'hl': 'en',
        'gl': 'us',
        'device': 'desktop',
    },
    'organic_results': [
        {'position': i, 'link': 'https://www.fiverr.com/categories' if i == 3 else 'https://example.com'}
        for i in range(1, 12)
    ],
    'ads': [{'position': 1, 'block_position': 'top', 'link': 'https://www.fiverr.com/cp/ugc'}],
}


class GoogleSerpParsingTests(unittest.TestCase):
    def test_parses_first_ten_organic_and_fiverr_ad(self):
        sample = serp_worker.parse(PAYLOAD, FOOTER, 'ugc', NOW)
        self.assertEqual(len(sample['organic']), 10)
        self.assertTrue(sample['organic'][2]['fiverr'])
        self.assertEqual(sample['ads'][0]['rank'], 1)
        self.assertEqual(sample['ads'][0]['block'], 'top')
        self.assertTrue(sample['ads'][0]['fiverr'])

    def test_ad_domain_fallback_does_not_follow_google_tracking_url(self):
        payload = copy.deepcopy(PAYLOAD)
        payload['ads'][0].update(link='https://www.google.com/aclk', displayed_link='fiverr.com › UGC')
        (ad,) = serp_worker.parse(payload, FOOTER, 'ugc', NOW)['ads']
        self.assertTrue(ad['fiverr'])
        self.assertIsNone(ad['url'])

    def test_rejects_unverified_invalid_or_stale_pages(self):
        cases = [
            (FOOTER.replace('not personalized', 'personalized'), NOW, 'unverified_personalization'),
            (FOOTER.replace('Austin, Texas', "Unknown - Can't determine location"), NOW, 'unverified_google_location'),
            (
                '<script>Results are not personalized</script><footer>Austin, TX</footer>',
                NOW,
                'unverified_personalization',
            ),
            (
                '<footer><span hidden>Results are not personalized</span>Austin, TX</footer>',
                NOW,
                'unverified_personalization',
            ),
            (FOOTER, NOW + DAY, 'stale_serp'),
        ]
        for html, now, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                serp_worker.parse(PAYLOAD, html, 'ugc', now)
        payload = copy.deepcopy(PAYLOAD)
        payload['search_parameters']['location_used'] = 'London,England,United Kingdom'
        with self.assertRaisesRegex(ValueError, 'unverified_location_or_device'):
            serp_worker.parse(payload, FOOTER, 'ugc', NOW)
        payload = copy.deepcopy(PAYLOAD)
        payload['organic_results'] = [payload['organic_results'][0]]
        with self.assertRaisesRegex(ValueError, 'missing_organic_positions'):
            serp_worker.parse(payload, FOOTER, 'ugc', NOW)

    def test_checks_same_archived_page_and_requests_fresh_results(self):
        payload = copy.deepcopy(PAYLOAD)
        payload['search_metadata']['raw_html_file'] = 'https://serpapi.com/searches/d7ac/eead.html'
        with patch.object(serp_worker, 'read_url', side_effect=[json.dumps(payload).encode(), FOOTER.encode()]) as http:
            with patch.object(serp_worker.time, 'time', return_value=NOW):
                sample = serp_worker.fetch('ugc', 'test-key')
        self.assertEqual(sample['source_id'], 'eead')
        request, archive = [call.args[0] for call in http.call_args_list]
        self.assertEqual(parse_qs(urlsplit(request).query)['no_cache'], ['true'])
        self.assertEqual(archive, payload['search_metadata']['raw_html_file'])
        payload['search_metadata']['raw_html_file'] = 'https://example.com/eead.html'
        with patch.object(serp_worker, 'read_url', return_value=json.dumps(payload).encode()) as http:
            with self.assertRaisesRegex(ValueError, 'missing_google_html'):
                serp_worker.fetch('ugc', 'test-key')
        self.assertEqual(http.call_count, 1)


class FiverrQueueTests(unittest.TestCase):
    def setUp(self):
        self.db = queue_worker.connect(Path(':memory:'))
        self.addCleanup(self.db.close)
        with self.db:
            # The reference weight is the first root of a new database (#70); these tests compare on 'vpn'.
            self.db.execute("INSERT INTO weight VALUES('vpn',1,1,1,NULL,0,'reference')")
            queue_worker.enqueue(self.db, ['heavy', 'verified'])
            self.db.execute('INSERT INTO related_job(term) SELECT term FROM query')
            self.db.execute("UPDATE query SET added=1 WHERE term='heavy'")
            self.db.execute("UPDATE query SET added=2 WHERE term='verified'")
            self.db.executemany(
                "INSERT INTO weight(term,value,status) VALUES(?,?,'measured')",
                [('heavy', 100), ('verified', 1)],
            )

    def observe(self, term, at, rank, source_id, ads=()):
        job = self.reserve(term, at)
        organic = [dict(rank=rank, fiverr=True)] if rank else []
        self.assertTrue(
            serp_store.save(
                self.db,
                job,
                dict(organic=organic, ads=ads, checked_at=at, source_id=source_id, location=serp_worker.LOCATION),
            )
        )

    def reserve(self, term, at):
        with self.db:
            self.db.execute('UPDATE weight SET value=value+1000 WHERE term=?', (term,))
        try:
            job = serp_store.claim(self.db, at)
            self.assertEqual(job[0], term)
        finally:
            with self.db:
                self.db.execute('UPDATE weight SET value=value-1000 WHERE term=?', (term,))
        return job

    def test_related_prefers_verified_and_recent_top_three_only(self):
        self.observe('heavy', NOW - 2 * DAY, None, 'heavy-ad', ads=[{'fiverr': True}])
        self.observe('verified', NOW - 2 * DAY, 3, '1')
        self.observe('verified', NOW - DAY, 1, '2')
        with patch.object(related_queue.time, 'time', return_value=NOW):
            self.assertEqual(related_queue.batch_jobs(self.db, limit=1).fetchone()['term'], 'heavy')
        self.observe('verified', NOW, 2, '3')
        with patch.object(related_queue.time, 'time', return_value=NOW):
            self.assertEqual(related_queue.batch_jobs(self.db, limit=1).fetchone()['term'], 'verified')
        self.observe('verified', NOW + DAY, 4, '4')
        with patch.object(related_queue.time, 'time', return_value=NOW + DAY):
            self.assertEqual(related_queue.batch_jobs(self.db, limit=1).fetchone()['term'], 'heavy')
        self.assertFalse(serp_store.report(self.db, NOW - 5 * DAY, 'verified')[0]['leads_to_fiverr'])
        self.assertEqual(
            [entry['term'] for entry in serp_store.report(self.db, NOW - 5 * DAY, ads_only=True)], ['heavy']
        )

    def test_autocomplete_prefers_fiverr_except_existing_oldest_slot(self):
        for i in range(3):
            self.observe('verified', NOW - i * DAY, 3, str(i))
        for tick, expected in [(0, 'verified'), (4, 'heavy')]:
            with self.db:
                self.db.execute("UPDATE discovery SET state='pending'")
                self.db.execute("INSERT OR REPLACE INTO setting VALUES('discovery_priority_tick',?)", (tick,))
            with patch.object(graph_queue.time, 'time', return_value=NOW):
                observed = []
                result = graph_queue.step(
                    self.db,
                    queue_worker,
                    lambda term, observed=observed: observed.append(term) or [],
                )
            self.assertEqual(result, 'saved')
            self.assertEqual(observed, [expected])

    def test_interrupted_claim_is_durable_and_pause_leaves_jobs_available(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'trends.sqlite'
            first = queue_worker.connect(path)
            with first:
                first.execute("INSERT INTO weight VALUES('vpn',1,1,1,NULL,0,'reference')")
                queue_worker.enqueue(first, ['job'])
                first.execute("INSERT INTO weight(term,value,status) VALUES('job',3,'measured')")
            self.assertEqual(serp_store.claim(first, NOW)[0], 'job')
            first.close()
            second = queue_worker.connect(path)
            try:
                self.assertIsNone(serp_store.claim(second, NOW + 100))
                queue_worker.set_paused(second, True)
                self.assertIsNone(serp_store.claim(second, NOW + DAY))
                queue_worker.set_paused(second, False)
                self.assertEqual(serp_store.claim(second, NOW + DAY)[0], 'job')
            finally:
                second.close()

    def test_deleted_job_cannot_reappear_or_overwrite_new_claim(self):
        job = self.reserve('heavy', NOW)
        self.assertIn('serp_check', dict(branch_delete._statements(self.db)))
        with self.db:
            self.db.execute("DELETE FROM serp_check WHERE term='heavy'")
        new_job = self.reserve('heavy', NOW)
        self.assertNotEqual(job, new_job)
        self.assertFalse(
            serp_store.save(
                self.db, job, dict(organic=[], ads=[], checked_at=NOW, source_id='old', location=serp_worker.LOCATION)
            )
        )
        self.assertEqual(self.db.execute("SELECT status FROM serp_check").fetchone()[0], 'started')


class SerpWorkerStartTests(unittest.TestCase):
    def test_start_backs_up_and_migrates_an_old_database_before_checking(self):
        import sqlite3
        from contextlib import closing

        from trends.db import schema

        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / 'trends.sqlite'
            with closing(sqlite3.connect(database)) as db:
                db.execute("CREATE TABLE query(term TEXT PRIMARY KEY, parent TEXT, depth INTEGER, added REAL)")
                db.execute("CREATE TABLE setting(key TEXT PRIMARY KEY, value TEXT)")
                db.commit()
            with (
                patch.object(serp_worker, 'DATABASE', database),
                patch.dict(serp_worker.os.environ, {'SERPAPI_API_KEY': 'test'}),
                patch.object(serp_worker, 'step', return_value='source_unavailable'),
                patch('sys.argv', ['serp_worker', '--once']),
            ):
                self.assertEqual(serp_worker.main(), 2)
            self.assertEqual(len(list((Path(tmp) / 'backups').iterdir())), 1)
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(schema.version(db), schema.LATEST)


if __name__ == '__main__':
    unittest.main()
