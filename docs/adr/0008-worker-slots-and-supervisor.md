# ADR-0008: N queue workers in slots, kept by a supervisor

- **Status:** Proposed
- **Date:** 2026-12-07
- **Decided by:** Ars, plan in issue #28 ("подготовь систему к выходу в многопоток"); issue #31. Accepted when Ars merges the PR.

## Context

One queue worker ran under one `worker.lock`. A second process failed at once. Branch deletion took that lock to tell "no collector running". The branch policy read a single heartbeat row. With task claims (ADR-0006), several workers can share the database. They now need:

- a way to start several workers;
- an identity for each worker;
- a place where every live worker is visible.

## Decision

- **Slots.** A worker holds one slot lock. Slot 0 is the old `worker.lock`, so a worker of the previous version and a new one never run together. Slot i > 0 is `worker-<i>.lock`. A worker takes the slot given by `--slot`, or the first free slot below N.
- **N.** N is the setting `worker_slots`: default 1, limited to 1..8 (8 is the gateway thread pool and Tor measurement in #28). Set it with `queue_worker.py --slots N`. A worker whose slot is no longer below N exits between turns.
- **What a slot sets:**
  - the claim owner `w<slot>`;
  - the gateway slot `TRENDS_WORKER_SLOT` (ADR-0007);
  - ~~the telemetry worker name: `queue`, or `queue-<slot>` above slot 0~~ (removed with the monitor sends, [ADR-0011](0011-telemetry-outside-the-repository.md));
  - the log file `worker<-slot>.log` and the stall dump `stall-dump<-slot>.txt`. Slot 0 keeps the old names.
- **Worker table.** Every worker writes `worker(slot, pid, version, started, seen, phase)` on each turn and deletes its row when it stops. A worker is live if it has beaten within 120 s.
  - The branch policy is ready only when every live worker runs the current policy version.
  - Branch deletion waits until every live worker has finished its current turn.
  - Deletion counts the collector as offline only when it holds every slot lock.
- **Supervisor.** The task 'Google Trends Queue' runs `queue_supervisor.py` (`install_queue.ps1`). It keeps one `queue_worker.py --slot i` for each slot below N and reads N again every 5 s. It restarts a worker that exited: after 10 s, doubling on quick repeated exits up to 300 s. Each worker keeps its own stall watchdog.
- **Stopping.** Ending the supervisor ends its workers: "End" on the scheduled task, `Stop-Process` or a crash. On Windows the supervisor puts every worker into a Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`; the job closes with the supervisor's last handle and the system kills the workers. On Linux each worker asks for `PR_SET_PDEATHSIG` = SIGKILL. A killed worker leaves its claims and its running query; they return to the queue when its slot starts again (recovery of its own owner) or when their lease expires (ADR-0006).
- **Migrations.** `connect()` runs schema changes and the first-run backup under `migrate.lock`, one process at a time.

## Alternatives

- **N scheduled tasks, one per slot.** Rejected: changing N would mean registering tasks again. A dead slot could only be revived by the 5-min repeat trigger.
- **Workers as threads in one process.** Rejected:
  - one stall watchdog would end every worker;
  - the module state of the gateway key is per process.
- **Renaming slot 0's lock to `worker-0.lock`.** Rejected: during an upgrade the old worker holds `worker.lock`, and a new worker in `worker-0.lock` would run next to it.

## Consequences

- **Pros:**
  - N changes with one setting, without touching the scheduler.
  - A stalled worker is restarted alone.
  - Deletion and policy see every worker.
  - N=1 runs exactly one worker on the old lock and log names.
- **Costs:**
  - Stopping kills workers mid-turn, without their `finally`: a request in flight is lost and its claims wait for the slot's restart or the lease (up to 30 min). A dead worker's row in the worker table counts as live for up to 2 minutes after its last heartbeat.
  - On other systems (macOS) workers outlive the supervisor; slot locks still keep a new supervisor from doubling them.
  - The panel reads only slot 0's log until issue #33.
  - The existing task runs one worker until `install_queue.ps1` is run again.

## Verification

- `tests/queue/test_worker_slots.py`:
  - slot naming and the first free slot of N;
  - N limits;
  - deletion is offline only when no slot is held, and it waits for every live worker;
  - the policy is ready only when every live worker runs the current version;
  - slot names set the owner and files;
  - the supervisor keeps N, follows the setting and restarts with a growing delay;
  - killing a process that started a worker through `KillOnClose` kills the worker (Windows and Linux).
