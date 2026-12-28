"""Offline regression tests for the release preflight."""
import runpy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

gate = runpy.run_path(str(Path(__file__).with_name("verify-release.py")))
HEAD = "a" * 40
MERGE = "b" * 40


class ReleaseGate(unittest.TestCase):
    def setUp(self):
        self.pr = {"base": {"ref": "main"}, "head": {"sha": HEAD, "ref": "feature"},
                   "merged": True, "merge_commit_sha": MERGE}
        self.merge = {"tree": {"sha": "reviewed"}, "verification": {"verified": True}}
        self.tip = MERGE
        self.associations = [{"number": 1}]
        self.jobs = [{"name": n, "conclusion": "success", "html_url": f"job/{i}"}
                     for i, n in enumerate(sorted(gate["JOBS"]))]
        self.checks = [{"name": j["name"], "state": "SUCCESS", "link": j["html_url"]}
                       for j in self.jobs]

    def api(self, path):
        if path == "pulls/1":
            return self.pr
        if path == f"commits/{HEAD}":
            return {"commit": {"tree": {"sha": "reviewed"}}}
        if path == f"commits/{MERGE}":
            return {"commit": self.merge}
        if path == "git/ref/heads/main":
            return {"object": {"sha": self.tip}}
        if path.startswith("actions/workflows/ci.yml/runs?"):
            is_pr = "event=pull_request" in path
            return {"workflow_runs": [{
                "head_sha": HEAD if is_pr else MERGE,
                "head_branch": "feature" if is_pr else "main",
                "head_repository": {"full_name": gate["REPO"]},
                "pull_requests": self.associations, "conclusion": "success",
                "id": 5, "run_attempt": 1, "html_url": "fixture",
            }]}
        if path.startswith("actions/runs/5/"):
            return {"jobs": self.jobs}
        self.fail(path)

    def verify(self):
        with patch.dict(gate["main"].__globals__, api=self.api, pr_checks=self.lookup), patch.object(
            sys, "argv", ["verify-release.py", "1", HEAD]
        ), patch("builtins.print"):
            gate["main"]()

    def lookup(self, number):
        self.assertEqual(number, 1)
        self.assertTrue(self.pr["merged"])
        self.assertEqual(self.associations, [])
        return self.checks

    def test_merged_run_without_association(self):
        self.associations = []
        self.verify()

    def test_unmerged_run_without_association(self):
        self.associations = []
        self.pr["merged"] = False
        self.assertRaisesRegex(SystemExit, "before merge", self.verify)

    def test_explicit_other_pr(self):
        self.associations = [{"number": 2}]
        self.assertRaisesRegex(SystemExit, "another PR", self.verify)

    def test_missing_platform(self):
        self.associations = []
        self.checks.pop()
        self.assertRaisesRegex(SystemExit, "do not match", self.verify)

    def test_mismatched_check(self):
        self.associations = []
        for field, value in [("link", "other/attempt"), ("state", "SKIPPED"),
                             ("name", "different job")]:
            with self.subTest(field=field), patch.dict(self.checks[0], {field: value}):
                self.assertRaisesRegex(SystemExit, "do not match", self.verify)

    def test_ubuntu_alone_is_sufficient(self):
        self.assertEqual(gate["JOBS"], {"Build, Test, Lint & Audit (ubuntu-24.04)"})
        self.verify()

    def test_signed_matching_merge(self):
        self.verify()

    def test_rewritten_head(self):
        self.pr["head"]["sha"] = MERGE
        self.assertRaisesRegex(SystemExit, "reviewed head changed", self.verify)

    def test_skipped_job(self):
        self.jobs[0]["conclusion"] = "skipped"
        self.assertRaisesRegex(SystemExit, "missing successful jobs", self.verify)

    def test_unverified_merge(self):
        self.merge["verification"]["verified"] = False
        self.assertRaisesRegex(SystemExit, "unverified", self.verify)

    def test_changed_tree(self):
        self.merge["tree"]["sha"] = "other"
        self.assertRaisesRegex(SystemExit, "tree differs", self.verify)

    def test_moved_main(self):
        self.tip = HEAD
        self.assertRaisesRegex(SystemExit, "main has moved", self.verify)


if __name__ == "__main__":
    unittest.main()
