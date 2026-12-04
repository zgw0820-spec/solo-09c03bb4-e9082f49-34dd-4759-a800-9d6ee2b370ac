.PHONY: help install venv seed test run examples memory-check handover-memory compose-up compose-down compose-build compose-config clean

PYTHON ?= python3
VENV ?= .venv
PY ?= $(VENV)/bin/python

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

venv: ## Create a local virtualenv
	$(PYTHON) -m venv $(VENV)

install: venv ## Install runtime + test dependencies into .venv
	$(VENV)/bin/pip install --upgrade pip
	$(VENV)/bin/pip install -r requirements-dev.txt

seed: ## Generate the demo dataset into ./data (demo / demo-recover / demo-failed)
	$(PY) tools/make_archive.py demo

test: ## Run the pytest suite (codec, recovery, HTTP API, handover publishing)
	$(PY) -m pytest tests/ -q

run: ## Run the API locally on http://127.0.0.1:8000
	$(PY) -m uvicorn app.main:app --host 0.0.0.0 --port 8000

examples: ## Run the direct / recovery / failure / handover examples with byte verification
	bash examples/api_examples.sh

memory-check: ## Build a 64 MiB archive and prove bounded assembly memory
	$(PY) tools/check_memory.py --size-mib 64

handover-memory: ## Build a 64 MiB cross-source handover and prove bounded assembly memory
	$(PY) tools/check_handover_memory.py --size-mib 32

compose-config: ## Validate docker-compose.yml syntax
	docker compose config

compose-build: ## Build the Compose image
	docker compose build

compose-up: ## Build and start the service with Docker Compose
	docker compose up --build -d
	@echo "API: http://localhost:8000  (health: /health)"

compose-down: ## Stop and remove the Compose stack
	docker compose down

compose-examples: ## Run the example script inside the compose examples profile
	docker compose --profile examples run --rm examples

clean: ## Remove caches and local spool files
	rm -rf .pytest_cache __pycache__ app/__pycache__ tests/__pycache__
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
	rm -rf data/.spool
