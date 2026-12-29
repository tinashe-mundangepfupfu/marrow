"""Offline regression tests for the release preflight."""
import re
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
        self.ref = {"type": "tag", "sha": "e" * 40}
        self.tag = {"tag": "v9.8.7", "object": {"type": "commit", "sha": MERGE, "url": "fixture"},
                    "verification": {"verified": False, "reason": "unsigned"}}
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
        if path == "git/ref/tags/v9.8.7":
            return {"object": self.ref}
        if path == f"git/tags/{'e' * 40}":
            return self.tag
        self.fail(path)

    def verify(self, *options):
        with patch.dict(gate["main"].__globals__, api=self.api, pr_checks=self.lookup), patch.object(
            sys, "argv", ["verify-release.py", *options, "1", HEAD]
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

    def test_missing_check(self):
        self.associations = []
        self.checks.pop()
        self.assertRaisesRegex(SystemExit, "do not match", self.verify)

    def test_mismatched_check(self):
        self.associations = []
        for field, value in [("link", "other/attempt"), ("state", "SKIPPED"),
                             ("name", "different job")]:
            with self.subTest(field=field), patch.dict(self.checks[0], {field: value}):
                self.assertRaisesRegex(SystemExit, "do not match", self.verify)

    def test_every_ci_job_is_required(self):
        text = Path(__file__).parents[1].joinpath(".github/workflows/ci.yml").read_text()
        scenarios = re.search(r"^        scenario: \[(.+)\]$", text, re.M).group(1).split(", ")
        names = set()
        for name in re.findall(r"^    name: (.+)$", text, re.M):
            names |= {name.replace("${{ matrix.scenario }}", scenario) for scenario in scenarios}
        # A job without a name would escape the check above.
        jobs = re.findall(r"^  [a-z-]+:\n(?=    )", text[text.index("\njobs:"):], re.M)
        self.assertEqual(len(names), len(jobs) + len(scenarios) - 1)
        self.assertEqual(gate["JOBS"], names)

    def test_each_job_must_succeed(self):
        for job in self.jobs:
            for conclusion in ("failure", "skipped", "cancelled", None):
                with self.subTest(job=job["name"], conclusion=conclusion), patch.dict(job, conclusion=conclusion):
                    self.assertRaisesRegex(SystemExit, "missing successful jobs", self.verify)

    def test_signed_matching_merge(self):
        self.verify()

    def verify_tag(self):
        self.verify("--tag", "v9.8.7")

    def test_annotated_unsigned_tag(self):
        self.verify_tag()

    def test_lightweight_tag(self):
        self.ref = {"type": "commit", "sha": MERGE}
        self.assertRaisesRegex(SystemExit, "lightweight", self.verify_tag)

    def test_tag_elsewhere(self):
        for change in ({"sha": HEAD}, {"type": "tag"}):
            with self.subTest(change=change), patch.dict(self.tag["object"], change):
                self.assertRaisesRegex(SystemExit, "not on the verified merge", self.verify_tag)
        self.tag["tag"] = "v9.8.6"
        self.assertRaisesRegex(SystemExit, "another name", self.verify_tag)

    def test_tag_on_an_unverified_merge(self):
        self.merge["verification"]["verified"] = False
        self.assertRaisesRegex(SystemExit, "unverified", self.verify_tag)

    def test_rewritten_head(self):
        self.pr["head"]["sha"] = MERGE
        self.assertRaisesRegex(SystemExit, "reviewed head changed", self.verify)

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
