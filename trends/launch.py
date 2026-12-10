"""Run a module with its working data folder set (issue #5).

    python -m trends.launch --data DIR MODULE [ARGS...]

A scheduled task cannot set an environment variable for its program. The installers in
scripts/windows register this launcher instead, so a run copy (google-trends.run/prod) keeps
its queue, logs and panel state in a data folder outside the code. The launcher sets
TRENDS_DATA_DIR before the module imports trends.paths, so the module and every process it
starts (queue workers, the branch UI) read the same folder. Then it runs MODULE as __main__
with ARGS as its command line.
"""

import argparse
import os
import runpy
import sys
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m trends.launch', description=__doc__.split('\n\n')[0])
    parser.add_argument('--data', required=True, help='working data folder (TRENDS_DATA_DIR)')
    parser.add_argument('module', help='module to run, e.g. trends.panel.branch_service')
    parser.add_argument('args', nargs=argparse.REMAINDER, help='arguments of the module')
    options = parser.parse_args(argv)
    if 'trends.paths' in sys.modules:
        raise SystemExit('trends.launch: trends.paths is already imported; the data folder would be ignored')
    data = Path(options.data).expanduser().resolve()
    data.mkdir(parents=True, exist_ok=True)
    os.environ['TRENDS_DATA_DIR'] = str(data)
    sys.argv = [options.module, *options.args]
    runpy.run_module(options.module, run_name='__main__', alter_sys=True)


if __name__ == '__main__':
    main()
