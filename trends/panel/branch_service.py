"""Keep the local branch UI available; never start or stop the collector."""

import argparse
import json
import logging
import os
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

from trends import paths
from trends.file_lock import try_lock, unlock
from trends.paths import ROOT


class AlreadyRunning(Exception):
    pass


@contextmanager
def instance_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
        try:
            try_lock(handle)
        except OSError as exc:
            raise AlreadyRunning(str(path)) from exc
        try:
            yield
        finally:
            unlock(handle)


def healthy(port, database):
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health', timeout=2) as response:
            value = json.load(response)
        return value.get('service') == 'google-trends-branches' and value.get('database') == str(database.resolve())
    except (OSError, ValueError):
        return False


def run(database, port, state_dir, restart_delay=2):
    state_dir.mkdir(parents=True, exist_ok=True)
    with instance_lock(state_dir / 'service.lock'):
        logger = logging.getLogger('branches-service')
        logger.setLevel(logging.INFO)
        handler = RotatingFileHandler(state_dir / 'service.log', maxBytes=1024 * 1024, backupCount=3, encoding='utf-8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        logger.addHandler(handler)
        try:
            while True:
                # A supervisor crash may leave its UI child alive. Adopt that exact UI.
                if healthy(port, database):
                    time.sleep(restart_delay)
                    continue
                logger.info('Starting branch UI on port %s', port)
                command = [
                    sys.executable,
                    '-X',
                    'utf8',
                    '-B',
                    '-m',
                    'trends.panel.branch_ui',
                    '--database',
                    str(database),
                    '--port',
                    str(port),
                ]
                try:
                    with subprocess.Popen(
                        command,
                        cwd=ROOT,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding='utf-8',
                        errors='replace',
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                    ) as child:
                        (state_dir / 'runtime.json').write_text(
                            json.dumps(dict(supervisor=os.getpid(), child=child.pid, port=port, started=time.time())),
                            encoding='utf-8',
                        )
                        for line in child.stdout:
                            logger.info('UI: %s', line.rstrip())
                        logger.warning('Branch UI exited with code %s; restarting', child.wait())
                except OSError:
                    logger.exception('Cannot launch branch UI; retrying')
                time.sleep(restart_delay)
        finally:
            handler.close()
            logger.removeHandler(handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, default=paths.database())
    parser.add_argument('--port', type=int, default=8766)
    parser.add_argument('--state-dir', type=Path, default=paths.DATA / 'ui')
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error('Existing queue database required')
    try:
        run(args.database.resolve(), args.port, args.state_dir)
    except AlreadyRunning:
        return


if __name__ == '__main__':
    main()
