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
PACKAGE = "sha256:" + "f" * 64
TOOLS = ("docker", "helm", "gh", "git", "cosign", "make", "sha256sum", "e2e")

# Every fake tool is this program under another name. An unknown call fails the release.
FAKE = f"""#!{sys.executable} -I
import json, os, sys
from pathlib import Path
tool, args = Path(sys.argv[0]).name, sys.argv[1:]
state_file = Path(os.environ["CALLS"]).with_name("state")
state = json.loads(state_file.read_text()) if state_file.exists() else {{"builds": 0, "tags": {{}}, "releases": []}}
def save(): state_file.write_text(json.dumps(state))
def build(): return "sha256:" + str(state["builds"]) * 64
with open(os.environ["CALLS"], "a") as log:
    log.write(json.dumps([tool, args, "GH_TOKEN" in os.environ]) + "\\n")
def option(name): return args[args.index(name) + 1]
line = " ".join([tool, *args])
if os.environ["FAIL_AT"] and os.environ["FAIL_AT"] in line: sys.exit("simulated failure")
if line == "git rev-parse HEAD": print("{SHA}")
elif line.startswith("gh api ") and "/git/ref/heads/main" in line: print(os.environ["MAIN"])
elif line.startswith("gh api ") and "/releases?" in line: print("\\n".join(["v9.8.6", *state["releases"]]))
elif line.startswith("gh release create "): state["releases"].append(args[2]); save()
elif line.startswith(("docker login ", "helm registry login ")): sys.stdin.read()
elif line.startswith("docker buildx build "):
    state["builds"] += 1; save()
    Path(option("--metadata-file")).write_text(json.dumps({{"containerimage.digest": build()}}))
elif line.startswith("docker buildx imagetools inspect --raw "):
    print(json.dumps({{"manifests": [{{"platform": {{"os": "linux", "architecture": "amd64"}}}}]}}))
elif line.startswith("docker buildx imagetools inspect "): print(json.dumps({{"digest": state["tags"][args[3]]}}))
elif line.startswith("docker buildx imagetools create "):
    state["tags"][option("--tag")] = args[-1].split("@")[1]; save()
elif line.startswith("docker run "): print(os.environ["IMAGE_VERSION"])
elif line.startswith(("docker pull ", "docker tag ")): pass
elif line.startswith("helm package "):
    Path("dist").mkdir(exist_ok=True)
    Path("dist/marrow-cronjob-9.8.7.tgz").write_text("chart")
elif line.startswith("helm template "): print("image: {IMAGE}:9.8.7")
elif line.startswith("helm push "): print("Digest: {PACKAGE}")
elif line.startswith("helm pull "):
    Path(option("--destination"), "marrow-cronjob-9.8.7.tgz").write_text("chart")
    print("Digest: {PACKAGE}")
elif line.startswith("make bundle IMG="):
    for name in ("install", "webhook"): Path(f"dist/{{name}}.yaml").write_text(args[1])
elif line == "manager --version": print("9.8.7")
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


def digest(number):
    return "sha256:" + str(number) * 64


def before_test(build=1):
    return ["push image by digest", f"sign {IMAGE}@{digest(build)}", "test all"]


AFTER_TEST = ["tag image", "push chart", f"sign {CHART}@{PACKAGE}", "draft pre-release"]


class ReleaseOrder(unittest.TestCase):
    def setUp(self):
        """One checkout and one fake registry, so a test can run the release again."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        for tool in [self.root / "bin" / name for name in TOOLS] + [self.work / "bin/manager"]:
            tool.parent.mkdir(parents=True, exist_ok=True)
            tool.write_text(FAKE)
            tool.chmod(0o755)
        self.write("scripts/e2e-kind.sh", 'exec e2e "$@"\n')
        self.write("docs/releases/v9.8.7.md", "notes")
        self.write("charts/marrow-cronjob/Chart.yaml", 'version: 9.8.7\nappVersion: "9.8.7"\n')

    def write(self, name, text):
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def run_release(self, script=None, **changes):
        self.write("release.sh", script or RELEASE.read_text())
        calls = self.root / "calls"
        calls.write_text("")
        env = {
            "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "TMPDIR": str(self.root),
            "CALLS": str(calls), "GH_TOKEN": "fake", "GITHUB_ACTOR": "tester",
            "GITHUB_REPOSITORY": "tinashe-mundangepfupfu/marrow", "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/tags/v9.8.7", "RELEASE_TAG": "v9.8.7", "GITHUB_SHA": SHA,
            "MAIN": SHA, "IMAGE_VERSION": "9.8.7", "E2E_STATUS": "0", "FAIL_AT": "", **changes,
        }
        self.result = subprocess.run(
            ["bash", "release.sh"], cwd=self.work, env=env, capture_output=True, text=True, timeout=60)
        self.calls = [json.loads(line) for line in calls.read_text().splitlines()]
        return [event for event in (published(tool, args) for tool, args, _ in self.calls) if event]

    def assert_refused_before_login(self, **changes):
        self.assertEqual(self.run_release(**changes), [])
        self.assertNotEqual(self.result.returncode, 0)
        self.assertFalse([args for _, args, _ in self.calls if "login" in args])

    def test_versions_appear_only_after_the_test(self):
        events = self.run_release()
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
        self.assertEqual(events, before_test() + AFTER_TEST)
        for name in ("install", "webhook"):
            self.assertEqual((self.work / f"dist/{name}.yaml").read_text(), f"IMG={IMAGE}@{digest(1)}")
        tag = next(args for _, args, _ in self.calls if args[:3] == ["buildx", "imagetools", "create"])
        self.assertEqual(tag[3:], ["--tag", f"{IMAGE}:9.8.7", f"{IMAGE}@{digest(1)}"])
        draft = next(args for _, args, _ in self.calls if args[:2] == ["release", "create"])
        self.assertLessEqual({"install.yaml", "webhook.yaml", "marrow-cronjob-9.8.7.tgz", "SHA256SUMS",
                              "SHA256SUMS.sigstore.json", "oci-digests.txt"}, set(draft))

    def test_a_failed_test_publishes_no_version(self):
        self.assertEqual(self.run_release(E2E_STATUS="1"), before_test())
        self.assertNotEqual(self.result.returncode, 0)

    def test_an_image_with_another_version_is_never_tagged(self):
        self.assertEqual(self.run_release(IMAGE_VERSION="9.8.6"), before_test()[:2])
        self.assertNotEqual(self.result.returncode, 0)

    def test_a_failed_run_can_be_repeated(self):
        for step in ("cosign sign ", "docker pull", "docker run", "e2e all", "imagetools create",
                     "helm push", "helm pull", "cosign sign-blob", "gh release create"):
            with self.subTest(step=step):
                self.setUp()
                self.run_release(FAIL_AT=step)
                self.assertNotEqual(self.result.returncode, 0)
                self.assertEqual(self.run_release(), before_test(2) + AFTER_TEST)
                self.assertEqual(self.result.returncode, 0, self.result.stderr)
                state = json.loads((self.root / "state").read_text())
                self.assertEqual(state["tags"], {f"{IMAGE}:9.8.7": digest(2)})
        # Once a draft exists, its artifacts must not change.
        self.assert_refused_before_login()

    def test_the_tests_get_no_publishing_token(self):
        self.run_release()
        self.assertEqual([token for tool, _, token in self.calls if tool == "e2e"], [False])

    def test_a_wrong_order_is_noticed(self):
        lines = RELEASE.read_text().splitlines(keepends=True)
        test = next(line for line in lines if "scripts/e2e-kind.sh" in line)
        lines.remove(test)
        events = self.run_release("".join(lines) + test, E2E_STATUS="1")
        self.assertNotEqual(events[:3], before_test())
        self.assertLess(events.index("tag image"), events.index("test all"))

    def test_other_refs_and_revisions_are_refused(self):
        for changes in ({"GITHUB_EVENT_NAME": "workflow_dispatch"}, {"GITHUB_REF": "refs/heads/main"},
                        {"GITHUB_SHA": "d" * 40}, {"MAIN": "d" * 40}, {"RELEASE_TAG": "v9.8"},
                        {"GITHUB_REPOSITORY": "someone/fork"}):
            with self.subTest(changes=changes):
                self.assert_refused_before_login(**changes)

    def test_versions_must_agree(self):
        for chart in ('version: 9.8.6\nappVersion: "9.8.7"\n', 'version: 9.8.7\nappVersion: "9.8.6"\n'):
            with self.subTest(chart=chart):
                self.write("charts/marrow-cronjob/Chart.yaml", chart)
                self.assert_refused_before_login()
        self.setUp()
        self.write("bin/manager", FAKE.replace('print("9.8.7")', 'print("9.8.6")'))
        self.assert_refused_before_login()

    def test_release_notes_are_required(self):
        (self.work / "docs/releases/v9.8.7.md").unlink()
        self.assert_refused_before_login()


if __name__ == "__main__":
    unittest.main()
