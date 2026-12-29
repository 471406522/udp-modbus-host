# -*- mode: python ; coding: utf-8 -*-
# ---------------------------------------------------------------------------
# 体积优化版打包配置（功能、界面均不变，只是不把用不到的东西装进 exe）
#
#  1) asyncua 在本软件里只当 OPC UA 客户端用：
#     - 旧配置用 collect_all('asyncua')，把整个包的 .py 源码又以「数据文件」身份
#       复制了一份（15 MB），运行时其实只走 PYZ 里的字节码 —— 纯重复，去掉。
#     - 服务器才需要的标准地址空间（standard_address_space，8.9 MB 源码）
#       只在「启动 OPC UA 服务器」时才被 internal_server 延迟导入，本软件不做服务器。
#  2) Pillow 只保留画界面要用的扩展，去掉 AVIF(7.5 MB)/WebP/ImageCms（本程序只画
#    PNG/矢量贴图，ImageCms 仅在 convert('LAB') 分支里才延迟导入）。
#  3) 去掉 .pyi 类型存根、sqlite3、单测/文档等运行期用不到的组件。
# ---------------------------------------------------------------------------
from PyInstaller.utils.hooks import collect_submodules, collect_all

SKIP = ("asyncua.server.standard_address_space",)


def _drop_src(items):
    """去掉被当成数据文件收进来的 .py/.pyi（PYZ 里已有字节码，重复带只占体积）"""
    return [i for i in items if not str(i[0]).lower().endswith((".py", ".pyi"))]


datas = [("报文解析上位机.ico", ".")]
binaries = [("C:/Users/47140/AppData/Local/Programs/Python/Python315/abi3t-compat/python3t.dll", ".")]

# 动态导入的 asyncua 子模块仍全部保留，保证 OPC UA 客户端各功能可用
hiddenimports = [m for m in collect_submodules("asyncua") if not m.startswith(SKIP)]

# cryptography：只保留 hook 需要的二进制与真正的数据文件，丢源码副本与 .pyi
_c = collect_all("cryptography")
datas += _drop_src(_c[0])
binaries += _c[1]
hiddenimports += _c[2]

excludes = [
    # OPC UA 服务器标准地址空间（本软件只做客户端）
    *SKIP,
    # Pillow 未使用的图像扩展
    "PIL._avif", "PIL.AvifImagePlugin",
    "PIL._webp", "PIL.WebPImagePlugin",
    "PIL._imagingcms", "PIL.ImageCms",
    "PIL.ImageQt", "PIL.ImageShow",
    # 运行期用不到
    "sqlite3",
    "unittest", "doctest", "pydoc", "pydoc_data",
    "lib2to3", "idlelib", "turtledemo", "test", "tkinter.test",
]

a = Analysis(
    ["udp_host.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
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
    name="多协议上位机",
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
