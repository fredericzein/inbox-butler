#!/usr/bin/env bash
# Store a secret in the local .env without it ever appearing in chat, shell history or the screen.
#   ./scripts/set_secret.sh TELEGRAM_BOT_TOKEN      -> prompts (hidden) and saves
#   ./scripts/set_secret.sh --check TODOIST_TOKEN   -> prints "set" or "missing", never the value
set -euo pipefail
cd "$(dirname "$0")/.."
ENV_FILE=".env"

if [[ "${1:-}" == "--check" ]]; then
  name="${2:?usage: --check NAME}"
  if grep -q "^${name}=." "$ENV_FILE" 2>/dev/null; then echo "$name: set"; else echo "$name: missing"; fi
  exit 0
fi

name="${1:?usage: set_secret.sh NAME}"
[[ "$name" =~ ^[A-Z_][A-Z0-9_]*$ ]] || { echo "Name must be UPPER_SNAKE_CASE"; exit 1; }

read -r -s -p "Paste value for $name (input hidden): " value; echo
[[ -n "$value" ]] || { echo "Empty value, nothing saved."; exit 1; }

touch "$ENV_FILE"; chmod 600 "$ENV_FILE"
grep -v "^${name}=" "$ENV_FILE" > "$ENV_FILE.tmp" || true
printf '%s=%s\n' "$name" "$value" >> "$ENV_FILE.tmp"
mv "$ENV_FILE.tmp" "$ENV_FILE"; chmod 600 "$ENV_FILE"
echo "$name saved to $ENV_FILE (local only)."
