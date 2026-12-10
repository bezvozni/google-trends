"""Project hooks of scripts/deploy.py: restart the queue and check that its workers came back.

    python scripts/deploy_hooks.py restart --data DIR [--task NAME ...]
    python scripts/deploy_hooks.py health --data DIR [--db PATH]

restart writes <data>/deploy-restart.json with the time, then ends and runs each scheduled
task (by default "Google Trends Queue"). Ending the supervisor's task ends its workers too
(queue_supervisor.KillOnClose); a killed worker's claims come back to the queue (ADR-0006).

health passes when every configured worker slot (setting worker_slots) has a live heartbeat
from a worker started after that restart. The database is --db, or the queue database of
--data (trends.paths.database with TRENDS_DATA_DIR=<data>). It is opened read-only.
deploy.py repeats health (health_tries, health_wait) while the workers start.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from trends.collector import worker_slots  # noqa: E402

TASKS = ('Google Trends Queue',)
MARKER = 'deploy-restart.json'


def restart(data, tasks=TASKS, *, clock=time.time, run=subprocess.run):
    """Record the restart time, then end and run each scheduled task. True when every run started."""
    data = Path(data)
    data.mkdir(parents=True, exist_ok=True)
    (data / MARKER).write_text(json.dumps({'time': clock(), 'tasks': list(tasks)}), encoding='utf-8')
    ok = True
    for task in tasks:
        # /End fails when the task is not running; that is not an error here.
        run(['schtasks', '/End', '/TN', task], capture_output=True, text=True)
        started = run(['schtasks', '/Run', '/TN', task], capture_output=True, text=True)
        if started.returncode:
            print(f'{task}: schtasks /Run failed: {(started.stderr or started.stdout).strip()}')
            ok = False
        else:
            print(f'{task}: restarted')
    return ok


def restarted_at(data):
    """The time restart recorded, or None when there is no readable marker."""
    try:
        value = json.loads((Path(data) / MARKER).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    moment = value.get('time') if isinstance(value, dict) else None
    return float(moment) if isinstance(moment, int | float) else None


def problems(db_path, since, *, now=None):
    """Why the workers do not count as restarted; [] when every slot has a new live worker."""
    if since is None:
        return ['no restart marker: run the restart hook first']
    path = Path(db_path)
    if not path.exists():
        return [f'no queue database at {path}']
    count = worker_slots.configured(path)
    try:
        db = sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True, timeout=30)
        try:
            rows = {w['slot']: w for w in worker_slots.workers(db, now)}
        finally:
            db.close()
    except sqlite3.Error as error:
        return [f'queue database unreadable: {error}']
    found = []
    for slot in range(count):
        worker = rows.get(slot)
        if worker is None or not worker['live']:
            found.append(f'slot {slot}: no live worker')
        elif (worker['started'] or 0) < since:
            found.append(f'slot {slot}: worker started before the restart')
    return found


def database(data, db=None):
    if db:
        return Path(db)
    from trends import paths

    return paths.database(environ={'TRENDS_DATA_DIR': str(data)}, queue=Path(data) / 'queue')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('hook', choices=('restart', 'health'))
    parser.add_argument('--data', required=True, help='TRENDS_DATA_DIR of production')
    parser.add_argument('--task', action='append', help='scheduled task to restart (repeatable)')
    parser.add_argument('--db', help='queue database (default: <data>/queue/trends.sqlite)')
    args = parser.parse_args(argv)
    if args.hook == 'restart':
        return 0 if restart(args.data, tuple(args.task or TASKS)) else 1
    found = problems(database(args.data, args.db), restarted_at(args.data))
    for line in found:
        print(line)
    if not found:
        print('workers restarted')
    return 1 if found else 0


if __name__ == '__main__':
    sys.exit(main())
