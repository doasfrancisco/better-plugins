#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
unit_dir="$HOME/.config/systemd/user"

npm i -g executor@beta

node_dir="$(dirname "$(command -v node)")"
executor_bin="$(readlink -f "$(command -v executor)")"

executor service stop >/dev/null 2>&1 || true

mkdir -p "$unit_dir"
sed -e "s|@NODE_DIR@|$node_dir|g" -e "s|@EXECUTOR_BIN@|$executor_bin|g" \
  "$here/executor.service" > "$unit_dir/executor.service"

loginctl enable-linger "$USER" >/dev/null 2>&1 || true
systemctl --user daemon-reload
systemctl --user enable --now executor.service

for _ in $(seq 1 30); do
  executor service status | grep -q '^http' && break
  sleep 1
done
executor service status

claude mcp remove -s user executor >/dev/null 2>&1 || true
claude mcp add -s user executor -- "$node_dir/node" "$executor_bin" mcp
