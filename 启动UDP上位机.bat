@echo off
chcp 936 >nul
cd /d "%~dp0"
set PY=python
where python >nul 2>nul
if errorlevel 1 set PY=
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python315\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python315\python.exe"
if not defined PY (
    echo [ERROR] Python not found. Install Python 3.9+ first.
    pause
    exit /b 1
)
%PY% udp_host.py --listen
if errorlevel 1 pause
