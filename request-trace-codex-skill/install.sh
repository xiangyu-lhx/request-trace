#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CODEX_HOME="${CODEX_HOME:-$HOME/.codex}"

mkdir -p "$CODEX_HOME/skills" "$CODEX_HOME/prompts"

cp -R "$ROOT_DIR/skills/request-trace" "$CODEX_HOME/skills/request-trace"
cp "$ROOT_DIR/prompts/request-trace.md" "$CODEX_HOME/prompts/request-trace.md"

echo "Installed request-trace skill to: $CODEX_HOME/skills/request-trace"
echo "Installed /request-trace prompt to: $CODEX_HOME/prompts/request-trace.md"
echo "Restart Codex to reload installed skills/prompts."

