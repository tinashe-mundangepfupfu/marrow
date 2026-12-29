# Metrics

An operator serves its metrics on `/metrics` of the probe address, port 8081 in the generated deployment, in the Prometheus text format 0.0.4.

Names, labels, buckets and meanings follow controller-runtime v0.25.0, which Kubebuilder v4.16.0 uses. Dashboards and alerts written for a Kubebuilder operator work without a change, among them the two dashboards of Kubebuilder's Grafana plugin. Only metrics that have no counterpart there start with `marrow_` or `blood_`.

Scrape each pod. The Service answers for a random replica.

## Reconciles

The label `controller` is the name of the `ControllerSpec`. A replica shows these metrics once its controllers run, so a standby has none. From then on every series exists, with the value 0.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `controller_runtime_reconcile_total` | counter | `controller`, `result` | Finished reconciles. `success`, `error`, `requeue` (again at once or after the backoff) or `requeue_after` (again after a time that the reconciler chose) |
| `controller_runtime_reconcile_errors_total` | counter | `controller` | Reconciles that failed, whether or not they are retried |
| `controller_runtime_terminal_reconcile_errors_total` | counter | `controller` | Failures that are not retried, such as `Error.permanent` |
| `controller_runtime_reconcile_timeouts_total` | counter | `controller` | Reconciles that were cut off by the reconcile timeout. They also count as errors |
| `controller_runtime_reconcile_time_seconds` | histogram | `controller` | How long a reconcile took, failed ones included |
| `controller_runtime_max_concurrent_reconciles` | gauge | `controller` | Workers of the controller |
| `controller_runtime_active_workers` | gauge | `controller` | Workers that are busy now |

## Work queues

`name` and `controller` are both the name of the controller, as in controller-runtime.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `workqueue_depth` | gauge | `name`, `controller`, `priority` | Objects that are due and wait. Those that wait for a later time do not count. `priority` is empty: Marrow's queue has no priorities |
| `workqueue_adds_total` | counter | `name`, `controller` | Objects that became due. An object that is already waiting is not added again |
| `workqueue_retries_total` | counter | `name`, `controller` | Objects put back with a delay: after an error, or by `RequeueAfter` |
| `workqueue_queue_duration_seconds` | histogram | `name`, `controller` | How long an object was due before a worker took it |
| `workqueue_work_duration_seconds` | histogram | `name`, `controller` | How long a worker had an object |
| `workqueue_unfinished_work_seconds` | gauge | `name`, `controller` | Time spent so far on everything that is being worked on, added up |
| `workqueue_longest_running_processor_seconds` | gauge | `name`, `controller` | Time spent so far on the oldest of them |

## API requests and leadership

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `rest_client_requests_total` | counter | `code`, `method`, `host` | HTTP requests to the API server, one for each attempt. `code` is `<error>` when no answer came. A watch counts once, when it is opened |
| `leader_election_master_status` | gauge | `name` | 1 while this replica holds the lease `name`, otherwise 0. Absent without leader election |

## Webhooks

