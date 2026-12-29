#!/usr/bin/env python3
"""Compare CRDs made with Schema.of<T>() on a real API server with what an operator decodes.

    check.py CONTEXT PROBE   (blood build marrow.e2e.schemas.main -o PROBE)

Needs a disposable cluster. It uses the namespace `default` and leaves its CRDs behind. The types are
in main.blood.
"""
import json
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request

GROUP, CRONJOBS = "schemas.marrow.test", "batch.example.io"
context, probe = sys.argv[1:]
KUBECTL = ["kubectl", "--context", context]
started = time.monotonic()
failures = []


def check(ok, message):
    if not ok:
        failures.append(message)
        print(f"FAIL: {message}", flush=True)


def step(text):
    print(f"== [schemas {time.monotonic() - started:.0f}s] {text}", flush=True)


def run(*command, text=None):
    done = subprocess.run(command, input=text, text=True, capture_output=True, timeout=120)
    return done.returncode, done.stdout + done.stderr


def output(*args, text=None):
    return subprocess.run([probe, *args], input=text, text=True, capture_output=True, check=True, timeout=60).stdout


def apply(text, *options):
    return run(*KUBECTL, "apply", *options, "-f", "-", text=text)


def install(name, *options):
    code, answer = apply(output("crd", name), *options)
    if code != 0:
        sys.exit(f"FAIL: the API server refused the CRD '{name}': {answer}")


def undecodable(rows):
    """The (kind, JSON text) rows that an operator cannot decode, with its reason."""
    if not rows:
        return {}
    answers = output("decode", text="".join(f"{kind}\t{text}\n" for kind, text in rows)).splitlines()
    assert len(answers) == len(rows)
    return {row: answer for row, answer in zip(rows, answers) if answer != "ok"}


class Server:
    """The API server behind `kubectl proxy`, so that numbers travel exactly as they are written."""

    def __init__(self):
        self.proxy = subprocess.Popen([*KUBECTL, "proxy", "--port=0"], stdout=subprocess.PIPE, text=True)
        self.base = "http://" + self.proxy.stdout.readline().split()[-1]
        self.settled = time.monotonic() + 30

    def request(self, method, path, body=None, content="application/json"):
        """Returns the status code, the message of a refusal, and the spec of an accepted object."""
        request = urllib.request.Request(self.base + path, method=method, data=body and body.encode(),
                                         headers={"Content-Type": content})
        try:
            with urllib.request.urlopen(request, timeout=30) as answer:
                code, text = answer.status, answer.read().decode()
        except urllib.error.HTTPError as error:
            answer = error.read().decode()
            # The API server may need a moment to serve a CRD that it has just established.
            if error.code == 404 and time.monotonic() < self.settled:
                time.sleep(0.5)
                return self.request(method, path, body, content)
            return error.code, json.loads(answer)["message"] if answer.startswith("{") else answer, None
        return code, "", text

    def create(self, kind, spec, name="trial"):
        """Stores the object only if it has a name of its own. A spec of None is left out."""
        group = CRONJOBS if kind == "CronJob" else GROUP
        path = f"/apis/{group}/v1/namespaces/default/{'cronjobs' if kind == 'CronJob' else kind.lower()}"
        dry = "?dryRun=All" if name == "trial" else ""
        spec = "" if spec is None else f',"spec":{spec}'
        code, message, text = self.request("POST", path + dry, (
            f'{{"apiVersion":"{group}/v1","kind":"{kind}","metadata":{{"name":"{name}"}}{spec}}}'))
        return code, message, spec_of(text)

    def patch(self, path, patch):
        code, message, text = self.request("PATCH", f"/apis/{path}", patch, "application/merge-patch+json")
        return code, message, text and json.loads(text)

    def read(self, plural, name):
        return json.loads(self.request("GET", f"/apis/{GROUP}/v1/namespaces/default/{plural}/{name}")[2])["spec"]


def spec_of(text):
    """The spec as text, because parsing it here could change its numbers."""
    if text is None:
        return None
    start = text.index('"spec":') + len('"spec":')
    return text[start:json.JSONDecoder().raw_decode(text, start)[1]]


def refused(answer, *parts):
    code, message, _ = answer
    check(code == 422 and all(part in message for part in parts), f"wanted a refusal with {parts}, got {code} {message}")


def accepted(answer):
    check(answer[0] in (200, 201), f"wanted this accepted, got {answer[0]} {answer[1]}")
    return answer[2]


def text(value):
    return json.dumps(value, ensure_ascii=False)


def check_established():
    code, answer = run(*KUBECTL, "wait", "--for=condition=Established", "crd", "--all", "--timeout=60s")
    check(code == 0, answer)
    code, answer = run(*KUBECTL, "get", "crd", "-o", "json")
    for crd in json.loads(answer)["items"]:
        found = {c["type"]: c["status"] for c in crd["status"]["conditions"]}
        check(found.get("Established") == "True" and found.get("NonStructuralSchema") != "True",
              f"conditions of {crd['metadata']['name']}: {found}")
    print(f"{len(json.loads(answer)['items'])} CRDs are established")


