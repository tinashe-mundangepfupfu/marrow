# Upstream Feedback for the Blood Compiler & Stdlib Team (from Marrow on Blood `0.0.23`)

> **Project:** Marrow — a verified, effect-typed Kubernetes operator framework written natively in Blood (14 workspace packages, 8 strict `caps: []` pure/reconciler libraries, deterministic VM controller runtime, formal verification harness, admission webhooks, and developer CLI).
> **Toolchain Evaluated:** Blood `0.0.23`
> **Debt Register Cross-Reference:** [`docs/REQUIREMENTS.md`](./REQUIREMENTS.md#63-blood-pre-10-debt-register)

---

## Upstream tracking

Marrow remains pinned to Blood `0.0.23`. We tested standalone examples on macOS arm64 with the official `0.0.25` binary and repeated the generic trait and simulation checks on `0.0.23`. The two new issues contain self-contained examples with no dependency on this repository.

| Topic | Upstream | Outcome |
|---|---|---|
| VM eligibility | [#10750](https://github.com/anomalyco/blood/issues/10750) | Filed a reproduction showing that an unused simulated clock read changes whether an in-memory mutex test can run on the VM. |
| Mixed release testing | [#10751](https://github.com/anomalyco/blood/issues/10751) | Proposed explicit mixed execution with per-engine counts and no silent skips. |
| DEBT-004/005 · mTLS | [#1694](https://github.com/anomalyco/blood/issues/1694), [#2936](https://github.com/anomalyco/blood/issues/2936) | Existing client identity requests. Marrow uses libcurl for outbound mTLS. |
| DEBT-006 · Traits | [#1957](https://github.com/anomalyco/blood/issues/1957), [#2184](https://github.com/anomalyco/blood/issues/2184) | Generic traits work in a simple case. Effectful trait operations remain restricted. |
| DEBT-007 · Virtual providers | [#5499](https://github.com/anomalyco/blood/issues/5499), [#9979](https://github.com/anomalyco/blood/issues/9979) | Existing reports cover clock and task layers. Reproduced the clock case. |
| DEBT-008 · Simulation callbacks | [Related discussion #2184](https://github.com/anomalyco/blood/issues/2184) | A callback calling an ambient service passed on both versions. No bug filed. |
| DEBT-009 · Stored function pointers | [#5092](https://github.com/anomalyco/blood/issues/5092) | Existing request matches the parser rejection on `0.0.25`. |

## 1. `DEBT-004` / `DEBT-005`: `pkg/tls` Production Audit, mTLS Client Certs, and Custom Verification

### Context & Impact
Kubernetes API servers rely heavily on TLS with two auth patterns that every production operator client must support:
1. **mTLS client certificates** (`client-certificate-data` / `client-key-data`, standard in `kind`, `kubeadm`, and many managed kubeconfigs).
2. **Explicit opt-in `insecure-skip-tls-verify`** for local ephemeral test clusters and developer tooling.

In Blood `0.0.23`:
- `pkg/tls` and `pkg/http/tls` are explicitly marked unaudited pre-alpha (not safe for production traffic).
- `tls.ClientConfig` does not yet expose client-certificate + private-key configuration (mTLS) or configurable certificate verification hooks (`insecure_skip_tls_verify` / custom CA + hostname verification controls).

### Minimal Reproduction
```blood
// Desired kubeconfig-compatible client TLS configuration in pkg/kube_http:
let cfg = tls.ClientConfig {
    root_cas_pem: ca_pem,
    // Currently unavailable in Blood 0.0.23 pkg/tls:
    client_cert_pem: .Some(cert_pem),
    client_key_pem: .Some(key_pem),
    insecure_skip_verify: false,
}
```

### Current Marrow Workaround
- `pkg/kube` isolates all network I/O behind `service marrow.kube.Transport`.
- `pkg/kube_http` (`Transport.BloodHttp`) serves bearer-token + CA-verified local/dev clusters and fails closed with `TransportError.UnsupportedAuth` when mTLS or `insecure_skip_tls_verify` is requested.
- `pkg/kube_ffitls` uses libcurl through `extern service` and `FfiTlsDriver` for outbound mTLS with TLS 1.2 or newer. The TLS backend depends on the libcurl build.

### Concrete Proposal
1. Add client-certificate mTLS fields (`client_cert_pem`, `client_key_pem` — ideally accepting `std.crypto.Secret` for key material so private keys are `volatile_zero`'d on drop) to `tls.ClientConfig`.
2. Add an explicit, opt-in `danger_accept_invalid_certs: bool = false` (or typed `VerifyMode` enum) with a lint warning if enabled outside dev/test code.
3. Publish a roadmap milestone for a formal third-party cryptographic/TLS audit of `pkg/tls` toward Blood `1.0`, allowing pure-Blood operators to retire C FFI TLS adapters cleanly.

---

## 2. `DEBT-006` · Trait operations and services

This example passed `blood check` on both tested releases.

```blood
namespace repro
pub trait Reader<T> {
    fn read(value: T) -> str;
}
pub struct Record {}
impl Reader<Record> for Record {
    fn read(value: Record) -> str { "ok" }
}
```

Adding `needs { Store }` to the trait method with a declared service produced `old_syntax` on `0.0.25`. The diagnostic explicitly reserves trait methods for pure operations. Marrow uses the `ReconcileHandler` service with typed JSON helpers for effectful dispatch. The bounded trait case in #1957 is a separate question.

## 3. `DEBT-007`: Capability Accounting for Virtual Providers (`SimClock`, `Tasks.Deterministic`) on `layer`s Under `caps: []`

### Context & Impact
Marrow's middleware layers (`ApiMetrics`, `ApiLog`, `ApiTrace`, `ApiRetry`) live in `pkg/ctrl`, which enforces `caps: []` so reconciler and runtime logic stay 100% hermetic and deterministic. When a `layer` declares `needs { std.sys.Clock }` or `needs { std.tasks.Tasks }` so it can measure latency or sleep between retries, Blood `0.0.23` charges `.Clock` / `.Scheduler` capabilities at `provide` sites under `caps: []` **even when the caller supplies pure virtual providers** (`std.tasks.SimClock` and `std.tasks.Tasks.Deterministic`).

### Minimal reproduction

With `Package { name: "repro", caps: [] }`, Blood `0.0.25` reports `service_wiring` and requests `.Clock`. A control test reading the simulated clock directly passed under `--engine vm`.

```blood
namespace repro
pub service Timer { fn now() -> u64; }
pub layer Virtual: Timer needs { std.sys.Clock } {
    fn now() -> u64 { std.sys.Clock.now() }
}
test "virtual" {
    provide { std.tasks.Tasks.Deterministic, std.tasks.SimClock, Virtual } {
        assert Timer.now() == std.sys.Clock.now()
    }
}
```

### Current Marrow Workaround
`pkg/ctrl` keeps `ApiMetrics`, `ApiLog`, `ApiTrace`, and `ApiRetry` free of `std.sys.Clock` and `std.tasks.Tasks` requirements, using `std.tasks.fiber_now()` (VM) / `std.perf.now_ns()` (native) for timing and exposing virtual-time retry backoff via a free function `retry_with_backoff` instead of an intercepting `layer`.

### Concrete Proposal
Distinguish **service interfaces** (`std.sys.Clock`, `std.tasks.Tasks`) from **host-backed providers** (`std.sys.SystemClock`, `std.tasks.Tasks.Native`) during capability checking:
- Declaring `needs { std.sys.Clock }` or `needs { std.tasks.Tasks }` on a `layer` or `fn` should require `.Clock` / `.Scheduler` only when satisfied by a host provider (`SystemClock`, `Tasks.Native`), **not** when discharged by a pure virtual provider (`SimClock`, `Tasks.Deterministic`).
- This lets `caps: []` libraries compose arbitrary virtual-time middleware layers seamlessly while preserving airtight host-capability isolation.

---

## 4. `DEBT-008` · Calling a service from `verify.simulate`

The original concern about forwarding caller effects did not reproduce. With `verify` declared as a `.Blood` dependency, this test passed on `0.0.23` and `0.0.25`, each with the matching package revision.

```blood
namespace repro
pub service Store { fn ready() -> bool; }
pub fn run() needs { Store } {
    let _ = verify.simulate("store", verify.CampaignOptions {}) { mut tape, mut reach =>
        if Store.ready() { verify.Check.Pass } else { verify.Check.Reject }
    }
}
pub layer Memory: Store {
    fn ready() -> bool { true }
}
test "campaign" {
    provide { Memory } { run() }
}
```

This checks service access in the callback. A migration of Marrow’s custom exploration loop still needs separate checks for replay, shrinking and coverage behavior.

## 5. `DEBT-009`: `fails` Rows on Stored `fn(...)` Function Pointers

### Context & Impact
HTTP routers and admission webhook dispatch tables naturally store handler function pointers in a `Vec<RouteEntry>`. In Blood `0.0.23`, stored `fn(...)` types cannot carry a `fails { E }` row, forcing table-driven dispatchers to wrap errors in `Result<T, E>` even though inline functions and closures use `fails { E }` + `?` everywhere else.

### Minimal Reproduction
```blood
// Rejected in Blood 0.0.23: stored fn pointer cannot declare `fails { WebhookError }`
pub struct RouteEntry {
    pub path: str,
    pub handler: fn(str) -> str fails { WebhookError },
}
```

### Current Marrow Workaround
`pkg/webhook_http`'s `RouteEntry.handler` returns `Result<str, marrow.webhook.Error>` (converted via `try ...` at registration and `?` at dispatch), while inline handlers (`handle_validate`, `handle_mutate`, `handle_convert`) remain idiomatic `fails { marrow.webhook.Error }`.

### Concrete Proposal
Allow non-capturing `fn(A) -> B fails { E }` function pointer types in struct fields and collections (with matching variance/checked propagation at indirect call sites via `?` / `catch`), unifying error ergonomics across direct and table-driven dispatch.

---

## 6. Mixed release and VM testing

On `0.0.25`, the two-test example in [#10751](https://github.com/anomalyco/blood/issues/10751) passes with `blood test`. With `blood test --release`, the arithmetic test passes and the virtual-time test is refused. Blood already emits a direct diagnostic for the incompatible `--engine vm --release` combination.

Marrow routes individual targets through `marrow verify`. The [upgrade guide](./UPGRADING_BLOOD.md#test-tiers--execution-modes) lists the separate commands and documents the simulated clock workaround tracked in [#10750](https://github.com/anomalyco/blood/issues/10750).

---

## 7. `DEBT-010`: C Calls that Wait Keep a Pool Slot

`std.tasks.PoolTasks` runs as many tasks at once as the process has CPUs. A Blood wait gives its slot to another task, a C call does not. `std.sys.Fs` and the DNS lookup use `std.rt.enter_blocking` and `std.rt.exit_blocking` around such calls, but both are unbound names in a package.

With libcurl waiting inside C, an operator with two busy watches and one CPU ran 3 reconciles per second instead of about 380. With 3 CPUs or more nothing was wrong.

### Current Marrow Workaround
The C code only does what is possible without waiting. It returns the sockets and the time to wait, and Blood waits with `std.sys.Poll`.

### Concrete Proposal
A public bracket for C calls that wait, for example an attribute on an `extern service` operation, or a lint for C calls that hold a slot for long.
