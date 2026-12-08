@echo off
rem Avvio per Windows: doppio clic. Installa uv se manca, poi lancia avvio.py.
rem Installa e prepara tutti e due i NER engine (spaCy e GLiNER2-PII): la prima volta scarica circa 2,5 GB.
cd /d "%~dp0"
set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"
where uv >nul 2>nul
if errorlevel 1 (
  echo Installo uv ^(una sola volta, niente permessi di amministratore^)...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
  set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"
  where uv >nul 2>nul
  if errorlevel 1 (
    echo Installazione di uv non riuscita. Controlla la connessione.
    pause
    exit /b 1
  )
)
uv run --extra gliner avvio.py
echo.
echo Gateway fermato.
pause
