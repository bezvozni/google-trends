"""Offline tests: the remote is a local bare repository, hooks are small Python commands."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import deploy

PY = f'"{sys.executable}"'


def run(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


def commit(repo, name):
    (Path(repo) / name).write_text(name, encoding="utf-8")
    run(repo, "add", name)
    run(repo, "commit", "-q", "-m", f"add {name}")
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


class DeployTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        remote = root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        self.seed = root / "seed"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.seed)], check=True)
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            run(self.seed, "config", k, v)
        self.first = commit(self.seed, "a.txt")
        run(self.seed, "remote", "add", "origin", str(remote))
        run(self.seed, "push", "-q", "origin", "main")
        self.repo = root / "proj" / "repo"
        subprocess.run(["git", "clone", "-q", str(remote), str(self.repo)], check=True)
        self.seen = root / "seen.txt"
        self.cfg = {
            "repo": str(self.repo),
            "run": str(root / "proj" / "repo.run" / "prod"),
            "log": str(root / "proj" / "deploy" / "repo.jsonl"),
            "restart": f"{PY} -c \"import os; open(r'{self.seen}','w').write(os.environ['OTEL_RESOURCE_ATTRIBUTES'])\"",
            "health": f"{PY} -c \"pass\"",
            "health_tries": 2,
            "health_wait": 0,
        }
        deploy.init(self.cfg)

    def tearDown(self):
        self.tmp.cleanup()

    def push(self, name):
        sha = commit(self.seed, name)
        run(self.seed, "push", "-q", "origin", "main")
        return sha

    def head(self):
        return deploy.git(self.cfg["run"], "rev-parse", "HEAD")

    def entries(self):
        return [json.loads(x) for x in Path(self.cfg["log"]).read_text(encoding="utf-8").splitlines()]

    def test_deploys_origin_main_and_records_sha(self):
        new = self.push("b.txt")
        self.assertEqual(deploy.deploy(self.cfg), 0)
        self.assertEqual(self.head(), new)
        self.assertEqual(deploy.git(self.cfg["run"], "symbolic-ref", "-q", "HEAD", check=False), "")
        self.assertIn(f"service.version={new}", self.seen.read_text(encoding="utf-8"))
        e = self.entries()[-1]
        self.assertEqual((e["sha"], e["previous"], e["result"]), (new, self.first, "ok"))

    def test_dry_run_changes_nothing(self):
        self.push("b.txt")
        self.assertEqual(deploy.deploy(self.cfg, dry_run=True), 0)
        self.assertEqual(self.head(), self.first)
        self.assertFalse(Path(self.cfg["log"]).exists())

    def test_rollback_to_an_older_main_commit(self):
        self.push("b.txt")
        deploy.deploy(self.cfg)
        self.assertEqual(deploy.deploy(self.cfg, sha=self.first), 0)
        self.assertEqual(self.head(), self.first)

    def test_refuses_commit_not_in_main(self):
        run(self.seed, "checkout", "-q", "-b", "claude/1-x")
        side = commit(self.seed, "side.txt")
        run(self.seed, "push", "-q", "origin", "claude/1-x")
        with self.assertRaisesRegex(deploy.Refused, "not in origin/main"):
            deploy.deploy(self.cfg, sha=side)
        self.assertEqual(self.head(), self.first)

    def test_refuses_dirty_copy(self):
        (Path(self.cfg["run"]) / "a.txt").write_text("hotfix", encoding="utf-8")
        with self.assertRaisesRegex(deploy.Refused, "changes"):
            deploy.deploy(self.cfg)

    def test_refuses_branch(self):
        run(self.cfg["run"], "checkout", "-q", "-b", "prod")
        with self.assertRaisesRegex(deploy.Refused, "on a branch"):
            deploy.deploy(self.cfg)

    def test_unhealthy_is_recorded_and_fails(self):
        self.push("b.txt")
        cfg = self.cfg | {"health": f"{PY} -c \"raise SystemExit(1)\""}
        self.assertEqual(deploy.deploy(cfg), 1)
        self.assertEqual(self.entries()[-1]["result"], "unhealthy")

    def test_journal_inside_run_copy_is_refused(self):
        path = Path(self.tmp.name) / "deploy.json"
        path.write_text(json.dumps(self.cfg | {"log": str(Path(self.cfg["run"]) / "deploy.jsonl")}), encoding="utf-8")
        with self.assertRaisesRegex(deploy.Refused, "outside"):
            deploy.load(str(path))


if __name__ == "__main__":
    unittest.main()
