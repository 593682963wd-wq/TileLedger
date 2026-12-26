#!/bin/sh
set -eu
cd "$(dirname "$0")"
docker compose up -d --build --wait
printf '\nTileLedger  http://127.0.0.1:%s/\n' "${TILELEDGER_PORT:-8780}"
docker compose exec -T web python docker/access.py
