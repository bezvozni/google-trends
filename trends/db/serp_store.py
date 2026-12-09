"""Durable Google Search observations and the Fiverr expansion signal."""

import json
from datetime import datetime, timezone
from uuid import uuid4

from trends.db import branch_policy
from trends.db.query_store import is_paused

# This expression is used only with hard-coded queue aliases.
def fiverr_priority(term):
    return f"""(
        SELECT count(*)=3 AND min(coalesce(fiverr_rank BETWEEN 1 AND 3, 0))
        FROM (
            SELECT fiverr_rank FROM serp_check
            WHERE term={term} AND status='saved' AND checked_at>=?
            ORDER BY day DESC LIMIT 3
        )
    )"""


FRESH_SECONDS = 14 * 86400


def initialize(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS serp_check(
            term TEXT NOT NULL, day TEXT NOT NULL, status TEXT NOT NULL,
            checked_at REAL NOT NULL, claim_id TEXT NOT NULL,
            source_id TEXT UNIQUE, location TEXT,
            organic TEXT, ads TEXT, fiverr_rank INTEGER, error TEXT,
            PRIMARY KEY(term, day)
        )
    """)
    db.commit()


def claim(db, now):
    day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
    with db:
        db.execute('BEGIN IMMEDIATE')
        if is_paused(db):
            return None
        row = db.execute(branch_policy.REACHABLE + """
            SELECT w.term FROM weight w JOIN reachable USING(term)
            WHERE w.status='measured' AND NOT EXISTS(
                SELECT 1 FROM serp_check s WHERE s.term=w.term AND s.day=?
            )
            ORDER BY w.value DESC, w.term LIMIT 1
        """, (day,)).fetchone()
        if row is None:
            return None
        term = row[0]
        claim_id = uuid4().hex
        db.execute(
            "INSERT INTO serp_check(term,day,claim_id,status,checked_at) VALUES(?,?,?,'started',?)",
            (term, day, claim_id, now),
        )
        return term, day, claim_id


def save(db, job, sample):
    if datetime.fromtimestamp(sample['checked_at'], timezone.utc).date().isoformat() != job[1]:
        return False
    organic = sample['organic']
    ranks = [item['rank'] for item in organic if item['fiverr']]
    with db:
        result = db.execute("""
            UPDATE OR IGNORE serp_check
            SET status='saved', checked_at=?, source_id=?, location=?,
                organic=?, ads=?, fiverr_rank=?
            WHERE term=? AND day=? AND claim_id=? AND status='started'
        """, (
            sample['checked_at'], sample['source_id'], sample['location'],
            json.dumps(organic, ensure_ascii=False), json.dumps(sample['ads'], ensure_ascii=False),
            min(ranks, default=None), *job,
        ))
        return result.rowcount == 1


def fail(db, job, error):
    with db:
        db.execute("""UPDATE serp_check SET status='failed', error=?
                      WHERE term=? AND day=? AND claim_id=? AND status='started'""", (error, *job))


def report(db, since, term=None, ads_only=False):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='serp_check'").fetchone():
        return []
    rows = db.execute(f"""
        SELECT w.term, w.value AS weight, {fiverr_priority('w.term')} AS leads_to_fiverr
        FROM weight w WHERE (? IS NULL OR w.term=?)
          AND EXISTS (
              SELECT 1 FROM serp_check s WHERE s.term=w.term AND (NOT ? OR (
                  s.status='saved' AND s.checked_at>=? AND EXISTS (
                      SELECT 1 FROM json_each(s.ads) WHERE json_extract(value, '$.fiverr')=1
                  )
              ))
          )
        ORDER BY w.value DESC,w.term LIMIT ?
    """, (since, term, term, ads_only, since, -1 if ads_only else 25))
    result = []
    for row in rows:
        entry = dict(row)
        entry['leads_to_fiverr'] = bool(entry['leads_to_fiverr'])
        entry['checks'] = []
        for check in db.execute("""SELECT day,status,checked_at,source_id,location,
                                   fiverr_rank,organic,ads,error FROM serp_check
                                   WHERE term=? AND (NOT ? OR checked_at>=?)
                                   ORDER BY day DESC LIMIT ?""",
                                (row['term'], ads_only, since, -1 if ads_only else 7)):
            snapshot = dict(check)
            for name in ('organic', 'ads'):
                if snapshot[name] is not None:
                    snapshot[name] = json.loads(snapshot[name])
            entry['checks'].append(snapshot)
        result.append(entry)
    return result
