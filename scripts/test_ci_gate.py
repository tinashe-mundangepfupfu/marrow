"""Test the decisions of ci_gate.py and that ci.yml uses them for every job."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from ci_gate import ALWAYS, docs_only, problems

ROOT = Path(__file__).parents[1]
LONG = ("kind", "scaffold", "webhook-tls")


def needs(code="true", **results):
    jobs = {name: {"result": "success", "outputs": {}} for name in (*ALWAYS, *LONG)}
    jobs["scope"]["outputs"] = {"code": code}
    for name, result in results.items():
        jobs[name.replace("_", "-")]["result"] = result
    return jobs


class Scope(unittest.TestCase):
    def test_only_text_counts_as_docs(self):
        self.assertTrue(docs_only(["docs/WEBHOOKS.md", "docs/releases/v1.0.0.md", "README.md"]))
        for path in ("charts/marrow-cronjob/README.md", ".github/workflows/ci.yml", "scripts/a.py",
                     "pkg/docs/a.blood", "Dockerfile", "LICENSE", "docs"):
            self.assertFalse(docs_only(["README.md", path]), path)
        self.assertFalse(docs_only([]))

    def test_reads_the_change_from_the_merge_commit(self):
        with tempfile.TemporaryDirectory() as folder:
            def git(*args):
                subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                "-c", "commit.gpgsign=false", *args], cwd=folder, check=True, capture_output=True)

            def commit(path, *command):
                Path(folder, path).parent.mkdir(exist_ok=True)
                if command:
                    git(*command)
                else:
                    Path(folder, path).write_text(path)
                git("add", "-A")
                git("commit", "-m", path)

            def scope(event="pull_request"):
                env = {**os.environ, "GITHUB_EVENT_NAME": event}
                return subprocess.check_output([sys.executable, ROOT / "scripts/ci_gate.py", "scope"],
                                               cwd=folder, env=env, text=True).strip()
            git("init", "-b", "main")
            commit("code.py")
            for branch, path, command, expected in (
                    ("text", "docs/a b.md", (), "code=false"), ("mixed", "other.py", (), "code=true"),
                    ("moved", "docs/code.py", ("mv", "code.py", "docs/code.py"), "code=true")):
                git("checkout", "-b", branch, "main")
                commit("docs/first.md")
                commit(path, *command)
                git("checkout", "main")
                # Work on main in the meantime is not part of the pull request.
                commit(f"main-{branch}.py")
                git("checkout", "--detach", "main")
                git("merge", "--no-ff", "-m", "merge", branch)
                self.assertEqual(scope(), expected, branch)
                self.assertEqual(scope("push"), "code=true", branch)
                git("checkout", "main")


class Result(unittest.TestCase):
    def test_every_job_must_pass(self):
        self.assertEqual(problems(needs()), [])
        for name in (*ALWAYS, *LONG):
            for result in ("failure", "cancelled", "skipped"):
                self.assertTrue(problems(needs(**{name.replace("-", "_"): result})), (name, result))

    def test_only_long_jobs_may_be_skipped_for_docs(self):
        skipped = dict.fromkeys(("kind", "scaffold", "webhook_tls"), "skipped")
        self.assertEqual(problems(needs("false", **skipped)), [])
        self.assertTrue(problems(needs("false", kind="failure")))
        for name in ALWAYS:
            self.assertTrue(problems(needs("false", **{name: "skipped"})), name)
        # Without a decision nothing may be skipped.
        self.assertTrue(problems(needs("", **skipped)))
        self.assertTrue(problems({}))


class Workflow(unittest.TestCase):
    def test_the_last_job_needs_every_other_job(self):
        text = (ROOT / ".github/workflows/ci.yml").read_text().split("\njobs:\n")[1]
        blocks = re.split(r"^  ([a-z-]+):\n", text, flags=re.M)[1:]
        jobs = dict(zip(blocks[::2], blocks[1::2]))
        last = jobs.pop("passed")
        self.assertEqual(set(jobs), {*ALWAYS, *LONG})
        self.assertEqual(set(re.search(r"^    needs: \[(.+)\]$", last, re.M).group(1).split(", ")), set(jobs))
        self.assertIn("    if: always()\n", last)
        for name, block in jobs.items():
            skippable = "    needs: scope\n    if: needs.scope.outputs.code == 'true'\n" in block
            self.assertEqual(skippable, name in LONG, name)


if __name__ == "__main__":
    unittest.main()
