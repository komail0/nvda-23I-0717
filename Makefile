.DEFAULT_GOAL := help
.PHONY: help data up down logs ps test train mock-replay mock-stop export-evidence

MOCK_ENV := DATA_MODE=replay MARKET_API_URL=http://mock:9000 MARKET_API_TOKEN=mock-token SESSION_ID=mock-session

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

mock-replay: ## Run the stack in replay mode against the local mock (no .env edits)
	$(MOCK_ENV) docker compose --profile mock up -d --build

mock-stop: ## Stop the mock and return the app to offline mode from .env
	docker compose --profile mock stop mock
	docker compose --profile mock rm -f mock
	docker compose up -d app

export-evidence: ## Copy the evidence volume to evidence/runtime/
	mkdir -p evidence/runtime
	docker compose cp app:/evidence/. evidence/runtime/
