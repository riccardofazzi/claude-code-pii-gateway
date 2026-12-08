#!/bin/bash
# Builds claude-code-pii-gateway.zip (no .venv, data, logs, caches or personal config:
# on first start the gateway uses the defaults defined in src/pii_gateway/settings.py).
# Usage: ./scripts/build-zip.sh [output.zip]
cd "$(dirname "$0")/.." || exit 1
OUT="${1:-$PWD/claude-code-pii-gateway.zip}"
TMP="$(mktemp -d)"
DEST="$TMP/claude-code-pii-gateway"
mkdir -p "$DEST/src/pii_gateway/static" "$DEST/docs" "$DEST/launchers"
for f in src/pii_gateway/*.py src/pii_gateway/static/panel.html pyproject.toml uv.lock README.md docs/getting-started.md launchers/start-macos.command launchers/start-windows.bat; do
  [ -e "$f" ] && cp -p "$f" "$DEST/$f" || echo "(missing $f, skipping)"
done
rm -f "$OUT"
(cd "$TMP" && zip -qr -X "$OUT" claude-code-pii-gateway -x '*/.venv/*' '*/__pycache__/*' '*/vault.json' '*.log')
rm -rf "$TMP"
echo "Created $OUT ($(du -h "$OUT" | cut -f1))"
