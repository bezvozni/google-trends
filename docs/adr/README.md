# Architecture Decision Records (ADR)

Consequential decisions of this repository, in [MADR](https://adr.github.io/madr/) form, each tied to the tests that enforce it. Carousel core rules, `bezvozni/agentic-carousel` `protocols/CORE_RULES.md`.

## Index

| ID | Status | Decision | Verification |
|---|---|---|---|

## Rules

1. A new ADR starts from [0000-template.md](0000-template.md) as `NNNN-short-title.md` and gets a row above.
2. An accepted ADR is not rewritten. A changed decision is a new ADR marked `Supersedes ADR-XXXX`; the old one becomes `Superseded by ADR-YYYY`.
3. `## Verification` names, in backticks, the tests or checks that fail when the decision is broken. An ADR without one stays `Proposed`. CI (`.github/scripts/check_adr.py`) fails when an ADR is missing from this index or names a file that does not exist.
