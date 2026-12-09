"""Where the code is and where its working data lives.

ROOT is the repository folder. Working data (database, logs, locks, UI state)
stays in ROOT/data, outside git (ADR-0002).
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / 'data'
