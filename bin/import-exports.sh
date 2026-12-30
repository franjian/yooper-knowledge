#!/usr/bin/env bash
# Import the data exports in exports/inbox, then keep each zip read-only in exports/raw.
#   bin/import-exports.sh                          # everything in the inbox
#   bin/import-exports.sh --count                  # only say what is in there
#   bin/import-exports.sh [--count] exports/raw/some.zip   # one again, for example with a better parser
set -euo pipefail
cd "$(dirname "$0")/.."
count=()
if [ "${1:-}" = --count ]; then count=(--count); shift; fi
mkdir -p exports/inbox exports/raw
shopt -s nullglob
if [ $# -gt 0 ]; then zips=("$@"); else zips=(exports/inbox/*.zip); fi

failed=0
for zip in "${zips[@]}"; do
    zip=$(realpath -- "$zip")
    echo "== $(basename -- "$zip")"
    if ! docker compose run --rm --no-deps -T --volume "$(dirname -- "$zip"):/exports:ro" import \
        python -m archive.exports "${count[@]}" "/exports/$(basename -- "$zip")"; then
        failed=1
        continue
    fi
    if [ ${#count[@]} = 0 ] && [ "$(dirname -- "$zip")" = "$PWD/exports/inbox" ]; then
        raw="exports/raw/$(basename -- "$zip")"
        if [ -e "$raw" ]; then echo "already in exports/raw, left in the inbox" >&2; failed=1; continue; fi
        mv -- "$zip" "$raw"
        chmod 400 -- "$raw"
    fi
done
exit "$failed"
