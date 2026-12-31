#!/usr/bin/env bash
# Give the waiting chats their tags, then archive them or leave them out. --all: judge every waiting chat again, after
# changing TAG_LIST. --trial: show what the archived chats would get, and store nothing. See bin/review-chats.sh.
set -euo pipefail
cd "$(dirname "$0")/.."
gateway=$(docker network inspect query-archive_db -f '{{(index .IPAM.Config 0).Gateway}}')
docker compose run --rm --no-deps -T -e "LOCAL_MODEL_URL=http://$gateway:${LOCAL_MODEL_PORT:-8080}" tag \
    python -m archive.tag "$@"
