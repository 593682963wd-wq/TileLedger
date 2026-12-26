#!/bin/sh
# Use a new, private file for each dump. Never replace an earlier export.
set -eu
umask 077
cd "$(dirname "$0")"
mkdir -p .backups
stamp=$(date -u +%Y%m%dT%H%M%SZ)
path=".backups/ledger-$stamp.dump"
(
  set -C
  docker compose exec -T db pg_dump --format=custom --no-owner --no-privileges -U ledger tileledger > "$path"
)
docker compose exec -T db pg_restore --list < "$path" > /dev/null
printf 'Backup / 数据库备份  %s\n' "$path"
