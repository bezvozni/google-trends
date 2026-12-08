"""Planned permanent deletion, with shared-node preservation and a worker boundary."""
from collections import defaultdict
from contextlib import contextmanager, closing
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from trends.db import query_store

OPERATION = 'branch_delete_operation'
PREFIX = 'branch_deleted:'
RECEIPT = 'branch_delete_receipt:'


class DeleteConflict(ValueError):
    pass


def operation(db):
    row = db.execute('SELECT value FROM setting WHERE key=?', (OPERATION,)).fetchone()
    return json.loads(row[0]) if row else None


def status(db, request_id):
    row = db.execute('SELECT value FROM setting WHERE key=?', (RECEIPT+request_id,)).fetchone()
    if row:
        return json.loads(row[0])
    active = operation(db)
    if not active or active['request_id'] != request_id:
        raise KeyError(request_id)
    return dict(active, elapsed=max(0, int(time.time()-active['started'])),
                worker_seen=_runtime(db).get('seen'))


def _receipt(db, state, outcome, **result):
    value = dict(request_id=state['request_id'], term=state['term'], state=outcome,
                 started=state['started'], finished=time.time(), **result)
    db.execute('INSERT OR REPLACE INTO setting VALUES(?,?)',
               (RECEIPT+state['request_id'], json.dumps(value)))


def _walk(start, links, forbidden=()):
    seen = set(forbidden)
    pending = list(start)
    found = set()
    while pending:
        term = pending.pop()
        if term in seen:
            continue
        seen.add(term)
        found.add(term)
        pending.extend(links[term])
    return found


def plan(db, term):
    queries = {row['term']: row['added'] for row in db.execute('SELECT term,added FROM query')}
    if term not in queries:
        raise KeyError(term)
    children, parents = defaultdict(set), defaultdict(set)
    for parent, child in db.execute('SELECT parent,child FROM edge'):
        children[parent].add(child)
        parents[child].add(parent)
    descendants = _walk([term], children) & queries.keys()
    ancestors = (_walk([term], parents) & queries.keys()) - {term}
    roots = {row[0] for row in db.execute('SELECT term FROM branch_root')} - {term}
    # Saved alternative branches protect data even when their expansion is paused.
    alternative = _walk(roots, children, {term})
    preserved = (descendants & alternative) - {term}
    remove = (descendants - preserved) | {term}
    identities = [(name, queries[name]) for name in sorted(remove)]
    fingerprint = hashlib.sha256(json.dumps(
        [term,identities,sorted(preserved)], ensure_ascii=False).encode()).hexdigest()
    return dict(term=term, remove=sorted(remove), preserved=sorted(preserved),
                ancestors=sorted(ancestors-remove), fingerprint=fingerprint,
                counts=_counts(db, remove))


def _statements(db):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    terms = '(SELECT value FROM json_each(:terms))'
    conditions = {
        'series': f'batch_id IN (SELECT id FROM batch WHERE term IN {terms})',
        'related_edge': f'parent IN {terms} OR child IN {terms} OR response_id IN (SELECT id FROM related_response WHERE parent IN {terms})',
        'related_response': f'parent IN {terms}',
        'comparison': f'term IN {terms} OR anchor IN {terms}',
        'batch': f'term IN {terms}', 'weight': f'term IN {terms}',
        'weight_retry': f'term IN {terms}', 'calibration': f'term IN {terms}',
        'related_job': f'term IN {terms}', 'discovery': f'term IN {terms}',
        'serp_check': f'term IN {terms}',
        'branch_root': f'term IN {terms}', 'branch_policy': f'term IN {terms}',
        'edge': f'parent IN {terms} OR child IN {terms}', 'query': f'term IN {terms}',
    }
    return [(table, condition) for table,condition in conditions.items() if table in tables]


def _counts(db, terms):
    args = dict(terms=json.dumps(sorted(terms)))
    return {table: db.execute(f'SELECT count(*) FROM {table} WHERE {where}', args).fetchone()[0]
            for table,where in _statements(db)}


@contextmanager
def worker_slot(db):
    """Hold every worker slot's OS lock when no collector worker is running."""
    filename = db.execute('PRAGMA database_list').fetchone()[2]
    if not filename:  # Isolated in-memory fixtures have no external collector.
        yield True
        return
    from trends.collector import worker_slots
    # Slot 0 is the old worker.lock: a worker of the previous version is seen too.
    with worker_slots.hold_all(Path(filename).parent) as offline:
        yield offline


