PYTHON ?= python3

VENV_PYTHON ?= .venv/bin/python

# A VENV_PYTHON override disables automatic `.venv` creation.
BOOTSTRAP := $(filter .venv/bin/python,$(VENV_PYTHON))

# Installs the checkout editable with extra $(1), only from the hashed pins of constraints-dev.txt.
venv_install = $(VENV_PYTHON) tools/maintenance/install_pinned.py --project . --extras $(1) --editable

TEST_ARGS ?=
UNIT_JOBS ?= 4
DOCS_PORT ?= 8000

.PHONY: setup sync test unit lint format types links docs-lint publication versions boundary check docs-build observe generate
.PHONY: chart-tools chart-check chart-e2e-tools chart-e2e envtest local-e2e fleet-qualify release-tools release-dry-run release-notes
.PHONY: docs-setup docs-serve
.PHONY: help fix

.venv/bin/python:
	$(PYTHON) -m venv .venv
	.venv/bin/python tools/maintenance/install_pinned.py --project . --extras dev --editable

setup: .venv/bin/python

sync: $(BOOTSTRAP)
	$(call venv_install,dev)

help:
	@printf '%s\n' \
	  'Usage: make <target> [VARIABLE=value]' \
	  '' \
	  '  setup        Create the default development environment when missing' \
	  '  sync         Refresh constrained development dependencies' \
	  '  test         Run unit tests, with optional TEST_ARGS' \
	  '  unit         Run the full unit suite with coverage, ignoring TEST_ARGS' \
	  '  check        Run all local CI gates, including the full unit suite' \
	  '  lint         Check Python lint rules' \
	  '  format       Check Python formatting' \
	  '  fix          Apply safe Ruff lint fixes, then format Python files' \
	  '  types        Check the package and tools types with mypy' \
	  '  links        Check documentation paths and heading anchors' \
	  '  docs-lint    Check documentation page types, word limits and writing rules' \
	  '  publication  Check tracked files for private data' \
	  '  boundary     Check engine terms and the import rules of src/README.md' \
	  '  versions     Check publication version metadata' \
	  '  generate     Regenerate the chart files, doc tables and reference layouts from their sources' \
	  '  docs-setup   Install constrained documentation dependencies' \
	  '  docs-serve   Preview docs at http://127.0.0.1:8000/Narwhal/' \
	  '  docs-build   Build documentation in strict mode' \
	  '  chart-tools  Install the pinned helm and kubeconform into local/bin' \
	  '  chart-check  Lint, render and validate the Helm chart' \
	  '  envtest      Install the pinned kube-apiserver and etcd for the API server tests' \
	  '  chart-e2e    Run the chart and the fleet controller on kind, and fail over its routers' \
	  '  local-e2e    Run a fleet with narwhal deploy --target local on CPUs and send it a request' \
	  '  fleet-qualify  Deploy FLEET on SSH hosts, check it with the capacity trial TRIAL and stop it' \
	  '  release-tools    Install the pinned helm, cosign and syft into local/bin' \
	  '  release-dry-run  Publish both images, the chart and the manifest to a throwaway local registry and verify them' \
	  '  release-notes    Preview the next release notes compiled from changelog.d/' \
	  '  observe      Start provisioned Prometheus and Grafana services' \
	  '  help         Show this command list without setting up an environment' \
	  '' \
	  'Overrides:' \
	  '  PYTHON         Interpreter for environment creation and metadata checks (python3)' \
	  '  VENV_PYTHON    Existing Python for package targets (.venv/bin/python)' \
	  '  TEST_ARGS      pytest options for test only (empty)' \
	  '  UNIT_JOBS      Worker processes for unit (4)' \
	  '  DOCS_PORT      Loopback preview port for docs-serve (8000)' \
	  '  HELM           helm for chart-check (local/bin/helm)' \
	  '  KUBECONFORM    kubeconform for chart-check (local/bin/kubeconform)' \
	  '  RELEASE_TOOLS  Directory of helm, cosign and syft for release-dry-run (local/bin)'

test: $(BOOTSTRAP)
	$(VENV_PYTHON) -m pytest $(TEST_ARGS)

