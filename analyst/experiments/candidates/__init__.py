"""Candidate judges for the bench. One file per tool; see ../README.md."""

import csv
from pathlib import Path

EVAL = Path(__file__).resolve().parents[1] / 'eval'


def saved_labels(pattern='*.csv'):
    """(term, root) -> Jev label from the eval CSVs matching pattern. Candidates get the labels of the
    eval being run from bench.context instead, so a later version never leaks into an earlier one."""
    out = {}
    for path in sorted(EVAL.glob(pattern)):
        with open(path, encoding='utf-8', newline='') as f:
            rows = list(csv.DictReader(f))
        for r in rows:
            if 'label' in r:
                out[(r['term'], r['root'])] = r['label']
    return out
