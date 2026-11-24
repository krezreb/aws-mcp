# make up                      start aws-mcp
# make up NETWORK=net1,net2    also join these existing (external) Docker networks
NETWORK ?=
DOCKER_COMPOSE ?= docker compose

comma := ,
nets := $(subst $(comma), ,$(NETWORK))

.PHONY: up down

up:
	@{ echo 'services: {aws-mcp: {networks: {$(foreach n,$(nets),$(n): {}$(comma))}}}'; \
	   echo 'networks: {$(foreach n,$(nets),$(n): {external: true}$(comma))}'; } \
	| $(DOCKER_COMPOSE) -f compose.yaml -f - up -d --build

down:
	$(DOCKER_COMPOSE) down
