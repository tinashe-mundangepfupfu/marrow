# Marrow

Marrow is a framework for Kubernetes operators, written in Blood. The toolchain is pinned in `workspace.blood`. Read `CONTRIBUTING.md` before a change, and `.github/workflows/ci.yml` for the checks that count.

## Rules

- Ask the owner before you push, open or merge a pull request, tag, publish, or change GitHub settings.
- Never commit, edit, or delete `docs/SECURITY_AUDIT.html`, and never commit `docs/handover/`.
- Never touch the kind cluster `marrow-bench` or the containers `marrow-grafana` and `marrow-prometheus`. Remove only what you created, by its exact name.
- Run `export KUBECONFIG=/nonexistent` before `blood test`, so that no test can reach a real cluster.
- No personal paths in tracked files. CI searches for them.
- Do not weaken a check to make it pass. Do not report a check that you did not run.
- Work in a branch or a worktree of your own. The stash is shared between worktrees, so do not use it.
- Write the failing test first and see it fail for the right reason. After the fix, break the code on purpose and see the test catch it.
- The author of a change does not approve it. A security review and a QA run, by sessions that did not write the code, approve the exact commit.
- Write comments and docs in plain words, and only what the code does not say.

## Blood

```sh
blood --version              # must print the version pinned in workspace.blood
blood guide                  # then: blood guide language | effects | ownership | testing | ffi | traps
blood map --sig 'marrow.*'
```

- A test for the VM engine needs `provide { std.tasks.Tasks.Deterministic, std.tasks.SimClock }` and a read of the clock as its first statement. Without them it can pass natively and CI refuses it.
- A closure that captures something can only be passed straight into a call. It cannot be stored or returned.
- There are no generic services and no generic trait methods.
- `Option<Refined>` and `Vec<Refined>` do not compile. See `docs/SCHEMAS.md`.
- Types of other packages, such as `http.*`, `tls.*` and `yaml.*`, must not appear in public signatures of `marrow.*` or `examples.*`.
- Pure packages keep `caps: []`: `pkg/core`, `pkg/schema`, `pkg/cron`, `pkg/kube`, `pkg/k8s`, `pkg/ctrl`, `pkg/verify`, `pkg/webhook`, and `examples/cronjob`. Host access belongs in the adapter and binary packages.
- Write explicit `pub` or `priv` on every top-level item and struct field. Document every public item with `///`.
- Never call `str.clear()` in library or test code. Put `@budget(max_heap_allocs: 0)` only on `priv fn` test wrappers.
- Pin the toolchain only in the root `workspace.blood`.

## Commands

Inner loop, on the package you are editing:

```sh
export KUBECONFIG=/nonexistent
blood test pkg/core
blood test --engine vm pkg/ctrl
```

Before a pull request:

```sh
blood pkg fetch
blood check
blood lint
blood test
for p in core schema kube k8s cron ctrl verify webhook; do blood test --engine vm pkg/$p; done
blood test --engine vm examples/cronjob
blood build marrow.cli.main -o /tmp/marrow && /tmp/marrow doctor && rm -f /tmp/marrow
```

After a change to `config/`, the chart, or a script, also run the tests named in `CONTRIBUTING.md`. The kind runs and `scripts/test-webhook-tls.sh` need Docker. Run at most two heavy checks at the same time. Look at the exit code of the check itself, not of a pipe after it.

Use Conventional Commits. Do not commit `.blood/`, build output, or local paths.