def check_cronjob(server):
    refused(server.create("CronJob", None), "spec: Required value")
    refused(server.create("CronJob", "{}"), "spec.schedule: Required value")
    refused(server.create("CronJob", text({"schedule": ""})), "spec.schedule", "at least 1 chars")
    refused(server.create("CronJob", text({"schedule": "a" * 129})), "spec.schedule: Too long")
    refused(server.create("CronJob", text({"schedule": "é" * 129})), "spec.schedule: Too long")
    accepted(server.create("CronJob", text({"schedule": "é" * 128})))
    for field, value in (("successfulJobsHistoryLimit", 101), ("startingDeadlineSeconds", 0)):
        refused(server.create("CronJob", text({"schedule": "@hourly", field: value})), f"spec.{field}: Invalid value")
    stored = accepted(server.create("CronJob", text({"schedule": "@hourly"}), "defaults"))
    check(json.loads(stored) == {
        "schedule": "@hourly", "concurrencyPolicy": "Allow", "suspend": False, "successfulJobsHistoryLimit": 3,
        "failedJobsHistoryLimit": 1, "jobImage": "busybox:latest"}, f"defaults of a CronJob: {stored}")
    check(not undecodable([("cronjob", stored)]), "the operator cannot read a CronJob with only a schedule")
    for status in output("statuses").splitlines():
        accepted(server.patch(f"{CRONJOBS}/v1/namespaces/default/cronjobs/defaults/status", f'{{"status":{status}}}'))


INTEGERS = {  # field: smallest and largest value of its type
    "u8": (0, 2**8 - 1), "u16": (0, 2**16 - 1), "u32": (0, 2**32 - 1), "i8": (-2**7, 2**7 - 1),
    "i16": (-2**15, 2**15 - 1), "i32": (-2**31, 2**31 - 1), "i64": (-2**63, 2**63 - 1), "nullOrSmall": (0, 2**8 - 1),
    "few": (1, 50), "around": (-4, 9), "seven": (7, 7), "large": (0, 2**53), "u64": (0, 2**63 - 1),
}
FLOATS = {  # field: values around each limit
    "f32": ["3.4028235e38", "-3.4028235e38", "3.4028236e38", "-3.4028236e38", "3.5e38", "1e-50"],
    "f64": ["1.7976931348623157e308", "5e-324", "1e-400", str(2**64)],
    "share": ["0", "-0.0", "5e-324", "1e-400", "0.5", "1", "1.0", "1.0000000000000002"],
    "tilt": ["-3", "-3.0000001", "-3.0000003", "2", "2.00000001", "2.0000003", "1.99999999"],
}


def check_bounds(server):
    """A value that the API server stores and the operator cannot decode is an object that nobody reconciles."""
    rows = []
    for field, (low, high) in INTEGERS.items():
        rows += [(field, str(value), low <= value <= high) for value in {low - 1, low, high, high + 1}]
    rows += [(field, value, None) for field, values in FLOATS.items() for value in values]
    # One to four bytes for each character, and characters that a reader sees as one.
    for unit in ("a", "é", "€", "😀", "\u0301", "\u200d", "\u0000"):
        for count in (1, 2, 5, 6):
            name = text(unit * count)
            rows += [("name", name, 2 <= count <= 5), ("names", f'["ab",{name}]', 2 <= count <= 5)]
    rows += [("fewByName", f'{{"a":1,"b":{value}}}', 1 <= value <= 50) for value in (0, 1, 50, 51)]
    rows += [("level", '"Low"', True), ("level", '"low"', False), ("flag", "false", True), ("flag", "0", False)]
    rows += [(field, "null", True) for field in ("u8", "few", "name", "names", "fewByName", "level", "nullOrSmall")]

    sent = {(field, value): f'{{"{field}":{value}}}' for field, value, _ in rows}
    stored = {}
    for field, value, wanted in rows:
        code, message, spec = server.create("Bounds", sent[field, value])
        check(code in (201, 422), f"{field}={value}: {code} {message}")
        check(wanted is None or wanted == (code == 201), f"{field}={value}: wanted accepted={wanted}, got {code} {message}")
        stored[field, value] = spec
    stopped = undecodable([("bounds", spec) for spec in stored.values() if spec is not None])
    for (_, spec), reason in stopped.items():
        check(False, f"the API server stores {spec}, and the operator cannot read it: {reason}")
    unreadable = undecodable([("bounds", spec) for spec in sent.values()])
    for (field, value), spec in stored.items():
        # Rounding may let the operator read a little more. The API server drops null itself.
        if spec is None and field not in FLOATS and field != "u64":
            check(("bounds", sent[field, value]) in unreadable, f"only the API server refuses {field}={value}")
    print(f"{len(stored)} values: {sum(spec is not None for spec in stored.values())} stored, all of them readable")


