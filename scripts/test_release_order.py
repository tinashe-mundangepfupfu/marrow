"""Run the jobs of release.yml with fake tools and check what reaches the registry, and when. No network."""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE = (ROOT / "scripts/release.sh").read_text()
WORKFLOW = (ROOT / ".github/workflows/release.yml").read_text()
SHA = "c" * 40
IMAGE = "ghcr.io/tinashe-mundangepfupfu/marrow-cronjob"
CHART = "ghcr.io/tinashe-mundangepfupfu/charts/marrow-cronjob"
PACKAGE = "sha256:" + "f" * 64
MACHINES = {"ubuntu-24.04": "x86_64", "ubuntu-24.04-arm": "aarch64"}
TOOLS = ("docker", "helm", "gh", "cosign", "e2e")
JOBS = ["build-amd64", "build-arm64", "test-amd64", "test-arm64", "publish"]

# Every fake tool is this program under another name. An unknown call fails the release. The registry
# and the image store of each runner are in one file. EVENTS gets what others could see, in order.
FAKE = f"""#!{sys.executable} -IS
import gzip, hashlib, json, os, shutil, sys
env = os.environ
tool, args = os.path.basename(sys.argv[0]), sys.argv[1:]
def read(path):
    with open(path) as file: return file.read()
def write(path, text):
    with open(path, "w") as file: file.write(text)
state = json.loads(read(env["STATE"])) if os.path.exists(env["STATE"]) else dict(
    builds=0, manifests={{}}, tags={{}}, local={{}}, releases=[])
line = " ".join([tool, *args])
def event(text):
    with open(env["EVENTS"], "a") as log: log.write(text + "\\n")
def save(): write(env["STATE"], json.dumps(state))
def option(name): return args[args.index(name) + 1]
def sha(data): return "sha256:" + hashlib.sha256(data.encode()).hexdigest()
def put(manifest):
    data = manifest if isinstance(manifest, str) else json.dumps(manifest)
    state["manifests"][sha(data)] = data
    return sha(data)
def get(ref):
    assert ref.startswith("{IMAGE}"), ref
    rest = ref[len("{IMAGE}"):]
    return state["manifests"][rest[1:] if rest[0] == "@" else state["tags"][rest[1:]]]
if env["FAIL_AT"] and env["FAIL_AT"] in env["JOB"] + ": " + line: sys.exit("simulated failure")
if "login" in args: event("login")
if line.startswith("gh api ") and "/git/ref/heads/main" in line: print(env["MAIN"])
elif line.startswith("gh api ") and "/releases?" in line: print("\\n".join(["v9.8.6", *state["releases"]]))
elif line.startswith("gh release create "):
    # The signature covers SHA256SUMS, so a file that it does not list is a file nobody can check.
    listed = [row.split()[1] for row in read("SHA256SUMS").splitlines()]
    files = [arg for arg in args if os.path.isfile(arg) and arg != option("--notes-file")]
    assert sorted(files) == sorted([*listed, "SHA256SUMS"]), files
    assert args[-1] == "SHA256SUMS.sigstore.json", args
    assert "benchmark-report.html" in files, files
    event("draft pre-release" if {{"--draft", "--prerelease"}} <= set(args) else "public release")
    state["releases"].append(args[2]); save()
elif line.startswith(("docker login ", "helm registry login ")): sys.stdin.read()
elif line.startswith("docker buildx build "):
    arch = option("--platform")[len("linux/"):]
    # A real runner could build the other architecture only under emulation.
    assert arch == dict(x86_64="amd64", aarch64="arm64")[env["MACHINE"]]
    assert "push-by-digest=true" in option("--output") and "--tag" not in args and "-t" not in args
    state["builds"] += 1
    image = put(dict(config=arch, build=state["builds"]))
    proofs = ["https://spdx.dev/Document", "https://slsa.dev/provenance/v1"]
    proof = put(dict(build=state["builds"], layers=[
        dict(annotations={{"in-toto.io/predicate-type": kind}}) for kind in proofs if env["NO_PROOF"] not in kind]))
    digest = put(dict(manifests=[
        dict(digest=image, platform=dict(os="linux", architecture=arch)),
        dict(digest=proof, platform=dict(os="unknown", architecture="unknown"),
             annotations={{"vnd.docker.reference.digest": image}})]))
    save(); event("push " + arch + " by digest")
    write(option("--metadata-file"), json.dumps({{"containerimage.digest": digest}}))
elif line.startswith("docker buildx imagetools inspect --raw "):
    data = get(args[-1])
    sys.stdout.write(data + " " if env["CORRUPT"] == env["JOB"] else data)
elif line.startswith("docker buildx imagetools inspect "): print(json.dumps(dict(digest=sha(get(args[3])))))
elif line.startswith("docker buildx imagetools create "):
    sources = [ref for ref in args if ref.startswith("{IMAGE}@") and ref != (option("--tag") if "--tag" in args else "")]
    parts = [get(ref) for ref in sources]
    merged = [m for part in parts for m in json.loads(part)["manifests"]]
    if env["DROP_FROM_INDEX"]: merged.pop()
    index = parts[0] if len(parts) == 1 else json.dumps(dict(manifests=merged), indent=2)
    if "--dry-run" in args: print(index)
    else:
        target = option("--tag")[len("{IMAGE}"):]
        digest = put(index)
        if target[0] == "@":
            # Real buildx pushes to the digest it computed, whatever the target says.
            event("push index by digest")
        else:
            state["tags"][target[1:]] = digest; event("tag image " + target[1:])
        save()
elif line.startswith("docker pull "): get(args[-1]); state["local"][env["JOB"] + args[-1]] = args[-1].split("@")[1]; save()
elif line.startswith("docker tag "): state["local"][env["JOB"] + args[2]] = state["local"][env["JOB"] + args[1]]; save()
elif line.startswith("docker run "): print(env["IMAGE_VERSION"])
elif line.startswith("helm package "):
    os.makedirs("dist", exist_ok=True)
    # The machine changes the compression, as another build of Helm could.
    with open("dist/marrow-cronjob-9.8.7.tgz", "wb") as file:
        file.write(gzip.compress(("chart" + env["SOURCE_DATE_EPOCH"] + env["CHART_CHANGE"]).encode(),
                                 9 if env["MACHINE"] == "x86_64" else 0, mtime=0))
elif line.startswith("helm template "): print("image: {IMAGE}:9.8.7")
elif line.startswith("helm push "): event("push chart"); print("Digest: {PACKAGE}")
elif line.startswith("helm pull "):
    shutil.copy("dist/marrow-cronjob-9.8.7.tgz", option("--destination"))
    print("Digest: {PACKAGE}")
elif line.startswith("cosign sign "): event("sign " + args[-1])
elif tool == "cosign": pass
elif tool == "e2e":
    assert args == ["all"] and os.path.isfile(env["RELEASE_CHART"])
    assert read("dist/install.yaml") == env["IMG"] == "{IMAGE}:9.8.7"
    event("test " + env["MACHINE"] + " " + state["local"][env["JOB"] + env["IMG"]])
    if any(name in env for name in ("GH_TOKEN", "NEEDS")): event("the tests got a token")
else: sys.exit("unexpected call: " + line)
"""


