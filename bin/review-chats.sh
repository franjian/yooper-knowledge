#!/usr/bin/env bash
# Sort the imported chats into ready for approval and held back. Add --all to check every chat again,
# after changing the rules or PRIVATE_WORDS. LOCAL_MODEL_PORT is a chat model's port on this machine.
set -euo pipefail
cd "$(dirname "$0")/.."
# The container has no way out to the internet. It reaches this machine through its own network's gateway.
gateway=$(docker network inspect query-archive_db -f '{{(index .IPAM.Config 0).Gateway}}')
docker compose run --rm --no-deps -T -e "LOCAL_MODEL_URL=http://$gateway:${LOCAL_MODEL_PORT:-8080}" review \
    python -m archive.review "$@"
