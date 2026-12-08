#!/bin/bash
# Avvio per Mac: doppio clic. Installa uv se manca, poi lancia avvio.py.
# Installa e prepara tutti e due i NER engine (spaCy e GLiNER2-PII): la prima volta scarica circa 2,5 GB.
cd "$(dirname "$0")" || exit 1
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  echo "Installo uv (una sola volta, niente password)..."
  curl -LsSf https://astral.sh/uv/install.sh | sh || { echo "Installazione di uv non riuscita. Controlla la connessione."; read -r -p "Premi Invio per chiudere"; exit 1; }
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi
uv run --extra gliner avvio.py
echo
read -r -p "Gateway fermato. Premi Invio per chiudere"
