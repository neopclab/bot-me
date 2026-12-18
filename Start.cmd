@echo off
setlocal
cd /d "%~dp0"
docker compose up -d --wait --wait-timeout 120
if errorlevel 1 goto fail
powershell.exe -NoProfile -Command "$key = (docker compose exec -T panel cat /keys/panel.key); if ($LASTEXITCODE -ne 0 -or $key.Length -lt 32) {exit 1}; Start-Process ('http://127.0.0.1:8765/?setup#' + $key.Trim())"
if not errorlevel 1 exit /b 0
:fail
echo Check Docker Desktop and run Start.cmd again.
pause
exit /b 1
