# Marrow — A Verified, Effect-Typed Kubernetes Operator Framework in Blood

> **Name:** **Marrow** — bone marrow produces blood; Marrow produces Kubernetes operators written in [Blood](https://github.com/anomalyco/blood).

Marrow is not a Go-to-Blood port of Kubebuilder. It rethinks Kubernetes operator development around Blood's core strengths: **typed effects (`needs`/`provide`)**, **compile-time capability sandboxing (`caps`)**, **formal model checking (`pkg/verify`)**, **deterministic virtual-time concurrency**, **linear types**, and **zero-GC arena-scoped execution**.

---

## 1. Why Marrow Improves on Kubebuilder

| Kubebuilder Pain Point (Go) | Marrow's Blood-Native Improvement |
|---|---|
| **Comment-marker drift & `DeepCopy` boilerplate** (`//+kubebuilder:rbac`, `zz_generated.deepcopy.go`) | **Zero `DeepCopy` codegen** (Blood has structural `.clone()` + zero-RC ownership) and **Effect-Derived RBAC**: typed resource capability services declare what a reconciler reads/writes, letting `marrow gen` emit minimal, compiler-verified RBAC manifests instead of drifting comments. |
| **Slow, flaky `envtest` (`etcd` + `kube-apiserver`)** and untestable hidden I/O (`time.Now()`, HTTP, goroutines) | **Hermetic Reconcilers + Deterministic Cluster Simulation**: reconciler packages declare `caps: []` in `package.blood` so the compiler blocks direct OS/network/clock access. Every side effect flows through `needs { ... }`. Tests run in milliseconds via `provide { marrow.kube.Api.Memory, std.tasks.Tasks.Deterministic, std.tasks.SimClock }` with reproducible seeds and zero external binaries. |
| **No verification of distributed reconciler invariants** (non-idempotency, finalizer deadlocks, `409 Conflict` storms, stale watches, orphaned children) | **Built-in Model Checking & Property Shrinking (`marrow.verify`)**: backed by Blood's `pkg/verify` (`Model<S, A>`, `explore`, `liveness`, `verify.property`). Explores, within configured bounds, event interleavings, conflicts, `410 Gone` relists, and deletions — proving convergence, idempotency, and finalizer termination, and shrinking failures to minimal `--replay bt1_...` traces. |
| **Leaked workqueue keys, watches, and goroutines** (`queue.Done`, `context.Context`, split-brain on lease loss) | **Linear Types + Structured Concurrency**: dequeued items carry a `linear struct WorkTicket` that *must* be resolved (`ack`, `requeue`, `requeue_after`, `forget`); watches (`WatchHandle`) and leases (`LeaseGuard`) are linear resources; `Manager.run` uses `race` + `scope` so lease loss cancels and joins every worker before returning. |
| **Reflection (`Scheme`, `interface{}`) & high idle GC RSS** (50–150 MB per operator) | **Static Composition, Zero-GC, Per-Reconcile Arenas & Budgets**: no `Scheme` reflection registry or `dyn` vtables. Watch streams parse with zero-copy `std.json.Cursor`; each reconcile runs inside `provide { std.mem.Arena }`; `std.SecureMap` protects label/webhook maps from HashDoS; `@budget(max_heap_allocs: ...)` guards hot paths in tests. |
| **Fragile hand-coded reconcile boilerplate** (`DeletionTimestamp`, finalizers, status conflict retries, `ObservedGeneration`, `Conditions`) | **Typestate Lifecycle Reconciler**: separates `apply` vs `cleanup` (with automatic finalizer fencing), typed `StatusPatch<S>` (cannot accidentally mutate `spec`), automatic `ObservedGeneration`/`Conditions`, and declarative desired-state diffing via `pkg/diff` + Server-Side Apply. |
| **Divergent validation** across CRD OpenAPI YAML, admission webhooks, and reconciler code | **Single Source of Truth**: Blood `where` refined types, field defaults, and `marrow.schema` specs drive CRD OpenAPI v3 YAML, admission webhook checks, and reconciler invariants from one definition. |

---

## 2. Workspace Layout

```text
marrow/
├── workspace.blood                 # Blood workspace manifest (toolchain pinned to 0.0.23)
├── PLAN.md                         # This plan
├── pkg/
│   ├── core/                       # GVK, ObjectMeta, TypeMeta, Conditions, OwnerRef, Patch, Outcome (caps: [])
│   ├── schema/                     # Declarative OpenAPI v3 schema builder, CRD & RBAC YAML emission (pkg/yaml)
│   ├── kube/                       # Typed K8s API service, Transport layers (Memory, BloodHttp, future FfiTls),
│   │                               # kubeconfig/in-cluster auth, WatchHandle (linear), Server-Side Apply
│   ├── ctrl/                       # Informer cache, DeltaFIFO, linear WorkTicket workqueue (pkg/ratelimit,
│   │                               # pkg/schedule), typestate Reconciler, Finalizer fencing, Leader Election
│   │                               # (LeaseGuard), Manager (scope/race), healthz/readyz/metrics (pkg/metrics)
│   ├── webhook/                    # Validating, Mutating (JSON Patch), and Conversion admission server (pkg/http)
│   └── verify/                     # Reconciler Model<S, A> harness, fault injection (409/410/503/reorder/drop),
│                                   # liveness & idempotency checkers, property shrinking (pkg/verify)
├── cmd/
│   └── marrow/                     # CLI (`@derive(cli.Command)`): init, create api, create webhook,
│                                   # gen crds|rbac|manifests, verify, doctor
└── examples/
    └── cronjob/                    # Reference operator (Kubebuilder CronJob tutorial equivalent,
                                    # plus bounded model checking & deterministic fault tests!)
```

### Capability Isolation by Design (`package.blood`)
- `pkg/core`, `pkg/schema`, and **user reconciler packages**: `caps: []` — pure, hermetic, compiler-enforced zero host access.
- `pkg/kube` (live transport) & `pkg/webhook`: explicit minimal caps (`.Fs`, `.Net`, `.Clock`, `.Env`, `.Random`, `.Scheduler`).
- `pkg/verify`: `test_deps` only, runs deterministically in Blood's VM with `Tasks.Deterministic` + `SimClock`.

---

## 3. Core Architecture & Blood Idioms

### 3.1 Effect-Typed Kubernetes Services & Middleware Layers
Because Blood supports composable wrapping layers (`layer S.Wrap: S needs { S }`), cross-cutting operator concerns stack cleanly in a single `provide` block with zero boilerplate:

```blood
// Production wiring in operator main():
provide {
    std.tasks.PoolTasks,
    marrow.kube.Transport.BloodHttp(cfg),
    marrow.kube.Api.Live,
    marrow.kube.Api.Retry(retry_policy),       // exponential backoff via pkg/schedule
    marrow.kube.Api.Metrics,                   // Prometheus latencies via pkg/metrics
    marrow.kube.Api.Trace,                     // OpenTelemetry spans via pkg/otel
    marrow.events.Recorder.Live,
} {
    marrow.ctrl.Manager.run(manager)?
}

// Deterministic test wiring (milliseconds, no envtest):
provide {
    std.tasks.Tasks.Deterministic,
    std.tasks.SimClock,
    marrow.kube.Api.Memory(seed_cluster),
    marrow.events.Recorder.Memory,
} {
    marrow.ctrl.Manager.run_until_quiescent(manager)?
}
```

### 3.2 Linear Types for Operator Safety
- **`linear struct WorkTicket`**: returned by `WorkQueue.pop()`. Must be consumed via `ticket.ack()`, `ticket.requeue()`, `ticket.requeue_after(d)`, or `ticket.forget()`. Eliminates permanently wedged keys.
- **`linear struct WatchHandle`**: returned by `Api.watch(...)`. Must be explicitly closed via `defer WatchHandle.close(move w)`, guaranteeing socket/stream cleanup on `410 Gone` or cancellation.
- **`linear struct LeaseGuard`**: acquired by leader election; `race` links leadership renewal with the controller `scope` so losing the lease cancels all workers and joins them before releasing leadership.

### 3.3 Typestate Reconciler Lifecycle (Better than Raw `Reconcile`)
Instead of forcing every developer to write defensive boilerplate for deletion, finalizers, and status updates, Marrow provides a structured `ResourceController` flow:
1. **Fetch & Filter:** Informer cache hit + predicate evaluation (zero-copy `view` checks, `generationChanged` / `annotationChanged`).
2. **Per-Reconcile Arena:** Executes inside `provide { std.mem.Arena }` for O(1) scratch cleanup.
3. **Lifecycle Dispatch:**
   - Active object without finalizer → framework attaches finalizer (if cleanup hook is enabled) before first `apply`.
   - Active object → calls `apply(obj: view T, mut status: StatusPatch<T.Status>) -> Outcome`.
   - Deleting object (`deletionTimestamp` present) → calls `cleanup(obj: view T) -> CleanupOutcome`; only removes finalizer on `.Cleaned`.
4. **Status Commit:** Automatic `ObservedGeneration` stamp, diff check (skip no-op status writes), and targeted `/status` subresource patch.

### 3.4 Static Dispatch Without `dyn`
Blood intentionally omits `dyn` trait objects and associated types. Marrow turns this into an advantage:
- Controllers are monomorphized generics (`Controller<T, R>`) or composed via a generated static `Dispatch` enum in the operator's `cmd/manager`.
- Zero vtable indirection, full inlining across controller loops, and **complete compile-time checking** of every controller's `needs` and `fails` rows.

### 3.5 Security & Pre-Alpha Honesty
- **HashDoS protection:** Labels, annotations, and webhook request maps use `std.SecureMap` (not unseeded `Map`).
- **TLS / Crypto caveat:** Blood `v0.0.23` marks `pkg/tls` and `pkg/http/tls` as unaudited pre-alpha. Marrow abstracts network I/O behind `service marrow.kube.Transport`:
  - Phase 2 ships `Transport.BloodHttp` (pure Blood, works out of the box with `kind`, local clusters, and `kubectl proxy`).
  - Phase 6 adds an optional `Transport.FfiTls` layer (via Blood's `extern service` / C FFI to OpenSSL or rustls) for hardened production clusters until Blood's native TLS is audited.

---

## 4. Phased Implementation Roadmap

### Phase 1 — Workspace, Core K8s Types & Schema Foundation (`pkg/core`, `pkg/schema`)
**Goal:** Establish the Blood workspace, zero-overhead K8s data model, and single-source-of-truth CRD/RBAC generation.
- Initialize `workspace.blood` (pin `toolchain: "0.0.23"`) and package manifests with strict `caps`.
- Implement `pkg/core`:
  - `GroupVersionKind`, `GroupVersionResource`, `NamespacedName`, `ObjectMeta`, `TypeMeta`, `OwnerReference`, `Condition`, `ConditionStatus`, `ObjectList<T>`, `StatusError` (`404`, `409`, `410`, `422`, `429`, `5xx`).
  - Typed `ReconcileOutcome` (`.Done`, `.Requeue`, `.RequeueAfter(std.time.Duration)`) and `CleanupOutcome` (`.Cleaned`, `.RetryAfter(std.time.Duration)`).
  - `@derive(std.Json, Eq, Show)` serialization tests + zero-copy `std.json.Cursor` metadata extractor.
  - `@budget(max_heap_allocs: 0)` test wrappers for key formatting and metadata lookup hot paths.
- Implement `pkg/schema`:
  - Declarative `CrdSpec` & OpenAPI v3 schema DSL (`Object`, `String`, `Integer`, `Min/Max`, `Enum`, `Immutable`, `XValidation` CEL rules, subresources `/status` & `/scale`, printer columns).
  - Typed RBAC `PolicyRule` model & YAML serializer using `pkg/yaml`.
- **Milestone / Exit Gate:** `blood test` + `blood check` + `blood lint` pass; `pkg/core` and `pkg/schema` compile with `caps: []` and emit valid Kubernetes `apiextensions.k8s.io/v1` CRD YAML.

### Phase 2 — Typed Kubernetes Client & In-Memory Cluster (`pkg/kube`)
**Goal:** Build the `Api` service, an authoritative in-memory Kubernetes API server (`Api.Memory`), and a live HTTP/Watch transport (`Transport.BloodHttp`).
- Define `service marrow.kube.Api` (CRUD, `/status` patch, Server-Side Apply, List with `resourceVersion` + pagination, Watch returning `linear struct WatchHandle`).
- Define fine-grained capability traits/services (e.g., read/write/status/watch scopes) so reconcilers declare minimal `needs`.
- Implement **`Api.Memory`** (the `envtest` replacement!):
  - Enforces `resourceVersion` monotonic bumps and `409 Conflict` optimistic concurrency.
  - Enforces `deletionTimestamp` + finalizer blocking semantics (only deletes when `finalizers` is empty!).
  - Enforces `/status` subresource isolation, `generation` bumps on `spec` change, OwnerReference garbage collection simulation, and Watch event fan-out + `410 Gone` compaction.
  - Supports deterministic fault-injection wrapper layer `Api.Faults` (inject `409`, `410`, `429`, `503`, dropped watches, reordered events).
- Implement **`Transport.BloodHttp`** (`pkg/http` + `pkg/http/tls` + `pkg/yaml`):
  - Kubeconfig parser (`~/.kube/config`, context selection, bearer token, client cert/key, CA bundle) and in-cluster ServiceAccount config (`/var/run/secrets/kubernetes.io/serviceaccount/`).
  - Chunked HTTP watch stream parser using `std.json.Cursor` with Bookmark support.
- **Milestone / Exit Gate:** Full unit test suite against `Api.Memory` AND live smoke test against a local `kind` cluster (create/get/watch/patch/delete a ConfigMap & custom resource).

### Phase 3 — Controller Runtime, Linear WorkQueue & Manager (`pkg/ctrl`)
**Goal:** Build the structured-concurrency controller runtime with linear work tickets, informers, leader election, and observability.
- **Linear WorkQueue (`WorkQueue<K>`):**
  - Deduplicating dirty/processing queue backed by `std.sync.Channel` + `std.sync.Mutex` + `pkg/ratelimit` + `pkg/schedule` (exponential backoff with jitter).
  - `pop()` returns `linear struct WorkTicket<K>` so every item must be explicitly resolved.
- **Informer / Reflector / Store:**
  - List-then-watch reflector with automatic `410 Gone` relist, bookmark tracking, and backoff reconnect.
  - Local indexed cache (`Store<T>`) with `view` reads and secondary field indexes.
  - Predicates (`GenerationChanged`, `LabelChanged`, `AnnotationChanged`, custom closures).
- **Typestate Reconciler Runner:**
  - Runs each reconcile inside `provide { std.mem.Arena }` with configurable `with_timeout`.
  - Automatic finalizer fencing (`apply` vs `cleanup`), `ObservedGeneration` & `Conditions` helpers, and Server-Side Apply diff helper (`pkg/diff`).
  - Wrapping middleware layers: `Api.Metrics` (`pkg/metrics`), `Api.Log` (`pkg/log`), `Api.Trace` (`pkg/otel`).
- **Leader Election (`LeaseGuard`):**
  - `coordination.k8s.io/v1` Lease acquisition/renewal returning `linear struct LeaseGuard`.
  - `Manager.run` uses `race` + `scope`: if lease renewal fails or SIGTERM arrives, cancels `scope_token()` and joins all workers, informers, and HTTP servers cleanly.
- **Health & Metrics Server (`pkg/http` + `pkg/metrics`):**
  - `/healthz`, `/readyz`, and Prometheus `/metrics` (`marrow_reconcile_total`, `marrow_reconcile_duration_seconds`, `marrow_workqueue_depth`).
- **Milestone / Exit Gate:** Deterministic VM tests (`Tasks.Deterministic` + `SimClock`) verifying backoff, deduplication, `410 Gone` relist recovery, graceful shutdown, and lease-loss fencing with zero real sleeps.

### Phase 4 — Reconciler Verification Harness (`pkg/verify`)
**Goal:** Deliver Marrow's signature advantage over Kubebuilder — push-button bounded verification and shrinking for user operators.
- Build a reusable `marrow.verify` suite on top of Blood's `pkg/verify`:
  - **`ReconcilerModel<S, A>`:** Models cluster state + pending watch events + injected faults (`Conflict409`, `Gone410`, `Transient503`, `DuplicateDelivery`, `UserSpecUpdate`, `UserDelete`, `ChildDeleted`).
  - **Built-in Universal Operator Properties (opt-in per controller):**
    1. *Idempotency:* Re-reconciling a converged state performs zero writes (`0` mutating API calls).
    2. *Convergence (Liveness):* Under fair scheduling after faults cease, the resource reaches `Ready=True` with `observedGeneration == generation`.
    3. *Finalizer Termination:* After deletion is requested, the resource eventually cleans up external/child state and terminates (no finalizer deadlock).
    4. *No Orphaned Children:* Every created child carries a valid `OwnerReference` or is explicitly cleaned up on deletion.
    5. *Conflict Safety:* Under arbitrary `409 Conflict` injection, no spec/status corruption occurs and convergence still holds.
  - **Shrinking & Replay:** Failing invariants shrink to the minimal sequence of cluster actions and emit a replayable `blood test --replay bt1_...` command.
  - **Mutation Testing Hook:** Uses `verify.breaks` to confirm the operator's verification suite actually catches injected bugs (e.g., missing finalizer removal).
- **Milestone / Exit Gate:** Deliberately introduce 3 classic operator bugs (infinite reconcile loop, missing finalizer cleanup, non-idempotent child creation) and verify `marrow.verify` catches and shrinks all 3 automatically.

### Phase 5 — Admission Webhooks (`pkg/webhook`)
**Goal:** Unified validation, defaulting, and conversion webhooks sharing the exact same Blood types and `marrow.schema` rules.
- Implement `AdmissionReview` (`admission.k8s.io/v1`) and `ConversionReview` (`apiextensions.k8s.io/v1`) handlers over `pkg/http`.
- Typed `Validator<T>`, `Defaulter<T>` (automatically computes RFC 6902 JSON Patch via `pkg/diff`!), and `Converter<From, To>` interfaces.
- Automatic cert reload watcher (`pkg/watch`) for cert-manager mounted TLS certs.
- Deterministic loopback webhook tests via `http.Call.Loopback` (no sockets required).
- **Milestone / Exit Gate:** Loopback tests validate rejection, JSON Patch mutation diffs, and multi-version CRD conversion.

### Phase 6 — Developer CLI (`cmd/marrow`), Reference Operator (`examples/cronjob`), & Hardening
**Goal:** Kubebuilder-class developer experience plus an end-to-end showcase operator.
- **`marrow` CLI** (`@derive(cli.Command)`):
  - `marrow init --domain example.io --repo ...` — scaffolds Blood workspace (`workspace.blood`, hermetic reconciler package with `caps: []`, binary manager package, `Dockerfile` distroless/scratch multi-stage build).
  - `marrow create api --group batch --version v1 --kind CronJob` — scaffolds API types, schema definition, typestate reconciler, and pre-wired `marrow.verify` model-checking test file!
  - `marrow create webhook --group batch --version v1 --kind CronJob --defaulting --programmatic-validation`
  - `marrow gen manifests` — runs the project's schema/effect reflector to emit `config/crd/`, `config/rbac/`, and `config/webhook/` YAML (no comment-marker drift!).
  - `marrow verify` — runs `blood test --engine vm` across property & model-checking suites and summarizes proved invariants.
  - `marrow doctor` — checks Blood toolchain version, `kind`/`kubectl` connectivity, and package capability boundaries (`caps: []` audit).
- **Reference Operator (`examples/cronjob`):**
  - Full Blood port + upgrade of the Kubebuilder CronJob tutorial, including:
    - Deterministic virtual-time scheduling tests (advancing `SimClock` across cron ticks!).
    - Bounded `marrow.verify` checks for concurrency policy (`Allow`/`Forbid`/`Replace`), history limits, and finalizer cleanup.
    - Live deployment & e2e verification on `kind` (comparing binary size & idle RSS against the Go Kubebuilder equivalent!).
- **Production Hardening Track:**
  - Optional `Transport.FfiTls` layer (OpenSSL/rustls via `extern service`) as an audited TLS backend option until Blood's native TLS is production-audited.
  - Benchmark suite (`blood bench` + `blood profile --alloc`) tracking reconcile latency and heap allocations.

---

## 5. Immediate Next Step

Start **Phase 1**:
1. Create `workspace.blood` and `pkg/core/package.blood` (`caps: []`) + `pkg/schema/package.blood`.
2. Build and test the core Kubernetes types, zero-copy `Cursor` metadata reader, and CRD YAML generator with `blood test && blood check && blood lint`.
