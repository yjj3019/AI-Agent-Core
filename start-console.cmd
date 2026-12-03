@echo off
rem lacore test console: settings are entered on the web page
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"
python -m lacore.webui --open %*