def _begin(db):
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')


def _release(db, request_id):
    with db:
        _begin(db)
        state = operation(db)
        if state is None or state['request_id'] != request_id:
            return
        if state['owned_pause']:
            current = db.execute("SELECT value FROM setting WHERE key='maintenance_pause'").fetchone()
            if current and current[0] == '1':
                query_store.write_pause(db,False)
                if state['prior_pause'] is None:
                    db.execute("DELETE FROM setting WHERE key='maintenance_pause'")
                else:
                    db.execute("UPDATE setting SET value=? WHERE key='maintenance_pause'", (state['prior_pause'],))
        db.execute('DELETE FROM setting WHERE key=?', (OPERATION,))


def cancel(db, request_id):
    with db:
        _begin(db)
        state = operation(db)
        if not state or state['request_id'] != request_id:
            try:
                done = status(db, request_id)
            except KeyError:
                # Revoke even a delayed POST that has not reached its claim yet.
                _receipt(db,dict(request_id=request_id,term='',started=time.time()),'cancelled')
                return False
            if done['state'] in ('completed','cancelled','failed'):
                return done['state']=='completed'
            raise DeleteConflict('Операция уже завершена или отменена')
        committed = state['state'] == 'committed'
        if not committed:
            _receipt(db,state,'cancelled')
        _release(db, request_id)
        return committed


def _runtime(db):
    row = db.execute("SELECT value FROM setting WHERE key='branch_policy_runtime'").fetchone()
    return json.loads(row[0]) if row else {}


def _tombstones(db, terms):
    # Old in-memory enqueue implementations also obey these database gates.
    for table in ('query','discovery','branch_root','related_job','weight','weight_retry'):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            db.execute(f'''CREATE TRIGGER IF NOT EXISTS deleted_{table}_insert BEFORE INSERT ON {table}
                WHEN EXISTS(SELECT 1 FROM setting WHERE key='branch_deleted:'||NEW.term)
                BEGIN SELECT RAISE(IGNORE); END''')
    db.execute('''CREATE TRIGGER IF NOT EXISTS deleted_edge_insert BEFORE INSERT ON edge
        WHEN EXISTS(SELECT 1 FROM setting WHERE key='branch_deleted:'||NEW.parent OR key='branch_deleted:'||NEW.child)
        BEGIN SELECT RAISE(IGNORE); END''')
    db.executemany('INSERT OR REPLACE INTO setting VALUES(?,?)',
                   [(PREFIX+term,str(time.time())) for term in terms])


