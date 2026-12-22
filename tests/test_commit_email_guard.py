import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
GOOD = "bot" + "@users.noreply.github.com"
BAD = "user" + "@example.invalid"


def workflow(name):
    return yaml.load((ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)


class Repo(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Hidden")
        self.git("config", "user.email", GOOD)
        self.tree = self.git("write-tree")

    def git(self, *args, **env):
        return subprocess.check_output(
            ["git", *args], cwd=self.cwd, env={**os.environ, **env}, text=True
        ).strip()

    def commit(self, author=GOOD, committer=GOOD, parents=(), message="test",
               tree=None, name="Hidden", date="1700000000 +0000"):
        args = [arg for parent in parents for arg in ("-p", parent)]
        return self.git("commit-tree", tree or self.tree, "-m", message, *args,
                        GIT_AUTHOR_NAME=name, GIT_COMMITTER_NAME="Hidden",
                        GIT_AUTHOR_EMAIL=author, GIT_COMMITTER_EMAIL=committer,
                        GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)


class EmailGuard(Repo):
    def check_history(self, code, *refs):
        result = subprocess.run(
            [sys.executable, "-I", ROOT / "scripts/commit_email_guard.py", *refs],
            cwd=self.cwd, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, code)
        for marker in ("@", "Hidden"):
            self.assertNotIn(marker, result.stdout + result.stderr)
        return result.stdout

    def test_allowed(self):
        base = self.commit(GOOD.upper(), "noreply" + "@github.com")
        head = self.commit("NoReply" + "@Anthropic.COM", parents=[base])
        self.assertIn("commits=2 problems=0", self.check_history(0, head))

    def test_roles(self):
        for a, c in [(BAD, GOOD), (GOOD, BAD), (BAD, BAD)]:
            sha = self.commit(a, c)
            output = self.check_history(1, sha)
            for role, value in (("author", a), ("committer", c)):
                self.assertEqual(f"not_allowed: {sha[:7]} {role}" in output, value == BAD)

    def test_lookalikes(self):
        for address in ("", "invalid", GOOD + ".invalid", "noreply" + "@github.com.invalid",
                        "xnoreply" + "@github.com", "noreply" + "@noreply.anthropic.com",
                        "x" + "@x.users.noreply.github.com", "x@" + GOOD):
            self.assertIn("problems=1", self.check_history(1, self.commit(address)))

    def test_merge(self):
        base = self.commit()
        left = self.commit(BAD, parents=[base])
        right = self.commit(GOOD, BAD, parents=[base])
        self.git("update-ref", "HEAD", self.commit(parents=[left, right]))
        self.assertIn("commits=3 problems=2", self.check_history(1, "HEAD^1", "HEAD^2"))

    def test_shallow(self):
        sha = self.commit()
        (self.cwd / ".git/shallow").write_text(sha + "\n")
        self.assertIn("shallow", self.check_history(1, sha))

    def test_workflow(self):
        job = workflow("guard.yml")["jobs"]["guard"]
        self.assertEqual(job["permissions"], {"contents": "read"})
        self.assertEqual(job["steps"][0]["with"]["fetch-depth"], "0")
        step = job["steps"][-1]
        self.assertIn("github.event_name", step["env"]["EVENT_NAME"])
        self.assertRegex(step["run"], r"(?s)pull_request.*guard.py HEAD\^1 HEAD\^2.*else.*guard.py HEAD\s")
