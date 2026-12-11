@echo off
rem lacore test console: settings are entered on the web page
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"
if not defined LACORE_SETTINGS set "LACORE_SETTINGS=%LOCALAPPDATA%\lacore\agentcore\settings.json"
python -m lacore.webui --open %*
