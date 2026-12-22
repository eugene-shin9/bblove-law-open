from contextlib import chdir, redirect_stdout
import hashlib
import importlib.util
import io
import os
from unittest.mock import patch

from test_commit_email_guard import BAD, ROOT, Repo, workflow

spec = importlib.util.spec_from_file_location("retarget", ROOT / "scripts/retarget_release_tags.py")
tags = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tags)


class Retarget(Repo):
    def setUp(self):
        super().setUp()
        self.old = self.commit(BAD, BAD)
        self.new = self.commit()
        self.git("update-ref", "HEAD", self.new)
        self.git("tag", "a", self.old)
        self.calls = []
        self.waits = []
        self.remote = {}
        self.failure = None

    def request(self, tag, sha=None):
        self.calls.append((tag, sha))
        if sha is None:
            return self.remote.get(tag, self.old)
        if tag == "b" and self.failure:
            raise tags.ApiError(f"HTTP {self.failure} denied hidden-token")
        self.remote[tag] = sha

    def check_run(self, code=0, apply=True):
        out = io.StringIO()
        summary = self.cwd / "summary"
        summary.write_text("")
        with chdir(self.cwd), redirect_stdout(out), patch.dict(
            os.environ, GITHUB_STEP_SUMMARY=str(summary), GITHUB_TOKEN="hidden-token"
        ):
            result = tags.main(["--apply"] if apply else [], self.request, self.waits.append)
        self.assertEqual(result, code)
        output = out.getvalue()
        self.assertEqual(output, summary.read_text())
        for marker in ("@", "Hidden", "hidden-token"):
            self.assertNotIn(marker, output)
        return output

    def test_plan(self):
        self.git("tag", "z", self.old)
        output = self.check_run(apply=False)
        digest = hashlib.sha256(f"a {self.new}\nz {self.new}\n".encode()).hexdigest()
        self.assertIn("plan_sha256=" + digest, output)
        self.assertIn(f"a {self.old[:7]} -> {self.new[:7]}", output)
        self.assertFalse(self.calls)

    def test_skip(self):
        self.git("tag", "-a", "ledger", "-m", "test", self.old)
        self.git("tag", "-f", "a", self.new)
        self.assertIn("move=0 already=1 annotated=1", self.check_run())
        self.assertFalse(self.calls)

    def test_different_fields(self):
        (self.cwd / "file").write_text("test")
        self.git("add", "file")
        for change in (dict(tree=self.git("write-tree")), dict(message="different"),
                       dict(date="1700000000 +0100"), dict(name="Other")):
            self.git("tag", "-f", "b", self.commit(**change))
            self.assertIn("unmatched(0)", self.check_run(1))
            self.assertFalse(self.calls)

    def test_duplicate(self):
        self.git("update-ref", "HEAD", self.commit(parents=[self.new]))
        self.assertIn("unmatched(2)", self.check_run(1))
        self.assertFalse(self.calls)

    def test_invalid(self):
        self.git("tag", "bad/tag", self.old)
        self.assertIn("unmatched=1", self.check_run(1))
        self.assertFalse(self.calls)

    def test_shallow(self):
        (self.cwd / ".git/shallow").write_text(self.new + "\n")
        self.assertNotIn("plan_sha256", self.check_run(1))
        self.assertFalse(self.calls)

    def three_tags(self):
        for tag in ("b", "c"):
            self.git("tag", tag, self.old)

    def test_stop_and_resume(self):
        self.three_tags()
        for status in (403, 429):
            self.git("tag", "-f", "a", self.old)
            self.calls.clear()
            self.failure = status
            output = self.check_run(1)
            self.assertIn(f"HTTP {status} denied", output)
            self.assertIn("applied=1 gone=0 remaining=2", output)
            self.assertEqual(self.calls, [("a", self.new), ("b", self.new), ("b", None)])
            self.git("tag", "-f", "a", self.remote["a"])
            self.calls.clear()
            self.failure = None
            self.assertIn("already=1", self.check_run())
            self.assertEqual(self.calls, [("b", self.new), ("c", self.new), ("b", None), ("c", None)])

    def test_gone(self):
        self.three_tags()
        self.failure = 404
        self.remote["b"] = None
        self.assertIn("applied=2 gone=1 remaining=0 mismatch_after=0", self.check_run())
        self.assertEqual(self.waits, [1, 1])
        self.assertEqual(self.calls[-3:], [("a", None), ("b", None), ("c", None)])

    def test_mismatch(self):
        with patch.object(self, "request", return_value=self.old):
            self.assertIn("mismatch_after=1", self.check_run(1))

    def test_workflow(self):
        config = workflow("retarget-release-tags.yml")
        self.assertEqual(list(config["on"]), ["workflow_dispatch"])
        self.assertEqual(config["permissions"], {})
        job = config["jobs"]["retarget"]
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertEqual(job["if"], "github.ref == 'refs/heads/main'")
        checkout, python, run = job["steps"]
        for step, guard in zip((checkout, python), workflow("guard.yml")["jobs"]["guard"]["steps"]):
            self.assertRegex(step["uses"], r"@[a-f0-9]{40}$")
            self.assertEqual(step["uses"], guard["uses"])
        self.assertEqual(checkout["with"], {"persist-credentials": "false", "fetch-depth": "0"})
        self.assertIn("inputs.apply", run["env"]["APPLY"])
        self.assertNotIn("${{", run["run"])
