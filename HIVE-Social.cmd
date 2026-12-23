@echo off
title HIVE-Social
cd /d "%~dp0"
set PYTHONUTF8=1
wsl -d MOM-Postiz -- docker start hive-social-db-1 >nul
"C:\envs\hive-social\Scripts\python.exe" -u mcp_server\server.py daemon
pause
