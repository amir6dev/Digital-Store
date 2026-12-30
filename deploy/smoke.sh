#!/usr/bin/env bash
# CI-only disposable Compose project. No Telegram connection.
set -euo pipefail
export COMPOSE_PROJECT_NAME="storeci$(openssl rand -hex 6)"
export APP_ENV=dev DEMO_ENABLED=false OWNER_ID=100
export POSTGRES_PASSWORD="$(openssl rand -hex 20)"
export MIGRATION_PASSWORD="$(openssl rand -hex 20)"
export APP_PASSWORD="$(openssl rand -hex 20)"
export BOT_TOKEN="fixture-$(openssl rand -hex 24)"
marker=$(mktemp store/.env.ci.XXXXXXXX)
trap 'rm -f "$marker"; docker compose --profile admin --profile telegram down -v --remove-orphans' EXIT
printf 'BOT_TOKEN=%s\n' "$BOT_TOKEN" > "$marker"
docker compose config -q
docker compose --profile admin --profile telegram build
docker image save "${COMPOSE_PROJECT_NAME}-bot" | python deploy/check_image.py
docker compose up -d --wait db
docker compose run --rm --no-deps migrate
docker compose run --rm --no-deps check
docker compose --profile admin run --rm --no-deps owner
docker compose --profile admin run --rm --no-deps owner
docker compose run --rm --no-deps --entrypoint sh check -c 'test "$(id -u)" != 0 && test ! -f /app/.env'
# Identity mismatch must abort migration and prevent bot startup.
export APP_ENV=staging
if docker compose --profile telegram up -d bot; then exit 1; fi
migration=$(docker compose --profile telegram ps -a -q migrate)
test -n "$migration"
test "$(docker inspect -f '{{.State.ExitCode}}' "$migration")" -ne 0
docker logs "$migration" 2>&1 | grep -F 'SchemaError'
test -z "$(docker compose --profile telegram ps -a --filter status=running -q bot)"
id=$(docker compose --profile telegram ps -a -q bot)
if [ -n "$id" ]; then test "$(docker inspect -f '{{.State.Status}}' "$id")" = created; fi
