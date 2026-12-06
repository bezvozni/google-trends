# ADR-0002: No state, databases, secrets or logs in the repository

- **Status:** Accepted
- **Date:** 2026-12-06
- **Decided by:** Ars — [AGENTS.md](../../AGENTS.md) (databases, queue, results, keys, tokens, cookies, logs, `.venv` and caches are not added); [issue #10](https://github.com/bezvozni/google-trends/issues/10)

## Context

The working copy on the PC holds a 300 MB SQLite queue, worker logs, lock
files, collection results and, at times, tokens. The repository is shared by
several agents and pushed to GitHub. One careless `git add -A` could publish
the database or a credential, and the history would keep it.

## Decision

- Runtime state stays out of Git: `data/`, `state/`, SQLite and other database
  files with their `-wal`/`-shm`, logs, lock files, `.venv`, caches.
- Secrets never enter Git: `.env*` (except `.env.example`), keys and
  certificates, DPAPI blobs, tokens in any file.
- Binaries and archives are not tracked.
- `.gitignore` lists these, and a test checks the tracked files themselves,
  so a forced add is caught too.
- Test inputs are small, reviewed files in `tests/fixtures/<area>/`.

## Alternatives

- **Rely on `.gitignore` only.** Rejected: `git add -f` and renamed files
  bypass it silently.
- **Encrypted state in the repository.** Rejected: the queue changes every
  minute and is not source.

## Consequences

- **Pros:** pushing is safe by default; the repository stays small; CI sees
  exactly what reviewers see.
- **Costs:** the database and results need their own backup outside Git;
  a new fixture must not look like a database or a key.

## Verification

- `tests/repo/test_tracked_files.py` — fails when a tracked path is runtime state, a database, a log, a lock, a secret, a binary, or when a tracked file contains a credential pattern.
