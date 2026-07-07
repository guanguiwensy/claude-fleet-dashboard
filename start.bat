@echo off
chcp 65001 >nul
title Claude Fleet Dashboard
cd /d "%~dp0"
echo Starting Claude Fleet Dashboard...  (close this window or press Ctrl+C to stop)
echo.
python fleet_dashboard.py
pause
