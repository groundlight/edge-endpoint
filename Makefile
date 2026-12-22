.PHONY: install install-lint install-pre-commit test test-with-docker test-all lint format test-helm-template
SHELL := /bin/bash

install:
	uv sync --no-install-project

install-lint:  ## Install the linter dependencies
	uv sync --no-install-project --only-group lint

install-pre-commit: install  ## Install pre-commit hooks. Requires .pre-commit-config.yaml at the root
	uv run pre-commit install

test: install  ## Run unit tests in verbose mode
	. test/setup_plain_test_env.sh && uv run pytest --cov=app --cov-report=lcov -vs -k "not _live"

test-with-docker: install  ## Run tests that require a live edge-endpoint server and valid GL API token
	. test/setup_plain_test_env.sh && uv run pytest -vs -k "_live"

test-all: test test-with-docker  ## Run all tests in one make command
	@echo "All tests completed."

test-with-k3s-helm:
	. test/integration/test-with-k3s-helm.sh

validate-setup-helm:
	test/validate_setup_helm.sh

test-helm-template:  ## Render-time assertions for the Helm chart (no cluster)
	test/helm/test_edge_artifacts_map.sh
	test/helm/test_inference_server.sh
	test/helm/test_inference_mode.sh
	test/helm/test_tensorrt_settings.sh
	test/helm/test_tensorrt_engine_delivery.sh
	test/helm/test_gpu_sharing.sh
	test/helm/test_gpu_placement.sh
	test/helm/test_worker_settings.sh
	test/helm/test_require_configured_detectors.sh

# Adjust which paths we lint
LINT_PATHS="app test"

lint: install-lint  ## Run linter to check formatting and style
	./code-quality/lint ${LINT_PATHS}

format: install-lint  ## Run standard python formatting
	./code-quality/format ${LINT_PATHS}

# You can add any args to your helm install by adding `HELM_ARGS="<your args>".
# For example, `make helm-install HELM_ARGS="--set groundlightApiToken=api_2hRQVo...."` to set your token.
HELM_ARGS =

# The strongly encouraged default release name is "edge-endpoint" but there are cases where you might want to
# override it, e.g. multi-tenant clusters. Set the HELM_RELEASE_NAME to the name you prefer.
HELM_RELEASE_NAME = edge-endpoint

# Note that the namespace we specify here is the namespace where we keep the helm history (always "default") not
# the namespace where the resources are deployed. The namespace where the resources are deployed is 
# specified in the values.yaml file (default is "edge").
helm-install:
	helm upgrade -i -n default --dependency-update ${HELM_ARGS} ${HELM_RELEASE_NAME} deploy/helm/groundlight-edge-endpoint 

helm-package:
	helm package deploy/helm/groundlight-edge-endpoint --dependency-update

# TODO: update this with inference server support
helm-local:
	helm upgrade -i -n default --dependency-update ${HELM_ARGS} --set=edgeEndpointTag=dev ${HELM_RELEASE_NAME} deploy/helm/groundlight-edge-endpoint 
	# Restart any deployments so that they pick up the new image
	kubectl rollout restart deployment -n $$(helm get -n default values ${HELM_RELEASE_NAME} --all -o json | jq -r '.namespace') edge-endpoint