def ensure_reference(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='weight'").fetchone():
        return
    if not db.execute('SELECT 1 FROM weight LIMIT 1').fetchone():
        row = db.execute('SELECT q.term FROM query q JOIN branch_root r USING(term) ORDER BY q.added,q.term LIMIT 1').fetchone()
        if row:
            db.execute("INSERT INTO weight VALUES(?,1,1,1,NULL,?,'reference')", (row[0],time.time()))


def prepare(path):
    """Back up committed WAL before installing additive, initially inactive gates."""
    with closing(sqlite3.connect(path,timeout=30)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='deleted_query_insert'").fetchone():
            return None
        folder = Path(path).parent/'backups'
        folder.mkdir(exist_ok=True)
        backup = folder/f'before-delete-gates-{time.time_ns()}.sqlite'
        with closing(sqlite3.connect(backup)) as target:
            db.backup(target)
            if target.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
                raise RuntimeError('Delete-gate backup integrity check failed')
        with db:
            _begin(db)
            before = db.total_changes
            _tombstones(db,[])
            if db.total_changes != before:
                raise RuntimeError('Gate installation unexpectedly changed data')
        return backup


def execute(db, term, fingerprint, request_id, timeout=None, resume=False):
    with worker_slot(db) as offline:
        with db:
            _begin(db)
            if db.execute('SELECT 1 FROM setting WHERE key=?',(RECEIPT+request_id,)).fetchone():
                raise DeleteConflict('Эта операция уже завершена. Проверьте её результат.')
            before = _runtime(db)
            # Every live worker slot must finish its current turn, not just one of them.
            from trends.collector import worker_slots
            workers_before = worker_slots.workers(db)
            state = operation(db)
            if resume:
                if not state or state['request_id']!=request_id or state.get('fingerprint')!=fingerprint:
                    raise DeleteConflict('Подтверждённый план восстановления не найден')
                if not offline and not query_store.is_paused(db):
                    raise DeleteConflict('Пауза снята другим владельцем. Подтвердите удаление заново.')
            else:
                if state:
                    raise DeleteConflict('Другое удаление уже выполняется; его можно отменить')
                row = db.execute("SELECT value FROM setting WHERE key='maintenance_pause'").fetchone()
                prior = row[0] if row else None
                state = dict(request_id=request_id,term=term,fingerprint=fingerprint,started=time.time(),state='waiting',
                             owned_pause=not offline and prior!='1',prior_pause=prior)
                db.execute('INSERT INTO setting VALUES(?,?)', (OPERATION,json.dumps(state)))
                if state['owned_pause']:
                    query_store.write_pause(db,True)
        try:
            deadline = time.monotonic()+timeout if timeout is not None else None
            while not offline:
                active = operation(db)
                if not active or active['request_id'] != request_id:
                    raise DeleteConflict('Удаление отменено')
                # Main publishes heartbeat after the previous request finishes,
                # before each phase; all four phases honour maintenance_pause.
                if (_runtime(db).get('seen',0) > before.get('seen',0) and
                        worker_slots.advanced(workers_before, worker_slots.workers(db))):
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    raise DeleteConflict('Не подтверждено завершение текущей проверки. Данные не удалены.')
                time.sleep(.25)
            with db:
                _begin(db)
                active = operation(db)
                if not active or active['request_id'] != request_id:
                    raise DeleteConflict('Удаление отменено')
                if not offline:
                    paused = db.execute("SELECT value FROM setting WHERE key='maintenance_pause'").fetchone()
                    if not paused or paused[0]!='1':
                        raise DeleteConflict('Пауза снята другим владельцем. Данные не удалены.')
                current = plan(db,term)
                if current['fingerprint'] != fingerprint:
                    raise DeleteConflict('Состав ветки изменился. Обновите предварительный просмотр.')
                terms = current['remove']
                _tombstones(db,terms)
                args = dict(terms=json.dumps(terms))
                counts = {}
                for table,where in _statements(db):
                    counts[table] = db.execute(f'DELETE FROM {table} WHERE {where}',args).rowcount
                db.execute('''UPDATE query SET parent=(SELECT parent FROM edge WHERE child=query.term AND parent<>query.term ORDER BY discovered,parent LIMIT 1)
                    WHERE parent IN (SELECT value FROM json_each(:terms))''',args)
                ensure_reference(db)
                state['state'] = 'committed'
                db.execute('UPDATE setting SET value=? WHERE key=?', (json.dumps(state),OPERATION))
                # Commit the outcome with deletion, so a lost HTTP response is recoverable.
                _receipt(db,state,'completed',removed_count=len(terms),
                         preserved_count=len(current['preserved']),counts=counts)
            return dict(removed=terms,preserved=current['preserved'],counts=counts)
        except Exception as exc:
            with db:
                _begin(db)
                active = operation(db)
                if active and active['request_id']==request_id:
                    message = str(exc) if isinstance(exc,DeleteConflict) else 'Удаление не выполнено. Обновите предварительный просмотр.'
                    _receipt(db,state,'failed',error=message)
            raise
        finally:
            _release(db,request_id)


def recover(db):
    """Resume only the stored confirmed plan after exclusive UI startup."""
    state=operation(db)
    if not state:return None
    request_id=state['request_id']
    if db.execute('SELECT 1 FROM setting WHERE key=?',(RECEIPT+request_id,)).fetchone():
        _release(db,request_id)
        return status(db,request_id)
    try:
        if state.get('state')!='waiting' or not state.get('fingerprint'):
            raise DeleteConflict('После перезапуска обновите предварительный просмотр и подтвердите удаление. Старый план не сохранён.')
        execute(db,state['term'],state['fingerprint'],request_id,resume=True)
    except Exception as exc:
        with db:
            _begin(db)
            active=operation(db)
            if active and active['request_id']==request_id:
                message=str(exc) if isinstance(exc,DeleteConflict) else 'Не удалось восстановить удаление. Подтвердите план заново.'
                _receipt(db,state,'failed',error=message)
        _release(db,request_id)
    return status(db,request_id)
