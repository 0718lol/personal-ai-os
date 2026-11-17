#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

# Install dependencies explicitly during setup; startup must also work offline.
if [ -x ".venv/bin/python" ]; then
  exec .venv/bin/python server.py
fi
if [ -x "../../.venv-image/bin/python" ]; then
  exec "../../.venv-image/bin/python" server.py
fi
for candidate in python3.13 python3.12 python3.11 "$HOME/.local/bin/python3.13" "$HOME/.local/bin/python3.12" "$HOME/.local/bin/python3.11"; do
  if command -v "$candidate" >/dev/null 2>&1; then
    exec "$candidate" server.py
  fi
done
exec python3 server.py
