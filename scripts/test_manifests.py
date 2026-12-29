"""Render the chart and the Kustomize targets with several values. Needs helm and kubectl, no cluster."""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "charts/marrow-cronjob"
WEBHOOK = ("--set", "webhook.enabled=true")
CA = ("--set-string", "webhook.caBundle=Q0E=")


def render(*options):
    """Rendered documents of the chart by (kind, name), or the error text."""
    result = subprocess.run(
        ["helm", "template", "op", CHART, "--namespace", "team-a", *options],
        capture_output=True, text=True)
    if result.returncode:
        return result.stderr
    return documents(result.stdout)


def documents(text):
    found = {}
    for part in re.split(r"^---$", text, flags=re.M):
        kind = re.search(r"^kind: (\S+)$", part, re.M)
        if kind:
            name = re.search(r"^  name: (\S+)$", part, re.M).group(1)
            assert (kind.group(1), name) not in found
            found[kind.group(1), name] = part
    return found


def kustomize(target):
    return documents(subprocess.check_output(["kubectl", "kustomize", ROOT / target], text=True))


def role_rules(text):
    """The rules of a Role. Helm and Kustomize order and indent the keys differently."""
    rules, values = [], None
    for line in text.split("\nrules:\n")[1].splitlines():
        if not line.startswith((" ", "-")):
            break
        item = line.strip()
        if key := re.fullmatch(r"(- )?(\w+):", item):
            if key[1]:
                rules.append({})
            values = rules[-1].setdefault(key[2], [])
        elif item:
            values.append(item.removeprefix("- ").strip('"'))
    return rules


class Manager(unittest.TestCase):
    def test_default_is_two_replicas_with_leader_election(self):
        chart, base = render(), kustomize("config/default")
        for docs in (chart, base):
            pod = docs["Deployment", "marrow-cronjob"]
            for required in ("replicas: 2\n", "- --leader-elect\n", "maxUnavailable: 0\n",
                             "maxSurge: 1\n", "terminationGracePeriodSeconds: 30\n",
                             "whenUnsatisfiable: ScheduleAnyway\n", "pod-template-hash",
                             "memory: 512Mi\n", "memory: 64Mi\n"):
                self.assertIn(required, pod)
            self.assertIn("minAvailable: 1\n", docs["PodDisruptionBudget", "marrow-cronjob"])
            role = docs["Role", "marrow-cronjob"]
            # Only its own lease. RBAC cannot limit `create` by name.
            self.assertCountEqual([rule for rule in role_rules(role) if "leases" in rule["resources"]], [
                {"apiGroups": ["coordination.k8s.io"], "resources": ["leases"], "verbs": ["create"]},
                {"apiGroups": ["coordination.k8s.io"], "resources": ["leases"],
                 "resourceNames": ["marrow-cronjob-leader"], "verbs": ["get", "update"]},
            ])
        self.assertEqual({key for key in chart}, {
            (kind, "marrow-cronjob") for kind in (
                "ServiceAccount", "Role", "RoleBinding", "Service", "Deployment", "PodDisruptionBudget")})
        self.assertFalse([key for key in base if "ebhook" in key[0] + key[1]])

    def test_one_replica_keeps_leader_election_without_a_budget(self):
        docs = render("--set", "replicaCount=1")
        self.assertIn("replicas: 1\n", docs["Deployment", "marrow-cronjob"])
        self.assertIn("- --leader-elect\n", docs["Deployment", "marrow-cronjob"])
        self.assertNotIn(("PodDisruptionBudget", "marrow-cronjob"), docs)

    def test_bad_replica_counts_are_named(self):
        for value in ("0", "-1", "1.5", "two", "", "null"):
            with self.subTest(value=value):
                self.assertRegex(render("--set", f"replicaCount={value}"),
                                 "replicaCount must be a whole number from 1 to 999")
        self.assertRegex(render(*WEBHOOK, *CA, "--set", "webhook.replicaCount=0"),
                         "webhook.replicaCount must be a whole number")

    def test_memory_can_be_overridden(self):
        pod = render("--set", "resources.limits.memory=1Gi")["Deployment", "marrow-cronjob"]
        self.assertIn("memory: 1Gi\n", pod)
        self.assertNotIn("512Mi", pod)


