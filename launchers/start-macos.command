#!/bin/bash
# macOS launcher: double-click. Installs uv if missing, then starts the gateway (pii-gateway entry point).
# Prepares both NER engines (spaCy and GLiNER2-PII): the first run downloads about 2.5 GB.
cd "$(dirname "$0")/.." || exit 1
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  echo "Installing uv (one time only, no password needed)..."
  curl -LsSf https://astral.sh/uv/install.sh | sh || { echo "Could not install uv. Check your connection."; read -r -p "Press Enter to close"; exit 1; }
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi
uv run --extra gliner pii-gateway
echo
read -r -p "Gateway stopped. Press Enter to close"
