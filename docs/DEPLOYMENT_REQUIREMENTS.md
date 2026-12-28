# Marrow v0.3.0 deployment and distribution

## Product outcome

A developer can test a real operator image in kind without pushing it. A cluster operator can install the reference CronJob manager through Kubernetes manifests or Helm without a Blood compiler. Both paths use the same custom resource schema, permissions and runtime defaults.

## Acceptance register

P0 items gate the release. Mark a row passed only with command results or a workflow link for the candidate revision. Record platform, tool versions, cluster version and image digest or local image ID. Distinguish implemented, locally tested, CI tested and release verified. A rendered chart alone cannot establish live behavior.

| ID | Priority | Acceptance criterion | Required evidence |
|---|---|---|---|
| DEP-01 | P0 | A documented Kubebuilder-style workflow covers manifest generation, CRD installation, local run, image build and push, deploy, undeploy, installer bundle, Helm packaging and E2E. Commands accept an image override and explicit Kubernetes context. Preserve existing local runner and verification commands. | Run from a clean checkout. Help and quickstart identify prerequisites and distinguish local commands from release assets. |
| DEP-02 | P0 | Build the manager in a multi-stage Linux container with pinned toolchain and verified dependency inputs. Ship runtime libraries and CA roots, exclude credentials and build tools. Run as a non-root UID with a read-only root filesystem, no privilege escalation, dropped capabilities, runtime-default seccomp and resource requests and limits. | Build image, inspect runtime configuration and verify the hardened pod becomes Ready without a host kubeconfig. |
| DEP-03 | P0 | Derive the CRD and operator permissions from the Blood definitions. Repeated generation produces identical files. Kustomize composes the CRD, service account, binding, workload, probes and metrics Service. Watch one namespace by default using a scoped binding. Use a single controller replica unless leadership is coordinated. | Check generated drift, build the default and local configurations, and inspect live authorization. The account can reconcile the CR and Jobs and emit events, but cannot read Secrets or manage Jobs in an unrelated namespace. |
| DEP-04 | P0 | Render a self-contained dist/install.yaml with the selected image. Applying twice converges. Undeploy removes the workload and its access without silently deleting CRDs, custom resources or shared namespaces. Document separate destructive cleanup. | Apply to a disposable cluster, wait for CRD establishment and Deployment readiness, reapply and verify cleanup. |
| DEP-05 | P0 | Distribute a Helm chart using the same generated CRD and equivalent permissions and security settings. Support release namespace, image repository and tag or digest, pull policy and resource overrides. Explain how existing CRDs are upgraded and retained. | Helm lint, template, package, then install, upgrade and uninstall in kind. Verify CRD retention and no stale workload or binding. |
| DEP-06 | P0 | Exercise both install paths with the actual container on disposable kind clusters. Load local images directly, use in-cluster credentials with verified outbound TLS and test the custom batch.example.io CronJob. | For each path, check readiness and metrics, verify a valid scheduled CR produces an owned batch/v1 Job and observe successful reconciliation. Reject invalid input. Use bounded waits, failure logs and guaranteed cleanup scoped to test resources. Never delete or retarget an existing user cluster. |
| DEP-07 | P0 | Run Linux deployment checks on pull requests with read-only permissions. Publish versioned images and OCI charts to GHCR only from trusted release refs. Publish the matching installer and checksums as release assets. Pin action SHAs and validate release inputs. | PR checks run without write credentials. Record the trusted publish run, GHCR digests and installer checksum. Verify anonymous pulls and a clean install from the published artifacts before announcing availability. |
| DEP-08 | P1 | Offer linux/amd64 and linux/arm64 when supported by the pinned toolchain. Produce a software bill of materials, provenance and verifiable signatures bound to published digests. | Inspect the platform list, test each supported architecture and verify signatures and attestations. Document unsupported platforms and blockers. |
| DEP-09 | P1 | Reuse deployment scaffolding across newly generated operator projects. | Generate a fresh project under a different name, render its resources and verify that no reference manager identifiers or permissions leak into the new project. |
| DEP-10 | P2 | Provide GitOps examples for Flux and Argo CD. | Render examples against the published chart with a pinned version. |

## Release boundary

Use a disposable cluster and local images for development. Keep credentials, cluster state and personal paths out of version control. Publishing packages, creating tags and announcing releases are separate release actions. Keep the framework's pre-alpha and TLS limitations visible. Report blockers explicitly and avoid claims of production readiness.

## Candidate evidence

- DEP-01 through DEP-05 passed locally. A clean checkout ran `blood pkg fetch`, `make bundle helm IMG=marrow-cronjob:dev` and the manifest drift check. Kustomize 5.8.1 rendered the local overlay. Helm 4.3.3 linted, rendered and packaged the chart.
- DEP-06 passed on Linux ARM64 with kind 0.33.0 and Kubernetes 1.37.0. Image ID `sha256:c6234c6d028640f190664ad0edac073a60c762eec471fc0b156ad8ff931d7371` ran as 65532. Installer Job `tick-1798484760` and Helm Job `tick-1798484820` completed with matching owner UIDs and success timestamps. Both tests checked probes, metrics, access, validation and retained resources. Helm revision 2 applied the CPU override.
- DEP-07 and DEP-08 require a protected tag for registry and signing validation. The offline release rehearsal used simulated registry and signing commands with real Helm and Kustomize rendering. Verify anonymous pulls before publishing the release.
- DEP-09 passed the fresh Widget project test. DEP-10 examples are provided for review pending the published OCI chart.