generate: $(BOOTSTRAP)
	$(VENV_PYTHON) tools/maintenance/crd_schema.py
	$(VENV_PYTHON) tools/maintenance/reference_layouts.py
	$(VENV_PYTHON) tools/maintenance/cli_reference.py
	$(VENV_PYTHON) tools/maintenance/product_reference.py
	$(VENV_PYTHON) tools/maintenance/configuration_reference.py
	$(VENV_PYTHON) tools/maintenance/http_reference.py
	$(VENV_PYTHON) tools/maintenance/telemetry_reference.py

# Tools whose tests fail, rather than skip, when the tool is missing: helm, promtool.
REQUIRE_TOOLS ?=

unit: $(BOOTSTRAP)
	NARWHAL_REQUIRE_TOOLS=$(REQUIRE_TOOLS) $(VENV_PYTHON) -m pytest -q -n $(UNIT_JOBS) --cov

SOURCES := src tools tests overrides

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

docs-lint:
	$(PYTHON) tools/maintenance/check_docs.py

publication:
	$(PYTHON) tools/maintenance/check_publication.py

versions:
	$(PYTHON) tools/maintenance/release.py check

boundary:
	$(PYTHON) tools/maintenance/check_boundary.py

# The `checks` job of `.github/workflows/ci.yml` runs `make envtest`, then this target.
check: REQUIRE_TOOLS = helm
check: publication versions boundary lint format types chart-check unit links docs-lint docs-build

docs-setup: $(BOOTSTRAP)
	$(call venv_install,docs)

docs-serve: $(BOOTSTRAP)
	$(VENV_PYTHON) -m zensical serve --dev-addr 127.0.0.1:$(DOCS_PORT)

docs-build: $(BOOTSTRAP)
	$(VENV_PYTHON) -m zensical build --strict --clean

observe: $(BOOTSTRAP)
	$(VENV_PYTHON) -m narwhal.observability.stack.start.cli

CHART := deploy/helm/narwhal
CHART_TOOLS := local/bin
CHART_SCHEMAS := local/schemas
CHART_OUT := runs/chart
CHART_KUBE_VERSION ?= 1.35.0
HELM ?= $(CHART_TOOLS)/helm
KUBECONFORM ?= $(CHART_TOOLS)/kubeconform

chart-tools:
	$(PYTHON) tools/maintenance/chart_tools.py $(CHART_TOOLS)

chart-check: $(BOOTSTRAP) chart-tools
	$(VENV_PYTHON) tools/maintenance/operator_schemas.py $(CHART_SCHEMAS)
	$(VENV_PYTHON) tools/maintenance/gateway_crds.py $(CHART_SCHEMAS)
	$(VENV_PYTHON) tools/maintenance/chart_check.py --chart $(CHART) --schemas $(CHART_SCHEMAS) \
	  --out $(CHART_OUT) --helm $(HELM) --kubeconform $(KUBECONFORM) \
	  --kube-version $(CHART_KUBE_VERSION)

chart-e2e-tools:
	$(PYTHON) tools/maintenance/chart_tools.py --e2e $(CHART_TOOLS)

envtest:
	$(PYTHON) tools/maintenance/chart_tools.py --envtest $(CHART_TOOLS)

# Needs Docker and about 3 GB of memory.
chart-e2e: $(BOOTSTRAP) chart-e2e-tools
	$(VENV_PYTHON) tools/maintenance/chart_e2e.py --tools $(CHART_TOOLS)

# Downloads the llama.cpp CPU build and a small model.
local-e2e: $(BOOTSTRAP)
	$(VENV_PYTHON) tools/maintenance/local_e2e.py

# Needs SSH access to the GPU hosts of FLEET. QUALIFY_ARGS adds options such as --baseline.
QUALIFY_ARGS ?=
fleet-qualify: $(BOOTSTRAP)
	$(VENV_PYTHON) tools/maintenance/fleet_qualification.py --fleet "$(FLEET)" --trial "$(TRIAL)" $(QUALIFY_ARGS)

# Needs Docker with buildx.
RELEASE_TOOLS ?= $(CHART_TOOLS)

release-tools:
	$(PYTHON) tools/maintenance/chart_tools.py --release $(RELEASE_TOOLS)

release-dry-run: $(BOOTSTRAP) release-tools
	$(VENV_PYTHON) tools/maintenance/release_dry_run.py --tools $(RELEASE_TOOLS)

release-notes: $(BOOTSTRAP)
	$(VENV_PYTHON) -m towncrier build --draft --version NEXT
