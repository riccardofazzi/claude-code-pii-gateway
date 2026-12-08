@echo off
rem Windows launcher: double-click. Installs uv if missing, then starts the gateway (pii-gateway entry point).
rem Prepares both NER engines (spaCy and GLiNER2-PII): the first run downloads about 2.5 GB.
cd /d "%~dp0.."
set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"
where uv >nul 2>nul
if errorlevel 1 (
  echo Installing uv ^(one time only, no administrator rights needed^)...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
  set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"
  where uv >nul 2>nul
  if errorlevel 1 (
    echo Could not install uv. Check your connection.
    pause
    exit /b 1
  )
)
uv run --extra gliner pii-gateway
echo.
echo Gateway stopped.
pause
