"""Keep the local branch UI available; never start or stop the collector."""
import argparse
from contextlib import contextmanager
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parent


class AlreadyRunning(Exception):
    pass


@contextmanager
def instance_lock(path):
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('a+b') as handle:
        if handle.tell()==0:handle.write(b'0');handle.flush()
        handle.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as exc:
            raise AlreadyRunning(str(path)) from exc
        try:yield
        finally:
            handle.seek(0)
            if os.name=='nt':msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
            else:fcntl.flock(handle,fcntl.LOCK_UN)


def healthy(port,database):
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health',timeout=2) as response:
            value=json.load(response)
        return value.get('service')=='google-trends-branches' and value.get('database')==str(database.resolve())
    except (OSError,ValueError):return False


def run(database,port,state_dir,restart_delay=2):
    state_dir.mkdir(parents=True,exist_ok=True)
    with instance_lock(state_dir/'service.lock'):
        logger=logging.getLogger('branches-service')
        logger.setLevel(logging.INFO)
        handler=RotatingFileHandler(state_dir/'service.log',maxBytes=1024*1024,backupCount=3,encoding='utf-8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        logger.addHandler(handler)
        try:
            while True:
                # A supervisor crash may leave its UI child alive. Adopt that exact UI.
                if healthy(port,database):
                    time.sleep(restart_delay)
                    continue
                logger.info('Starting branch UI on port %s',port)
                command=[sys.executable,'-X','utf8','-B',str(ROOT/'branch_ui.py'),
                         '--database',str(database),'--port',str(port)]
                try:
                    with subprocess.Popen(command,cwd=ROOT,stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,
                            encoding='utf-8',errors='replace',
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0) as child:
                        (state_dir/'runtime.json').write_text(json.dumps(dict(
                            supervisor=os.getpid(),child=child.pid,port=port,started=time.time())),encoding='utf-8')
                        for line in child.stdout:logger.info('UI: %s',line.rstrip())
                        logger.warning('Branch UI exited with code %s; restarting',child.wait())
                except OSError:
                    logger.exception('Cannot launch branch UI; retrying')
                time.sleep(restart_delay)
        finally:
            handler.close();logger.removeHandler(handler)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',type=Path,default=ROOT/'data/queue/trends.sqlite')
    parser.add_argument('--port',type=int,default=8766)
    parser.add_argument('--state-dir',type=Path,default=ROOT/'data/ui')
    args=parser.parse_args()
    if not args.database.is_file():parser.error('Existing queue database required')
    try:run(args.database.resolve(),args.port,args.state_dir)
    except AlreadyRunning:return


if __name__=='__main__':main()
