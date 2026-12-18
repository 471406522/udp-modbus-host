@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo  打包 UDP/Modbus 报文解析上位机  -^>  dist\报文解析上位机.exe
echo ============================================
set PY=C:\Users\47140\AppData\Local\Programs\Python\Python315\python.exe
if not exist "%PY%" set PY=python
"%PY%" -m pip install --quiet pyinstaller pyserial pillow
"%PY%" -m PyInstaller --noconfirm --clean --onefile --windowed --icon "报文解析上位机.ico" --add-data "报文解析上位机.ico;." --name "报文解析上位机" udp_host.py
if errorlevel 1 (
    echo.
    echo 打包失败，请把上面的报错发给开发。
    pause
    exit /b 1
)
echo.
echo 打完收工：dist\报文解析上位机.exe
echo 首次启动要 5 秒左右（解压到临时目录），之后每次也一样，属正常。
pause
