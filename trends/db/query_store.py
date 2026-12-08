"""Shared query insertion for the collector and local branch controls."""

import time

# A suggestions or related-queries task whose request failed this many times by
# its own fault (not a network failure, a gateway pause or Google's refusal page)
# ends as 'failed' instead of retrying forever, so the analyst can open the next
# tier (issue #71).
FAILED_AFTER = 8


def is_paused(db):
    return db.execute("SELECT 1 FROM setting WHERE key='maintenance_pause' AND value='1'").fetchone() is not None


def write_pause(db, enabled):
    """Apply the existing durable gate inside the caller's transaction."""
    db.execute("INSERT OR REPLACE INTO setting VALUES('maintenance_pause',?)", ('1' if enabled else '0',))
    for table in ('query', 'discovery'):
        if enabled:
            for event in ('INSERT', 'UPDATE'):
                db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS maintenance_{table}_{event} AFTER {event} ON {table} "
                    "WHEN NEW.state='pending' AND EXISTS(SELECT 1 FROM setting "
                    "WHERE key='maintenance_pause' AND value='1') "
                    f"BEGIN UPDATE {table} SET state='maintenance_pending' WHERE term=NEW.term; END"
                )
            db.execute(f"UPDATE {table} SET state='maintenance_pending' WHERE state='pending'")
        else:
            for event in ('INSERT', 'UPDATE'):
                db.execute(f'DROP TRIGGER IF EXISTS maintenance_{table}_{event}')
            db.execute(f"UPDATE {table} SET state='pending' WHERE state='maintenance_pending'")


def set_paused(db, enabled):
    # Durable gating also works for an old worker which has no in-memory pause hook.
    with db:
        write_pause(db, enabled)


def normalize_term(term):
    term = ' '.join(term.strip().lower().split())
    return term if term and len(term) <= 200 else None


def _shorten(db, term, parent, depth):
    """Depth is the shortest path from a root (issue #72): a shorter new path moves the node up.

    The node takes the new parent and depth, and every descendant reached through
    it gets a matching shorter depth. Its own parent stays the first one that gave
    that depth.
    """
    cur = db.execute(
        'UPDATE query SET parent=?, depth=? WHERE term=? AND (depth IS NULL OR depth>?)', (parent, depth, term, depth)
    )
    if not cur.rowcount:
        return
    frontier = [(term, depth)]
    while frontier:
        node, level = frontier.pop()
        for (child,) in db.execute('SELECT child FROM edge WHERE parent=?', (node,)).fetchall():
            cur = db.execute(
                'UPDATE query SET parent=?, depth=? WHERE term=? AND (depth IS NULL OR depth>?)',
                (node, level + 1, child, level + 1),
            )
            if cur.rowcount:
                frontier.append((child, level + 1))


def enqueue(db, terms, parent=None, depth=0, revive=False):
    added = []
    for term in terms:
        term = normalize_term(term)
        if term is None:
            continue
        if revive:
            db.execute('DELETE FROM setting WHERE key=?', ('branch_deleted:' + term,))
        cur = db.execute(
            'INSERT OR IGNORE INTO query(term,parent,depth,added,updated) VALUES(?,?,?,?,?)',
            (term, parent, depth, time.time(), time.time()),
        )
        db.execute('INSERT OR IGNORE INTO discovery(term) VALUES(?)', (term,))
        if parent is not None:
            db.execute('INSERT OR IGNORE INTO edge VALUES(?,?,?)', (parent, term, time.time()))
        else:
            db.execute('INSERT OR IGNORE INTO branch_root VALUES(?)', (term,))
        if cur.rowcount:
            added.append(term)
        else:
            _shorten(db, term, parent, depth)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='weight'").fetchone():
        from trends.panel.branch_delete import ensure_reference

        ensure_reference(db)
    return added
