@echo off
rem Double-click to open the tunnel to the server. See tunnel.ps1.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tunnel.ps1" %*
if errorlevel 1 pause