def check_rules(server):
    git, image = '"Git":{"url":"x"}', '"Image":{"name":"y"}'
    refused(server.create("Rules", '{"host":"A b"}'), "spec.host", "should match")
    refused(server.create("Rules", '{"host":"a","size":3}'), "spec.size", "must be even")
    refused(server.create("Rules", '{"host":"a","source":{}}'), "spec.source", "at least 1 properties")
    refused(server.create("Rules", f'{{"host":"a","source":{{{git},{image}}}}}'), "spec.source: Too many")
    refused(server.create("Rules", '{"host":"a","source":{"Git":{}}}'), "spec.source.Git.url: Required value")
    spec = f'{{"host":"a","size":4,"source":{{{git}}}}}'
    stored = accepted(server.create("Rules", spec, "fixed"))
    # `zone` is empty and omit_empty, so it has no default, which its pattern would refuse.
    check(json.loads(stored) == json.loads(spec) | {"color": ""}, f"stored rules: {stored}")
    check(not undecodable([("rules", stored)]), "the operator cannot read the stored rules")
    path = f"{GROUP}/v1/namespaces/default/rules/fixed"
    refused(server.patch(path, '{"spec":{"host":"b"}}'), "spec.host", "field is immutable")
    accepted(server.patch(path, '{"spec":{"zone":"first"}}'))
    refused(server.patch(path, '{"spec":{"zone":"second"}}'), "spec.zone", "field is immutable")

    code, answer = apply(output("crd", "costly"))
    check(code != 0 and "estimated rule cost exceeds budget" in answer, f"a costly rule: {answer}")
    install("cheap")


TASK = """
apiVersion: schemas.marrow.test/v1
kind: Task
metadata: {name: web}
spec:
  template:
    metadata: {labels: {app: web}, annotations: {note: kept}}
    spec:
      containers:
        - name: web
          image: nginx
          ports: [{containerPort: 80, name: http}, {containerPort: 53, protocol: UDP}]
          resources: {requests: {cpu: 100m}, limits: {cpu: 1}}
          readinessProbe: {httpGet: {path: /, port: http}}
        - {name: side, image: busybox}
      volumes: [{name: data, emptyDir: {}}]
"""


def check_task(server):
    for _ in range(2):
        code, answer = apply(TASK)
        check(code == 0, f"kubectl apply of a Task: {answer}")
    spec = server.read("task", "web")
    template = spec["template"]
    check(template["metadata"] == {"labels": {"app": "web"}, "annotations": {"note": "kept"}}, f"metadata: {template}")
    ports = template["spec"]["containers"][0]["ports"]
    check([port["protocol"] for port in ports] == ["TCP", "UDP"], f"protocols: {ports}")
    check(not undecodable([("task", text(spec))]), "the operator cannot read the Task")
    code, answer = apply(TASK.replace("name: side", "name: web"))
    check(code != 0 and "spec.template.spec.containers[1]: Duplicate value" in answer, f"two containers: {answer}")
    pod = {"apiVersion": "v1", "kind": "Pod", "metadata": template["metadata"] | {"name": "web"}, "spec": template["spec"]}
    code, answer = run(*KUBECTL, "create", "--dry-run=server", "-f", "-", text=text(pod))
    check(code == 0, f"a Pod from the template: {answer}")


def check_large():
    code, answer = apply(output("crd", "large"))
    check(code != 0 and "may not be more than 262144 bytes" in answer, f"plain apply of a large CRD: {answer}")
    install("large", "--server-side")


def check_changed_default(server):
    accepted(server.create("Knob", "{}", "old"))
    install("later-knob")
    deadline = time.monotonic() + 30
    while server.read("knob", "old") != {"level": 3, "extra": 7}:
        if time.monotonic() > deadline:
            check(False, f"an object stored with the old default: {server.read('knob', 'old')}")
            break
        time.sleep(0.5)
    # Each replica of an API server learns of a CRD by itself, but this cluster has only one.
    new = accepted(server.create("Knob", "{}", "new"))
    check(json.loads(new) == {"level": 5, "extra": 7}, f"an object made after the change: {new}")


step("CRDs from types are accepted and structural")
code, answer = apply((Path(__file__).parents[2] / "config/crd/cronjobs.batch.example.io.yaml").read_text())
check(code == 0, answer)
for name in ("bounds", "rules", "task", "knob"):
    install(name)
check_established()
server = Server()
try:
    step("CronJob: refusals, defaults and a status")
    check_cronjob(server)
    step("every bound of a type, at the limit and next to it")
    check_bounds(server)
    step("pattern, CEL, immutable and an enum with data")
    check_rules(server)
    step("a Pod template in a spec")
    check_task(server)
    step("a CRD that is too large for a plain apply")
    check_large()
    step("a changed default")
    check_changed_default(server)
    check_established()
finally:
    server.proxy.kill()
if failures:
    sys.exit(f"{len(failures)} schema checks failed")
print(f"PASS: schemas in {time.monotonic() - started:.0f}s")
