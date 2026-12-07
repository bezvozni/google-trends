"""The analyst's marks (issue #80): what it measured about a node, apart from the tier.

Every verdict row the cascade writes also leaves its facts in the shared table
``mark`` (see ``mark_store.py``):

- ``embed``: cosine of the node to the root cloud centroid; source = embedding model;
- ``overlap``: Jaccard of the parent's related queries with the root cloud;
- ``jev``: Jev's own answer, label yes/adjacent/no, value = its probability;
  version = question version and a hash of the root's description, so an answer
  given under an older description stays as a fact and is recognised as stale;
- ``jev_neighbour``: an answer taken from a near-duplicate, value = cosine,
  detail = that node, label and source copied from it.

Judge errors and «waiting for the judge» are not facts and leave no mark.
"""
import hashlib
import json
import re

import mark_store
from .judge import QUESTION_VERSION

NEIGHBOUR = re.compile(r'^neighbour: (.*) \(([0-9.]+)\)$')


def jev_version(description, question=QUESTION_VERSION):
    digest = hashlib.sha1(description.encode('utf-8')).hexdigest()[:12] if description else '-'
    return 'q%s:%s' % (question, digest)


def from_verdict(row, model, description, question=QUESTION_VERSION):
    """Marks of one verdict row (term, root, overlap, embed, label, prob, tier, reason, judge, at)."""
    term, root, overlap, cosine, label, prob, _tier, reason, judge, at = row
    out = []
    if cosine is not None:
        out.append((term, root, 'embed', cosine, None, None, model, None, at))
    if overlap is not None:
        out.append((term, root, 'overlap', overlap, None, None, 'related_jaccard', None, at))
    version = jev_version(description, question)
    if reason == 'judge' and label is not None:
        out.append((term, root, 'jev', prob, label, None, judge, version, at))
    else:
        near = NEIGHBOUR.match(reason or '')
        if near and label is not None:
            out.append((term, root, 'jev_neighbour', float(near.group(2)), label, near.group(1), judge, version, at))
    return out


def backfill(db):
    """Marks for verdicts written before #80, once. The caller owns the transaction.

    Judge answers in ``verdict`` are current: a changed description or question
    deleted the old ones. So they get the current version. The embedding model is
    the one the last run stored (``analyst_state.embedder``)."""
    done = db.execute("SELECT 1 FROM analyst_state WHERE key='marks_backfilled'").fetchone()
    if done:
        return 0
    row = db.execute("SELECT value FROM analyst_state WHERE key='embedder'").fetchone()
    model = json.loads(row[0]) if row and row[0] else None
    row = db.execute("SELECT value FROM analyst_state WHERE key='judge_question'").fetchone()
    # No stored version: the answers predate question versions (#67), i.e. version 1.
    question = row[0] if row else 1
    described = dict(db.execute('SELECT root,description FROM root_topic'))
    rows = []
    for v in db.execute('SELECT term,root,overlap,embed,judge_label,judge_p,tier,reason,judge,judged_at FROM verdict'):
        rows.extend(from_verdict(v, model, described.get(v[1]), question))
    # A fact measured later (a run after #80) wins over its copy from an old verdict.
    db.executemany('INSERT OR IGNORE INTO mark(%s) VALUES(%s)' % (','.join(mark_store.COLUMNS),
                                                                  ','.join('?' * len(mark_store.COLUMNS))), rows)
    db.execute("INSERT OR REPLACE INTO analyst_state VALUES('marks_backfilled', ?, strftime('%s','now'))",
               (json.dumps(len(rows)),))
    return len(rows)
