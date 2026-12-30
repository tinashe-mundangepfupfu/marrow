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
            if name != "scope":
                self.assertIn("\n        arch: [amd64, arm64]\n", block, name)
                self.assertIn("\n    runs-on: ${{ matrix.arch == 'arm64' && 'ubuntu-24.04-arm' || 'ubuntu-24.04' }}\n", block)
        # Nothing may leave out one combination, or let a job fail without a trace.
        for word in ("exclude:", "include:", "continue-on-error", "qemu"):
            self.assertNotIn(word, text)


class Tools(unittest.TestCase):
    def install(self, machine, tool):
        """Run ci-tools.sh with a fake curl that writes other bytes. Returns the exit code and the URL."""
        with tempfile.TemporaryDirectory() as folder:
            for name, text in (("uname", f"echo {machine}"),
                               ("curl", 'while [ "$1" != -o ]; do url=$1; shift; done; echo "$url" > "$RUNNER_TEMP/url"; echo x > "$2"')):
                Path(folder, name).write_text(f"#!/bin/sh\n{text}\n")
                Path(folder, name).chmod(0o755)
            env = {"PATH": f"{folder}:{os.environ['PATH']}", "RUNNER_TEMP": folder, "GITHUB_PATH": f"{folder}/path"}
            result = subprocess.run(["bash", ROOT / "scripts/ci-tools.sh", tool], env=env, capture_output=True)
            url = Path(folder, "url")
            return result.returncode, url.read_text() if url.exists() else "", Path(folder, "path").exists()

    def test_each_architecture_gets_its_own_file_and_other_bytes_are_refused(self):
        for tool in ("blood", "helm", "kind", "cosign"):
            for machine, name in (("x86_64", r"-(amd64|x86_64)\b"), ("aarch64", r"-arm64\b")):
                code, url, installed = self.install(machine, tool)
                self.assertRegex(url, name)
                self.assertNotEqual(code, 0, (tool, machine))
                self.assertFalse(installed)
        self.assertEqual(self.install("riscv64", "kind")[1:], ("", False))

    def test_every_tool_has_two_digests_and_blood_the_same_as_in_the_image(self):
        text = (ROOT / "scripts/ci-tools.sh").read_text()
        pins = {tool: re.findall(r"\b[0-9a-f]{64}\b", part) for tool, part in
                re.findall(r"^        (\w+)\)\n(.+?);;$", text, re.M | re.S)}
        self.assertEqual(set(pins), {"blood", "helm", "kind", "cosign"})
        self.assertEqual({len(set(digests)) for digests in pins.values()}, {2})
        self.assertEqual(re.findall(r"digest=([0-9a-f]{64})", (ROOT / "Dockerfile").read_text()), pins["blood"])


if __name__ == "__main__":
    unittest.main()
