#!/usr/bin/env bash
# Give new questions and answers their vectors, for search by meaning. The first run does them all and can take hours:
# to use a faster copy of the same model for it, set EMBED_URL to an address on this stack's own networks.
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose run --rm --no-deps -T embed
