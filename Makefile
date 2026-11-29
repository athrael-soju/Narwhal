PYTHON ?= python3

# Package targets use the project virtual environment.
VENV_PYTHON ?= .venv/bin/python

# A VENV_PYTHON override disables automatic `.venv` creation.
BOOTSTRAP := $(filter .venv/bin/python,$(VENV_PYTHON))

# A venv that `uv venv` made has no pip, so uv installs into it.
venv_install = if $(VENV_PYTHON) -m pip --version >/dev/null 2>&1; then \
	  $(VENV_PYTHON) -m pip install $(1); \
	else \
	  uv pip install --python $(VENV_PYTHON) $(1); \
	fi

TEST_ARGS ?=
DOCS_PORT ?= 8000

.PHONY: setup sync test unit lint format types links publication versions boundary check docs-build observe
.PHONY: chart-tools chart-check chart-e2e-tools chart-e2e release-tools release-dry-run
.PHONY: coverage
.PHONY: docs-setup docs-serve
.PHONY: help fix

.venv/bin/python:
	$(PYTHON) -m venv .venv
	.venv/bin/pip install -e '.[dev]' -c constraints-dev.txt

setup: .venv/bin/python

sync: $(BOOTSTRAP)
	$(call venv_install,-e '.[dev]' -c constraints-dev.txt)

help:
	@printf '%s\n' \
	  'Usage: make <target> [VARIABLE=value]' \
	  '' \
	  '  setup        Create the default development environment when missing' \
	  '  sync         Refresh constrained development dependencies' \
	  '  test         Run unit tests, with optional TEST_ARGS' \
	  '  unit         Run the full unit suite, ignoring TEST_ARGS' \
	  '  check        Run all local CI gates, including the full unit suite' \
	  '  lint         Check Python lint rules' \
	  '  format       Check Python formatting' \
	  '  fix          Apply safe Ruff lint fixes, then format Python files' \
	  '  types        Check package types with mypy' \
	  '  links        Check documentation paths and heading anchors' \
	  '  publication  Check tracked files for private data' \
	  '  boundary     Check that engine-specific code stays in backend packages' \
	  '  versions     Check publication version metadata' \
	  '  coverage     Run unit tests and write coverage reports under runs/' \
	  '  docs-setup   Install constrained documentation dependencies' \
	  '  docs-serve   Preview docs at http://127.0.0.1:8000/Narwhal/' \
	  '  docs-build   Build documentation in strict mode' \
	  '  chart-tools  Install the pinned helm and kubeconform into local/bin' \
	  '  chart-check  Lint, render and validate the Helm charts, and run their tests' \
	  '  chart-e2e    Run both charts and the fleet controller on kind, and fail over its routers' \
	  '  release-tools    Install the pinned helm, cosign and syft into local/bin' \
	  '  release-dry-run  Publish both images, the charts and the manifest to a throwaway local registry and verify them' \
	  '  observe      Start provisioned Prometheus and Grafana services' \
	  '  help         Show this command list without setting up an environment' \
	  '' \
	  'Overrides:' \
	  '  PYTHON         Interpreter for environment creation and metadata checks (python3)' \
	  '  VENV_PYTHON    Existing Python for package targets (.venv/bin/python)' \
	  '  TEST_ARGS      unittest discovery options for test only (empty)' \
	  '  DOCS_PORT      Loopback preview port for docs-serve (8000)' \
	  '  COVERAGE_ARGS  Arguments for the coverage runner (empty)' \
	  '  HELM           helm for chart-check (local/bin/helm)' \
	  '  KUBECONFORM    kubeconform for chart-check (local/bin/kubeconform)' \
	  '  RELEASE_TOOLS  Directory of helm, cosign and syft for release-dry-run (local/bin)'

test: $(BOOTSTRAP)
	$(VENV_PYTHON) -m unittest discover -s tests -t . $(TEST_ARGS)

coverage: $(BOOTSTRAP)
	$(VENV_PYTHON) tools/maintenance/run_coverage.py $(COVERAGE_ARGS)

unit: $(BOOTSTRAP)
	$(VENV_PYTHON) -m unittest discover -s tests -t .

SOURCES := src tools tests

lint: $(BOOTSTRAP)
	$(VENV_PYTHON) -m ruff check $(SOURCES)

format: $(BOOTSTRAP)
	$(VENV_PYTHON) -m ruff format --check $(SOURCES)

fix: $(BOOTSTRAP)
	$(VENV_PYTHON) -m ruff check --fix $(SOURCES)
	$(VENV_PYTHON) -m ruff format $(SOURCES)

types: $(BOOTSTRAP)
	$(VENV_PYTHON) -m mypy

links: $(BOOTSTRAP)
	$(VENV_PYTHON) tools/maintenance/check_links.py

publication:
	$(PYTHON) tools/maintenance/check_publication.py

versions:
	$(PYTHON) tools/maintenance/release.py check

boundary:
	$(PYTHON) tools/maintenance/check_backend_boundary.py

