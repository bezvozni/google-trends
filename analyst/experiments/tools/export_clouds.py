"""Export each root's depth-1 queries from a database copy as eval/clouds_<version>.csv (read-only).

    python -m analyst.experiments.tools.export_clouds --db COPY.sqlite --version v2 [--root R ...]
"""
import argparse
import csv
from pathlib import Path

from analyst.experiments.tools.jev_labels import open_copy

EVAL = Path(__file__).resolve().parents[1] / 'eval'


def main(argv=None):
    ap = argparse.ArgumentParser(prog='export_clouds')
    ap.add_argument('--db', required=True)
    ap.add_argument('--version', required=True)
    ap.add_argument('--root', action='append')
    a = ap.parse_args(argv)
    db = open_copy(a.db)
    roots = a.root or [t for t, in db.execute('SELECT term FROM query WHERE parent IS NULL ORDER BY term')]
    path = EVAL / ('clouds_%s.csv' % a.version)
    if path.exists():
        raise SystemExit('%s exists: eval files are fixed, choose a new version' % path.name)
    with open(path, 'w', newline='', encoding='utf-8') as f:
        w = csv.writer(f, lineterminator='\n')
        w.writerow(('root', 'term'))
        for r in roots:
            for t, in db.execute('SELECT term FROM query WHERE parent=? AND depth=1 ORDER BY term', (r,)):
                w.writerow((r, t))
    print('written', path)


if __name__ == '__main__':
    main()