The webhook server is a program of its own and serves its metrics on a port of its own, which is off by default. [How to turn it on](WEBHOOKS.md#metrics)

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `controller_runtime_webhook_requests_total` | counter | `webhook`, `code` | Answered requests by path and HTTP status. 200 and 500 start at 0 |
| `controller_runtime_webhook_latency_seconds` | histogram | `webhook` | Time from the complete request to the answer |
| `controller_runtime_webhook_requests_in_flight` | gauge | `webhook` | Requests that a handler is working on. Handlers run one at a time, so all paths together have at most 1 |
| `certwatcher_read_certificate_total` | counter | | Looks at the certificate files, one every 10 seconds |
| `certwatcher_read_certificate_errors_total` | counter | | Looks that found no usable pair. The server then keeps the previous one |
| `marrow_webhook_failed_connections_total` | counter | `reason` | Connections that never became a counted request, or ended before their answer: `refused`, `inactive`, `busiest_client` and `buffer_full` when a limit was reached, `timeout`, `tls_handshake`, `control_messages`. controller-runtime has no such limits |
| `marrow_build_info` | gauge | `version`, `blood_version` | As above |

## Process

| Metric | Type | Linux | macOS |
|---|---|---|---|
| `process_cpu_seconds_total` | counter | yes | yes |
| `process_resident_memory_bytes`, `process_virtual_memory_bytes`, `process_virtual_memory_max_bytes` | gauge | yes | yes |
| `process_open_fds`, `process_max_fds` | gauge | yes | yes |
| `process_start_time_seconds` | gauge | yes | yes |
| `process_network_receive_bytes_total`, `process_network_transmit_bytes_total` | counter | yes, for the whole pod | no |

They mean the same as in the Prometheus client for Go. The webhook server does not have them yet. A figure that the system does not give is absent and not 0.

## Marrow's own

| Metric | Type | Labels | Why it exists |
|---|---|---|---|
| `marrow_informer_last_contact_age_seconds` | gauge | `group`, `resource`, `namespace` | Time since the API server last answered a list or watch. A watch that silently died shows nowhere else. `namespace` is set when a single one is watched |
| `marrow_build_info` | gauge, always 1 | `version`, `blood_version` | Which release runs in which pod. `blood_version` is the version of Blood that this release of Marrow is made for |
| `blood_threads` | gauge | | Threads of the process, on Linux. It takes the place of `go_threads` |

With the Prometheus Operator, the label `namespace` of the first one arrives as `exported_namespace`, because the scrape target already has a `namespace`.

## Differences from controller-runtime

- `controller_runtime_reconcile_panics_total` does not exist. A panic in Blood ends the process with exit status 101, so no scrape could ever see the counter rise. Watch for restarts instead.
- `go_*` metrics do not exist, because there is no Go runtime.
- Kubebuilder serves webhooks from the manager. In Marrow they are a program of their own, so their metrics come from other pods.
- A webhook answers a malformed review with the HTTP status 400. controller-runtime puts the 400 into a review with the HTTP status 200. The API server sends no malformed reviews, so `code="400"` points to another client. An object that does not fit your type is refused in a review with the HTTP status 200, so it counts as `code="200"`.
- A request that is refused before it is complete, such as one over the size limit, is not in `controller_runtime_webhook_requests_total`.
- The latency, size and retry metrics of the API client (`rest_client_request_duration_seconds` and others) are opt-in in controller-runtime and do not exist here.
- Histograms have the classic buckets only. Native histograms need the protobuf format.
- While all workers are busy, it can take up to 5 seconds until `workqueue_depth` and `workqueue_adds_total` include a delayed object that has become due. `workqueue_queue_duration_seconds` still counts from the right moment.
- Attaching a finalizer is a reconcile of its own with the result `requeue`.

## Example alerts

```yaml
groups:
  - name: operator
    rules:
      - alert: OperatorHasNoSingleLeader
        expr: sum by (namespace, name) (leader_election_master_status) != 1
        for: 2m
      - alert: OperatorLostTheApiServer
        expr: marrow_informer_last_contact_age_seconds > 180
      - alert: ReconcilesKeepFailing
        expr: sum by (namespace, controller) (rate(controller_runtime_reconcile_errors_total[5m])) > 0
        for: 15m
      - alert: ReconcileFailedForGood
        expr: sum by (namespace, controller) (increase(controller_runtime_terminal_reconcile_errors_total[15m])) > 0
      - alert: ReconcileIsStuck
        expr: workqueue_longest_running_processor_seconds > 300
      - alert: ObjectsWaitTooLong
        expr: histogram_quantile(0.99, sum by (namespace, name, le) (rate(workqueue_queue_duration_seconds_bucket[5m]))) > 60
        for: 10m
      - alert: WebhookFails
        expr: sum by (namespace, webhook) (rate(controller_runtime_webhook_requests_total{code="500"}[5m])) > 0
        for: 5m
      - alert: WebhookCertificateUnusable
        expr: increase(certwatcher_read_certificate_errors_total[10m]) > 5
      - alert: OperatorKeepsRestarting
        expr: changes(process_start_time_seconds[1h]) > 3
```

`OperatorHasNoSingleLeader` stays silent when no replica runs at all. Combine it with an alert on the Deployment.
