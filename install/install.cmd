@echo off
rem Double-click to install or update etabs-mcp (read-only mode). See INSTALL_TH.md.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
echo.
pause
