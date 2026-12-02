.PHONY: up down build logs ps test clean

COMPOSE = docker compose

up:
	$(COMPOSE) up -d --build

down:
	$(COMPOSE) down -v

build:
	$(COMPOSE) build

logs:
	$(COMPOSE) logs -f --tail=50

ps:
	$(COMPOSE) ps

test:
	pytest

clean:
	$(COMPOSE) down -v --rmi local
