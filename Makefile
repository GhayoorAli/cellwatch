.DEFAULT_GOAL := help
.PHONY: help setup env certs check lint types test test-unit test-database test-delivery vcan up demo demo-logins down clean drop-test evidence

COMPOSE := docker compose
SITES := site1 site2 site3 site4 site5
DROPS ?= 50

help: ## Show this list
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "%-14s %s\n", $$1, $$2}'

setup: ## Install the Python environment
	uv sync --frozen

env: ## Create .env with random secrets, if missing
	@sh deploy/gen-env.sh

certs: ## Create development certificates, if missing
	@sh deploy/gen-dev-certs.sh

check: ## Lint, types and all tests, in parallel
	@$(MAKE) -j3 lint types test

lint:
	uv run ruff check
	uv run ruff format --check

types:
	uv run mypy

test:
	@$(MAKE) -j3 test-unit test-database test-delivery

test-unit:
	uv run pytest -q tests/unit

test-database: # storage, tenant isolation, web
	uv run pytest -q tests/integration/test_store.py tests/integration/test_web.py tests/isolation

test-delivery: # processes, broker, CAN, end to end
	uv run pytest -q tests/integration/test_delivery.py tests/integration/test_recording.py tests/integration/test_socketcan.py tests/e2e

vcan: ## Create vcan0 (Linux, needs root)
	sudo modprobe vcan
	ip link show vcan0 >/dev/null 2>&1 || sudo ip link add vcan0 type vcan
	sudo ip link set vcan0 up

up: env certs ## Start the server without demo data
	$(COMPOSE) up -d --build --wait timescaledb mosquitto ingest api

demo: up ## Start everything with 2 SIMULATED companies and 5 sites
	@$(COMPOSE) run --rm admin seed-demo --output /demo
	@echo "Writing 26 hours of simulated history for each site (about a minute)"
	@pids=; for s in $(SITES); do $(COMPOSE) run --rm history $$s & pids="$$pids $$!"; done; \
	 for p in $$pids; do wait $$p || exit 1; done
	$(COMPOSE) --profile demo up -d
	@$(MAKE) --no-print-directory demo-logins

demo-logins: ## Show the demo logins again
	@$(COMPOSE) run --rm --entrypoint cat admin /demo/logins.txt
	@echo; echo "Open http://localhost:$$(sed -n 's/^CW_WEB_PORT=//p' .env)"

down: ## Stop all containers, keep the data
	$(COMPOSE) --profile demo down

clean: ## Stop and DELETE the data of this project
	$(COMPOSE) --profile demo --profile tools down -v

drop-test: env certs ## Cut the network DROPS times (default 50, about 25 min) and compare every frame
	uv run python tools/drop_test.py --drops $(DROPS)

evidence: ## Regenerate docs/evidence/imbalance.md
	uv run python tools/imbalance_evidence.py
