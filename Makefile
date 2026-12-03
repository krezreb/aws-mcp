# make up                      start aws-mcp
# make up NETWORK=net1,net2    also join these existing (external) Docker networks
# make logs                    follow the container logs (last 100 lines first)
NETWORK ?=
DOCKER_COMPOSE ?= docker compose

comma := ,
nets := $(subst $(comma), ,$(NETWORK))

.PHONY: up down logs

up:
	@mkdir -p "$${AWS_MCP_CONFIG_DIR:-$$HOME/.config/aws-mcp}"  # else Docker creates it owned by root
	@{ echo 'services: {aws-mcp: {networks: {$(foreach n,$(nets),$(n): {}$(comma))}}}'; \
	   echo 'networks: {$(foreach n,$(nets),$(n): {external: true}$(comma))}'; } \
	| $(DOCKER_COMPOSE) -f compose.yaml -f - up -d --build
	@echo
	@echo 'Agent (MCP client):  claude mcp add --transport http aws http://aws-mcp:8000/mcp'
	@echo 'Human (AWS profiles): curl -s --noproxy aws-mcp http://aws-mcp:8080 | sh   # or: | sh -s -- ACCOUNT...'

down:
	$(DOCKER_COMPOSE) down

logs:
	$(DOCKER_COMPOSE) logs -f --tail=100
