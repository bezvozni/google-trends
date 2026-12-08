"""Import an English/Russian/Ukrainian weekly Google Trends browser export."""

import argparse
import csv
import hashlib
import io
import json
import re
import sys
from pathlib import Path

import pandas as pd

from trends import paths
from trends.tools.collect_trends import collect


def read_export(path, terms):
    text = path.read_text(encoding='utf-8-sig')
    rows = list(csv.reader(io.StringIO(text)))
    first = next((i for i, row in enumerate(rows) if row and re.fullmatch(r'\d{4}-\d{2}-\d{2}', row[0])), None)
    if first is None or first < 1:
        raise ValueError('No dated series found in CSV')
    header = rows[first - 1]
    if len(header) != len(terms) + 1:
        raise ValueError('CSV query count does not match supplied terms')
    for label, term in zip(header[1:], terms, strict=False):
        if label.split(': (')[0] != term:
            raise ValueError('CSV query order does not match supplied terms')
    frame = pd.DataFrame([row for row in rows[first:] if row], columns=['date', *terms])
    frame['date'] = pd.to_datetime(frame['date'], errors='raise')
    if frame['date'].duplicated().any() or not frame['date'].is_monotonic_increasing:
        raise ValueError('Dates must be unique and sorted')
    if len(frame) > 1 and not frame['date'].diff().dropna().eq(pd.Timedelta(days=7)).all():
        raise ValueError('This importer supports weekly exports only')
    for term in terms:
        frame[term] = pd.to_numeric(frame[term], errors='raise')
        if frame[term].isna().any() or not frame[term].between(0, 100).all():
            raise ValueError('Expected numeric Trends indices from 0 through 100')
    frame['isPartial'] = frame['date'] + pd.Timedelta(days=7) > pd.Timestamp.now(tz='UTC').tz_localize(None).normalize()
    return frame.set_index('date')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('csv', type=Path)
    parser.add_argument('terms', nargs='+')
    parser.add_argument('--geo', required=True, help='Use WORLD for worldwide, otherwise the selected region code')
    parser.add_argument('--timeframe', default='today 12-m')
    parser.add_argument('--output', type=Path, default=paths.DATA / 'imports')
    args = parser.parse_args()
    try:
        frame = read_export(args.csv, args.terms)
        digest = hashlib.sha256(args.csv.read_bytes()).hexdigest()
        code, result = collect(
            args.terms,
            args.timeframe,
            '' if args.geo == 'WORLD' else args.geo,
            args.output.resolve(),
            fetch=lambda *unused: frame,
            transport='browser-csv',
            provider=digest,
        )
        result['source'] = {'method': 'browser-csv', 'path': str(args.csv.resolve()), 'sha256': digest}
        if code == 0:
            Path(result['file']).with_suffix('.source.json').write_text(
                json.dumps(result['source'], indent=2), encoding='utf-8'
            )
        print(json.dumps(result, ensure_ascii=True))
        return code
    except (ValueError, OSError) as exc:
        print(json.dumps({'status': 'error', 'message': str(exc)}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
