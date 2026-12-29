"""Run release.sh with fake tools and check what reaches the registry, and when. No network."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RELEASE = Path(__file__).resolve().with_name("release.sh")
SHA = "c" * 40
IMAGE = "ghcr.io/tinashe-mundangepfupfu/marrow-cronjob"
CHART = "ghcr.io/tinashe-mundangepfupfu/charts/marrow-cronjob"
BUILD = "sha256:" + "1" * 64
PACKAGE = "sha256:" + "2" * 64
TOOLS = ("docker", "helm", "gh", "git", "cosign", "make", "sha256sum", "e2e")

# Every fake tool is this program under another name. An unknown call fails the release.
FAKE = f"""#!{sys.executable} -I
import json, os, sys
from pathlib import Path
tool, args = Path(sys.argv[0]).name, sys.argv[1:]
with open(os.environ["CALLS"], "a") as log:
    log.write(json.dumps([tool, args, "GH_TOKEN" in os.environ]) + "\\n")
def option(name): return args[args.index(name) + 1]
line = " ".join([tool, *args])
if line == "git rev-parse HEAD": print("{SHA}")
elif line.startswith("gh api ") and "/git/ref/heads/main" in line: print(os.environ["MAIN"])
elif line.startswith("gh api ") and "/releases?" in line: print(os.environ["RELEASES"])
elif line.startswith("gh release create "): pass
elif line.startswith(("docker login ", "helm registry login ")): sys.stdin.read()
elif line.startswith("docker buildx build "):
    Path(option("--metadata-file")).write_text(json.dumps({{"containerimage.digest": "{BUILD}"}}))
elif line.startswith("docker buildx imagetools inspect --raw "):
    print(json.dumps({{"manifests": [{{"platform": {{"os": "linux", "architecture": "amd64"}}}}]}}))
elif line.startswith("docker buildx imagetools inspect "): print(json.dumps({{"digest": "{BUILD}"}}))
elif line.startswith(("docker buildx imagetools create ", "docker pull ", "docker tag ")): pass
elif line.startswith("helm package "):
    Path("dist").mkdir(exist_ok=True)
    Path("dist/marrow-cronjob-9.8.7.tgz").write_text("chart")
elif line.startswith("helm template "): print("image: {IMAGE}:9.8.7")
elif line.startswith("helm push "): print("Digest: {PACKAGE}")
elif line.startswith("helm pull "):
    Path(option("--destination"), "marrow-cronjob-9.8.7.tgz").write_text("chart")
    print("Digest: {PACKAGE}")
elif line.startswith("make bundle IMG="): Path("dist/install.yaml").write_text(args[1])
elif line.startswith("cosign ") or tool == "sha256sum": pass
elif tool == "e2e": sys.exit(int(os.environ["E2E_STATUS"]))
else: sys.exit("unexpected call: " + line)
"""


def published(tool, args):
    """What a call makes visible to others, or None."""
    line = " ".join([tool, *args])
    if tool == "e2e":
        return "test " + " ".join(args)
    if line.startswith("docker buildx build "):
        by_digest = "push-by-digest=true" in line and "--tag" not in args and "-t" not in args
        return "push image by digest" if by_digest else "push image with a tag"
    if line.startswith("docker push "):
        return "push image with a tag"
    if line.startswith("docker buildx imagetools create "):
        return "tag image"
    if line.startswith("helm push "):
        return "push chart"
    if line.startswith("cosign sign "):
        return "sign " + args[-1]
    if line.startswith("gh release create "):
        return "draft pre-release" if {"--draft", "--prerelease"} <= set(args) else "public release"
    return None


class ReleaseOrder(unittest.TestCase):
    def run_release(self, script=None, **changes):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name in TOOLS:
            tool = root / "bin" / name
            tool.parent.mkdir(exist_ok=True)
            tool.write_text(FAKE)
            tool.chmod(0o755)
        work = root / "work"
        (work / "scripts").mkdir(parents=True)
        (work / "scripts/e2e-kind.sh").write_text('exec e2e "$@"\n')
        (work / "release.sh").write_text(script or RELEASE.read_text())
        env = {
            "PATH": f"{root / 'bin'}:{os.environ['PATH']}", "TMPDIR": str(root),
            "CALLS": str(root / "calls"), "GH_TOKEN": "fake", "GITHUB_ACTOR": "tester",
            "GITHUB_REPOSITORY": "tinashe-mundangepfupfu/marrow", "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/tags/v9.8.7", "RELEASE_TAG": "v9.8.7", "GITHUB_SHA": SHA,
            "MAIN": SHA, "RELEASES": "v9.8.6", "E2E_STATUS": "0", **changes,
        }
        self.result = subprocess.run(
            ["bash", "release.sh"], cwd=work, env=env, capture_output=True, text=True, timeout=60)
        calls = root / "calls"
        self.calls = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        self.installer = work / "dist/install.yaml"
        self.installer = self.installer.read_text() if self.installer.exists() else None
        return [event for event in (published(tool, args) for tool, args, _ in self.calls) if event]

    BEFORE_TEST = ["push image by digest", f"sign {IMAGE}@{BUILD}", "test all"]

    def test_versions_appear_only_after_the_test(self):
        events = self.run_release()
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
        self.assertEqual(events, self.BEFORE_TEST + [
            "tag image", "push chart", f"sign {CHART}@{PACKAGE}", "draft pre-release"])
        self.assertEqual(self.installer, f"IMG={IMAGE}@{BUILD}")
        tag = next(args for _, args, _ in self.calls if args[:3] == ["buildx", "imagetools", "create"])
        self.assertEqual(tag[3:], ["--tag", f"{IMAGE}:9.8.7", f"{IMAGE}@{BUILD}"])

    def test_a_failed_test_publishes_no_version(self):
        self.assertEqual(self.run_release(E2E_STATUS="1"), self.BEFORE_TEST)
        self.assertNotEqual(self.result.returncode, 0)

    def test_the_tests_get_no_publishing_token(self):
        self.run_release()
        self.assertEqual([token for tool, _, token in self.calls if tool == "e2e"], [False])

    def test_a_wrong_order_is_noticed(self):
        lines = RELEASE.read_text().splitlines(keepends=True)
        test = next(line for line in lines if "scripts/e2e-kind.sh" in line)
        lines.remove(test)
        events = self.run_release("".join(lines) + test, E2E_STATUS="1")
        self.assertNotEqual(events[:3], self.BEFORE_TEST)
        self.assertLess(events.index("tag image"), events.index("test all"))

    def test_refusals_come_before_any_login(self):
        for changes in ({"GITHUB_EVENT_NAME": "workflow_dispatch"}, {"GITHUB_REF": "refs/heads/main"},
                        {"GITHUB_SHA": "d" * 40}, {"MAIN": "d" * 40}, {"RELEASES": "v9.8.6\nv9.8.7"},
                        {"RELEASE_TAG": "v9.8"}, {"GITHUB_REPOSITORY": "someone/fork"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.run_release(**changes), [])
                self.assertNotEqual(self.result.returncode, 0)
                self.assertFalse([args for _, args, _ in self.calls if "login" in args])


if __name__ == "__main__":
    unittest.main()
