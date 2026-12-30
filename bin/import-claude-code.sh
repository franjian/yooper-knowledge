#!/usr/bin/env bash
# Import the Claude Code sessions that claude_code_filter.py prints, from standard input.
#   python3 -I src/archive/claude_code_filter.py | bin/import-claude-code.sh <name of this machine>
#   ssh <machine> <the filter> | bin/import-claude-code.sh <name of that machine>
set -euo pipefail
source=${1:?usage: import-claude-code.sh NAME < sessions}
cd "$(dirname "$0")/.."
docker compose run --rm --no-deps -T import python -m archive.claude_code "$source"
