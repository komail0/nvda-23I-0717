.DEFAULT_GOAL := help
.PHONY: help data up down logs ps test train mock-replay mock-status mock-export mock-stop export-evidence

MOCK_ENV := DATA_MODE=replay MARKET_API_URL=http://mock:9000 MARKET_API_TOKEN=mock-token SESSION_ID=mock-session \
	MOCK_EVENTS=24 MOCK_AUTO_ADVANCE_SECONDS=8 MOCK_SCENARIO=malformed,shift,flaky
# The mock demo is a separate compose project with its own volumes, so its predictions and
# drift ledger never mix with the real replay's evidence (stack in .env stays untouched).
MOCK := docker compose -p nvda-mock --profile mock

help: ## List targets
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*## "}{printf "  %-16s %s\n", $$1, $$2}'

data: ## Restore data/nvda.csv from the DVC cache
	scripts/fetch_data.sh

up: ## Build and start the stack (mode from .env)
	docker compose up --build -d

down: ## Stop the stack, keeping named volumes
	docker compose down

logs: ## Follow app logs
	docker compose logs -f --tail=100 app

ps: ## Show service status
	docker compose ps

test: ## Run pytest inside the deployment image
	docker compose run --rm --no-deps app pytest -q

train: ## Train/register a model inside the running app container
	docker compose exec app python -m nvda.train

mock-replay: ## Demo: stop the main stack (volumes kept) and run a full replay against the local mock
	docker compose down
	$(MOCK_ENV) $(MOCK) up -d --build

mock-status: ## Show the mock demo's agent status
	@curl -s localhost:8000/agent/status; echo

mock-export: ## Copy the mock demo's evidence volume to evidence/replay_mock/
	mkdir -p evidence/replay_mock
	$(MOCK) cp app:/evidence/. evidence/replay_mock/

mock-stop: ## Stop the mock demo (its volumes kept) and restart the main stack from .env
	$(MOCK) down
	docker compose up -d

export-evidence: ## Copy the evidence volume to evidence/runtime/
	mkdir -p evidence/runtime
	docker compose cp app:/evidence/. evidence/runtime/
