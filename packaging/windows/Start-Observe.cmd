@echo off
setlocal
cd /d "%~dp0"
"%~dp0ArbitrageLiveV2.exe" --data-dir "%~dp0data\v2" --network --open-browser %*
if errorlevel 1 pause
