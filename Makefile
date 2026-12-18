# Tool images (promtool, otelcol) come from docker-compose.yml, so the
# versions used for checks are the versions that run. Nothing extra to install.

COMPOSE ?= docker compose
PYTHON  ?= python3
VENV    ?= .venv
VPY     := $(VENV)/bin/python

.DEFAULT_GOAL := help

.PHONY: help
help: ## Show targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-20s %s\n", $$1, $$2}'

$(VPY): services/requirements.txt services/requirements-dev.txt
	$(PYTHON) -m venv $(VENV)
	$(VPY) -m pip install --upgrade pip
	$(VPY) -m pip install -r services/requirements-dev.txt
	@touch $(VPY)

.PHONY: venv
venv: $(VPY) ## Create .venv with dev dependencies

# ---------------------------------------------------------------- stack
.PHONY: up
up: ## Build and start the stack, wait for healthchecks
	$(COMPOSE) up -d --build --wait

.PHONY: down
down: ## Stop the stack and delete its volumes
	$(COMPOSE) --profile load down -v --remove-orphans

.PHONY: load
load: ## Run the k6 load generator (K6_VUS, K6_DURATION to tune)
	$(COMPOSE) --profile load up k6

.PHONY: smoke
smoke: ## End-to-end check against a running stack
	$(PYTHON) scripts/smoke_test.py

.PHONY: e2e
e2e: ## up + smoke + down (what CI runs)
	$(MAKE) up
	$(PYTHON) scripts/smoke_test.py || ($(COMPOSE) logs --no-color --tail=200; $(MAKE) down; exit 1)
	$(MAKE) down

# ---------------------------------------------------------------- checks
.PHONY: test
test: $(VPY) test-rules ## Unit tests (services + config) and promtool rule tests
	$(VPY) -m pytest

.PHONY: lint
lint: $(VPY) check-rules validate-collector validate-backends ## ruff, promtool check, otelcol validate, compose config
	$(VPY) -m ruff check .
	$(VPY) -m ruff format --check .
	$(VPY) scripts/build_dashboards.py --check
	$(COMPOSE) config --quiet

.PHONY: fmt
fmt: $(VPY) ## Auto-format Python and regenerate dashboards
	$(VPY) -m ruff format .
	$(VPY) -m ruff check --fix .
	$(VPY) scripts/build_dashboards.py

.PHONY: dashboards
dashboards: $(VPY) ## Regenerate grafana/dashboards/*.json
	$(VPY) scripts/build_dashboards.py

.PHONY: check-rules
check-rules: ## promtool check config + rules
	$(COMPOSE) run --rm --no-deps --entrypoint promtool prometheus check config /etc/prometheus/prometheus.yml

.PHONY: test-rules
test-rules: ## promtool rule unit tests
	$(COMPOSE) run --rm --no-deps -v "$(CURDIR)/prometheus/tests":/etc/prometheus/tests:ro -w /etc/prometheus/tests \
		--entrypoint promtool prometheus test rules shop.rules.test.yml pipeline.rules.test.yml

.PHONY: validate-collector
validate-collector: ## otelcol-contrib validate
	$(COMPOSE) run --rm --no-deps otel-collector validate --config=/etc/otelcol/config.yaml

.PHONY: validate-backends
validate-backends: ## Loki -verify-config and Tempo -config.verify
	$(COMPOSE) run --rm --no-deps loki -config.file=/etc/loki/loki.yaml -verify-config
	$(COMPOSE) run --rm --no-deps tempo -config.file=/etc/tempo/tempo.yaml -config.verify=true

.PHONY: lock
lock: ## Re-pin services/requirements.txt from requirements.in (inside the runtime image)
	docker run --rm -v "$(CURDIR)/services:/w" -w /w python:3.13.18-slim-trixie sh -c \
		'pip install -q --root-user-action=ignore -r requirements.in && { \
		  echo "# Fully pinned runtime dependencies, resolved from requirements.in inside"; \
		  echo "# python:3.13.18-slim-trixie. Regenerate with \`make lock\`."; \
		  pip freeze --exclude pip; } > requirements.txt'
