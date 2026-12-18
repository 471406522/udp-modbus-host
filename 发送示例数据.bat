@echo off
chcp 936 >nul
cd /d "%~dp0"
set PY=python
where python >nul 2>nul
if errorlevel 1 set PY=
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python315\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python315\python.exe"
if not defined PY (
    echo [ERROR] Python not found.
    pause
    exit /b 1
)
%PY% udp_sender.py --port 8000 --hz 20
pause
