# ADR-0004: Browser CSV import rules

- **Status:** Accepted
- **Date:** 2026-12-06
- **Decided by:** Ars — README of 21.11.2026 (browser CSV as a working path, its import rules); [issue #10](https://github.com/bezvozni/google-trends/issues/10)

## Context

When automatic collection is blocked, a person can download the
"Interest over time" CSV from Google Trends in a browser. The file has no
machine-readable request: query order, region and period exist only in the
header text and in what the person chose on the page. A wrong guess silently
corrupts comparisons.

## Decision

- `import_csv.py` accepts only weekly exports with numeric indices 0–100,
  in English, Russian or Ukrainian interface text.
- Query labels must match the supplied terms in number and order.
- Dates must be unique, sorted and exactly a week apart.
- Values like `<1` are rejected, not turned into a guessed number.
- The current, incomplete week is marked partial and left out of averages.
- `--geo` (required, `WORLD` for worldwide) and `--timeframe` must state what
  was chosen in the browser; the importer cannot check them.
- The result records the source path and SHA256 of the CSV, and the cache key
  includes that hash. The original CSV is kept separately.
- The numbers are relative search interest, not market size.

## Alternatives

- **Parse any CSV shape.** Rejected: daily, monthly and multi-region exports
  have other semantics.
- **Map `<1` to 0 or 0.5.** Rejected: it invents precision.

## Consequences

- **Pros:** imported series are as trustworthy as collected ones and are
  traceable to their file.
- **Costs:** daily, monthly and `<1` exports need new rules first.

## Verification

- `tests/collector/test_import_csv.py` — real Ukrainian export; wrong order and count rejected; `<1`, non-weekly, unsorted and out-of-range values rejected; current week marked partial.
