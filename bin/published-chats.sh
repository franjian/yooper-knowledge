#!/usr/bin/env bash
# Print the approved chats as one line of JSON. A site builder reads this and needs no login to the archive.
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose run --rm --no-deps -T published
