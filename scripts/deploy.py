"""Deploy a commit from origin/main into the run copy <repo>.run/prod (issue 64).

Production runs only commits that are in origin/main. There is no prod branch and no
automatic deploy: Ars, or an agent at his request, runs this command.

    python deploy.py --config deploy.json            # deploy origin/main
    python deploy.py --config deploy.json --sha SHA  # deploy or roll back to a commit from main
    python deploy.py --config deploy.json --dry-run  # checks only, changes nothing
    python deploy.py --config deploy.json --init     # create the run copy once

Steps: fetch; refuse a dirty run copy or one on a branch; refuse a commit that is not an
ancestor of origin/main (git merge-base --is-ancestor); check out the commit detached;
project hooks install -> restart -> health; append SHA, time and result to the journal.
Hooks get DEPLOY_SHA, DEPLOY_PREVIOUS and OTEL_RESOURCE_ATTRIBUTES with service.version=<SHA>.

Copy this file into the project (for example scripts/deploy.py) with its own deploy.json;
the hooks are the project's part. Data, state and logs live outside the run copy.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path


class Refused(Exception):
    pass


def git(folder, *args, check=True) -> str:
    r = subprocess.run(
        ["git", "-C", str(folder), *args], capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if check and r.returncode:
        raise Refused(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout.strip() if r.returncode == 0 else ""


def inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


def load(path: str) -> dict:
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("run", "log"):
        if not cfg.get(key):
            raise Refused(f"deploy.json needs '{key}'")
    if inside(Path(cfg["log"]), Path(cfg["run"])):
        raise Refused("the journal must live outside the run copy")
    return cfg


def hook(cfg: dict, name: str, env: dict) -> bool:
    cmd = cfg.get(name)
    if not cmd:
        return True
    print(f"[{name}] {cmd}", flush=True)
    return (
        subprocess.run(cmd, shell=True, cwd=cfg["run"], env=env, timeout=cfg.get("hook_timeout", 1800)).returncode == 0
    )


def healthy(cfg: dict, env: dict) -> bool:
    for attempt in range(int(cfg.get("health_tries", 5))):
        if attempt:
            time.sleep(float(cfg.get("health_wait", 10)))
        if hook(cfg, "health", env):
            return True
    return False


def journal(cfg: dict, entry: dict):
    log = Path(cfg["log"])
    log.parent.mkdir(parents=True, exist_ok=True)
    entry = {"time": datetime.now(UTC).isoformat(timespec="seconds"), **entry}
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def init(cfg: dict) -> str:
    run, repo = Path(cfg["run"]), cfg.get("repo")
    if run.exists():
        raise Refused(f"{run} already exists")
    if not repo:
        raise Refused("deploy.json needs 'repo' (the main copy) for --init")
    git(repo, "fetch", "--quiet", "origin")
    git(repo, "worktree", "add", "--detach", str(run), "origin/main")
    return git(run, "rev-parse", "HEAD")


def check(cfg: dict, sha: str | None) -> tuple[str, str]:
    """Everything that must hold before anything changes. Returns (target, previous)."""
    run = Path(cfg["run"])
    if not (run / ".git").exists():
        raise Refused(f"{run} is not a git copy; create it with --init")
    git(run, "fetch", "--quiet", "origin")
    if git(run, "status", "--porcelain"):
        raise Refused("the run copy has changes: nobody edits production; find out whose they are")
    if git(run, "symbolic-ref", "-q", "HEAD", check=False):
        raise Refused("the run copy is on a branch: production is a detached commit from origin/main")
    target = git(run, "rev-parse", "--verify", f"{sha or 'origin/main'}^{{commit}}")
    if subprocess.run(["git", "-C", str(run), "merge-base", "--is-ancestor", target, "origin/main"]).returncode:
        raise Refused(f"{target[:7]} is not in origin/main: merge the PR first")
    return target, git(run, "rev-parse", "HEAD")


def deploy(cfg: dict, sha: str | None = None, dry_run: bool = False) -> int:
    target, previous = check(cfg, sha)
    print(f"deploy {previous[:7]} -> {target[:7]}" + (" (dry run)" if dry_run else ""))
    if dry_run:
        return 0
    git(cfg["run"], "checkout", "--quiet", "--detach", target)
    env = dict(os.environ, DEPLOY_SHA=target, DEPLOY_PREVIOUS=previous)
    attrs = [
        a for a in env.get("OTEL_RESOURCE_ATTRIBUTES", "").split(",") if a and not a.startswith("service.version=")
    ]
    env["OTEL_RESOURCE_ATTRIBUTES"] = ",".join(attrs + [f"service.version={target}"])
    result = "ok"
    if not hook(cfg, "install", env):
        result = "install failed"
    elif not hook(cfg, "restart", env):
        result = "restart failed"
    elif not healthy(cfg, env):
        result = "unhealthy"
    journal(cfg, {"sha": target, "previous": previous, "result": result})
    if result != "ok":
        print(
            f"{result}. Roll back: python deploy.py --config <deploy.json> --sha {previous}, "
            f"then revert the bad commit in main by a PR.",
            file=sys.stderr,
        )
        return 1
    print(f"deployed {target[:7]}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(Path(__file__).with_name("deploy.json")))
    ap.add_argument("--sha", help="a commit from origin/main (default: origin/main itself)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--init", action="store_true", help="create the run copy as a detached worktree")
    a = ap.parse_args(argv)
    try:
        cfg = load(a.config)
        if a.init:
            print(f"created {cfg['run']} at {init(cfg)[:7]}")
            return 0
        return deploy(cfg, a.sha, a.dry_run)
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
