#!/usr/bin/env bash
# Run all Compose commands through this script so the project `.env` is NOT used for
# Compose YAML variable interpolation (avoids `$btc` in BTC_ONLY_KEYWORDS being eaten).
# Services still receive variables from `env_file: .env` in docker-compose.yml.
#
# Usage (from repo root or anywhere):
#   bash scripts/compose_openclaw.sh pull openclaw
#   bash scripts/compose_openclaw.sh up -d openclaw
#   bash scripts/compose_openclaw.sh logs -f openclaw
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export COMPOSE_DISABLE_ENV_FILE=1
exec docker compose -f "$ROOT/docker-compose.yml" "$@"
