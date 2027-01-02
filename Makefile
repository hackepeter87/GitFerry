PYTHON_BOOTSTRAP ?= python3
PYTHON := .venv/bin/python
PYTEST := .venv/bin/pytest
RUFF := .venv/bin/ruff
MYPY := .venv/bin/mypy
GITFERRY_VERSION := 0.5.0rc2
GITFERRY_SOURCE_REVISION := $(shell git rev-parse HEAD)
CONTAINER_BUILD_CANDIDATE ?= oven/bun:1.5.0-alpine
CONTAINER_RUNTIME_CANDIDATE ?= python:3.13.18-alpine3.25
CONTAINER_SCANNER_CANDIDATE ?= ghcr.io/aquasecurity/trivy:0.77.0
CONTAINER_CANDIDATE_OUTPUT ?= artifacts/container-candidates
export CONTAINER_BUILD_CANDIDATE CONTAINER_RUNTIME_CANDIDATE
export CONTAINER_SCANNER_CANDIDATE CONTAINER_CANDIDATE_OUTPUT

.PHONY: doctor setup test test-browser test-integration test-gitea-upgrade test-integration-diagnostics test-integration-failure-contract test-clean container-build container-candidate-audit

doctor:
	PYTHON_BOOTSTRAP=$(PYTHON_BOOTSTRAP) ./scripts/doctor.sh

setup:
	$(PYTHON_BOOTSTRAP) scripts/check_python.py
	$(PYTHON_BOOTSTRAP) -m venv .venv
	.venv/bin/pip install --disable-pip-version-check '.[dev]'
	cd frontend && npm ci --ignore-scripts

test:
	PYTHONPATH=backend/src $(RUFF) check backend tests/integration scripts/check_container_candidates.py
	PYTHONPATH=backend/src $(RUFF) format --check backend tests/integration scripts/check_container_candidates.py
	PYTHONPATH=backend/src $(MYPY) backend/src
	PYTHONPATH=backend/src $(PYTEST) backend/tests -q
	node --test scripts/issue-claims.test.cjs
	cd frontend && npm run build

test-browser:
	cd frontend && npm run test:e2e

test-integration:
	./tests/integration/run.sh

test-gitea-upgrade:
	./tests/integration/run-gitea-upgrade-probe.sh

test-integration-diagnostics:
	./tests/integration/capture_diagnostics.sh

test-integration-failure-contract:
	./tests/integration/failure_contract.sh

test-clean:
	./tests/integration/clean.sh

container-build:
	docker build \
		--build-arg GITFERRY_VERSION=$(GITFERRY_VERSION) \
		--build-arg GITFERRY_SOURCE_REVISION=$(GITFERRY_SOURCE_REVISION) \
		-f containers/gitferry.Dockerfile -t gitferry:dev .

container-candidate-audit:
	$(PYTHON_BOOTSTRAP) scripts/check_container_candidates.py
