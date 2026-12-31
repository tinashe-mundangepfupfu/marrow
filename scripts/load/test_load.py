"""Tests for the load tooling itself. Run: python3 scripts/load/test_load.py"""

import json
from pathlib import Path
import ssl
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

sys.dont_write_bytecode = True  # Keep the source tree clean.
import fake_api  # noqa: E402
import run  # noqa: E402

CJ = "/apis/batch.example.io/v1/namespaces/default/cronjobs"


class FakeApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.cluster, server, _ = fake_api.start(self.dir)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = "https://127.0.0.1:%d" % server.server_port
        self.tls = ssl.create_default_context(cafile=str(self.dir / "ca.crt"))

    def call(self, method, path, body=None, kind="application/json"):
        request = urllib.request.Request(
            self.base + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + (self.dir / "token").read_text(), "Content-Type": kind})
        try:
            with urllib.request.urlopen(request, context=self.tls, timeout=10) as reply:
                return reply.status, reply.read()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.read()

    def test_paging_returns_every_object_once(self):
        for i in range(5):
            fake_api.create_cronjob(self.cluster, "cj-%d" % i, 0)
        names, token = [], ""
        while True:
            page = json.loads(self.call("GET", "%s?limit=2&continue=%s" % (CJ, token))[1])
            names += [o["metadata"]["name"] for o in page["items"]]
            token = page["metadata"].get("continue", "")
            if not token:
                break
        self.assertEqual(names, ["cj-%d" % i for i in range(5)])

    def test_writes_follow_server_rules(self):
        fake_api.create_cronjob(self.cluster, "a", 0)
        merge = "application/merge-patch+json"
        obj = json.loads(self.call("PATCH", CJ + "/a", {"metadata": {"finalizers": ["x"]}}, merge)[1])
        self.assertEqual(obj["metadata"]["generation"], 1)
        stale = dict(obj, metadata=dict(obj["metadata"], resourceVersion="1"))
        self.assertEqual(self.call("PUT", CJ + "/a", stale)[0], 409)
        self.assertEqual(self.call("PUT", CJ + "/a/status", dict(obj, status={"n": 1}))[0], 200)
        # A finalizer holds the object until it is removed.
        self.assertEqual(self.call("DELETE", CJ + "/a")[0], 200)
        held = json.loads(self.call("GET", CJ + "/a")[1])
        self.assertTrue(held["metadata"]["deletionTimestamp"])
        self.assertEqual(held["status"], {"n": 1})
        self.assertEqual(self.call("PATCH", CJ + "/a", {"metadata": {"finalizers": None}}, merge)[0], 200)
        self.assertEqual(self.call("GET", CJ + "/a")[0], 404)

    def test_watch_resumes_and_expires(self):
        start = self.cluster.rv
        fake_api.create_cronjob(self.cluster, "a", 0)
        fake_api.create_cronjob(self.cluster, "b", 0)
        path = CJ + "?watch=true&timeoutSeconds=0.3&resourceVersion=%d"
        events = [json.loads(line) for line in self.call("GET", path % (start + 1))[1].splitlines()]
        self.assertEqual([e["object"]["metadata"]["name"] for e in events], ["b"])
        self.cluster.table(fake_api.CRONJOBS).compacted_rv = start + 1
        self.assertEqual(self.call("GET", path % start)[0], 410)

    def test_faults(self):
        self.cluster.rotate("other")
        self.assertEqual(self.call("GET", CJ)[0], 401)
        fake_api.write_token(self.dir, "other")
        self.assertEqual(self.call("GET", CJ)[0], 200)
        self.cluster.fail_for(60)
        self.assertEqual(self.call("GET", CJ)[0], 503)


class GrowthTest(unittest.TestCase):
    def problems(self, rss, fds):
        return run.growth_problems([{"rss": r, "fds": f} for r, f in zip(rss, fds)])

    def test_growth(self):
        flat = [20] * 8
        self.assertEqual(self.problems([5, 9, 20, 20, 20, 21, 21, 21], flat), [])
        self.assertEqual(len(self.problems([20, 20, 20, 20, 22, 23, 24, 25], flat)), 1)
        self.assertEqual(len(self.problems(flat, [20, 20, 20, 20, 20, 21, 21, 21])), 1)

    def test_one_extra_descriptor_does_not_fail_a_short_run(self):
        # Six samples, the old one-minute count: each quarter is one reading, and 21 against 22 fails.
        self.assertEqual(len(self.problems([20] * 6, [21, 21, 21, 21, 21, 22])), 1)
        # Twelve samples: one extra open file does not move the median, and a real rise still fails.
        steady = [21] * 12
        steady[-1] = 22
        self.assertEqual(self.problems([20] * 12, steady), [])
        self.assertEqual(len(self.problems([20] * 12, [21] * 6 + [22] * 6)), 1)

    def test_requests_in_flight_do_not_hide_or_fake_a_leak(self):
        def sampled(open_files):
            busy = iter([6, 0, 3, 6, 1, 4, 2, 5] * 12)
            read = lambda leaked: 15 + leaked + next(busy)
            return [run.idle_descriptors(lambda: read(leaked), read(leaked)) for leaked in open_files]

        self.assertEqual(sampled([0] * 12), [15] * 12)
        self.assertEqual(self.problems([20] * 12, sampled([0] * 12)), [])
        self.assertEqual(len(self.problems([20] * 12, sampled([0] * 9 + [1] * 3))), 1)

    def test_a_different_mix_of_the_same_readings_is_no_growth(self):
        self.assertEqual(self.problems([20] * 8, [17, 17, 13, 21, 21, 13, 21, 19]), [])
        self.assertEqual(len(self.problems([20] * 8, [17, 17, 13, 21, 21, 13, 22, 20])), 1)

    def test_a_short_run_takes_more_samples(self):
        self.assertEqual(run.soak_sample_secs(1, 10), 5)
        self.assertEqual(run.soak_sample_secs(5, 10), 10)


if __name__ == "__main__":
    unittest.main()
