# Test fixtures

Committed inputs for the offline tests, one folder per test area (`tests/fixtures/<area>/`),
read through `tests.paths.fixture(area, name)`. A fixture holds no personal data, cookies,
tokens or PC paths; its origin is written here, next to it (ADR-0026).

| File | Origin | Used by |
|---|---|---|
| `collector/api-live-response.json` | A Google Trends `widgetdata/multiline` answer for `vpn` and `proxy`, saved from a live run in November 2026 (old `recovery/` folder on the owner's PC, moved here by old issue #9/#10). | `tests/collector/test_trends_api.py` |
| `collector/browser-vpn-proxy-20261121.csv` | The CSV that the Google Trends page exported in the browser on 21.11.2026 for `vpn` and `proxy`, worldwide, Ukrainian interface. | `tests/collector/test_import_csv.py` |
| `collector/explore-metadata.json` | `explore` widget metadata for five comparison terms, US, saved on 26.11.2026 (tokens are an old expired session). | `tests/collector/test_warmup.py`, `tests/collector/test_comparison_events.py` |

A new fixture is a saved, anonymised Google answer or a small synthetic file. Add a row here
in the same commit.
