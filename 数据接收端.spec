# -*- mode: python ; coding: utf-8 -*-
# ---------------------------------------------------------------------------
# 体积优化版打包配置（功能、界面均不变，只是不把用不到的东西装进 exe）
#  - Pillow 只保留画界面要用的扩展，去掉 AVIF(7.5 MB)/WebP/ImageCms
#  - 去掉 .pyi、sqlite3、单测/文档等运行期用不到的组件
# ---------------------------------------------------------------------------

a = Analysis(
    ["数据接收端.py"],
    pathex=[],
    binaries=[("C:/Users/47140/AppData/Local/Programs/Python/Python315/abi3t-compat/python3t.dll", ".")],
    datas=[("报文解析上位机.ico", ".")],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Pillow 未使用的图像扩展（本程序只画 PNG/矢量贴图）
        "PIL._avif", "PIL.AvifImagePlugin",
        "PIL._webp", "PIL.WebPImagePlugin",
        "PIL._imagingcms", "PIL.ImageCms",
        "PIL.ImageQt", "PIL.ImageShow",
        # 运行期用不到
        "sqlite3",
        "unittest", "doctest", "pydoc", "pydoc_data",
        "lib2to3", "idlelib", "turtledemo", "test", "tkinter.test",
    ],
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="数据接收端",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=["报文解析上位机.ico"],
)
