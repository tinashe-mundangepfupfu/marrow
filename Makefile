SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
IMG ?= ghcr.io/tinashe-mundangepfupfu/marrow-cronjob:0.6.0
CONTEXT ?=
NAMESPACE ?= marrow-system
MANAGER ?= bin/manager
export IMG CONTEXT NAMESPACE MANAGER

.PHONY: help manager manifests install run docker-build docker-push deploy undeploy bundle build-installer helm e2e test-e2e context
help:
	@echo 'Local: manager manifests install run | Image: docker-build docker-push'
	@echo 'Distribution: bundle build-installer helm | Cluster: deploy undeploy test-e2e'
	@echo 'Set CONTEXT for install/run/deploy/undeploy. Override IMG for your registry.'

manager:
	mkdir -p bin
	blood build examples.cronjob.manager.main -o "$$MANAGER"

manifests: manager
	scripts/manifests.sh

context:
	@test -n "$$CONTEXT" || { echo 'Set CONTEXT to an explicit kubectl context' >&2; exit 1; }

install: context manifests
	kubectl --context="$$CONTEXT" apply -k config/crd
	kubectl --context="$$CONTEXT" wait --for=condition=Established crd/cronjobs.batch.example.io --timeout=60s

run: context manager
	@umask 077; cfg=$$(mktemp); trap 'rm -f "$$cfg"' EXIT; \
	kubectl --context="$$CONTEXT" config view --minify --flatten --raw > "$$cfg"; \
	KUBECONFIG="$$cfg" "$$MANAGER" --ffi-tls --ns "$$NAMESPACE"

docker-build:
	docker build -t "$$IMG" .

docker-push:
	docker push "$$IMG"

bundle build-installer: manifests
	scripts/bundle.sh

deploy: context bundle
	kubectl --context="$$CONTEXT" apply -f dist/install.yaml
	kubectl --context="$$CONTEXT" -n marrow-system rollout status deployment/marrow-cronjob --timeout=120s

undeploy: context
	scripts/bundle.sh --uninstall | kubectl --context="$$CONTEXT" delete --ignore-not-found -f -

helm: manifests
	helm lint charts/marrow-cronjob
	helm template marrow-cronjob charts/marrow-cronjob --include-crds --namespace marrow-system >/dev/null
	mkdir -p dist
	helm package charts/marrow-cronjob --destination dist

e2e test-e2e: bundle helm docker-build
	scripts/e2e-kind.sh
