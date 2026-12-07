"""Candidate judges for the bench. One file per tool; see ../README.md."""
import csv
from pathlib import Path

EVAL = Path(__file__).resolve().parents[1] / 'eval'


def saved_labels():
    """(term, root) -> Jev label from every eval CSV (for candidates that replay or reuse Jev)."""
    out = {}
    for path in sorted(EVAL.glob('*.csv')):
        with open(path, encoding='utf-8', newline='') as f:
            rows = list(csv.DictReader(f))
        for r in rows:
            if 'label' in r:
                out[(r['term'], r['root'])] = r['label']
    return out
