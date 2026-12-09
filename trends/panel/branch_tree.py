"""Read-only neighbourhoods and structural paths for the visual query tree."""

import time
from collections import defaultdict, deque

from trends.collector import weights
from trends.db import branch_policy, claims
from trends.panel import branch_delete


def path_to_root(db, term):
    """Choose one shortest saved path; never confuse a cycle with a root."""
    if not db.execute('SELECT 1 FROM query WHERE term=?', (term,)).fetchone():
        raise KeyError(term)
    roots = {row[0] for row in db.execute('SELECT term FROM branch_root')}
    parents = defaultdict(list)
    for parent, child in db.execute('SELECT parent,child FROM edge ORDER BY parent,child'):
        parents[child].append(parent)
    pending = deque([term])
    toward_term = {term: None}
    while pending:
        current = pending.popleft()
        if current in roots:
            path = []
            while current is not None:
                path.append(current)
                current = toward_term[current]
            return path
        for parent in parents[current]:
            if parent not in toward_term:
                toward_term[parent] = current
                pending.append(parent)
    # Retain inspectability of a disconnected historical component.
    return [term]


def children(db, parent=None, focus=None, direction='children'):
    """Fetch one visible level, ranked by the existing shared weight scale."""
    if parent is not None and not db.execute('SELECT 1 FROM query WHERE term=?', (parent,)).fetchone():
        raise KeyError(parent)
    path = path_to_root(db, focus) if focus is not None else None
    if direction not in ('children', 'parents'):
        raise ValueError('Unknown direction')
    relation = (
        'JOIN branch_root r ON r.term=q.term'
        if parent is None
        else 'JOIN edge e ON e.child=q.term AND e.parent=?'
        if direction == 'children'
        else 'JOIN edge e ON e.parent=q.term AND e.child=?'
    )
    parameters = () if parent is None else (parent,)
    if parent is None and path:
        relation = 'JOIN (SELECT term FROM branch_root UNION SELECT ?) r ON r.term=q.term'
        parameters = (path[0],)
    rows = db.execute(
        f'''SELECT q.term,q.state,coalesce(p.blocked,0) blocked,
        (SELECT count(*) FROM edge WHERE parent=q.term) children,
        (SELECT count(*) FROM edge WHERE child=q.term) parents
        FROM query q {relation} LEFT JOIN branch_policy p ON p.term=q.term''',
        parameters,
    ).fetchall()
    measured = weights.values(db)
    reachable = branch_policy.reachable(db)
    busy = claims.working(db)
    nodes = [
        dict(
            row, weight=measured.get(row['term']), reachable=row['term'] in reachable, working=busy.get(row['term'], [])
        )
        for row in rows
    ]
    nodes.sort(
        key=lambda node: (node['weight'] is None, -(node['weight']['score'] if node['weight'] else 0), node['term'])
    )
    return dict(parent=parent, nodes=nodes, path=path, operation=branch_delete.operation(db), updated=time.time())
