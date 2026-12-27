@echo off
setlocal
title 罗盘测试发送（瑞芬 DCM260）

REM 用法：双击 = 127.0.0.1:16005 每 200ms 一帧
REM       也可以带参数：罗盘测试发送.bat 192.168.1.5 16005 100
REM       目标 IP / 端口 要和主界面「监听地址 / 监听端口」对上

set IP=%~1
if "%IP%"=="" set IP=127.0.0.1
set PORT=%~2
if "%PORT%"=="" set PORT=16005
set GAP=%~3
if "%GAP%"=="" set GAP=200

set PY=
where python >nul 2>nul && set PY=python
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python315\python.exe" set PY="%LOCALAPPDATA%\Programs\Python\Python315\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python314\python.exe" set PY="%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set PY="%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PY (
  echo 没找到 Python。装了 Python 3 以后再双击，或者把 python.exe 加到 PATH。
  pause
  exit /b 1
)

%PY% "%~dp0罗盘测试发送.py" %IP% %PORT% %GAP%
pause