def read_jobs(text):
    """The parts of release.yml that decide the order, the machine, the rights and what is handed on."""
    anchors = dict(re.findall(r"^    \w+: &([\w-]+)\n((?:(?:      .*)?\n)+)", text, re.M))
    text = re.sub(r" [&]([\w-]+)$", "", text, flags=re.M)
    text = re.sub(r" \*([\w-]+)$", lambda match: "\n" + anchors[match[1]].rstrip("\n"), text, flags=re.M)
    blocks = re.split(r"^  ([a-z0-9-]+):\n", text[text.index("\njobs:\n"):], flags=re.M)[1:]
    jobs = {}
    for name, block in zip(blocks[::2], blocks[1::2]):
        def pairs(key, block=block):
            section = re.search(rf"^    {key}:\n((?:      \S.*\n)+)", block, re.M)
            return dict(re.findall(r"^      ([\w-]+): (.+)$", section[1], re.M)) if section else {}
        needs = re.search(r"^    needs: \[?([^\]\n]+)", block, re.M)
        jobs[name] = {
            "needs": needs[1].split(", ") if needs else [],
            "runs-on": re.search(r"^    runs-on: (.+)$", block, re.M)[1],
            "permissions": pairs("permissions"), "env": pairs("env"), "outputs": pairs("outputs"),
            "condition": re.search(r"^    if: (.+)$", block, re.M),
            "token": "github.token" in block,
            "step": re.findall(r"run: scripts/release\.sh (\w+)$", block, re.M),
            "step env": dict(re.findall(r"^          ([A-Z_]+): (\$\{\{.+\}\})$", block, re.M)),
        }
    return jobs


