@echo off
cd /d "%~dp0"
echo ============================================
echo  打包 多协议上位机  -^>  dist\多协议上位机.exe
echo ============================================
set PY=C://Users//47140//AppData//Local//Programs//Python//Python315//python.exe
if not exist "%PY%" set PY=python
"%PY%" -m pip install --quiet pyinstaller pyserial pillow asyncua
if errorlevel 1 (
    echo.
    echo 依赖安装失败，请检查网络后重试。
    pause
    exit /b 1
)
rem 用 spec 打包：带齐 python3t.dll 与 cryptography/asyncua，否则 OPC UA 在 exe 里会报 DLL 缺失
"%PY%" -m PyInstaller --noconfirm --clean "多协议上位机.spec"
if errorlevel 1 (
    echo.
    echo 打包失败，请把上面的报错发给开发。
    pause
    exit /b 1
)
echo.
echo 打完收工：dist\多协议上位机.exe
echo 首次启动要 5 秒左右（解压到临时目录），之后每次也一样，属正常。
pause
