#!/bin/bash
# Crea gateway-privacy.zip (senza .venv, dati, log, cache, config.json personale:
# al primo avvio il gateway usa i valori di default scritti in gateway.py). Uso: ./crea-zip.sh [destinazione.zip]
cd "$(dirname "$0")" || exit 1
OUT="${1:-$PWD/gateway-privacy.zip}"
TMP="$(mktemp -d)"
DEST="$TMP/gateway-privacy"
mkdir -p "$DEST"
for f in gateway.py archivio.py configurazione.py dirotta.py avvio.py pannello.html pyproject.toml uv.lock docs/LEGGIMI.md "Avvia gateway.command" "Avvia gateway.bat"; do
  [ -e "$f" ] && cp -p "$f" "$DEST/" || echo "(manca $f, salto)"
done
rm -f "$OUT"
(cd "$TMP" && zip -qr -X "$OUT" gateway-privacy -x '*/.venv/*' '*/dati/*' '*/__pycache__/*' '*/vault.json' '*.log')
rm -rf "$TMP"
echo "Creato $OUT ($(du -h "$OUT" | cut -f1))"