class Case(unittest.TestCase):
    tested = {}

    def setUp(self):
        """One checkout and one fake registry, so a test can run the release again."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "work"
        for tool in TOOLS:
            self.write(self.root / "bin" / tool, FAKE)
        self.write(self.root / "bin/uname", '#!/bin/sh\necho "$MACHINE"\n')
        self.write(self.root / "bin/git", f"""#!/bin/sh
case "$*" in
    "rev-parse HEAD") echo {SHA} ;;
    "log -1 --format=%ct") echo 1700000000 ;;
    *) exit 1 ;;
esac
""")
        self.write("scripts/e2e-kind.sh", 'exec e2e "$@"\n')
        self.write("scripts/bundle.sh", '#!/bin/sh\nprintf %s "$IMG" | tee dist/install.yaml > dist/webhook.yaml\n')
        self.write("docs/releases/v9.8.7.md", "notes")
        self.write("docs/benchmark-report.html", "report")
        self.write("charts/marrow-cronjob/Chart.yaml", 'version: 9.8.7\nappVersion: "9.8.7"\n')
        self.done = {}

    def write(self, name, text):
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)

    def run_release(self, script=RELEASE, workflow=WORKFLOW, keep=(), per_job=None, **changes):
        """What GitHub does with release.yml: a job runs after the jobs it needs, if all succeeded.

        `keep` names jobs of the last run that do not run again. `per_job` holds more variables for one job.
        """
        self.write("scripts/release.sh", script)
        events = self.root / "events"
        events.write_text("")
        done = {name: self.done[name] for name in keep}
        done.setdefault("verify", {"result": "success", "outputs": {}})
        self.stderr = ""
        for name, job in read_jobs(workflow).items():
            if name in done:
                continue
            needs = {need: done[need] for need in job["needs"]}
            if any(need["result"] != "success" for need in needs.values()):
                done[name] = {"result": "skipped", "outputs": {}}
                continue

            def value(expression):
                expression = expression.strip("${} ")
                if expression == "github.token":
                    return "fake"
                if expression == "toJSON(needs)":
                    return json.dumps(needs)
                _, need, _, output = expression.split(".")
                return needs[need]["outputs"].get(output, "") if need in needs else ""
            output = self.root / "output"
            output.write_text("")
            env = {
                "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "TMPDIR": str(self.root),
                "STATE": str(self.root / "state"), "EVENTS": str(events), "JOB": name,
                "MACHINE": MACHINES[job["runs-on"]], "GITHUB_OUTPUT": str(output), "GITHUB_ACTOR": "tester",
                "GITHUB_REPOSITORY": "tinashe-mundangepfupfu/marrow", "GITHUB_EVENT_NAME": "push",
                "GITHUB_REF": "refs/tags/v9.8.7", "RELEASE_TAG": "v9.8.7", "GITHUB_SHA": SHA, "MAIN": SHA,
                "IMAGE_VERSION": "9.8.7", "FAIL_AT": "", "NO_PROOF": "none", "CORRUPT": "",
                "DROP_FROM_INDEX": "", "CHART_CHANGE": "",
                **{key: value(text) for key, text in {**job["env"], **job["step env"]}.items()},
                **changes, **(per_job or {}).get(name, {}),
            }
            result = subprocess.run(["bash", "scripts/release.sh", *job["step"]], cwd=self.work, env=env,
                                    capture_output=True, text=True, timeout=60)
            self.stderr += result.stderr
            written = dict(line.split("=", 1) for line in output.read_text().splitlines())
            outputs = {key: written.get(text.strip("${} ").split(".")[-1], "") for key, text in job["outputs"].items()}
            done[name] = {"result": "failure" if result.returncode else "success", "outputs": outputs}
        self.done = done
        self.events = events.read_text().splitlines()
        return [event for event in self.events if event != "login"]

    def run_publish(self, change=None, **changes):
        """Only the last job, after a run that built and tested both images. `change` edits its outcome."""
        if not Case.tested:
            self.run_release(per_job={"publish": {"FAIL_AT": "publish: "}})
            Case.tested.update(done=json.dumps(self.done), state=(self.root / "state").read_text())
        (self.root / "state").write_text(Case.tested["state"])
        self.done = json.loads(Case.tested["done"])
        self.assertEqual(self.results(), ["success"] * 4 + ["failure"])
        if change:
            change(self.done)
        return self.run_release(keep=("verify", *JOBS[:4]), **changes)

    def results(self):
        return [self.done[name]["result"] for name in JOBS]

    def state(self):
        return json.loads((self.root / "state").read_text())

    def digest(self, arch):
        return self.done[f"build-{arch}"]["outputs"]["digest"]

    def before(self):
        """What a complete run does until everything is tested."""
        return ["push amd64 by digest", "push arm64 by digest",
                f"test x86_64 {self.digest('amd64')}", f"test aarch64 {self.digest('arm64')}"]

    def after(self):
        manifests = self.state()["manifests"]
        parts = [json.loads(manifests[self.digest(arch)])["manifests"] for arch in ("amd64", "arm64")]
        index = self.state()["tags"]["9.8.7"]
        self.assertEqual(json.loads(manifests[index])["manifests"], parts[0] + parts[1])
        signed = [index, parts[0][0]["digest"], parts[1][0]["digest"]]
        return ["push index by digest", *(f"sign {IMAGE}@{digest}" for digest in signed),
                "tag image 9.8.7", "push chart", f"sign {CHART}@{PACKAGE}", "draft pre-release"]

    def assert_complete(self, events):
        self.assertEqual(self.results(), ["success"] * 5, self.stderr)
        self.assertEqual(events, self.before() + self.after())

    def assert_unpublished(self, events):
        """Nothing that a user could install, and nothing signed either."""
        words = ("push index", "sign", "tag", "push chart", "draft", "public")
        self.assertEqual([event for event in events if event.startswith(words)], [])
        self.assertEqual(self.state()["tags"], {})
        self.assertNotEqual(self.done["publish"]["result"], "success")


class ReleaseOrder(Case):
    def test_versions_appear_only_after_both_tests(self):
        self.assert_complete(self.run_release())
        index = self.state()["tags"]["9.8.7"]
        for name in ("install", "webhook"):
            self.assertEqual((self.work / f"dist/{name}.yaml").read_text(), f"{IMAGE}@{index}")
        digests = (self.work / "dist/oci-digests.txt").read_text().split()
        self.assertEqual(digests[0], f"{IMAGE}@{index}")
        self.assertEqual(digests[1:], [event.split()[1] for event in self.events if event.startswith("sign ")][1:])

    def test_one_failed_architecture_publishes_nothing(self):
        for arch in ("amd64", "arm64"):
            for step in ("buildx build", "e2e all"):
                with self.subTest(arch=arch, step=step):
                    self.setUp()
                    job = f"{'build' if step == 'buildx build' else 'test'}-{arch}"
                    self.assert_unpublished(self.run_release(per_job={job: {"FAIL_AT": step}}))
                    self.assertEqual(self.done["publish"]["result"], "skipped")

    def test_publish_itself_requires_every_job(self):
        """Also when somebody weakens the workflow."""
        needs = "needs: [verify, build-amd64, build-arm64, test-amd64, test-arm64]"
        self.assertIn(needs, WORKFLOW)
        for name in JOBS[:-1]:
            with self.subTest(missing=name):
                self.assert_unpublished(self.run_publish(workflow=WORKFLOW.replace(needs, needs.replace(f", {name}", ""))))
                self.assertEqual(self.done["publish"]["result"], "failure")
            for result in ("failure", "cancelled", "skipped"):
                with self.subTest(job=name, result=result):
                    def change(done):
                        done[name]["result"] = result
                        needs_text.update(NEEDS=json.dumps(done))
                        done[name]["result"] = "success"
                    needs_text = {}
                    self.assert_unpublished(self.run_publish(change, per_job={"publish": needs_text}))
                    self.assertEqual(self.done["publish"]["result"], "failure")

    def test_a_digest_changed_between_jobs_is_refused(self):
        for job, key in (("build-amd64", "digest"), ("build-arm64", "digest"), ("test-amd64", "tested"),
                         ("test-arm64", "tested"), ("test-amd64", "chart"), ("test-arm64", "chart")):
            for new in ("sha256:" + "e" * 64, ""):
                with self.subTest(job=job, key=key, new=new):
                    self.assert_unpublished(self.run_publish(lambda done: done[job]["outputs"].update({key: new})))
                    self.assertEqual(self.events, [])

    def test_images_that_were_not_the_tested_ones_are_refused(self):
        """Every digest here is an image of this release that passed its tests, but not for this place."""
        def place(amd64, arm64):
            def change(done):
                digests = {arch: done[f"build-{arch}"]["outputs"]["digest"] for arch in ("amd64", "arm64")}
                for arch, source in (("amd64", amd64), ("arm64", arm64)):
                    done[f"build-{arch}"]["outputs"]["digest"] = digests[source]
                    done[f"test-{arch}"]["outputs"]["tested"] = digests[source]
            return change
        for wrong in (("arm64", "amd64"), ("amd64", "amd64"), ("arm64", "arm64")):
            with self.subTest(wrong=wrong):
                self.assert_unpublished(self.run_publish(place(*wrong)))
                self.assertEqual(self.done["publish"]["result"], "failure")
        self.assertEqual(self.run_publish(place("amd64", "arm64")), self.after())

    def test_a_job_on_the_wrong_machine_is_refused(self):
        wrong = WORKFLOW.replace("runs-on: ubuntu-24.04-arm", "runs-on: ubuntu-24.04")
        self.assert_unpublished(self.run_release(workflow=wrong))

    def test_the_registry_must_return_the_bytes_of_the_digest(self):
        self.assert_unpublished(self.run_release(CORRUPT="build-arm64"))
        self.assertEqual(self.done["build-arm64"]["result"], "failure")
        self.assert_unpublished(self.run_publish(CORRUPT="publish"))

    def test_the_index_holds_exactly_the_tested_images(self):
        self.assert_unpublished(self.run_publish(DROP_FROM_INDEX="1"))
        self.assertEqual(self.events, ["login", "login"])

    def test_sbom_and_provenance_are_required(self):
        for kind in ("spdx", "slsa"):
            with self.subTest(kind=kind):
                self.setUp()
                self.assert_unpublished(self.run_release(per_job={"build-arm64": {"NO_PROOF": kind}}))
                self.assertEqual(self.done["build-arm64"]["result"], "failure")

    def test_a_chart_that_differs_from_the_tested_one_is_refused(self):
        self.assert_unpublished(self.run_publish(CHART_CHANGE="x"))
        self.assertEqual(self.events, [])

    def test_an_image_with_another_version_is_never_tested(self):
        events = self.run_release(per_job={"test-arm64": {"IMAGE_VERSION": "9.8.6"}})
        self.assert_unpublished(events)
        self.assertFalse([event for event in events if event.startswith("test aarch64")])

    def test_a_failed_run_can_be_repeated(self):
        for step in ("test-arm64: docker pull", "test-amd64: e2e all"):
            for failed_jobs_only in (True, False):
                with self.subTest(step=step, failed_jobs_only=failed_jobs_only):
                    self.setUp()
                    self.assert_unpublished(self.run_release(FAIL_AT=step))
                    first = self.digest("amd64")
                    keep = [name for name, job in self.done.items() if job["result"] == "success"]
                    events = self.run_release(keep=keep if failed_jobs_only else ())
                    self.assertEqual(events[-len(self.after()):], self.after())
                    self.assertEqual(self.digest("amd64") == first, failed_jobs_only)
        for step in ("docker login", "imagetools create --tag", "cosign sign ", "helm push", "helm pull",
                     "cosign sign-blob", "gh release create"):
            with self.subTest(step=step):
                self.run_publish(FAIL_AT="publish: " + step if step == "docker login" else step)
                self.assertEqual(self.done["publish"]["result"], "failure")
                self.assertEqual(self.run_release(keep=("verify", *JOBS[:4])), self.after())
                self.assertEqual(list(self.state()["tags"]), ["9.8.7"])
        # Once a draft exists, its artifacts must not change.
        self.assertEqual(self.run_release(keep=("verify", *JOBS[:4])), [])
        self.assertEqual(self.done["publish"]["result"], "failure")
        self.assertEqual(self.events, [])

    def test_the_tests_get_no_token(self):
        self.assertNotIn("the tests got a token", self.run_release())
        self.setUp()
        self.assert_unpublished(self.run_release(per_job={"test-arm64": {"GH_TOKEN": "fake"}}))
        self.assertEqual(self.done["test-arm64"]["result"], "failure")

    def test_a_wrong_order_is_noticed(self):
        # An index that is pushed before its content is compared, and one that gets its version first.
        push = '    docker buildx imagetools create --tag "$ref" "${refs[@]}"\n'
        tag = '    docker buildx imagetools create --tag "$image:$version" "$ref"\n'
        for line, before in ((tag, push), (tag, "    for signed in"), (push, "    docker buildx imagetools create --dry")):
            self.assertEqual((RELEASE.count(line), RELEASE.count(before)), (1, 1))
            script = RELEASE.replace(line, "").replace(before, line + before)
            self.assertNotEqual(self.run_publish(script=script), self.run_publish())

    def test_other_refs_and_revisions_are_refused(self):
        for changes in ({"GITHUB_EVENT_NAME": "workflow_dispatch"}, {"GITHUB_REF": "refs/heads/main"},
                        {"GITHUB_SHA": "d" * 40}, {"RELEASE_TAG": "v9.8"}, {"GITHUB_REPOSITORY": "someone/fork"},
                        {"MACHINE": "riscv64"}):
            with self.subTest(changes=changes):
                self.run_release(**changes)
                self.assertEqual(self.results()[:2], ["failure"] * 2)
                self.assertEqual(self.events, [])
        # The job with the publishing rights checks again, as the tests take a while.
        for changes in ({"MAIN": "d" * 40}, {"GITHUB_SHA": "d" * 40}):
            with self.subTest(changes=changes):
                self.assert_unpublished(self.run_publish(**changes))
                self.assertEqual(self.events, [])
        self.setUp()
        self.run_release(MAIN="d" * 40)
        self.assertEqual(self.events, [])

    def test_versions_must_agree(self):
        for chart in ('version: 9.8.6\nappVersion: "9.8.7"\n', 'version: 9.8.7\nappVersion: "9.8.6"\n'):
            with self.subTest(chart=chart):
                self.write("charts/marrow-cronjob/Chart.yaml", chart)
                self.run_release()
                self.assertEqual(self.events, [])

    def test_release_notes_are_required(self):
        (self.work / "docs/releases/v9.8.7.md").unlink()
        self.run_release()
        self.assertEqual(self.events, [])


class Workflow(unittest.TestCase):
    def setUp(self):
        self.jobs = read_jobs(WORKFLOW)

    def test_every_architecture_is_built_and_tested_on_its_own_runner(self):
        self.assertEqual(list(self.jobs), ["verify", *JOBS])
        for arch, runner in (("amd64", "ubuntu-24.04"), ("arm64", "ubuntu-24.04-arm")):
            build, test = self.jobs[f"build-{arch}"], self.jobs[f"test-{arch}"]
            self.assertEqual((build["runs-on"], test["runs-on"]), (runner, runner))
            self.assertEqual((build["step"], test["step"]), (["build"], ["test"]))
            self.assertEqual((build["needs"], test["needs"]), (["verify"], [f"build-{arch}"]))
            self.assertEqual(test["env"], {"DIGEST": f"${{{{ needs.build-{arch}.outputs.digest }}}}"})
        self.assertEqual(self.jobs["publish"]["needs"], ["verify", *JOBS[:4]])
        # Any condition of its own could let a job run after a failure.
        self.assertEqual([name for name, job in self.jobs.items() if job["condition"]], ["verify"])
        self.assertNotIn("continue-on-error", WORKFLOW)
        self.assertNotIn("qemu", WORKFLOW)

    def test_permissions_are_minimal(self):
        self.assertIn("\npermissions: {}\n", WORKFLOW)
        self.assertLessEqual(set(self.jobs["verify"]["permissions"].values()), {"read"})
        for arch in ("amd64", "arm64"):
            self.assertEqual(self.jobs[f"build-{arch}"]["permissions"], {"contents": "read", "packages": "write"})
            self.assertEqual(self.jobs[f"test-{arch}"]["permissions"], {"contents": "read"})
            self.assertFalse(self.jobs[f"test-{arch}"]["token"])
        self.assertEqual(self.jobs["publish"]["permissions"],
                         {"contents": "write", "packages": "write", "id-token": "write"})


if __name__ == "__main__":
    unittest.main()