class Version(unittest.TestCase):
    def test_one_version_everywhere(self):
        source = (ROOT / "pkg/core/lib.blood").read_text()
        version = re.search(r'version\(\) -> str \{ "([^"]+)" \}', source).group(1)
        for name, expected in (
                ("pkg/cron/lib.blood", f'"{version}"'),
                ("charts/marrow-cronjob/Chart.yaml", f'\nversion: {version}\nappVersion: "{version}"\n'),
                ("config/base/deployment.yaml", f"/marrow-cronjob:{version}\n"),
                ("config/webhook/deployment.yaml", f"/marrow-cronjob:{version}\n"),
                ("config/gitops/argocd.yaml", f'targetRevision: "{version}"'),
                ("config/gitops/flux.yaml", f'tag: "{version}"'),
                ("Makefile", f"/marrow-cronjob:{version}\n"),
                ("scripts/e2e-kind.sh", f"/marrow-cronjob:{version}}}"),
                ("README.md", f"  --version {version} "),
                ("docs/DEPLOYMENT.md", f"  --version {version} "),
                (f"docs/releases/v{version}.md", f"  --version {version} ")):
            with self.subTest(name=name):
                self.assertIn(expected, (ROOT / name).read_text())


class Webhook(unittest.TestCase):
    NAME = "marrow-cronjob-webhook"

    def test_ca_bundle(self):
        docs = render(*WEBHOOK, *CA, "--set-string", "webhook.certSecretName=my-tls",
                      "--set", "webhook.allowFrom[0].ipBlock.cidr=10.0.0.0/16")
        self.assertIn('secretName: "my-tls"\n', docs["Deployment", self.NAME])
        self.assertIn("PodDisruptionBudget", {kind for kind, name in docs if name == self.NAME})
        self.assertRegex(docs["NetworkPolicy", self.NAME],
                         r"\n      from:\n +- ipBlock:\n +cidr: 10\.0\.0\.0/16\n")
        for kind in ("Mutating", "Validating"):
            text = docs[f"{kind}WebhookConfiguration", "marrow-cronjob-team-a"]
            self.assertIn('caBundle: "Q0E="\n', text)
            self.assertIn('namespace: "team-a"\n', text)
            self.assertIn('kubernetes.io/metadata.name: "team-a"\n', text)
            self.assertNotIn("cert-manager", text)
        self.assertNotIn("marrow-system", "".join(docs.values()))

    def test_cert_manager(self):
        docs = render(*WEBHOOK, "--set", "webhook.injectCaFrom=team-a/hook,webhook.replicaCount=1")
        text = docs["ValidatingWebhookConfiguration", "marrow-cronjob-team-a"]
        self.assertIn('cert-manager.io/inject-ca-from: "team-a/hook"\n', text)
        self.assertNotIn("caBundle", text)
        self.assertNotIn(("PodDisruptionBudget", self.NAME), docs)
        self.assertNotIn("from:", docs["NetworkPolicy", self.NAME])

    def test_exactly_one_ca_source(self):
        self.assertIn("needs webhook.caBundle or webhook.injectCaFrom", render(*WEBHOOK))
        self.assertIn("set only one of", render(*WEBHOOK, *CA, "--set", "webhook.injectCaFrom=a/b"))

    def test_kustomize_target_renders_the_same_objects(self):
        chart = {key for key in render(*WEBHOOK, *CA) if key[1] != "marrow-cronjob"}
        expected = {(kind, name.replace("team-a", "marrow-system")) for kind, name in chart}
        self.assertEqual(set(kustomize("config/webhook")), expected)


if __name__ == "__main__":
    unittest.main()
