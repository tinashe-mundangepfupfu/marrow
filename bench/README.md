# Benchmark: Marrow and Kubebuilder

[Results of 31 December 2026](RESULTS.md) · [raw data](RESULTS.json) · [interactive report](../docs/benchmark-report.html)

The same operator, a CronJob controller, written once with Marrow ([`examples/cronjob`](../examples/cronjob)) and once with Kubebuilder's libraries ([`go`](go)). Prometheus, Loki and Grafana record both on one kind cluster.

```sh
bench/bench.py up       # about 5 minutes; needs Docker with 8 GB, kind, kubectl and Go
bench/bench.py run      # about 35 minutes; writes bench/results/<time>/report.md and results.json
# Grafana is at http://127.0.0.1:13000, while it runs and after
bench/bench.py down
```

Keep the computer awake and on mains power. On a Mac, start it with `caffeinate -ims bench/bench.py run`.

For a quick look: `bench/bench.py run --repeats 1 --objects 200 --rates 50 --secs 15`.

## The report

`bench/report/make.py` turns the results into one HTML file. Blood draws its views: natively for the finished page, and as WebAssembly for the clicks in it.

```sh
bench/report/make.py series bench/results/<time>/results.json    # before bench.py down
cp bench/results/<time>/results.json bench/RESULTS.json
bench/report/make.py page bench/RESULTS.json docs/benchmark-report.html
```

Take the screenshots in `report/shots` from Grafana again, and check the words and marks in `report/text.json`. They belong to one run.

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

- Both run with the same manifests, except for the Role that each client needs, with the same limits, probes and node, 2 reconciles at a time, leader election, and without a limit on API requests. Only one runs at a time, and they take turns at going first.
- The Go operator looks up the Jobs of a CronJob through an index, as the CronJob tutorial of Kubebuilder does. Marrow's cache has one built in.
- Two settings that Kubebuilder leaves to you are on, because Marrow always works that way: the cache drops `managedFields`, and an operator's own status update does not reconcile the object again. In an earlier run without them, the Go operator took 68 MiB instead of 60 MiB. CPU time cannot be compared between the two runs, because the computer was slower in the second one: Marrow needed 15% more for the same work.
- Neither reconciles periodically.
- The Jobs are suspended, so no other pods compete for the CPU.

## What it does not show

- kind runs the API server, etcd and the operators on one computer. At high rates the API server can be the limit. Compare the two columns, and not the numbers with those of a real cluster.
- The operators take turns, but with three runs one of them goes first twice.
- The time until everything is live after an outage. Both use the same retry delays, and these decide it.
- Peak memory during the start is read every 2 seconds, so a shorter peak can be missed.
- One controller with small objects. Nothing about large objects, many controllers or webhooks.
- The two programs do the same work, but not with the same requests: Marrow patches where client-go updates.
- Kubebuilder's operator updates from its cache. When the object has changed or gone meanwhile, the update fails and is retried. These are the failed reconciles while objects come and go. They do no harm.
