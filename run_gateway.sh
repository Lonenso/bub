#!/usr/bin/env bash
set -euo pipefail

# Simple supervisor for local development.
# It restarts `uv run bub gateway` whenever the process exits.
#
# Usage:
#   chmod +x run_gateway.sh
#   ./run_gateway.sh
#
# Optional env vars:
#   BUB_TELEGRAM_ALLOW_RESTART=1   # enable /restart command
#   BUB_TELEGRAM_ALLOW_USERS=...   # restrict who can chat/restart
#   BUB_TELEGRAM_ALLOW_CHATS=...   # restrict chats
#

restart_delay_seconds=${BUB_GATEWAY_RESTART_DELAY_SECONDS:-1}

while true; do
  echo "[runner] $(date -Is) starting: uv run bub gateway"
  uv run bub gateway
  code=$?
  echo "[runner] $(date -Is) bub gateway exited with code=${code}; restarting in ${restart_delay_seconds}s..."
  sleep "${restart_delay_seconds}"
done
