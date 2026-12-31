#!/usr/bin/env bash
# Import one Open WebUI account's chats. Run it nightly, as a user who can read the database file.
#   OPEN_WEBUI_USER_ID=<account id> bin/import-open-webui.sh [--count] /path/to/webui.db    # --count stores nothing
set -euo pipefail
: "${OPEN_WEBUI_USER_ID:?set it to the id of the account to import}"
count=()
if [ "${1:-}" = --count ]; then count=(--count); shift; fi
live=${1:?usage: import-open-webui.sh [--count] /path/to/webui.db}
cd "$(dirname "$0")/.."

stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
python3 -I src/archive/snapshot.py "$live" "$stage/webui.db"
if [ "$(id -u)" = 0 ]; then  # the container is not root
    chown -R "${ARCHIVE_UID:-1000}:${ARCHIVE_GID:-1000}" "$stage"
fi
docker compose run --rm --no-deps -T -e OPEN_WEBUI_USER_ID -v "$stage:/import:ro" import \
    python -m archive.open_webui "${count[@]}" /import/webui.db
