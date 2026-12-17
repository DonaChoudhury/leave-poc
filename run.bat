@echo off
cd /d "%~dp0"
where python >nul 2>nul && (python run.py %*) || (py -3 run.py %*)
pause