# Keep this order aligned with `.github/workflows/ci.yml`.
check: publication versions boundary lint format types unit links

docs-setup: $(BOOTSTRAP)
	$(call venv_install,-e '.[docs]' -c constraints-dev.txt)

docs-serve: $(BOOTSTRAP)
	$(VENV_PYTHON) -m mkdocs serve --dev-addr 127.0.0.1:$(DOCS_PORT)

docs-build: $(BOOTSTRAP)
	$(VENV_PYTHON) -m mkdocs build --strict --clean

# Start the provisioned Prometheus and Grafana services.
observe: $(BOOTSTRAP)
	$(VENV_PYTHON) -m narwhal.observability.stack.start.cli

# The Helm charts. The main chart is rendered for the synthetic fleet of the chart tests, with
# the bundled Prometheus and Grafana and with the cluster's, and validated against the
# Kubernetes API schemas of CHART_KUBE_VERSION, the pinned Prometheus Operator CRDs that
# tools/maintenance/operator_schemas.py writes, and the pinned Gateway API and Inference
# Extension CRDs that tools/maintenance/gateway_crds.py writes, for the release behind a Gateway
# in each mode, and for each Kubernetes reference layout of deploy/layouts with its fleet, its
# placeholders set. kubeconform has no schema for a CustomResourceDefinition, so the CRD chart's
# test compares its rendered CRD with the one fleet_resource defines. It has none for the
# NarwhalFleet either, which helm checks against the same schema in the chart's
# values.schema.json.
CHART := deploy/helm/narwhal
CRD_CHART := deploy/helm/narwhal-crds
CHART_TOOLS := local/bin
CHART_SCHEMAS := local/schemas
CHART_OUT := runs/chart
CHART_KUBE_VERSION ?= 1.35.0
HELM ?= $(CHART_TOOLS)/helm
KUBECONFORM ?= $(CHART_TOOLS)/kubeconform

chart-tools:
	$(PYTHON) tools/maintenance/chart_tools.py $(CHART_TOOLS)

chart-check: $(BOOTSTRAP) chart-tools
	mkdir -p $(CHART_OUT)
	$(HELM) lint --strict $(CRD_CHART)
	$(HELM) template narwhal-crds $(CRD_CHART) --kube-version $(CHART_KUBE_VERSION) \
	  > $(CHART_OUT)/crds.manifests.yaml
	$(VENV_PYTHON) tools/maintenance/operator_schemas.py $(CHART_SCHEMAS)
	$(VENV_PYTHON) tools/maintenance/gateway_crds.py $(CHART_SCHEMAS)
	$(VENV_PYTHON) -m tests.deployment.chart_fixtures $(CHART_OUT)/values.json \
	  $(CHART_OUT)/direct-values.json $(CHART_OUT)/cluster-values.json \
	  $(CHART_OUT)/route-values.json $(CHART_OUT)/pool-values.json
	$(VENV_PYTHON) -m tests.deployment.layouts --filled $(CHART_OUT)
	for fleet in values direct-values cluster-values route-values pool-values \
	  layout-kubernetes-one-node layout-kubernetes-two-nodes; do \
	  $(HELM) lint --strict $(CHART) --namespace example -f $(CHART_OUT)/$$fleet.json && \
	  $(HELM) template narwhal $(CHART) --namespace example --kube-version $(CHART_KUBE_VERSION) \
	    -f $(CHART_OUT)/$$fleet.json > $(CHART_OUT)/$$fleet.manifests.yaml && \
	  $(KUBECONFORM) -strict -summary -kubernetes-version $(CHART_KUBE_VERSION) \
	    -schema-location default \
	    -schema-location '$(CHART_SCHEMAS)/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
	    -skip NarwhalFleet $(CHART_OUT)/$$fleet.manifests.yaml || exit 1; \
	done
	HELM=$(HELM) $(VENV_PYTHON) -m unittest tests.deployment.test_helm_chart \
	  tests.deployment.test_crd_chart

chart-e2e-tools:
	$(PYTHON) tools/maintenance/chart_tools.py --e2e $(CHART_TOOLS)

# Needs Docker and about 3 GB of memory; creates and deletes its own kind cluster.
chart-e2e: $(BOOTSTRAP) chart-e2e-tools
	$(VENV_PYTHON) tools/maintenance/chart_e2e.py --tools $(CHART_TOOLS)

# The release workflow's image, chart and manifest publishing, rehearsed against a registry:3
# container on a loopback port with a throwaway cosign key. Needs Docker with buildx; writes
# nothing to a public registry or transparency log, and removes the registry, the keys and the
# image tags at the end.
RELEASE_TOOLS ?= $(CHART_TOOLS)

release-tools:
	$(PYTHON) tools/maintenance/chart_tools.py --release $(RELEASE_TOOLS)

release-dry-run: release-tools
	$(PYTHON) tools/maintenance/release_dry_run.py --tools $(RELEASE_TOOLS)
