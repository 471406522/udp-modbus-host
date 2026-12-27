# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['数据接收端.py'],
    pathex=[],
    binaries=[('C:/Users/47140/AppData/Local/Programs/Python/Python315/abi3t-compat/python3t.dll', '.')],
    datas=[('报文解析上位机.ico', '.')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='数据接收端',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['报文解析上位机.ico'],
)
