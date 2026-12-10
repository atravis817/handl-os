@echo off
REM Handl desktop sync for Windows. Double-click to start. No terminal needed.
set HANDL_API_BASE=https://handl-os-production.up.railway.app
set HANDL_SYNC_INTERVAL=120
python "%~dp0handl_backend\local_sync.py"
pause
