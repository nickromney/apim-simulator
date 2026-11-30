.DEFAULT_GOAL := help
SHELL := /bin/bash

REPO_ROOT := $(abspath ../..)
COMPOSE ?= docker compose
STACK_SLOT_WIDTH ?= 100
PORT_OFFSET ?= 0
ifneq ($(strip $(STACK_SLOT)),)
PORT_OFFSET := $(shell expr $(STACK_SLOT) \* $(STACK_SLOT_WIDTH))
endif
APIM_GATEWAY_PORT ?= $(shell expr 8000 + $(PORT_OFFSET))
STACK_INSTANCE_SUFFIX := $(strip $(if $(STACK_SLOT),s$(STACK_SLOT),$(if $(filter-out 0,$(PORT_OFFSET)),o$(PORT_OFFSET),)))
export APIM_GATEWAY_PORT

# The root `ai-foundry` stack with the fragments config swapped in. The Compose
# project name matches the root `make up-ai-foundry`, so the two replace each
# other instead of both answering to the `apim-simulator` name on the shared
# `aifoundry` network.
FOUNDRY_CONFIG := /app/examples/policy-fragments/apim.foundry.json
COMPOSE_FOUNDRY := $(COMPOSE) --project-directory "$(REPO_ROOT)" \
	$(if $(STACK_INSTANCE_SUFFIX),--project-name apim-simulator-ai-foundry-$(STACK_INSTANCE_SUFFIX)) \
	-f "$(REPO_ROOT)/compose.yml" -f "$(REPO_ROOT)/compose.public.yml" -f "$(REPO_ROOT)/compose.ai-foundry.yml"
UV_RUN := uv run --project "$(REPO_ROOT)" --extra dev

.PHONY: help up-foundry down-foundry logs-foundry smoke-foundry compose-config-foundry

help:
	@echo "Core fragments against the AI Foundry simulator: make -C examples/policy-fragments <target> [STACK_SLOT=7]"
	@echo "  up-foundry              Start the gateway with the assistant APIs calling AI Foundry"
	@echo "  smoke-foundry           Prove redaction, safety blocks, fail-closed and rate limits through the gateway"
	@echo "  down-foundry / logs-foundry   Stop or follow the gateway"
	@echo "  compose-config-foundry  Render the Compose configuration"
	@echo "Start the AI Foundry simulator first with 'make up' in your checkout of"
	@echo "https://github.com/nickromney/aifoundry-simulator."

up-foundry:
	@$(MAKE) --no-print-directory -C "$(REPO_ROOT)" check-aifoundry-network
	AI_FOUNDRY_APIM_CONFIG_PATH=$(FOUNDRY_CONFIG) $(COMPOSE_FOUNDRY) up --build -d

down-foundry:
	$(COMPOSE_FOUNDRY) down --remove-orphans

logs-foundry:
	$(COMPOSE_FOUNDRY) logs -f apim-simulator

smoke-foundry:
	cd "$(REPO_ROOT)" && $(UV_RUN) python "$(CURDIR)/smoke_foundry.py" \
		--gateway-url "http://127.0.0.1:$(APIM_GATEWAY_PORT)"

compose-config-foundry:
	AI_FOUNDRY_APIM_CONFIG_PATH=$(FOUNDRY_CONFIG) $(COMPOSE_FOUNDRY) config
