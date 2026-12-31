# Benchmark: Marrow and Kubebuilder

[Results of 31 December 2026](RESULTS.md) · [raw data](RESULTS.json)

The same operator, a CronJob controller, written once with Marrow ([`examples/cronjob`](../examples/cronjob)) and once with Kubebuilder's libraries ([`go`](go)). Prometheus, Loki and Grafana record both on one kind cluster.

```sh
bench/bench.py up       # about 5 minutes; needs Docker with 8 GB, kind, kubectl and Go
bench/bench.py run      # about 35 minutes; writes bench/results/<time>/report.md and results.json
open http://127.0.0.1:13000   # Grafana, while it runs or after
bench/bench.py down
```

For a quick look: `bench/bench.py run --repeats 1 --objects 200 --rates 50 --secs 15`.

## What it measures

| Phase | Question |
|---|---|
| Start | 1,000 objects exist already. How long until all are Ready, and what does that cost? |
| Idle | What does the operator use when nothing changes? |
| 50 to 400 changes per second | How long until a change is live, and where does the operator fall behind? |
| Objects come and go | The same with new and deleted objects and their Jobs |
| Outage | All writes of the operator fail for a while, except for its lease. How much load does the operator make meanwhile, and how fast does it recover? |

"Live" is measured from outside, by the load generator: from sending the change until the status of the object reports that generation as Ready. Counts and CPU time come from the metrics of the operator, read at the start and the end of each phase. Peaks come from Prometheus and log lines from Loki. Both operators use the same metric names, so everything is read in the same way. Memory is the resident set of the process; that of the container is its working set, which also counts cached files and so varies more. The limit applies to the container.

## What makes it fair

- Both run with the same manifests, limits, probes and node, 2 reconciles at a time, leader election, and without a limit on API requests. Only one runs at a time, and they take turns at going first.
- The Go operator looks up the Jobs of a CronJob through an index, as the CronJob tutorial of Kubebuilder does. Marrow's cache has one built in.
- Neither reconciles periodically.
- The Jobs are suspended, so no other pods compete for the CPU.

## What it does not show

- kind runs the API server, etcd and the operators on one computer. At high rates the API server can be the limit. Compare the two columns, and not the numbers with those of a real cluster.
- One controller with small objects. Nothing about large objects, many controllers or webhooks.
- The two programs do the same work, but not with the same requests: Marrow patches where client-go updates.
- Kubebuilder's operator updates from its cache. When the object has changed or gone meanwhile, the update fails and is retried. These are the failed reconciles while objects come and go. They do no harm.
- Kubebuilder's operator reconciles an object a second time after its own status update, as Kubebuilder sets it up by default. Marrow does not. A predicate in the Go operator could save part of that CPU time.
