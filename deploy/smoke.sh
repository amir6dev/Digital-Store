#!/usr/bin/env bash
# CI-only disposable Compose project. No Telegram connection.
set -euo pipefail
export COMPOSE_PROJECT_NAME="storeci$(openssl rand -hex 6)"
export APP_ENV=dev DEMO_ENABLED=false OWNER_ID=100
export POSTGRES_PASSWORD="$(openssl rand -hex 20)"
export MIGRATION_PASSWORD="$(openssl rand -hex 20)"
export APP_PASSWORD="$(openssl rand -hex 20)"
export BOT_TOKEN="fixture-token-do-not-ship"
trap 'docker compose --profile admin --profile telegram down -v --remove-orphans' EXIT
docker compose config -q
docker compose --profile admin --profile telegram build
docker compose up -d db --wait
docker compose run --rm --no-deps migrate
docker compose run --rm --no-deps check
docker compose --profile admin run --rm --no-deps owner
docker compose --profile admin run --rm --no-deps owner
docker compose run --rm --no-deps --entrypoint sh check -c 'test "$(id -u)" != 0 && test ! -f /app/.env'
# Identity mismatch must abort migration and prevent bot startup.
export APP_ENV=staging
if docker compose --profile telegram up -d bot; then exit 1; fi
test "$(docker compose ps -a -q migrate | xargs docker inspect -f '{{.State.ExitCode}}')" != 0
test -z "$(docker compose ps -a --filter status=running -q bot)"
id=$(docker compose ps -a -q bot)
if [ -n "$id" ]; then test "$(docker inspect -f '{{.State.Status}}' "$id")" = created; fi
