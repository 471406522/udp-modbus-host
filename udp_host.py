# -*- coding: utf-8 -*-
"""上位机（Python + tkinter，单窗口，UDP + Modbus RTU + Modbus TCP 三合一）

功能：
  · 通信方式一键切换：UDP 报文解析 / Modbus RTU 串口轮询 / Modbus TCP 网络轮询（三路可同时运行）
  · UDP 模式：报文规则全可自定义（帧头字节、帧尾字节、字段分隔符）
  · UDP 数据可设系数（字段模式逗号列表 / 数据定义逐项系数）
  · Modbus 模式：报文轮询表（01/02 读线圈、03/04 读寄存器，可自定义周期与数据名称）
  · 共用：解析结果定值表（原地跳动、按来源分行）、电脑时间、实时曲线、历史缓存、CSV 导出
  · 规则随改随生效，配置自动保存

依赖：标准库 + pyserial（只有 Modbus 模式用得到；UDP 模式无它也能跑）
"""

import bisect
import collections
import ctypes
import csv
import datetime
import io
import json
import math
import os
import queue
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import ui_theme as skin            # 换肤（浅色/深色）：必须在 tkinter 之前，里面先 import tkwebui
import tkwebui as ui
import tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog

import udp_parser as up

APP_NAME = "多协议上位机"      # 软件名：窗口标题、顶栏品牌字都用它（标题上不挂版本号）
APP_VER = "1.4.16"          # 内部版本号：只用于 README / 发布，界面不显示
# 默认开窗的客户区大小（物理像素）：开窗量出来就是 2484x1700（含标题栏和边框）。
# 已声明 DPI 感知后 Tk 坐标就是物理像素，直接用，见 App._def_size()。
TARGET_W, TARGET_H = 2480, 1636


# ---------- 高 DPI：声明 DPI 感知 + 按缩放系数铺排界面 ----------
# 以前这个进程没声明 DPI 感知：Windows 只给它 1280x1000 的画布，画好后整体拉伸
# 2 倍铺到 3072x1920 的屏上，所以字和表盘的每一根细线都是"放大出来的"，怎么看都糊。
# 这里改成 DPI 感知（像素 1:1 上屏），再把界面里写死的像素留白统一乘上缩放系数，
# 视觉大小不变、但每个像素都是真渲染出来的。
UI_SCALE = 1.0                 # 2.0 = 200% 缩放；1.0 = 老样子


def _dpi_enable():
    """开 DPI 感知并返回缩放系数（200% → 2.0）。设 UH_NO_DPI=1 可关掉回到旧行为。"""
    global UI_SCALE
    if os.environ.get("UH_NO_DPI"):
        UI_SCALE = 1.0
        return UI_SCALE
    u32 = ctypes.windll.user32
    ok = False
    try:                                   # Win10 1703+：per-monitor v2
        if hasattr(u32, "SetProcessDpiAwarenessContext"):
            ok = bool(u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)))
    except Exception:
        ok = False
    if not ok:
        try:                               # Win8.1+：system aware
            ok = bool(ctypes.windll.shcore.SetProcessDpiAwareness(2))
        except Exception:
            ok = False
    if not ok:
        try:                               # 最老的兜底
            ok = bool(u32.SetProcessDPIAware())
        except Exception:
            ok = False
    try:
        dpi = float(u32.GetDpiForSystem())
    except Exception:
        dpi = 96.0
    UI_SCALE = max(1.0, round(dpi / 96.0, 2)) if ok else 1.0
    return UI_SCALE


def _dp(v):
    """设计稿里的像素值 → 当前屏幕的真实像素值"""
    try:
        return int(round(float(v) * UI_SCALE))
    except Exception:
        return v


def _install_ui_scale():
    """DPI 感知之后 Tk 坐标 = 物理像素，把布局里写死的像素尺寸/留白按系数放大。

    只动"像素语义"的参数：pack/grid/place 的留白、Canvas/Frame 的宽高、
    表格列宽与行高、样式里的内边距。字体按点数走，Tk 会自己跟着缩放，不用管。
    """
    if UI_SCALE <= 1.01:
        return
    PAD = ("padx", "pady", "ipadx", "ipady")
    PLC = ("x", "y", "width", "height")

    def _scale_kw(kw, keys):
        for k in keys:
            v = kw.get(k)
            if v is None or isinstance(v, str):
                continue
            if isinstance(v, (tuple, list)):
                kw[k] = type(v)(_dp(e) if not isinstance(e, str) else e for e in v)
            else:
                kw[k] = _dp(v)
        return kw

    def _from_lib():
        """调用方是不是 tkwebui 自己：它内部已按 _tkwebui_scale 算好物理像素，
        再乘一遍就会变成双倍（下拉弹层的滚动条槽宽就这样从 24 变成 48，
        把文字挤出去了），所以跳过。"""
        try:
            f = sys._getframe(2)
        except Exception:
            return False
        for _ in range(3):
            if f is None:
                break
            if str(f.f_globals.get("__name__", "")).startswith("tkwebui"):
                return True
            f = f.f_back
        return False

    def _wrap(orig, keys):
        def fn(self, *a, **kw):
            if _from_lib():
                return orig(self, *a, **kw)
            return orig(self, *a, **_scale_kw(kw, keys))
        fn.__name__ = getattr(orig, "__name__", "fn")
        return fn

    for nm in ("pack", "pack_configure", "grid", "grid_configure"):
        o = getattr(tk.Misc, nm, None)
        if o is not None:
            setattr(tk.Misc, nm, _wrap(o, PAD))
    for nm in ("place", "place_configure"):
        o = getattr(tk.Misc, nm, None)
        if o is not None:
            setattr(tk.Misc, nm, _wrap(o, PLC))

    def _wrap_size(cls, keys=("width", "height")):
        try:
            oi = cls.__dict__.get("__init__") or cls.__init__
            if not getattr(oi, "_dp_wrapped", False):
                def init(self, *a, **kw):
                    if _from_lib():
                        return oi(self, *a, **kw)
                    return oi(self, *a, **_scale_kw(kw, keys))
                init._dp_wrapped = True
                cls.__init__ = init
            for nm in ("configure", "config"):
                oc = cls.__dict__.get(nm) or getattr(cls, nm, None)
                if oc is None or getattr(oc, "_dp_wrapped", False):
                    continue
                setattr(cls, nm, _wrap(oc, keys))
        except Exception:
            pass

    for cls in (tk.Canvas, tk.Frame, tk.LabelFrame, tk.PanedWindow):
        _wrap_size(cls)
    if hasattr(tk, "Label"):                 # 标签的折行宽度也是像素
        _wrap_size(tk.Label, ("wraplength",))

    try:                                     # 表格列宽（本软件自己按设计像素写的）
        _col = ttk.Treeview.column

        def tv_column(self, column, option=None, **kw):
            for k in ("width", "minwidth"):
                if kw.get(k) is not None:
                    kw[k] = _dp(kw[k])
            return _col(self, column, option, **kw)
        ttk.Treeview.column = tv_column
    except Exception:
        pass
    # 注意：**不能**去改 ttk.Style.configure 的 padding / rowheight / borderwidth /
    # arrowsSIZE。tkwebui 自己已经按 _tkwebui_scale 把这些算成物理像素了，
    # 再乘一遍会让「Popup.Quiet.TButton」这类弹层按钮的内边距变成 (48,32)，
    # 宽度不够、文字被挤没，下拉弹层就变成一个空白圆角大框（v1.4.12 的 bug）。
    # 本软件自己写的样式留白改在调用处用 _dp() 显式换算。


_dpi_enable()
_install_ui_scale()


# ---------- GPS 校时：把 NMEA 里的 UTC 日期/时间写进系统时间 ----------
def _set_system_time(local_dt):
    """把本机时间改成 local_dt（datetime，本地时间）。返回 (成功?, Win32 错误码)

    要 SE_SYSTEMTIME_NAME 权限：软件以管理员身份运行时才行；普通权限下
    SetLocalTime 会返回 ERROR_PRIVILEGE_NOT_HELD(1314 / 1300)，这里原样带回去。
    """
    try:
        from ctypes import wintypes

        class SYSTEMTIME(ctypes.Structure):
            _fields_ = [("wYear", wintypes.WORD), ("wMonth", wintypes.WORD),
                        ("wDayOfWeek", wintypes.WORD), ("wDay", wintypes.WORD),
                        ("wHour", wintypes.WORD), ("wMinute", wintypes.WORD),
                        ("wSecond", wintypes.WORD), ("wMilliseconds", wintypes.WORD)]

        class LUID(ctypes.Structure):
            _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

        class LUID_AND_ATTR(ctypes.Structure):
            _fields_ = [("Luid", LUID), ("Attributes", wintypes.DWORD)]

        class TOKEN_PRIVILEGES(ctypes.Structure):
            _fields_ = [("PrivilegeCount", wintypes.DWORD),
                        ("Privileges", LUID_AND_ATTR * 1)]

        k32 = ctypes.windll.kernel32
        adv = ctypes.windll.advapi32
        htok = wintypes.HANDLE()
        if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0020 | 0x0008,
                                    ctypes.byref(htok)):
            return False, k32.GetLastError()
        try:
            luid = LUID()
            if not adv.LookupPrivilegeValueW(
                    None, "SeSystemtimePrivilege", ctypes.byref(luid)):
                return False, k32.GetLastError()
            tp = TOKEN_PRIVILEGES()
            tp.PrivilegeCount = 1
            tp.Privileges[0].Luid = luid
            tp.Privileges[0].Attributes = 0x0002       # SE_PRIVILEGE_ENABLED
            adv.AdjustTokenPrivileges(htok, False, ctypes.byref(tp), 0, None, None)
            if k32.GetLastError() == 1300:             # ERROR_NOT_ALL_ASSIGNED
                return False, 1314
            # SYSTEMTIME.wDayOfWeek：0 = 周日，而 weekday() 0 = 周一，所以要 (wd+1)%7
            st = SYSTEMTIME(local_dt.year, local_dt.month,
                            (local_dt.weekday() + 1) % 7,
                            local_dt.day, local_dt.hour, local_dt.minute,
                            local_dt.second, local_dt.microsecond // 1000)
            if not k32.SetLocalTimeW(ctypes.byref(st)):
                return False, k32.GetLastError()
            return True, 0
        finally:
            k32.CloseHandle(htok)
    except Exception:
        return False, -1

try:                                    # CAN 后端（虚拟回环 / SLCAN / 各家 USB-CAN DLL）
    import can_bus as cb
except Exception as _cb_err:            # 少了这个文件也不能影响 UDP / Modbus
    cb = None
    print("CAN 模块没加载：", _cb_err)

try:
    import serial
    from serial.tools import list_ports
except Exception:                       # 没装 pyserial 时 UDP 功能照常可用
    serial = None
    list_ports = None

try:                                    # 报警响铃（Windows 才有；没有就只变红不出声）
    import winsound
except Exception:
    winsound = None


# ---------- 配色 / 字体（浅色 / 深色两套，开窗时按 config\界面主题.json 选一套） ----------
THEME_FILE = skin.theme_path("config", "界面主题.json")
THEME_MODE = skin.load_mode(THEME_FILE, "light")      # light / dark，顶栏可切
PAL = skin.palette(THEME_MODE)

BG = PAL["bg"]
PANEL = PAL["panel"]
PANEL2 = PAL["panel2"]
BORDER = PAL["border"]
TEXT = PAL["fg"]
SUBTEXT = PAL["muted"]
ACCENT = PAL["ok"]
ACCENT2 = PAL["blue"]
WARN = PAL["warn"]
ERR = PAL["err"]
ZEBRA = PAL["zebra"]          # 表格斑马行
SEL = PAL["row_sel"]          # 表格选中行
SPLIT_HL = PAL["border"]      # 分隔条滑过时的颜色
DASH_CARD = PAL.get("card") or PANEL2      # 仪表卡片底（比画布亮一档的白卡）
DASH_TRACK = PAL.get("track") or BORDER    # 表盘/圆环的底轨
DASH_ACC = PAL.get("accent") or ACCENT2    # 仪表主色：跟按钮同一种 Web 蓝

UI_FONT = ("Microsoft YaHei UI", 10)
SMALL = ("Microsoft YaHei UI", 9)
NUM_FONT = ("Consolas", 12, "bold")
MONO = ("Consolas", 9)

# ---------- 界面尺度（一处改，全界面统一） ----------
PAD = 12            # 卡片内左右留白
GAP = 10            # 卡片之间的间距
LEFT_W = 456        # 左栏宽度（够放下最长的那行标签）
IP_COLS = 15        # 填 IP 的输入框统一 15 字：正好装下 255.255.255.255，14 位会裁掉最后一位
TITLE_FONT = ("Microsoft YaHei UI", 10, "bold")
TINY = ("Microsoft YaHei UI", 8)

CFG_DIR_NAME = "config"          # 软件目录下的配置文件夹：配置 / 记录 / 运行锁都放这里
CONFIG_NAME = "udp_config.json"
LOCK_NAME = "运行锁.lock"        # 单实例锁，也放在 config 里
ICON_NAME = "报文解析上位机.ico"      # 窗口/任务栏图标（打包时随 exe 一起带上）
MAX_ROWS = 500
MAX_HISTORY = 20000          # 历史缓存的最大帧数（供导出 CSV / 曲线使用）

# 八路数据通道：UDP 报文 / TCP 客户端 / TCP 服务端 / Serial Port / Modbus TCP / CAN /
# PLC 协议（S7、三菱 MC）/ OPC UA
# 每路各自一套数据项、数值、历史、报文流、记录文件，互不覆盖，可以同时运行
CHAN_KEYS = ("udp", "tcpc", "tcps", "mb", "mt", "can", "ind", "ua")
# 「解析结果」顶上协议胶囊的默认排列（用户拖好之后定下来的顺序，可继续拖）
CHIP_ORDER = ("udp", "mb", "tcpc", "can", "mt", "tcps", "ind", "ua")
# 「通道」下拉框里显示的名字：Modbus 两路写全，别跟报文的 TCP 混
CHAN_PICK = {"udp": "UDP", "tcpc": "TCP客户端", "tcps": "TCP服务端",
             "mb": "Serial Port", "mt": "Modbus TCP", "can": "CAN 总线",
             "ind": "PLC协议", "ua": "OPC UA"}
CHAN_PICK_OF = {v: k for k, v in CHAN_PICK.items()}      # 显示名 → 通道键
# 老配置里的叫法照样认（工业协议 = 现在的 PLC 协议）
CHAN_PICK_OF.update({"Modbus RTU": "mb", "RTU": "mb", "工业协议": "ind", "工业": "ind",
                     "PLC协议": "ind"})
CHAN_LABEL = {"udp": "UDP", "tcpc": "TCP客户端", "tcps": "TCP服务端",
              "mb": "Serial Port", "mt": "TCP", "can": "CAN", "ind": "PLC协议",
              "ua": "OPC UA"}
# 记录 CSV 的文件名后缀（界面上叫 Serial Port，文件名用短的 Serial：数据记录_Serial.csv）
REC_LABEL = dict(CHAN_LABEL, mb="Serial", ind="PLC", ua="OPCUA")
# 老版本用过的记录文件后缀：开机时改名 / 并进新表，历史不丢
REC_OLD_LABELS = {"mb": ("Serial Port", "RTU"), "ind": ("工业",), "ua": ("OPC UA",)}
# 窄地方（顶栏、勾选项）用的短名，免得把一行挤爆
CHAN_SHORT = {"udp": "UDP", "tcpc": "TCP客", "tcps": "TCP服", "mb": "Serial", "mt": "TCP",
              "can": "CAN", "ind": "PLC", "ua": "OPC"}
# 胶囊行距：上下各留一半，两行胶囊之间 = CHIP_ROW_GAP，按钮那排跟胶囊之间也用它
CHIP_ROW_GAP = 4
# 「解析结果」表的协议列用长名，跟顶栏页面 / 状态胶囊上的叫法对齐
CHAN_TITLE = {"udp": "UDP 报文", "tcpc": "TCP 客户端", "tcps": "TCP 服务端",
              "mb": "Serial Port", "mt": "Modbus TCP", "can": "CAN 总线",
              "ind": "PLC协议", "ua": "OPC UA"}
CHAN_COLOR = {"udp": ACCENT2, "tcpc": ACCENT2, "tcps": ACCENT2, "mb": ACCENT, "mt": WARN,
              "can": "#b07cf0", "ind": "#e3a008", "ua": "#4cc9f0"}
# 状态胶囊上的叫法：把「报文用的 TCP」和「Modbus TCP」分开，别混
CHIP_TITLE = {"udp": "UDP 报文", "tcpc": "TCP 客户端·报文", "tcps": "TCP 服务端·报文",
              "mb": "Serial Port", "mt": "Modbus TCP", "can": "CAN 总线",
              "ind": "PLC协议", "ua": "OPC UA"}
# 胶囊区被挤窄时改叫这个短名（状态文字也收起来），这样还能排两列、不至于竖成一列
CHIP_SHORT = {"udp": "UDP", "tcpc": "客户端", "tcps": "服务端", "mb": "串口",
              "mt": "Modbus", "can": "CAN", "ind": "PLC", "ua": "OPC"}
CHIP_TIP = {"udp": "收 UDP 报文",
            "tcpc": "作客户端连 TCP 服务器收报文",
            "tcps": "作服务端等别人来连",
            "mb": "串口 Modbus RTU / ASCII",
            "mt": "网口 Modbus TCP 轮询",
            "can": "USB-CAN 标准帧 / 扩展帧",
            "ind": "S7 / 三菱 MC 轮询",
            "ua": "OPC UA 轮询（匿名 / 用户名）"}

# 顶栏的页面下拉：页面键就是通道键（每页各有一套参数、规则、报文流、解析结果）
PAGES = (("udp", "① UDP 报文"),
         ("tcpc", "② TCP 客户端（报文）"),
         ("tcps", "③ TCP 服务端（报文）"),
         ("mb", "④ Serial Port 轮询"),
         ("mt", "⑤ Modbus TCP 轮询"),
         ("can", "⑥ CAN 总线"),
         ("ind", "⑦ PLC 协议"),
         ("ua", "⑧ OPC UA"))
PAGE_NAME = dict(PAGES)
MODBUS_CHANS = ("mb", "mt")          # 走报文轮询表的两页
RAW_CHANS = ("udp", "tcpc", "tcps", "can")
IND_PROTO_KEYS = ("s7", "mc3e", "mc4e", "mc1e", "ua")  # 走「报文规则 + 数据定义」的几页
# S7 地址表行尾可选的「类型」（不写就按地址后缀：DBW=字 / DBD=双字 / DBB=字节 / DBX=位 / M0.0=位）
S7_DTYPE_ALIAS = {"WORD": "WORD", "U16": "WORD", "INT": "INT", "I16": "INT",
                  "DWORD": "DWORD", "U32": "DWORD", "DINT": "DINT", "I32": "DINT",
                  "REAL": "REAL", "FLOAT": "REAL", "F32": "REAL",
                  "BYTE": "BYTE", "U8": "BYTE", "BIT": "BIT", "BOOL": "BIT"}
# 兼容原来的写法：页面 → 传输方式
RAW_MODE_OF = {"udp": "UDP", "tcpc": "TCPC", "tcps": "TCPS", "can": "CAN"}

# 仪表板：一块仪表能画成什么样
DASH_KINDS = (("dial", "指针表盘"), ("ring", "圆环表"), ("thermo", "液位柱"),
              ("liquid", "波浪液位表"), ("minimal", "极简环形表"), ("skin", "贴图工业表盘"),
              ("attitude", "姿态模型"), ("num", "数值卡片"), ("lamp", "指示灯"),
              ("btn", "按钮"), ("card", "读写卡片"))
# 贴图工业表盘的开源皮肤（底图随 exe 打包在 仪表皮肤/ 目录）
DASH_SKINS = (("hmi", "开源HMI圆弧表盘"), ("industrial", "开源工业刻度表盘"))
# 老配置里可能还留着已下线的仪表类型，读配置时直接丢掉
DASH_RETIRED = ("bar", "pie")
DASH_KIND_NAME = dict(DASH_KINDS)
DASH_KIND_KEY = {v: k for k, v in DASH_KINDS}
# 能发写命令的仪表（按钮 / 读写卡片）与只显示的仪表分开判断
DASH_WRITE_KINDS = ("btn", "card")
# 按钮的三种动作：单次写（原来那样）/ 自锁（1 0 交替）/ 复位（按下 1、抬起 0）
DASH_BTN_MODES = (("single", "点一次写"),
                  ("latch", "自锁（1 / 0 交替）"),
                  ("pulse", "复位（按下 1、抬起 0）"))
DASH_LAMP_COLORS = (("绿", "#31c48d"), ("红", "#f4564a"), ("黄", "#e3a008"), ("蓝", "#2f81f7"))
DASH_LAMP_COLOR = dict(DASH_LAMP_COLORS)
DASH_W, DASH_H, DASH_GAP = _dp(240), _dp(264), _dp(10)
DASH_MAX_W = _dp(360)          # 卡片最大宽度：宽屏按可用宽度伸展、居中，别在右边留大片空白
DASH_AIR_Q = (("high", "高清（3× 抗锯齿）"), ("std", "标准（2× 抗锯齿）"),
              ("fast", "快速（无抗锯齿）"))
DASH_AIR_SS = {"high": 3, "std": 2, "fast": 0}    # 超采样倍数，0 = 直接逐面画
DASH_SKY_TOP = (0x15, 0x36, 0x57)     # 姿态模型的天空：天顶压暗、地平线附近提亮
DASH_SKY_HOR = (0x35, 0x70, 0xa2)
DASH_GND_HOR = (0x5c, 0x47, 0x2c)     # 地面：地平线附近暖一点，越远越深
DASH_GND_BOT = (0x30, 0x25, 0x16)


def _lerp_rgb(a, b, t):
    """两个颜色之间按 t 插值（0~1），给渐变用"""
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return (int(a[0] + (b[0] - a[0]) * t), int(a[1] + (b[1] - a[1]) * t),
            int(a[2] + (b[2] - a[2]) * t))


def _rgb_hex(rgb):
    return "#%02x%02x%02x" % (min(255, max(0, rgb[0])), min(255, max(0, rgb[1])),
                              min(255, max(0, rgb[2])))


def _hex_rgb(h):
    """'#rrggbb' / '#rgb' → (r, g, b)；算配色过渡用"""
    h = str(h or "").strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    except Exception:
        return (0, 0, 0)

# 姿态模型里的 3D 飞机：dash_aircraft.py 里是低模顶点/面（纯数据），这里逐面算光照颜色
try:
    import dash_aircraft as _air_mod
    DASH_AIR_V = _air_mod.VERTS
    DASH_AIR_F = _air_mod.FACES
    DASH_AIR_M = getattr(_air_mod, "MATS", None)   # 可选：每个面的材质号 0 机身 / 1 翼面 / 2 座舱
except Exception:                       # 模型文件缺失也不影响其它仪表
    DASH_AIR_V, DASH_AIR_F, DASH_AIR_M = (), (), None

# 三种材质的基础色（材质号 → RGB）：逐面按光照算连续色，不再查色阶表，色带更顺
AIR_RGB = ((0xe6, 0xec, 0xf2), (0xa8, 0xc2, 0xda), (0x2f, 0x4a, 0x63))

# 姿态模型的可选抗锯齿：装了 Pillow 就用 3× 超采样渲染再缩回来（边缘没有毛刺、色阶连续）；
# 没装照样能用，退回 Canvas 逐面画三角形，只是边缘略硬。
try:
    from PIL import Image as _PILImage, ImageDraw as _PILDraw
    from PIL import ImageTk as _PILImageTk
    _PIL_AIR = True
except Exception:
    _PIL_AIR = False

try:                                    # 仪表板开源仪表内核（MIT：svg-gauge / liquid-gauge / justgage / arc2）
    import 开源仪表 as _OGG
except Exception:
    _OGG = None


def _air_face_normal(verts, f):
    """Newell 法算单位法向（薄长条四边形也算得稳，三点叉积会退化）"""
    nx = ny = nz = 0.0
    n = len(f)
    for i in range(n):
        a, b = verts[f[i]], verts[f[(i + 1) % n]]
        nx += (a[1] - b[1]) * (a[2] + b[2])
        ny += (a[2] - b[2]) * (a[0] + b[0])
        nz += (a[0] - b[0]) * (a[1] + b[1])
    nl = math.sqrt(nx * nx + ny * ny + nz * nz)
    if nl < 1e-9:
        return (0.0, 0.0, 0.0)
    return (nx / nl, ny / nl, nz / nl)


def _air_handed_volume(verts, faces, idxs, flip):
    """一组面的有向体积：闭合件算下来 > 0 就说明绕向朝外（朝里就整块翻过来）"""
    tot = 0.0
    for fi in idxs:
        f = faces[fi]
        p0 = verts[f[0]]
        for k in range(1, len(f) - 1):
            a, b, c = p0, verts[f[k]], verts[f[k + 1]]
            if flip[fi]:
                b, c = c, b
            tot += (a[0] * (b[1] * c[2] - b[2] * c[1])
                    - a[1] * (b[0] * c[2] - b[2] * c[0])
                    + a[2] * (b[0] * c[1] - b[1] * c[0])) / 6.0
    return tot


def _air_orient(verts, faces, mats=None):
    """统一绕向，并标出每个面「能不能背面剔除」，返回 (面, 法向, 材质号, 可剔除)。

    减面之后的模型不是一个整壳：43 个连通块里有一半是开边薄片（整流罩、天线、
    起落架小件……），这些片没有「里外」之分，剔了就会在某些角度整块消失。
    所以：
      1. 每个连通块各自用「法向远离本块中心」定种子，再沿共边把绕向传开；
      2. 封闭件（每条边正好两个面）再用有向体积兜底，整块反了就整块翻回来；
      3. 只有封闭件允许背面剔除，开边薄片两个面都画（法向朝相机那侧打光）。
    """
    if not verts or not faces:
        return (), (), (), ()
    # 边 → 面
    edge = {}
    for fi, f in enumerate(faces):
        n = len(f)
        for k in range(n):
            a, b = f[k], f[(k + 1) % n]
            key = (a, b) if a < b else (b, a)
            edge.setdefault(key, []).append((fi, 1 if a < b else -1))
    # 面邻接（共一条边就算连着）→ 连通块
    adj = [[] for _ in faces]
    for fs in edge.values():
        for i in range(len(fs)):
            for j in range(i + 1, len(fs)):
                adj[fs[i][0]].append(fs[j][0])
                adj[fs[j][0]].append(fs[i][0])
    comp = [-1] * len(faces)
    comps = []
    for s in range(len(faces)):
        if comp[s] != -1:
            continue
        ci = len(comps)
        comp[s] = ci
        members = [s]
        stack = [s]
        while stack:
            fi = stack.pop()
            for fj in adj[fi]:
                if comp[fj] == -1:
                    comp[fj] = ci
                    members.append(fj)
                    stack.append(fj)
        comps.append(members)
    # 块里有一条边不正好两个面 = 有开口，不能剔背面
    closed = [True] * len(comps)
    for fs in edge.values():
        if len(fs) != 2:
            for fi, _d in fs:
                closed[comp[fi]] = False

    flip = [False] * len(faces)
    for ci, members in enumerate(comps):
        # 本块自己的中心（各块离得远，用整机重心定朝向会错，比如尾轮、翼尖）
        cx = cy = cz = 0.0
        cnt = 0
        for fi in members:
            for vi in faces[fi]:
                v = verts[vi]
                cx += v[0]
                cy += v[1]
                cz += v[2]
                cnt += 1
        cx /= cnt
        cy /= cnt
        cz /= cnt
        seed, best = members[0], -1.0
        for fi in members:
            d = 0.0
            for vi in faces[fi]:
                v = verts[vi]
                d = max(d, (v[0] - cx) ** 2 + (v[1] - cy) ** 2 + (v[2] - cz) ** 2)
            if d > best:
                best, seed = d, fi
        n0 = _air_face_normal(verts, faces[seed])
        c0 = [sum(verts[i][k] for i in faces[seed]) / len(faces[seed])
              for k in range(3)]
        flip[seed] = (n0[0] * (c0[0] - cx) + n0[1] * (c0[1] - cy)
                      + n0[2] * (c0[2] - cz)) < 0
        done = {seed}
        stack = [seed]
        while stack:
            fi = stack.pop()
            f = faces[fi]
            n = len(f)
            for k in range(n):
                a, b = f[k], f[(k + 1) % n]
                key = (a, b) if a < b else (b, a)
                for fj, d in edge.get(key, ()):
                    if fj in done:
                        continue
                    d_me = 1 if a < b else -1
                    if flip[fi]:
                        d_me = -d_me
                    flip[fj] = (d_me == d)      # 同一条边两边方向相同 → 邻居也得翻
                    done.add(fj)
                    stack.append(fj)
        # 封闭件：绕向传下来之后整块体积为正才算朝外，为负就整块翻
        if closed[ci] and _air_handed_volume(verts, faces, members, flip) < 0.0:
            for fi in members:
                flip[fi] = not flip[fi]

    out_f, out_n, flat, cull = [], [], [], []
    for i, f in enumerate(faces):
        f2 = tuple(reversed(f)) if flip[i] else tuple(f)
        nn = _air_face_normal(verts, f2)
        out_f.append(f2)
        out_n.append(nn)
        # 材质号 2 = 座舱/桨叶/轮胎这种「指定深色」；0 = 机身，顺便把近水平面判成 1（机翼用淡蓝）
        mt = mats[i] if mats else 0
        flat.append(mt if mt else (1 if abs(nn[1]) > 0.55 else 0))
        cull.append(closed[comp[i]])
    return out_f, out_n, flat, cull


AIR_FACES, AIR_NORMALS, AIR_FLAT, AIR_CULL = _air_orient(DASH_AIR_V, DASH_AIR_F, DASH_AIR_M)

# 3D 飞机涂装：以前三种灰白基础色只靠明暗区分，整机看着像纯色石膏模；
# 现在按面在模型里的位置分块上色，逐面光照只压暗/提亮这块颜色，色相始终保留。
# 坐标：+X 机头、+Y 机背、+Z 右翼，最长边归一化到 1（Z 为 ±0.5）。
AIR_LIVERY = {
    "body":  (0xf2, 0xf4, 0xf6),   # 机身：象牙白
    "red":   (0xd8, 0x4a, 0x3e),   # 机头整流罩 / 尾翼 / 腰线：朱红
    "wing":  (0x9e, 0xc4, 0xe8),   # 机翼与平尾上表面：淡钢蓝
    "gold":  (0xf2, 0xb8, 0x46),   # 翼尖 / 前缘：琥珀黄
    "glass": (0x2b, 0x4a, 0x6b),   # 座舱玻璃
    "dark":  (0x3a, 0x42, 0x4e),   # 桨叶 / 轮胎 / 起落架
    "belly": (0xb9, 0xc4, 0xcf),   # 机腹
}


def _air_livery_colors(verts, faces, normals, flats):
    """按面中心坐标 + 法向 + 材质号，给每个面预分一块涂装色（只在导入时算一次）。"""
    P = AIR_LIVERY
    out = []
    for k, f in enumerate(faces):
        c = [sum(verts[i][j] for i in f) / len(f) for j in range(3)]
        x, y, z = c
        az = abs(z)
        n = normals[k]
        m = flats[k]
        if x > 0.352 and az < 0.10:                       # 机头最前：桨毂 / 桨叶
            col = P["dark"]
        elif m == 2 and y < -0.082 and az < 0.075:         # 机腹下方：起落架 / 轮胎
            col = P["dark"]
        elif m == 2 and y > 0.052 and -0.14 < x < 0.18 and az < 0.062:
            col = P["glass"]                              # 座舱玻璃
        elif x < -0.255:                                   # 垂尾 / 平尾
            col = P["red"]
        elif x > 0.245 and az < 0.10:                      # 机头整流罩
            col = P["red"]
        elif az > 0.415:                                   # 翼尖色块
            col = P["gold"]
        elif az < 0.082 and -0.034 < y < 0.012:            # 机身腰线
            col = P["red"]
        elif abs(n[1]) > 0.55 and az > 0.085:              # 机翼 / 平尾上表面
            col = P["wing"]
        elif y < -0.035 and az < 0.10:                     # 机腹
            col = P["belly"]
        else:
            col = P["body"]
        out.append(col)
    return tuple(out)


AIR_BASE = _air_livery_colors(DASH_AIR_V, AIR_FACES, AIR_NORMALS, AIR_FLAT)


def _clip_rect(pts, x0, y0, x1, y1):
    """把多边形裁进方框（Sutherland–Hodgman）：模型转起来时翼尖不会画到隔壁仪表上"""
    for axis, lim, keep_low in ((0, x0, True), (0, x1, False), (1, y0, True), (1, y1, False)):
        if not pts:
            return pts
        out = []
        n = len(pts)
        for i in range(n):
            a, b = pts[i], pts[(i + 1) % n]
            ia = (a[axis] >= lim) if keep_low else (a[axis] <= lim)
            ib = (b[axis] >= lim) if keep_low else (b[axis] <= lim)
            if ia:
                out.append(a)
            if ia != ib:
                t = (lim - a[axis]) / (b[axis] - a[axis])
                out.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
        pts = out
    return pts
IID_PREFIX = {"udp": "u", "tcpc": "c", "tcps": "s", "mb": "m", "mt": "t", "can": "a",
              "ind": "i", "ua": "p"}   # 表格行号前缀，避免各页撞号
# 解析结果表的默认列宽：拖表头分隔线可改，右键表头恢复成这一套
DEFAULT_PARSE_COLS = {"proto": 150, "idx": 40, "name": 240, "unit": 80, "value": 170}
# 多久没收到报文就把该路数值退回「—」（没数据就别留着旧值冒充实时值）
STALE_UDP_S = 5.0        # UDP：设备可能几秒才发一帧，给宽一点
STALE_MB_S = 2.5         # Modbus RTU / TCP：轮询周期短，超过 3 个周期没结果就算断了


def _ui_text(parent, text, fg=None, font=None, **kw):
    """卡片里的说明文字：默认 9 号灰色"""
    return tk.Label(parent, text=text, bg=PANEL, fg=fg or SUBTEXT,
                    font=font or SMALL, **kw)


def _ui_field(parent, label, make, gap=(0, 12)):
    """一排小格子：标签在上、控件在下（顶栏参数区用）"""
    box = tk.Frame(parent, bg=PANEL)
    box.pack(side="left", padx=gap)
    _ui_text(box, label).pack(anchor="w")
    w = make(box)
    w.pack(anchor="w", pady=(2, 0))
    return w


def _ui_stack(parent, label, make, gap=(0, 6)):
    """左栏卡片：标签一行、控件占满整行"""
    box = tk.Frame(parent, bg=PANEL)
    box.pack(fill="x", pady=gap)
    _ui_text(box, label).pack(anchor="w", pady=(0, 3))
    w = make(box)
    w.pack(fill="x")
    return w


def _ui_hr(parent, pad=(0, 8)):
    """卡片内部的细分隔线"""
    tk.Frame(parent, bg=BORDER, height=1).pack(fill="x", pady=pad)


def _ui_empty(parent, text):
    """空表格上的占位提示（有数据时由 _ui_empty_sync 收起来）"""
    lab = tk.Label(parent, text=text, bg=PANEL, fg="#5b6b7b", font=SMALL)
    lab.place(relx=0.5, rely=0.42, anchor="center")
    return lab


def _ui_empty_sync(tree, lab):
    """表里有行就藏占位提示，没有就摆出来"""
    if lab is None or tree is None:
        return
    try:
        empty = not tree.get_children()
    except Exception:
        return
    if empty:
        lab.place(relx=0.5, rely=0.42, anchor="center")
    else:
        lab.place_forget()


def _ipconfig_text():
    """跑一次 ipconfig 并按中文 / 英文码页解码成文本（拿不到就返回空串）"""
    try:
        flags = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW
        raw = subprocess.run(["ipconfig"], capture_output=True, timeout=8,
                             creationflags=flags).stdout
    except Exception:
        return ""
    for enc in ("mbcs", "utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "ignore")


# 网卡标题行：「以太网适配器 以太网 2:」/「Ethernet adapter Ethernet 2:」
_ADAPTER_PREFIX = re.compile(
    r"^\s*(?:(?:以太网|无线局域网|未知|隧道|PPP)\s*适配器|"
    r"(?:Ethernet|Wireless LAN|Unknown|Tunnel|PPP)\s+adapter)\s*", re.I)


def local_ipv4_adapters():
    """{IP: 网卡名}：一块网卡挂几个地址都会各占一条（虚拟网卡也算）

    网卡名只留设备名（去掉「以太网适配器」这类前缀），认不出就留空串。
    """
    text = _ipconfig_text()
    out = {}
    name = ""
    for line in text.splitlines():
        if not line.strip():
            continue
        # 网卡标题：顶格、以冒号结尾、不含 IP
        if not line[:1].isspace() and line.rstrip().endswith(":") and \
                not re.search(r"\d{1,3}(?:\.\d{1,3}){3}", line):
            name = _ADAPTER_PREFIX.sub("", line.rstrip().rstrip(":")).strip()
            continue
        m = re.search(r"(?:IPv4|IP Address)[^\d]*"
                      r"([0-9]{1,3}(?:\.[0-9]{1,3}){3})", line, re.I)
        if not m:
            continue
        ip = m.group(1)
        if ip.startswith("169.254."):          # 自动私有地址没意义
            continue
        out.setdefault(ip, name)
    return out


def local_ipv4_list(include_loopback=True):
    """枚举本机当前所有 IPv4 地址（有线/无线/虚拟网卡都算），按网卡顺序返回"""
    ips = list(local_ipv4_adapters().keys())
    if not ips:                                     # 兜底：走主机名解析
        def add(ip):
            ip = (ip or "").strip()
            if ip and not ip.startswith("169.254.") and ip not in ips:
                ips.append(ip)
        try:
            for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
                add(ip)
        except Exception:
            pass
        try:                                        # 再兜底：连一下外网看出口地址
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 53))
                add(s.getsockname()[0])
        except Exception:
            pass
    if include_loopback and "127.0.0.1" not in ips:
        ips.append("127.0.0.1")
    return ips


# ---------- 数据转发：把解析结果勾几项，按周期 UDP / TCP 发给别人 ----------
FWD_TARGETS = (("sub", "子软件"), ("raw", "其他软件"))
FWD_TARGET_LABEL = dict(FWD_TARGETS)
FWD_PROTOS = ("UDP", "TCP")
# 默认：发子软件、UDP、本机 6100、500ms 一帧、还没勾数据
FWD_DEF = {"on": False, "target": "sub", "proto": "UDP",
           "ip": "127.0.0.1", "port": "6100", "ms": "500", "items": []}


def fwd_payload(target, pairs):
    """拼一帧要发出去的内容（bytes），没东西可发就返回 None

    pairs：[(名称, 当前值)]，顺序 ＝ 用户勾选的顺序
      · 子软件：逐行「名称=值」，每行 \\r\\n（子软件靠名称归位，名称也是自定义名的依据）
      · 其他软件：只发值，逗号隔开，末尾回车（\\r\\n），别人按行 + 逗号就能切
    值里的「—」＝这一路还没数据，按空串发，别把占位符当数值丢给对面。
    """
    def _clean(v):
        s = str(v if v is not None else "").strip()
        return "" if s in ("", "—", "-", "None", "nan") else s

    clean = [(str(nm), _clean(v)) for nm, v in (pairs or [])]
    if not clean:
        return None
    if target == "raw":
        if not any(v for _, v in clean):
            return None
        return (",".join(v for _, v in clean) + "\r\n").encode("utf-8")
    return ("\r\n".join("%s=%s" % (nm, v) for nm, v in clean) + "\r\n").encode("utf-8")

DEFAULT_CFG = {
    "bind_addr": "0.0.0.0",
    "listen_port": "8000",
    "target_ip": "127.0.0.1",
    "target_port": "9000",
    "head": "68",
    "head_hex": True,
    "tail": "0D 0A",
    "tail_hex": True,
    "sep": ",",
    "sep_hex": False,
    "drop_head_chars": "0",
    "names": "",
    "units": "",
    "scales": "",
    "send_hex": False,
    "ui_ms": 500,
    "hist_max": MAX_HISTORY,
    "gps_clock": 1,         # NMEA 里有 UTC 日期+时间就自动校时（1 开 0 关）
    "stream_fmt": "HEX",
    "ip_modes": [],
    "rec_enable": True,
    "rec_path": "",
    "rec_iv": 0,
    "chip_order": list(CHIP_ORDER),
    # ---- Modbus RTU ----
    "comm": "UDP",
    "com": "COM9",
    "baud": "9600",
    "bytesize": "8",
    "parity": "无 (N)",
    "stopbits": "1",
    "slave": "1",
    "mb_func": "03 保持寄存器",
    "mb_start": "0",
    "mb_count": "8",
    "mb_kind": "u16",
    "mb_scale": "1",
    "mb_bias": "0",
    "mb_poll": "200",
    "mb_names": "",
    # ---- 端口配置：可以同时开好几个串口（每个口一套解析方式）----
    "serial_ports": [],
    # ---- Modbus TCP ----
    "tcp_ip": "192.168.1.10",
    "tcp_port": "502",
    # ---- 页面（五个页面：udp / tcpc / tcps / mb / mt）----
    "page": "udp",
    # ---- 报文解析：三页各自的规则 / 字段名 / 数据定义（切页面时整份换手）----
    "chan_cfg": {},
    "tcpc_ip": "127.0.0.1",
    "tcpc_port": "9000",
    "tcpc_lport": "",
    "tcpc_auto": True,
    "tcps_bind": "0.0.0.0",
    "tcps_port": "8000",
    # ---- 数据转发（解析结果勾几项发出去）：on/target/proto/ip/port/ms/items ----
    "forward": dict(FWD_DEF, items=[]),
}

# 报文三页的规则默认值（每页各存一份）
DEFAULT_CHAN_CFG = {"head": "68", "head_hex": True, "tail": "0D 0A", "tail_hex": True,
                    "sep": ",", "sep_hex": False, "drop": "0",
                    "names": "", "units": "", "scales": "",
                    "use_defs": False, "defs_and_rule": False,
                    "ip_modes": [], "defs": []}

# 一个 IP 能用的解析方式：以后加协议就往这张表里加一行（key, 全名, 短名, 用到规则栏, 用到定义栏）
# 勾选框那一排已经不写死了，设置窗按这张表列出来、按表里顺序解析
PARSE_KINDS = (
    ("nmea", "NMEA 语句解析", "NMEA", False, False),
    ("rf", "瑞芬罗盘（DCM260）", "罗盘", False, False),
    ("rule", "按报文规则切字段", "规则", True, False),
    ("defs", "按数据定义逐项取值", "定义", False, True),
)
PARSE_KEYS = tuple(x[0] for x in PARSE_KINDS)

# ---------- Modbus RTU 协议小工具 ----------
MB_KINDS = {"u16": 1, "i16": 1, "u32": 2, "i32": 2, "f32": 2}
# 32 位类型（u32 / i32 / f32）占 2 个寄存器，4 个字节怎么排：
# ABCD 高字在前（默认）/ CDAB 字交换 / BADC 字内字节对调 / DCBA 整个倒过来
MB_ORDERS = ("ABCD", "CDAB", "BADC", "DCBA")
MB_ORDER_HINT = {"ABCD": "高字在前", "CDAB": "字交换（低字在前）",
                 "BADC": "字内字节对调", "DCBA": "四字节倒序"}
# 16 位类型只有 1 个字：BADC / DCBA = 把这一字的两个字节对调（低字节在前），ABCD / CDAB 原样
MB_ORDER_HINT16 = {"ABCD": "原样（高字节在前）", "CDAB": "原样（一个字的字序没法换）",
                   "BADC": "高低字节对调（低字节在前）", "DCBA": "高低字节对调（低字节在前）"}

# 一条 Modbus 轮询项（左栏表格的一行）
REC_DIR_NAME = "记录"          # 记录根文件夹（默认在 软件目录\config 下，每路一个文件一直写）
REC_FILE_STEM = "数据记录"      # 每路一个文件一直写：数据记录_UDP.csv / _TCP客户端.csv / _RTU.csv…

DEFAULT_MB_ITEM = {"frame": "01 03 00 00 00 08", "kind": "u16", "scale": "1",
                   "bias": "0", "order": "ABCD", "names": "", "units": "",
                   "poll": "200", "on": True, "ch": "both"}
# 一条报文发往哪一路：both=两路都发，rtu=只 RTU，tcp=只 TCP
MB_CHOICES = (("both", "两路都发"), ("rtu", "只 Serial Port"), ("tcp", "只 Modbus TCP"))
MB_CH_LABEL = {"both": "R+T", "rtu": "R", "tcp": "T"}
MB_FUNCS = ("03 保持寄存器", "04 输入寄存器")
# 能拆成数据项的读功能码：01 读线圈 / 02 读离散输入 / 03 保持寄存器 / 04 输入寄存器
MB_READ_FUNCS = (1, 2, 3, 4)
MB_REG_FUNCS = (3, 4)
MB_PARITIES = ("无 (N)", "偶 (E)", "奇 (O)", "标记 (M)", "空格 (S)")


def mb_crc16(data):
    """Modbus RTU 的 CRC16（多项式 0xA001，初值 0xFFFF）"""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc


def mb_request(slave, func, start, count):
    """构造读寄存器请求帧（含 CRC）"""
    body = bytes([slave & 0xFF, func & 0xFF,
                  (start >> 8) & 0xFF, start & 0xFF,
                  (count >> 8) & 0xFF, count & 0xFF])
    crc = mb_crc16(body)
    return body + bytes([crc & 0xFF, (crc >> 8) & 0xFF])


def mb_registers(resp, slave, func, count):
    """校验响应帧并取出寄存器原始值列表；任何异常都抛 ValueError"""
    if not resp:
        raise ValueError("从站无响应（超时）")
    if len(resp) < 5:
        raise ValueError("响应帧太短：%d 字节" % len(resp))
    if resp[0] != slave:
        raise ValueError("从站地址不匹配（收到 %d）" % resp[0])
    if resp[1] == (func | 0x80):
        raise ValueError("从站返回异常码 %d" % resp[2])
    if resp[1] != func:
        raise ValueError("功能码不匹配（收到 %d）" % resp[1])
    n = resp[2]
    if len(resp) < 3 + n + 2:
        raise ValueError("数据区比声明的短（声明 %d 字节）" % n)
    crc = mb_crc16(resp[:3 + n])
    if resp[3 + n] != (crc & 0xFF) or resp[4 + n] != ((crc >> 8) & 0xFF):
        raise ValueError("CRC 校验失败")
    regs = [((resp[3 + 2 * i] << 8) | resp[4 + 2 * i]) for i in range(n // 2)]
    if len(regs) < count:
        raise ValueError("寄存器数量不足：要 %d，收到 %d" % (count, len(regs)))
    return regs[:count]


def mb_rtu_raw(body):
    """无条件补 CRC 的整帧（写线圈 05 的报文正好 6 字节，不能被 mb_frame_rtu 误判成「已带 CRC」）"""
    crc = mb_crc16(body)
    return body + bytes([crc & 0xFF, (crc >> 8) & 0xFF])


# ---------- Modbus ASCII：同一套 PDU，换个「:%02X…LRC + CRLF」的封装 ----------
def mb_ascii_lrc(data):
    """MODBUS ASCII 的 LRC：所有字节按位加，取反加一"""
    s = 0
    for b in data:
        s = (s + (b & 0xFF)) & 0xFF
    return ((0x100 - s) & 0xFF)


def mb_frame_ascii(body):
    """PDU（从站 功能码 参数…）→ ASCII 整帧：':' + 十六进制 + LRC + CRLF"""
    body = bytes(body)
    return (":" + body.hex().upper() + "%02X" % mb_ascii_lrc(body) + "\r\n").encode("ascii")


def mb_ascii_body(text):
    """ASCII 帧（:…CRLF，中间可能有换行 / 空格）→ 去掉帧头帧尾的字节串（含末尾 LRC）
    LRC 不对、不是十六进制、没有帧头，都抛 ValueError"""
    b = bytes(text or b"")
    if not b:
        raise ValueError("从站无响应（超时）")
    i = b.find(b":")
    if i < 0:
        raise ValueError("没找到帧头「:」")
    seg = b[i + 1:]
    for cut in (b"\r", b"\n"):           # 掐到第一个换行为止
        j = seg.find(cut)
        if j >= 0:
            seg = seg[:j]
    seg = b"".join(seg.split())          # 去掉换行 / 空格（有的设备会折行）
    if len(seg) % 2:
        raise ValueError("十六进制长度是奇数")
    try:
        data = bytes.fromhex(seg.decode("ascii"))
    except Exception:
        raise ValueError("帧里不是十六进制字符")
    if len(data) < 3:
        raise ValueError("帧太短（%d 字节）" % len(data))
    if (sum(data) & 0xFF) != 0:
        raise ValueError("LRC 校验失败")
    return data


def _ascii_head(data, slave, func):
    """ASCII 帧的公共检查 → 数据字节数 n（data 里已经把 LRC 算进去了）"""
    if data[0] != slave:
        raise ValueError("从站地址不匹配（收到 %d）" % data[0])
    if data[1] == (func | 0x80):
        raise ValueError("从站返回异常码 %d" % data[2])
    if data[1] != func:
        raise ValueError("功能码不匹配（收到 %d）" % data[1])
    n = data[2]
    if len(data) < 3 + n + 1:            # 3 + 数据 + LRC
        raise ValueError("数据区比声明的短（声明 %d 字节）" % n)
    return n


def mb_ascii_registers(text, slave, func, count):
    """ASCII 响应 → 寄存器原始值列表（读 03 / 04 用）"""
    data = mb_ascii_body(text)
    n = _ascii_head(data, slave, func)
    regs = [((data[3 + 2 * i] << 8) | data[4 + 2 * i]) for i in range(n // 2)]
    if len(regs) < count:
        raise ValueError("寄存器数量不足：要 %d，收到 %d" % (count, len(regs)))
    return regs[:count]


def mb_ascii_bits(text, slave, func, count):
    """ASCII 响应 → 0/1 列表（读 01 / 02 用）"""
    data = mb_ascii_body(text)
    n = _ascii_head(data, slave, func)
    out = []
    for byte in data[3:3 + n]:
        for k in range(8):
            out.append((byte >> k) & 1)
    if len(out) < count:
        raise ValueError("线圈数量不足：要 %d，收到 %d" % (count, len(out)))
    return out[:count]


def mb_bits(resp, slave, func, count):
    """读线圈/离散输入的响应 → 0/1 列表（每 8 个点一个字节，低位在前）"""
    if not resp:
        raise ValueError("从站无响应（超时）")
    if len(resp) < 5:
        raise ValueError("响应帧太短：%d 字节" % len(resp))
    if resp[0] != slave:
        raise ValueError("从站地址不匹配（收到 %d）" % resp[0])
    if resp[1] == (func | 0x80):
        raise ValueError("从站返回异常码 %d" % resp[2])
    if resp[1] != func:
        raise ValueError("功能码不匹配（收到 %d）" % resp[1])
    n = resp[2]
    if len(resp) < 3 + n + 2:
        raise ValueError("数据区比声明的短（声明 %d 字节）" % n)
    crc = mb_crc16(resp[:3 + n])
    if resp[3 + n] != (crc & 0xFF) or resp[4 + n] != ((crc >> 8) & 0xFF):
        raise ValueError("CRC 校验失败")
    out = []
    for byte in resp[3:3 + n]:
        for k in range(8):
            out.append((byte >> k) & 1)
    if len(out) < count:
        raise ValueError("线圈数量不足：要 %d，收到 %d" % (count, len(out)))
    return out[:count]


def mb_write_body(kind, slave, addr, values):
    """写命令的 PDU（从站 + 功能码 + 参数，不含 CRC）→ (body, 期望响应字节数, 功能码)
    kind: coil 线圈 / reg 保持寄存器；values 是 0/1 列表或整数列表"""
    slave = int(slave) & 0xFF
    addr = int(addr) & 0xFFFF
    vals = list(values)
    if kind == "coil":
        if len(vals) == 1:                      # 05 写单个线圈
            on = 0xFF00 if int(vals[0]) else 0x0000
            body = bytes([slave, 0x05, addr >> 8 & 0xFF, addr & 0xFF,
                          on >> 8 & 0xFF, on & 0xFF])
            return body, 8, 0x05
        n = len(vals)                           # 0F 写多个线圈
        nbyte = (n + 7) // 8
        data = bytearray(nbyte)
        for i, b in enumerate(vals):
            if int(b):
                data[i // 8] |= 1 << (i % 8)
        body = bytes([slave, 0x0F, addr >> 8 & 0xFF, addr & 0xFF,
                      n >> 8 & 0xFF, n & 0xFF, nbyte]) + bytes(data)
        return body, 8, 0x0F
    words = [int(v) & 0xFFFF for v in vals]
    if len(words) == 1:                         # 06 写单个寄存器
        v = words[0]
        body = bytes([slave, 0x06, addr >> 8 & 0xFF, addr & 0xFF, v >> 8 & 0xFF, v & 0xFF])
        return body, 8, 0x06
    n = len(words)                              # 10 写多个寄存器
    body = bytes([slave, 0x10, addr >> 8 & 0xFF, addr & 0xFF,
                  n >> 8 & 0xFF, n & 0xFF, (n * 2) & 0xFF])
    body += b"".join(bytes([w >> 8 & 0xFF, w & 0xFF]) for w in words)
    return body, 8, 0x10


def mb_read_body(kind, slave, addr, count):
    """读命令的 PDU → (body, 期望响应字节数, 功能码)"""
    slave = int(slave) & 0xFF
    addr = int(addr) & 0xFFFF
    count = max(1, int(count))
    func = 0x01 if kind == "coil" else 0x03
    body = bytes([slave, func, addr >> 8 & 0xFF, addr & 0xFF,
                  count >> 8 & 0xFF, count & 0xFF])
    nbyte = (count + 7) // 8 if kind == "coil" else count * 2
    return body, 5 + nbyte, func


def mb_check_ack(resp, slave, func):
    """写命令的响应就是原帧回显：核对从站、功能码，异常帧报异常码"""
    if not resp:
        raise ValueError("从站无响应（超时，没收到回显）")
    if len(resp) < 8:
        raise ValueError("响应帧太短：%d 字节" % len(resp))
    if resp[0] != slave:
        raise ValueError("从站地址不匹配（收到 %d）" % resp[0])
    if resp[1] == (func | 0x80):
        raise ValueError("从站返回异常码 %d" % resp[2])
    if resp[1] != func:
        raise ValueError("功能码不匹配（收到 %d）" % resp[1])
    return True


def mb_tcp_check_ack(resp, trans_id, unit, func):
    """Modbus TCP 的写响应校验（MBAP + PDU）"""
    if not resp:
        raise ValueError("从站无响应（超时）")
    if len(resp) < 9:
        raise ValueError("响应帧太短：%d 字节" % len(resp))
    tid, pid, _length = struct.unpack(">HHH", resp[0:6])
    if tid != (trans_id & 0xFFFF):
        raise ValueError("事务号不匹配（发 %d 收 %d）" % (trans_id, tid))
    if pid != 0:
        raise ValueError("协议标识不为 0（收到 %d）" % pid)
    if resp[6] != (unit & 0xFF):
        raise ValueError("单元号不匹配（收到 %d）" % resp[6])
    if resp[7] == (func | 0x80):
        raise ValueError("从站返回异常码 %d" % resp[8])
    if resp[7] != func:
        raise ValueError("功能码不匹配（收到 %d）" % resp[7])
    return True


def mb_tcp_bits(resp, trans_id, unit, func, count):
    """Modbus TCP 读线圈响应 → 0/1 列表"""
    mb_tcp_check_ack(resp, trans_id, unit, func)
    n = resp[8]
    if len(resp) < 9 + n:
        raise ValueError("数据区比声明的短（声明 %d 字节）" % n)
    out = []
    for byte in resp[9:9 + n]:
        for k in range(8):
            out.append((byte >> k) & 1)
    if len(out) < count:
        raise ValueError("线圈数量不足：要 %d，收到 %d" % (count, len(out)))
    return out[:count]


def mb_tcp_request(trans_id, unit, func, start, count):
    """构造 Modbus TCP 读寄存器请求（MBAP 头 7 字节 + PDU，不带 CRC）"""
    pdu = bytes([func & 0xFF,
                 (start >> 8) & 0xFF, start & 0xFF,
                 (count >> 8) & 0xFF, count & 0xFF])
    mbap = struct.pack(">HHHB", trans_id & 0xFFFF, 0, len(pdu) + 1, unit & 0xFF)
    return mbap + pdu


def mb_tcp_frame(trans_id, unit, body):
    """把「从站地址 + 功能码 + 参数」的报文套上 MBAP 头（单元号默认取报文首字节）"""
    u = (unit if unit is not None else body[0]) & 0xFF
    rest = body[1:]                       # 功能码 + 参数
    mbap = struct.pack(">HHHB", trans_id & 0xFFFF, 0, len(rest) + 1, u)
    return mbap + rest


def mb_frame_text_to_bytes(text):
    """把界面上填的十六进制报文变成字节；空格、逗号、0x、换行都容忍"""
    s = (text or "").replace("，", ",").replace(",", " ").replace("0x", " ").replace("0X", " ")
    s = s.replace("\n", " ").replace("\t", " ").replace("\r", " ")
    hexs = " ".join(s.split())          # 保留空格分段，好按段检查位数
    if not hexs:
        raise ValueError("报文是空的")
    for tok in hexs.split():
        if len(tok) % 2:
            raise ValueError("「%s」是奇数位（%d 位），每个字节要两位，如 01 03 00 00 00 04"
                             % (tok, len(tok)))
    clean = hexs.replace(" ", "")
    if len(clean) % 2:
        raise ValueError("十六进制位数是奇数（%d 位），每字节要两位" % len(clean))
    try:
        return bytes.fromhex(clean)
    except ValueError:
        raise ValueError("报文里有非十六进制字符：%s" % hexs)


def mb_frame_fields(body):
    """从「从站地址 + 功能码 + 参数」报文中取出从站/功能码/起始地址/数量；解析不了抛 ValueError"""
    if len(body) < 6:
        raise ValueError("报文至少 6 字节：从站地址 + 功能码 + 起始地址(2) + 数量(2)，当前 %d 字节"
                         % len(body))
    slave, func = body[0], body[1]
    start = (body[2] << 8) | body[3]
    num = (body[4] << 8) | body[5]
    if not 1 <= slave <= 247:
        raise ValueError("报文首字节是从站地址，范围 1~247（当前 %d）" % slave)
    return {"slave": slave, "func": func, "start": start, "num": num}


def mb_frame_rtu(body):
    """RTU 整帧：报文本身没带 CRC 就补上，已经带了（末两字节正好是 CRC）就原样用"""
    if len(body) > 6:
        crc = mb_crc16(body[:-2])
        if body[-2] == (crc & 0xFF) and body[-1] == ((crc >> 8) & 0xFF):
            return body
    crc = mb_crc16(body)
    return body + bytes([crc & 0xFF, (crc >> 8) & 0xFF])


def mb_tcp_registers(resp, trans_id, unit, func, count):
    """校验 Modbus TCP 响应并取出寄存器原始值；任何异常都抛 ValueError"""
    if not resp:
        raise ValueError("从站无响应（超时）")
    if len(resp) < 9:
        raise ValueError("响应帧太短：%d 字节" % len(resp))
    tid, pid, length = struct.unpack(">HHH", resp[0:6])
    if tid != (trans_id & 0xFFFF):
        raise ValueError("事务号不匹配（发 %d 收 %d）" % (trans_id, tid))
    if pid != 0:
        raise ValueError("协议标识不为 0（收到 %d）" % pid)
    if resp[6] != (unit & 0xFF):
        raise ValueError("单元号不匹配（收到 %d）" % resp[6])
    if resp[7] == (func | 0x80):
        raise ValueError("从站返回异常码 %d" % resp[8])
    if resp[7] != func:
        raise ValueError("功能码不匹配（收到 %d）" % resp[7])
    bc = resp[8]
    if len(resp) < 9 + bc:
        raise ValueError("数据区比声明的短（声明 %d 字节）" % bc)
    regs = [((resp[9 + 2 * i] << 8) | resp[10 + 2 * i]) for i in range(bc // 2)]
    if len(regs) < count:
        raise ValueError("寄存器数量不足：要 %d，收到 %d" % (count, len(regs)))
    return regs[:count]


def mb_decode(kind, regs, scale=1.0, bias=0.0, order="ABCD"):
    """按数据类型把寄存器列表转成物理量列表

    order 说的是字节怎么排：
    ABCD = 高字在前（默认，Modbus 常见的标准顺序）
    CDAB = 字交换（低字在前，很多仪表 / 变频器是这种）
    BADC = 每个字里两个字节对调
    DCBA = 四个字节整个倒过来
    32 位类型（u32 / i32 / f32）占 2 个寄存器，4 个字节按上面四种排；
    16 位类型（u16 / i16）只有 1 个字：BADC / DCBA 把这一字的两个字节对调（低字节在前），
    ABCD / CDAB 原样（一个字节的字没有字序可换）。
    """
    words = MB_KINDS.get(kind, 1)
    order = str(order or "ABCD").strip().upper()
    if order not in MB_ORDERS:
        order = "ABCD"
    out = []
    pos = 0
    while pos + words <= len(regs):
        chunk = regs[pos:pos + words]
        if kind in ("u16", "i16"):
            v = chunk[0] & 0xFFFF
            if order in ("BADC", "DCBA"):               # 16 位：两个字节对调（低字节在前）
                v = ((v & 0xFF) << 8) | (v >> 8)
            if kind == "i16" and v >= 0x8000:
                v -= 0x10000
        elif kind in ("u32", "i32", "f32"):
            hi, lo = chunk[0] & 0xFFFF, chunk[1] & 0xFFFF
            b = [(hi >> 8) & 0xFF, hi & 0xFF, (lo >> 8) & 0xFF, lo & 0xFF]   # ABCD
            if order == "CDAB":
                b = [b[2], b[3], b[0], b[1]]
            elif order == "BADC":
                b = [b[1], b[0], b[3], b[2]]
            elif order == "DCBA":
                b = [b[3], b[2], b[1], b[0]]
            raw32 = (b[0] << 24) | (b[1] << 16) | (b[2] << 8) | b[3]
            if kind == "u32":
                v = raw32
            elif kind == "i32":
                v = raw32 - 0x100000000 if raw32 >= 0x80000000 else raw32
            else:
                try:
                    v = struct.unpack(">f", bytes(b))[0]
                except Exception:
                    v = 0.0
                if v != v or abs(v) == float("inf"):
                    v = 0.0
        else:
            v = chunk[0]
        out.append(v * scale + bias)
        pos += words
    return out



# 表格页的「面板 key → 标签名」：悬浮窗开着时这颗标签也一起藏起来
PANEL_TAB = {"stream": "报文流", "parse": "解析结果", "alarm": "报警", "defs": "数据定义"}


def ckbutton(*args, **kwargs):
    """统一给勾选框套上自绘「勾号」样式（Tk 默认主题画的是叉号）"""
    kwargs.setdefault("style", "CK.TCheckbutton")
    return ttk.Checkbutton(*args, **kwargs)


_CK_KEEP = []          # 勾选框贴图（样式元素引用的是 Tk 图片名，得在进程里留活口）


class TabHost(tk.Frame):
    """极简标签容器：接口和 ttk.Notebook 的常用那几样一致（add/select/index/tab），
    但标签条由界面自己画，省得系统那排标签在深色底上留白边。"""

    def __init__(self, master, **kw):
        kw.setdefault("bg", BG)
        super().__init__(master, **kw)
        self._pages = []            # [页面, 标题, 状态]
        self._cur = -1

    def add(self, frame, text=""):
        frame.pack_forget()
        self._pages.append([frame, text, "normal"])
        if self._cur < 0:
            self.select(0)
        return frame

    def tabs(self):
        return [p[0]._w for p in self._pages]

    def _idx(self, key):
        if isinstance(key, bool):
            return -1
        if isinstance(key, int):
            return key if 0 <= key < len(self._pages) else -1
        if isinstance(key, str):
            if key in ("current", "end"):
                return self._cur
            for i, p in enumerate(self._pages):
                if p[0]._w == key or str(p[0]) == key:
                    return i
            try:
                return int(key)
            except Exception:
                return -1
        for i, p in enumerate(self._pages):
            if p[0] is key:
                return i
        return -1

    def select(self, key=None):
        if key is None:                         # 和 ttk.Notebook 一样：不传就返回当前页
            return self._pages[self._cur][0]._w if self._cur >= 0 else None
        i = self._idx(key)
        if i < 0:
            return None
        if self._pages[i][2] == "hidden":       # 隐藏的页不许切过去
            return self._pages[self._cur][0]._w if self._cur >= 0 else None
        for j, p in enumerate(self._pages):
            if j != i:
                p[0].pack_forget()
        self._pages[i][0].pack(fill="both", expand=True)
        self._cur = i
        try:
            self.event_generate("<<NotebookTabChanged>>", when="tail")
        except Exception:
            pass
        return self._pages[i][0]._w

    def index(self, key):
        i = self._idx(key)
        if i < 0:
            raise tk.TclError("bad tab index")
        return i

    def tab(self, key, option=None, **kw):
        i = self._idx(key)
        if i < 0:
            raise tk.TclError("bad tab")
        page = self._pages[i]
        if option is None and not kw:
            return page[2]
        if option is None:                  # 兼容 ttk.Notebook 的 tab(w, state="hidden")
            option = "state" if "state" in kw else ("text" if "text" in kw else None)
        if option == "state":
            if "state" in kw:
                page[2] = str(kw["state"])
                if page[2] == "hidden" and self._cur == i:
                    for j, p in enumerate(self._pages):
                        if j != i and p[2] != "hidden":
                            self.select(j)
                            break
                elif page[2] != "hidden" and self._cur < 0:
                    self.select(i)
            return page[2]
        if option == "text":
            if "text" in kw:
                page[1] = kw["text"]
            return page[1]
        return ""


class App:
    _inst_lock = None           # 单实例文件锁（整个进程共用）
    def __init__(self, selftest=False, autolisten=False):
        self.selftest = selftest
        self.autolisten = autolisten
        self.sock = None
        self.thread = None
        self.mb_thread = None
        self.mt_thread = None
        self.ser = None
        self.stop_flag = threading.Event()          # UDP 监听的停止信号
        self.mb_stop = threading.Event()            # RTU 轮询的停止信号（各管各的，停一路不影响别路）
        self.mt_stop = threading.Event()            # TCP 轮询的停止信号
        # ---- 报文解析这一页的另外两种传输：TCP 客户端 / TCP 服务端 ----
        self.raw_mode = "UDP"                       # UDP / TCPC / TCPS（跟着当前页面走）
        self.comm = "udp"                           # 当前页面 = 通道键：udp/tcpc/tcps/mb/mt
        # 三页「报文解析」各自一套规则 / 字段名 / 数据定义（切页面时整份换手）
        self.ch_cfg = {}
        self.raw_title_var = None                   # 建窗口后再建（Tk 变量要有 root）
        self.tcpc_sock = None                       # 客户端已连上的那条连接
        self.tcpc_thread = None
        self.tcpc_stop = threading.Event()
        self._tcpc_ok = False                       # 客户端当前是否真的连着（线程活着但可能正在重连）
        self.tcps_sock = None                       # 服务端的监听套接字
        self.tcps_thread = None
        self.tcps_stop = threading.Event()
        self.tcps_clients = {}                      # 服务端：addr -> 连接（发送时全部发一遍）
        self._tcps_lock = threading.Lock()
        # ---- CAN 总线：一个后端对象（自带收线程），主循环定时把帧抽出来 ----
        self.can_backend = None
        self._can_live = ""         # 运行中的后端描述（给右上角状态用）
        self._can_cyc_job = None    # 周期发送的定时器
        self._can_cyc_on = False
        self.q = queue.Queue()
        self._ui_q = queue.Queue()      # 后台线程要主线程帮忙刷界面时，把函数放这儿（Tk 不能跨线程调）
        # 写线圈 / 写保持寄存器 / 读一次 的命令队列（由轮询线程取走执行，避免两个线程抢同一个串口）
        self._mb_txq = queue.Queue()
        self._mt_txq = queue.Queue()
        self._dash_wres = {}        # 仪表上「上次写入结果」：id(仪表) -> {ok, msg, ts}
        self._wr_seq = 0            # 写命令编号（只用于日志）
        # 轮询线程共享的「报文表快照」（rtu / tcp 各一份）：改表时原地换掉，
        # 正在跑的线程下一圈就按新表发 —— 不重启线程、不重开串口
        self._poll_sig = {}

        self.pkt_count = 0
        self.frame_count = 0
        self.drop_count = 0
        # 每个通道各有一套数据项 / 数值 / 历史（两路同时跑时互不影响）
        self.chans = {src: self._new_chan() for src in CHAN_KEYS}
        self.dash_items = []        # 仪表板上的仪表（每块 = 一个数据项 + 一种画法）
        self._dash_sel = -1
        self._dash_job = None
        self.dash_floats = []       # 每块仪表单独弹出来的悬浮窗：[{"item","win","canvas"}]
        self._btn_lv = {}           # 自锁按钮的当前电平："dash:<id>" -> 0 / 1
        self._dash_pulse = None     # 正被按住的那个复位按钮（抬手要写 0）
        self.view = []              # 解析结果表的行：[{"src","i","name","unit"}]
        self.view_map = {}          # (src, 序号) -> 行序号
        self.parse_rows = []        # = view 里的名称（兼容旧代码）
        self.parse_units = []       # = view 里的单位
        self.parse_float = None     # 解析结果的悬浮窗（独立 Toplevel，没开时为 None）
        self.stream_float = None    # 报文流的悬浮窗（自带协议胶囊，只筛这一窗）
        self.tool_float = None      # 网络工具（Ping / 扫同网段）
        self.conv_float = None      # 进制转换（进制互转 / 十六进制↔浮点 / 进制↔ASCII）
        self._ping_busy = None      # 正在 Ping 时存那颗结果标签，防重复点
        self._scan_busy = False
        self._scan_stop = False
        self._scan_list = []
        self._scan_tree = None
        self._scan_lbl = None
        self._scan_menu_obj = None
        self._scan_last_note = ""
        self._panels = {}           # 各页表格区的位置记录（悬浮窗开着时本体可以收起来）
        self._mirrors = {}          # 报文流 / 报警 等整表镜像悬浮窗：{key: {...}}
        self.parse_cols = {}        # 解析结果表的列宽（拖表头分隔线改过才非空）
        self.parse_hbars = {}       # 解析结果表的横向滚动条（列宽超出窗口时才显示）
        self.pane_state_extra = {}   # 悬浮窗里那套协议状态胶囊
        self.defs = []              # 数据定义（一帧多项数据）
        self.mb_items = []          # Modbus 报文轮询表（每行一条请求报文）
        # 端口配置：同时开多个串口收报文（每个口自己一套解析方式）
        self.serial_ports = []      # [{"port","baud","bits","stop","prof":{...}}]
        self._sp_th = {}            # 端口 -> 接收线程
        self._sp_stop = {}          # 端口 -> threading.Event
        self._sp_state = {}         # 端口 -> {"names","units","vals"}（这个口解出来的最新一份）
        self.curve_wins = {}        # 行序号 -> 曲线窗口
        self.curve_view = {}        # 行序号 -> 视图状态（时间窗、跟随、悬停）
        self.latest_keys = []       # （旧「最新一帧」遗留）兼容用，恒为空
        self._next_table_ts = {src: 0.0 for src in CHAN_KEYS}   # 数据刷新节流（各路各自计时）
        self._def_off = {src: 0 for src in CHAN_KEYS}       # 两套同时生效时定义项从第几行起
        self._udp_def_off = 0                               # 当前页那一份（老代码还在读它）
        self._chan_rx = {src: 0.0 for src in CHAN_KEYS}   # 各路最近一次收到数据的时间（判超时）
        self._next_stat_ts = 0.0
        self._last_error = ""
        self._mb_live = ""          # RTU 运行中的串口描述（给右上角状态用）
        self._mt_live = ""          # TCP 运行中的地址描述
        self._rec_files = {}        # 自动记录：通道 -> (写器, 文件, 路径, 表头)
        self._rec_lock = threading.Lock()   # 写记录文件时串行化
        self._rec_last = {}         # 自动记录：通道 -> 上次写盘的时间戳（抽稀用）
        self._rec_cache = {}        # 记录文件读入缓存（曲线用）：路径 -> 增量读取状态
        self._series_cache = {}     # 记录文件按列解析缓存：(路径, 列名) -> 已解析点
        self.rec_rows = 0           # 本次运行写出去的行数

        # 报警：给数据项设上下限，超了就在「解析结果」里变红 + 响铃
        self.alarms = []            # [{"src","name","lo","hi"}]（lo / hi 为 float，None = 不限这一侧）
        self._alarm_hot = 0         # 当前超限的项数（响铃线程只看这个数）
        self._alarm_muted = False   # 手动「关掉响声」的开关
        self._alarm_stop = threading.Event()
        self._alarm_prev = {}       # (src, i) -> 上次是否超限（只在变化时重设标签）
        self.alarm_sound = None     # 「超限响铃」勾选框（建报警页时才有）

        self.sec_fold = {}          # 左栏卡片折叠状态：{标题: True/False}
        self.sec_order = {}         # 左栏卡片顺序（拖动换位后按页存）：{页: [标题…]}
        self.chip_order = list(CHIP_ORDER)   # 解析结果上协议胶囊的顺序（可拖动改）
        self._chip_views = []       # 每套胶囊（主界面 / 悬浮窗）都登记在这，排序时一起换
        self.left_w = LEFT_W        # 左栏宽度（拖中间的分隔条改）
        self._split_drag = None
        self._sec_drag = None       # 正在拖的卡片
        self._sec_rows = {}         # 左栏卡片的标题行 / 内容区（折叠时用）

        self._build_window()
        self._build_topbar()
        self._build_statusbar()
        self._build_main()
        self._fit_window()
        self._style_toplevel(self.root)   # 标题栏跟界面一个色，别顶着一条白
        self._load_config()
        if hasattr(self, "hist_max_var"):
            self._apply_hist_max(save=False)
        self._refresh_defs_table()
        self._on_rule_change()
        self._refresh_rec_dir()
        self._ensure_rec_files()
        for _src in RAW_CHANS:          # 「按数据定义取值」时先把项摆出来（值 —）
            _r = self.ch_cfg.get(_src) or {}
            if _r.get("use_defs") and _r.get("defs"):
                _names = up.field_names(len(_r["defs"]), self._udp_names(True, _src))
                self._set_chan_items(_src, _names,
                                     self._udp_units(len(_names), True, _src))
        self._update_run_state()
        self._pump_job = self.root.after(40, self._pump)
        if winsound is not None:        # 报警响铃单独一条线程：Beep 会阻塞，不能占主线程
            threading.Thread(target=self._alarm_beep_worker, daemon=True).start()
        page = str(getattr(self, "_pending_comm", "udp") or "udp")
        self.root.after(10, lambda p=page: self._set_comm(p))
        # 上次关软件时数据转发还开着：等界面跑起来自动接着发（参数不对就安静地不启动）
        _fwd0 = self._fwd_state()
        self._fwd_sync_button()
        if _fwd0.get("on") and _fwd0.get("items"):
            self.root.after(1500, lambda: self._fwd_start(silent=True))
        if autolisten:
            self.root.after(250, self._autostart)
        if selftest:
            self.root.after(400, self._selftest_done)

    def _autostart(self):
        """--listen 参数：按当前页面直接开始（UDP 监听 / TCP 客户端 / TCP 服务端 / Modbus 轮询）"""
        if self.comm == "mt":
            self._start_mt()
        elif self.comm == "mb":
            self._start_mb()
        elif self.comm == "tcpc":
            self._start_tcpc()
        elif self.comm == "tcps":
            self._start_tcps()
        elif self.comm == "can":
            self._start_can()
        else:
            self._start_listen()

    # ==================== 窗口 ====================
    @staticmethod
    def _asset(name):
        """资源文件位置：打包成 exe 后取解压目录，源码运行取脚本目录"""
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        return os.path.join(base, name)

    def _apply_window_icon(self):
        """标题栏 / 任务栏 / Alt-Tab 都用自己的图标（默认是 Tk 的羽毛）"""
        path = self._asset(ICON_NAME)
        if not os.path.exists(path):
            return
        try:
            self.root.iconbitmap(default=path)      # default 对后续所有 Toplevel 也生效
        except Exception:
            try:
                self.root.iconbitmap(path)
            except Exception:
                pass

    def _dark_titlebar(self, win):
        """把系统标题栏也刷成深色，别让上面顶着一条亮白色（Windows 10/11）"""
        if os.name != "nt":
            return
        bar, txt, edge = BG, TEXT, BORDER
        def _wrap(hx):
            hx = hx.lstrip("#")
            r, g, b = int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
            return ctypes.c_uint(r | (g << 8) | (b << 16))     # COLORREF = 0x00BBGGRR
        try:
            win.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
            one = ctypes.c_int(1)
            for attr in (20, 19):                 # 沉浸式深色：新系统 20，老 1903 是 19
                try:
                    if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                            hwnd, attr, ctypes.byref(one), ctypes.sizeof(one)) == 0:
                        break
                except Exception:
                    break
            for attr, col in ((35, bar), (36, txt), (34, edge)):   # 标题栏 / 标题文字 / 边框
                try:
                    c = _wrap(col)
                    ctypes.windll.dwmapi.DwmSetWindowAttribute(
                        hwnd, attr, ctypes.byref(c), ctypes.sizeof(c))
                except Exception:
                    pass
        except Exception:
            pass

    def _center_top(self, win, dy=24):
        """把弹窗摆到主窗上方中间（主窗最小化 / 宽度不够就按屏幕收一收）"""
        try:
            win.update_idletasks()
            sx, sy, sw, sh = self._screen_box()
            w = max(260, min(win.winfo_reqwidth() + 8, sw - 80))
            h = max(140, min(win.winfo_reqheight() + 8, sh - 140))
            hp = self._host_xywh(self.root)
            if hp:
                x = hp[0] + max(0, (hp[2] - w) // 2)
                y = hp[1] + dy
            else:                             # 主窗最小化了：屏幕中间，别跟着 -32000 跑
                x = sx + max(0, (sw - w) // 2)
                y = sy + max(dy, (sh - h) // 3)
            x, y, w, h = self._clamp_pos(x, y, w, h)
            win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            pass

    def _style_toplevel(self, win):
        """深色标题栏：先刷一次，等窗口真正显示出来再补一次（有的系统显示时会复位）"""
        self._dark_titlebar(win)
        def _again():
            try:
                if win.winfo_exists():
                    self._dark_titlebar(win)
            except Exception:
                pass
        try:
            win.after(200, _again)
        except Exception:
            pass

    # ---------- 窗口摆位：主窗最小化时 winfo_rootx 是 -32000，跟着算会把弹窗摆到看不见的地方 ----------
    def _screen_box(self):
        """可视区域（逻辑像素）：多屏时给虚拟屏，拿不到就用主屏"""
        try:
            x, y = self.root.winfo_vrootx(), self.root.winfo_vrooty()
            w, h = self.root.winfo_vrootwidth(), self.root.winfo_vrootheight()
            if w > 200 and h > 200:
                return x, y, w, h
        except Exception:
            pass
        try:
            return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        except Exception:
            return 0, 0, 1280, 800

    def _host_xywh(self, host=None):
        """host（默认主窗）在屏幕上的位置；被最小化 / 整窗在屏幕外就返回 None"""
        host = host if host is not None else self.root
        try:
            if host.state() == "iconic":
                return None
            x, y = host.winfo_rootx(), host.winfo_rooty()
            w, h = host.winfo_width(), host.winfo_height()
        except Exception:
            return None
        sx, sy, sw, sh = self._screen_box()
        if x <= -10000 or y <= -10000 or w <= 1 or h <= 1:
            return None
        if x + w < sx + 40 or y + h < sy + 40 or x > sx + sw - 40 or y > sy + sh - 40:
            return None
        return x, y, w, h

    def _clamp_pos(self, x, y, w, h, m=12):
        """把 (x,y,w,h) 收进屏幕里，保证整窗（含标题栏）都看得见"""
        sx, sy, sw, sh = self._screen_box()
        w = max(160, min(int(w), sw - 2 * m))
        h = max(120, min(int(h), sh - 2 * m))
        x = max(sx + m, min(int(x), sx + sw - w - m))
        y = max(sy + m, min(int(y), sy + sh - h - m))
        return x, y, w, h

    def _win_offscreen(self, win):
        """这个窗体现在摆在屏幕外（含 -32000 那个最小化哨兵位）吗"""
        try:
            if win.state() == "iconic":
                return False
            x, y = win.winfo_rootx(), win.winfo_rooty()
            w, h = win.winfo_width(), win.winfo_height()
        except Exception:
            return False
        if x <= -10000 or y <= -10000:
            return True
        sx, sy, sw, sh = self._screen_box()
        return (x + w < sx + 30 or y + h < sy + 30
                or x > sx + sw - 30 or y > sy + sh - 30)

    def _top_show(self, win, focus=True):
        """控件摆好、位置算好之后再一次性显示：避免先冒出一个默认大小的小窗（一闪而过）
        配套用法：建窗后立刻 win.withdraw()，收尾调这个"""
        try:
            win.update_idletasks()
        except Exception:
            pass
        try:
            win.deiconify()
            win.lift()
            win.update_idletasks()
        except Exception:
            pass
        # 兜底：算出来的位置在屏幕外（主窗最小化时最常见的坑）就摆回屏幕中间，
        # 否则带 grab 的对话框会「看得见的窗点不动、看不见的窗在吃输入」
        if self._win_offscreen(win):
            try:
                w = max(win.winfo_width(), win.winfo_reqwidth())
                h = max(win.winfo_height(), win.winfo_reqheight())
                sx, sy, sw, sh = self._screen_box()
                x, y, w, h = self._clamp_pos(sx + (sw - w) // 2,
                                            sy + max(60, (sh - h) // 3), w, h)
                win.geometry("%dx%d+%d+%d" % (w, h, x, y))
                win.update_idletasks()
            except Exception:
                pass
        if focus:
            try:
                win.focus_force()
            except Exception:
                pass

    def _warn_box(self, title, text, parent=None):
        """自己画一个提醒框：深色风格，跟程序一致
        （Tk 9 的原生 messagebox 在本程序这种自绘标题栏的窗口上偶尔不弹，干脆自己来）"""
        host = parent if parent is not None else self.root
        win = tk.Toplevel(host)
        win.withdraw()
        self._style_toplevel(win)
        win.title(title)
        win.configure(bg=BG)
        win.resizable(False, False)
        try:
            win.transient(host)
        except Exception:
            pass
        try:
            win.iconbitmap(default=self._asset(ICON_NAME))
        except Exception:
            pass

        box = tk.Frame(win, bg=BG)
        box.pack(fill="both", expand=True, padx=18, pady=14)
        tk.Label(box, text=text, bg=BG, fg=TEXT, font=UI_FONT, justify="left",
                 anchor="w", wraplength=_dp(360)).pack(anchor="w")

        def close(*_a):
            try:
                win.grab_release()
            except Exception:
                pass
            win.destroy()

        row = tk.Frame(box, bg=BG)
        row.pack(fill="x", pady=(14, 0))
        ttk.Button(row, text="知道了", width=8, style="Accent.TButton",
                   command=close).pack(side="right")
        win.bind("<Return>", close)
        win.bind("<Escape>", close)
        win.protocol("WM_DELETE_WINDOW", close)
        try:
            win.update_idletasks()
            w = max(300, win.winfo_reqwidth() + 40)
            h = win.winfo_reqheight() + 10
            hp = self._host_xywh(host) or self._host_xywh(self.root)
            sx, sy, sw, sh = self._screen_box()
            if hp:
                x = hp[0] + max(0, (hp[2] - w) // 2)
                y = hp[1] + max(60, (hp[3] - h) // 2)
            else:                              # 主窗最小化：摆屏幕中间
                x = sx + max(0, (sw - w) // 2)
                y = sy + max(60, (sh - h) // 3)
            x, y, w, h = self._clamp_pos(x, y, w, h)
            win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            pass
        win.deiconify()
        win.lift()
        try:
            if not self._win_offscreen(win):
                win.grab_set()
        except Exception:
            pass
        try:
            win.focus_force()
        except Exception:
            pass
        return win

    def _ask_box(self, title, text, parent=None, ok_text="确定", cancel_text="取消"):
        """自绘的「确定 / 取消」框，返回 True / False（原生 askyesno 同样弹不出来）"""
        host = parent if parent is not None else self.root
        win = tk.Toplevel(host)
        win.withdraw()
        self._style_toplevel(win)
        win.title(title)
        win.configure(bg=BG)
        win.resizable(False, False)
        try:
            win.transient(host)
        except Exception:
            pass
        try:
            win.iconbitmap(default=self._asset(ICON_NAME))
        except Exception:
            pass

        res = {"ok": False}
        box = tk.Frame(win, bg=BG)
        box.pack(fill="both", expand=True, padx=18, pady=14)
        tk.Label(box, text=text, bg=BG, fg=TEXT, font=UI_FONT, justify="left",
                 anchor="w", wraplength=_dp(360)).pack(anchor="w")

        def close(ok=False, *_a):
            res["ok"] = bool(ok)
            try:
                win.grab_release()
            except Exception:
                pass
            win.destroy()

        row = tk.Frame(box, bg=BG)
        row.pack(fill="x", pady=(14, 0))
        ttk.Button(row, text=cancel_text, width=8,
                   command=lambda: close(False)).pack(side="right")
        ttk.Button(row, text=ok_text, width=8, style="Accent.TButton",
                   command=lambda: close(True)).pack(side="right", padx=(0, 6))
        win.bind("<Return>", lambda e: close(True))
        win.bind("<Escape>", lambda e: close(False))
        win.protocol("WM_DELETE_WINDOW", lambda: close(False))
        try:
            win.update_idletasks()
            w = max(300, win.winfo_reqwidth() + 40)
            h = win.winfo_reqheight() + 10
            hp = self._host_xywh(host) or self._host_xywh(self.root)
            sx, sy, sw, sh = self._screen_box()
            if hp:
                x = hp[0] + max(0, (hp[2] - w) // 2)
                y = hp[1] + max(60, (hp[3] - h) // 2)
            else:                              # 主窗最小化：摆屏幕中间，别跟着 -32000 跑
                x = sx + max(0, (sw - w) // 2)
                y = sy + max(60, (sh - h) // 3)
            x, y, w, h = self._clamp_pos(x, y, w, h)
            win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            pass
        win.deiconify()
        win.lift()
        try:
            if not self._win_offscreen(win):
                win.grab_set()
            win.focus_force()
        except Exception:
            pass
        try:
            win.wait_window()
        except Exception:
            pass
        return res["ok"]

    def _build_window(self):
        self.root = tk.Tk()
        self.raw_title_var = tk.StringVar(master=self.root, value=CHAN_TITLE["udp"])  # 当前页协议名
        self.root.title(APP_NAME)
        self.root.configure(bg=BG)
        _sc = os.environ.get("UH_UI_SCALE")      # 高 DPI 屏上想放大/缩小界面可用它固定缩放
        if _sc:
            try:
                self.root.tk.call("tk", "scaling", float(_sc))
            except Exception:
                pass
        self.win_w, self.win_h = self._def_size()
        self.root.geometry("%dx%d" % (self.win_w, self.win_h))
        self.root.minsize(_dp(1280), _dp(768))
        self.root.bind("<Control-t>", lambda _e: self._switch_theme())   # Ctrl+T 切浅色/深色
        self._apply_window_icon()


        self._apply_web_theme()

    def _apply_web_theme(self):
        """套 tkwebui 的 Web 风格主题，再把本软件自己的样式名挂回去

        界面按钮/输入框/下拉框/表格/滚动条统一由 tkwebui 换肤（圆角、悬浮反馈），
        浅色 / 深色两套调色板来自 ui_theme；原有的 Accent./Stop./Alarm. 等样式名
        通过「克隆 tkwebui 的布局」保留，满屏老代码不用逐个改。
        """
        try:
            skin.apply(self.root, THEME_MODE)      # 把浅/深调色板塞给 tkwebui 再上主题
        except Exception as e:
            print("tkwebui 主题没套上：", e)
        st = ttk.Style(self.root)
        try:
            st.theme_use(ui.THEME)
        except Exception:
            pass
        # 主按钮：直接用 tkwebui 的 Primary 圆角底（强调色来自调色板）
        try:
            st.layout("Accent.TButton", st.layout("Primary.TButton"))
            st.configure("Accent.TButton", foreground="#ffffff",
                         font=("Microsoft YaHei UI", 9, "bold"))
            st.map("Accent.TButton", foreground=[("disabled", PAL["disabled"])])
        except Exception:
            pass
        # 串口「停止」按钮：暖色字，一眼看出哪个口还开着
        try:
            st.layout("Stop.TButton", st.layout("TButton"))
            st.configure("Stop.TButton", foreground=WARN)
        except Exception:
            pass
        st.configure("Sub.TLabel", background=BG, foreground=SUBTEXT, font=SMALL)
        # tkwebui 的按钮留白偏大，按本软件的字号收一档，免得定宽按钮把字裁掉
        # （统一代缩放已经撤掉，这里的像素自己按缩放系数换算）
        try:
            st.configure("TButton", font=SMALL, padding=(_dp(9), _dp(5)))
            st.configure("TCombobox", font=SMALL)
            st.configure("TCheckbutton", font=SMALL)
            st.configure("TRadiobutton", font=SMALL)
        except Exception:
            pass
        # 表格：等宽字 + 行高 27（tkwebui 默认正文字体，数字会左右跳）
        st.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT,
                     rowheight=_dp(27), font=MONO, borderwidth=0)
        st.configure("Treeview.Heading", background=PANEL2, foreground=SUBTEXT,
                     font=TINY, padding=(_dp(6), _dp(5)), relief="flat")
        st.map("Treeview", background=[("selected", SEL)],
               foreground=[("selected", TEXT)])
        st.configure("Alarm.Treeview", background=PANEL, fieldbackground=PANEL,
                     foreground=TEXT, rowheight=_dp(27), font=MONO, borderwidth=0)
        st.map("Alarm.Treeview", background=[("selected", SEL)],
               foreground=[("selected", ERR)])
        # 标签页：选中页用稍亮的底 + 强调色字
        st.configure("TNotebook", background=BG, borderwidth=0, tabmargins=(0, 0, 0, 0),
                     bordercolor=BG, lightcolor=BG, darkcolor=BG)
        st.configure("TNotebook.Tab", background=BG, foreground=SUBTEXT,
                     borderwidth=0, padding=(_dp(18), _dp(7)), font=SMALL,
                     bordercolor=BG, lightcolor=BG, darkcolor=BG)
        st.map("TNotebook.Tab",
               background=[("selected", PANEL2), ("active", PAL["hover"])],
               foreground=[("selected", ACCENT), ("active", TEXT)],
               font=[("selected", ("Microsoft YaHei UI", 9, "bold"))])
        try:
            self.root.option_add("*TCombobox*Listbox.background", PANEL)
            self.root.option_add("*TCombobox*Listbox.foreground", TEXT)
            self.root.option_add("*TCombobox*Listbox.selectBackground", SEL)
            self.root.option_add("*TCombobox*Listbox.selectForeground", TEXT)
        except Exception:
            pass
        self._install_check_style(st)
        st.configure("TCheckbutton", background=PANEL, foreground=SUBTEXT, font=SMALL)
        st.map("TCheckbutton", background=[("active", PANEL)],
               foreground=[("active", TEXT)])

    def _switch_theme(self):
        """顶栏切浅色 / 深色：记到 config\\界面主题.json，然后重启自己

        主题只能在开窗那一刻定（tkwebui 的圆角元素注册后不能重建），所以切完自动重启；
        配置、记录都在文件里，重启不丢。
        """
        new = "dark" if THEME_MODE == "light" else "light"
        skin.save_mode(new, THEME_FILE)
        try:
            self._save_config()
        except Exception:
            pass
        # 先放掉运行锁：不然重启后的自己被判成「已有实例」，自动记录会被关掉
        try:
            if App._inst_lock is not None:
                App._inst_lock.close()
                App._inst_lock = None
        except Exception:
            pass
        self._closing = True
        skin.relaunch(self.root, delay_ms=700)

    def _def_size(self):
        """默认开窗尺寸：按 2480x1636 物理像素换算成这层窗口用的坐标

        200% 缩放的屏上 Tk 拿到的是逻辑像素（窗口被系统整体放大 2 倍），
        所以这里按「物理宽度 / Tk 看到的宽度」求出倍数，再折算，
        最终量出来的窗口就是用户要求的那张截图的尺寸。
        """
        tw, th = TARGET_W, TARGET_H
        if UI_SCALE > 1.01:               # 已 DPI 感知：Tk 坐标=物理像素
            return (max(900, int(round(tw))), max(560, int(round(th))))
        ratio = 1.0
        try:
            # GetScaleFactorForDevice 不受进程 DPI 感知影响，未声明感知时也返回真实缩放（200）
            ratio = float(ctypes.windll.shcore.GetScaleFactorForDevice(0)) / 100.0
        except Exception:
            ratio = 1.0
        if ratio <= 1.01:                  # 100% 缩放：Tk 坐标就是物理像素
            ratio = 1.0
        return (max(900, int(round(tw / ratio))),
                max(560, int(round(th / ratio))))

    def _work_area(self):
        """桌面可用区域 (x, y, 宽, 高)：已经扣掉任务栏。

        窗口按客户区高度算尺寸，再加标题栏 / 边框才是外框，所以调用方按这个
        区域再留 40~60 px 余量；拿不到就退回「屏幕高 - 48」。
        """
        try:
            class _R(ctypes.Structure):
                _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long),
                            ("r", ctypes.c_long), ("b", ctypes.c_long)]
            r = _R()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0,
                                                          ctypes.byref(r), 0):
                w, h = r.r - r.l, r.b - r.t
                if w > 400 and h > 300:
                    return r.l, r.t, w, h
        except Exception:
            pass
        return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight() - 48

    def _fit_window(self):
        """按内容实际需要设置窗口尺寸；上限取桌面可用区域，别让底边钻到任务栏下面

        最小尺寸也跟着可用区域走：1366×768、125% 缩放的 1080p 这类小屏，可用宽度
        可能不到 1240，写死 minsize 会把窗口又顶出屏幕，所以这里取 min(常规值, 可用值)。
        """
        self.root.update_idletasks()
        ax, ay, aw, ah = self._work_area()
        cap_w = max(720, aw - 24)
        cap_h = max(360, ah - 64)
        min_w = min(1240, cap_w)
        min_h = min(720, cap_h)
        try:
            self.root.minsize(min_w, min_h)
        except Exception:
            pass
        # 默认开窗就按 2480x1636（物理像素；外框再多一圈边框 + 标题栏）。
        # 内容再宽也不再往外撑：宽了就横向挤一挤，用户按截图这个尺寸用得正好。
        w = min(self.win_w, cap_w)
        h = min(self.win_h, cap_h)
        x = max(ax, ax + (aw - w) // 2)
        self.root.geometry("%dx%d+%d+%d" % (w, h, x, ay + 8))

    # ==================== 顶栏 ====================
    @staticmethod
    def _ck_pil(on, hot=False, gap=8):
        """画一张勾选框（PIL 图，20×20 + 右侧 gap 透明留白）：4× 超采样后缩回

        右侧留白直接画进图里：ttk 的 image element 那个 padding 选项不生效，
        不然勾子和文字会贴在一起。
        """
        S, ss = 20, 4
        W = S * ss
        img = _PILImage.new("RGBA", (W, W), (0, 0, 0, 0))
        d = _PILDraw.Draw(img)
        pad = int(1.0 * ss)                      # 留 1 逻辑像素，圆角不被切
        box = (pad, pad, W - 1 - pad, W - 1 - pad)
        if on:
            base = _hex_rgb(ACCENT)
            face = _rgb_hex(_lerp_rgb(base, (255, 255, 255), 0.10 if hot else 0.0))
            edge = _rgb_hex(_lerp_rgb(base, (0, 0, 0), 0.20))
        else:
            face = PANEL2
            edge = _rgb_hex(_lerp_rgb(_hex_rgb(BORDER), _hex_rgb(SUBTEXT),
                                      0.42 if hot else 0.26))
        d.rounded_rectangle(box, radius=int(5.5 * ss), fill=face, outline=edge,
                            width=max(1, int(round(1.3 * ss))))
        if on:
            w = max(2, int(round(2.4 * ss)))     # 勾的线宽
            p1, p2, p3 = ((5.4 * ss, 10.3 * ss), (8.4 * ss, 13.2 * ss),
                          (14.6 * ss, 6.6 * ss))
            d.line((p1, p2, p3), fill="#ffffff", width=w, joint="curve")
            r = w / 2.0                          # 圆头：线两端补圆点，别留斜口
            for (x, y) in (p1, p3):
                d.ellipse((x - r, y - r, x + r, y + r), fill="#ffffff")
        img = img.resize((S, S), _PILImage.BOX)
        if not gap:
            return img
        out = _PILImage.new("RGBA", (S + gap, S), (0, 0, 0, 0))
        out.paste(img, (0, 0))
        return out

    def _ck_image(self, on, hot=False):
        """勾选框贴图：交给 Pillow 画（圆角和高缩放下 Tk 逐像素画全是台阶）

        没装 Pillow 就退回老的像素画法，功能不受影响。
        """
        if not _PIL_AIR:
            return self._ck_image_px(on)
        return _PILImageTk.PhotoImage(self._ck_pil(on, hot))

    @staticmethod
    def _ck_image_px(on, gap=8):
        """没装 Pillow 时的老画法（像素拼勾，边缘会硬一点）"""
        S = 20
        img = tk.PhotoImage(width=S + gap, height=S)
        img.put(ACCENT if on else PANEL2, to=(1, 1, S - 1, S - 1))
        edge = ACCENT if on else "#4a5a6b"
        img.put(edge, to=(1, 1, S - 1, 2))
        img.put(edge, to=(1, S - 2, S - 1, S - 1))
        img.put(edge, to=(1, 1, 2, S - 1))
        img.put(edge, to=(S - 2, 1, S - 1, S - 1))
        if on:
            img.put("#0b1116", to=(4, 9, 9, 16))
            img.put("#0b1116", to=(8, 13, 16, 16))
        for x in range(S):
            for y in range(S):
                if ((x in (1, S - 2) and y in (1, S - 2)) or x == 0 or y == 0
                        or x == S - 1 or y == S - 1):
                    img.transparency_set(x, y, True)
        return img

    def _install_check_style(self, style):
        """自绘勾选框：选中是圆角实底 + 白色勾，未选中是细边空框（Tk 自带主题画的是叉号）"""
        try:
            self._ck_off = self._ck_image(False)
            self._ck_off_hot = self._ck_image(False, hot=True)
            self._ck_on = self._ck_image(True)
            self._ck_on_hot = self._ck_image(True, hot=True)
            self._ck_imgs = [self._ck_off, self._ck_off_hot,
                             self._ck_on, self._ck_on_hot]      # 留住引用，别被回收
            _CK_KEEP.extend(self._ck_imgs)      # 样式是进程级的：图也挂到模块上，防窗口关了被回收
            try:
                style.element_create(
                    "CK.indicator", "image", self._ck_off,
                    ("selected", "active", self._ck_on_hot),
                    ("selected", self._ck_on),
                    ("active", self._ck_off_hot),
                    border=1, padding=(0, 0, 0, 0), sticky="")
            except tk.TclError:
                pass                    # 同进程里已经建过（多开窗口），复用原来的
            style.layout("CK.TCheckbutton", [
                ("Checkbutton.padding", {"sticky": "nswe", "children": [
                    ("CK.indicator", {"side": "left", "sticky": ""}),
                    ("Checkbutton.focus", {"side": "left", "sticky": "nswe",
                                           "children": [
                                               ("Checkbutton.label",
                                                {"sticky": "nswe"})]})]})])
            style.configure("CK.TCheckbutton", background=PANEL, foreground=SUBTEXT,
                            font=SMALL)
            style.map("CK.TCheckbutton", background=[("active", PANEL)],
                      foreground=[("active", TEXT)])
            # 弹窗底色是 BG，另配一套同款布局，免得勾选框后面拖一条 PANEL 色的补丁
            style.layout("CKD.TCheckbutton", style.layout("CK.TCheckbutton"))
            style.configure("CKD.TCheckbutton", background=BG, foreground=SUBTEXT,
                            font=SMALL)
            style.map("CKD.TCheckbutton", background=[("active", BG)],
                      foreground=[("active", TEXT)])
        except Exception as e:          # 装不上就退回原生样式，功能不受影响
            print("勾选样式没装上：", e)

    def _build_topbar(self):
        bar = tk.Frame(self.root, bg=PANEL)
        bar.pack(side="top", fill="x")
        head = tk.Frame(bar, bg=PANEL)          # 第一行：标题 + 页面切换 + 状态 + 时钟
        head.pack(side="top", fill="x", padx=PAD + 2, pady=(9, 7))

        # 顶栏第一行不再放「软件名 / 六路 / 页面」这些字：直接从页面色条 + 下拉框起
        # 页面切换：一个下拉框（五页各有自己的参数、规则、数据定义、报文流、解析结果）
        self.page_mark = tk.Frame(head, bg=CHAN_COLOR["udp"], width=4, height=22)
        self.page_mark.pack(side="left", padx=(0, 5))
        self.page_var = tk.StringVar(value=PAGE_NAME["udp"])
        self.page_pick = ttk.Combobox(head, textvariable=self.page_var, width=23,
                                      font=SMALL, state="readonly",
                                      values=[t for _k, t in PAGES])
        self.page_pick.pack(side="left")
        self.page_pick.bind("<<ComboboxSelected>>", self._on_page_pick)
        self.page_tip = tk.Label(head, text=CHIP_TIP["udp"], bg=PANEL, fg=SUBTEXT,
                                 font=TINY)
        self.page_tip.pack(side="left", padx=(8, 0))
        self._head = head
        head.bind("<Configure>", lambda _e: self._fit_page_tip(), add="+")
        # 开窗瞬间尺寸还没排定，可能误把提示收起来；等布局稳定后再校准一次
        self.root.after(200, self._fit_page_tip)
        self.comm = "udp"

        # 右侧：时钟 · 状态 · 开始/停止
        self.clock_var = tk.StringVar(value=time.strftime("%H:%M:%S"))
        self.clock_label = tk.Label(head, textvariable=self.clock_var, bg=PANEL, fg=TEXT,
                                    font=("Consolas", 15, "bold"))
        self.clock_label.pack(side="right", padx=(14, 2))
        self.theme_btn = ttk.Button(head, width=5,
                                    text=("深色" if THEME_MODE == "light" else "浅色"),
                                    command=self._switch_theme)
        self.theme_btn.pack(side="right", padx=(0, 8))
        # GPS 校时：NMEA 里带 UTC 日期+时间就自动改本机时间；点一下可以关掉
        self.gps_clock_on = True             # 配置里读，见 _apply_config
        self._gps_parts = {"date": None, "time": None, "at": 0.0}
        self._gps_try_at = 0.0               # 上次校时尝试（限流，别每条语句都改系统时间）
        self._gps_state = "off"              # off / idle / ok / admin / err
        self.gps_btn = tk.Label(head, text=" GPS 校时 开 ", bg=PANEL2, fg=SUBTEXT,
                                font=TINY, cursor="hand2", padx=6, pady=2,
                                highlightthickness=1, highlightbackground=BORDER)
        self.gps_btn.pack(side="right", padx=(0, 8))
        self.gps_btn.bind("<Button-1>", lambda e: self._toggle_gps_clock())
        self.gps_btn.bind("<Enter>", lambda e: self.gps_btn.configure(bg=PAL["active"]))
        self.gps_btn.bind("<Leave>", lambda e: self.gps_btn.configure(bg=PANEL2))
        self._paint_gps_btn()
        self.badge = tk.Label(head, text="未运行", bg=PANEL2, fg=SUBTEXT, font=SMALL,
                              padx=10, pady=3, highlightthickness=1,
                              highlightbackground=BORDER)
        self.badge.pack(side="right", padx=(0, 10))
        self.btn_listen = ttk.Button(head, text="开始监听", width=10, style="Accent.TButton",
                                     command=self._toggle_listen)
        self.btn_listen.pack(side="right")
        self.right_box = tk.Frame(head, bg=PANEL)      # 旧代码兼容用（不显示）

        # 第二行：当前通道的连接参数
        row2 = tk.Frame(bar, bg=PANEL)
        row2.pack(side="top", fill="x", padx=PAD + 2, pady=(0, 9))
        self.params_holder = row2
        self._build_params_udp(row2)
        self._build_params_mb(row2)
        self._build_params_mt(row2)
        self._build_params_can(row2)

        tk.Frame(self.root, bg=BORDER, height=1).pack(side="top", fill="x")
        self._style_comm_buttons("udp")
        self._tick_clock()

    def _fit_page_tip(self):
        """顶栏那句页面提示：窗口窄到挤不下就收起来，别把「开始监听」挤出窗口

        先按右边那串（时钟 / 状态 / 开始监听）加上下拉框的实际宽度算可用空间，
        剩余放不下整句提示就把它藏掉，宽回来再显示。
        """
        tip = getattr(self, "page_tip", None)
        head = getattr(self, "_head", None)
        if tip is None or head is None:
            return
        try:
            head.update_idletasks()
            need = (self.page_mark.winfo_reqwidth() + self.page_pick.winfo_reqwidth()
                    + self.btn_listen.winfo_reqwidth() + self.badge.winfo_reqwidth()
                    + self.clock_label.winfo_reqwidth() + self.theme_btn.winfo_reqwidth()
                    + self.gps_btn.winfo_reqwidth()
                    + tip.winfo_reqwidth() + 56)
            narrow = head.winfo_width() < need
            if narrow and tip.winfo_manager():
                tip.pack_forget()
            elif not narrow and not tip.winfo_manager():
                # 放回页面下拉框右边（clock_label 是第一行里紧跟下拉框的那一个），
                # 别塞到「开始监听」左边去了
                tip.pack(side="left", padx=(8, 0), before=self.clock_label)
        except Exception:
            pass

    # ---------- 顶栏参数区（三个通道各一套，切换时只换这一行） ----------
    def _build_params_udp(self, row):
        f = tk.Frame(row, bg=PANEL)
        self.udp_params = f
        f.pack(side="left", fill="y")

        # 三页「报文解析」各一套连接参数：UDP 监听 / TCP 客户端 / TCP 服务端
        # ① UDP：监听端口 / 监听地址 / 发送到
        gu = tk.Frame(f, bg=PANEL)
        self.raw_pane = {"udp": gu}
        self.port_var = tk.StringVar(value="8000")
        _ui_field(gu, "监听端口", lambda p: ttk.Entry(
            p, textvariable=self.port_var, width=7, font=("Consolas", 10),
            justify="center"))
        self.bind_var = tk.StringVar(value="0.0.0.0")
        self.bind_box = _ui_field(gu, "监听地址", lambda p: ttk.Combobox(
            p, textvariable=self.bind_var, width=IP_COLS, font=("Consolas", 10),
            state="normal", values=self._bind_choices(),
            postcommand=self._refresh_bind_addrs))
        self.tip_var = tk.StringVar(value="127.0.0.1")
        _ui_field(gu, "发送到 IP", lambda p: ttk.Entry(
            p, textvariable=self.tip_var, width=IP_COLS, font=("Consolas", 10)))
        self.tport_var = tk.StringVar(value="9000")
        _ui_field(gu, "端口", lambda p: ttk.Entry(
            p, textvariable=self.tport_var, width=6, font=("Consolas", 10),
            justify="center"))

        # ② TCP 客户端：连到别人的服务器
        gc = tk.Frame(f, bg=PANEL)
        self.raw_pane["tcpc"] = gc
        self.tcpc_ip_var = tk.StringVar(value="127.0.0.1")
        _ui_field(gc, "服务器 IP", lambda p: ttk.Entry(
            p, textvariable=self.tcpc_ip_var, width=IP_COLS, font=("Consolas", 10)))
        self.tcpc_port_var = tk.StringVar(value="9000")
        _ui_field(gc, "服务器端口", lambda p: ttk.Entry(
            p, textvariable=self.tcpc_port_var, width=7, font=("Consolas", 10),
            justify="center"))
        self.tcpc_lport_var = tk.StringVar(value="")
        _ui_field(gc, "本地端口", lambda p: ttk.Entry(
            p, textvariable=self.tcpc_lport_var, width=7, font=("Consolas", 10),
            justify="center"))
        self.tcpc_auto = tk.BooleanVar(value=True)
        ckbutton(gc, text="断线自动重连", variable=self.tcpc_auto).pack(
            side="left", padx=(0, 8), pady=(0, 4), anchor="s")
        _ui_text(gc, "自定义报文，非 Modbus TCP", font=TINY,
                 fg=SUBTEXT).pack(side="left", pady=(0, 4), anchor="s")

        # ③ TCP 服务端：等别人连进来（可同时连多个客户端）
        gs = tk.Frame(f, bg=PANEL)
        self.raw_pane["tcps"] = gs
        self.tcps_bind_var = tk.StringVar(value="0.0.0.0")
        self.tcps_bind_box = _ui_field(gs, "监听地址", lambda p: ttk.Combobox(
            p, textvariable=self.tcps_bind_var, width=IP_COLS, font=("Consolas", 10),
            state="normal", values=self._bind_choices(),
            postcommand=self._refresh_bind_addrs))
        self.tcps_port_var = tk.StringVar(value="8000")
        _ui_field(gs, "监听端口", lambda p: ttk.Entry(
            p, textvariable=self.tcps_port_var, width=7, font=("Consolas", 10),
            justify="center"))
        _ui_text(gs, "自定义报文，可多客户端；非 Modbus TCP",
                 font=TINY, fg=SUBTEXT).pack(side="left", padx=(0, 8), pady=(0, 4),
                                             anchor="s")

        tk.Frame(f, bg=BORDER, width=1, height=34).pack(side="left", padx=(2, 0))
        self._show_raw_pane("udp")

    def _show_raw_pane(self, src):
        """只显示某一页的连接参数（其余三页收起来）"""
        for k, pane in self.raw_pane.items():
            if k == src:
                pane.pack(side="left", fill="y")
            else:
                pane.pack_forget()

    # ---------- 顶栏：CAN 的连接参数 ----------
    CAN_BACKENDS = (("zlg", "周立功 / CANalyst-II"),
                    ("pcan", "PEAK PCAN-USB"),
                    ("kvaser", "Kvaser"),
                    ("slcan", "SLCAN Serial Port"),
                    ("virtual", "虚拟回环（无硬件）"))
    CAN_BACK_LABEL = dict(CAN_BACKENDS)

    def _build_params_can(self, row):
        f = tk.Frame(row, bg=PANEL)
        self.can_params = f
        f.pack(side="left", fill="y")

        self.can_back_var = tk.StringVar(value=self.CAN_BACK_LABEL["virtual"])
        _ui_field(f, "转换器", lambda p: ttk.Combobox(
            p, textvariable=self.can_back_var, width=22, font=SMALL, state="readonly",
            values=[t for _k, t in self.CAN_BACKENDS]))
        self.can_ch_var = tk.StringVar(value="0")
        _ui_field(f, "通道", lambda p: ttk.Combobox(
            p, textvariable=self.can_ch_var, width=4, font=("Consolas", 10),
            state="readonly", values=("0", "1")))
        self.can_baud_var = tk.StringVar(value="500k")
        _ui_field(f, "波特率", lambda p: ttk.Combobox(
            p, textvariable=self.can_baud_var, width=7, font=("Consolas", 10),
            state="readonly",
            values=("1000k", "800k", "500k", "250k", "125k", "100k", "50k", "20k", "10k")))
        self.can_mode_var = tk.StringVar(value="正常")
        _ui_field(f, "模式", lambda p: ttk.Combobox(
            p, textvariable=self.can_mode_var, width=6, font=SMALL, state="readonly",
            values=("正常", "只听")))
        self.can_port_var = tk.StringVar(value="")
        self.can_port_box = _ui_field(f, "Serial Port（SLCAN）", lambda p: ttk.Entry(
            p, textvariable=self.can_port_var, width=10, font=("Consolas", 10)))
        ttk.Button(f, text="自动识别", width=9,
                   command=self._can_detect).pack(side="left", padx=(2, 6), pady=(16, 0))
        _ui_text(f, "虚拟回环不用硬件；\n其它后端要装驱动 / DLL",
                 font=TINY, justify="left").pack(side="left", pady=(12, 0))

    def _can_back_key(self):
        lab = (self.can_back_var.get() or "").strip()
        for k, t in self.CAN_BACKENDS:
            if t == lab:
                return k
        return "virtual"

    def _can_baud(self):
        s = (self.can_baud_var.get() or "").strip().lower().replace("k", "")
        try:
            v = int(float(s)) * 1000
        except Exception:
            v = 500000
        return v

    def _can_detect(self):
        """点「自动识别」：按 ControlCAN → PCAN → Kvaser → SLCAN 找，找到就选上"""
        if cb is None:
            self._warn_box("CAN 模块缺失", "can_bus.py 没找到，CAN 功能用不了。")
            return
        name, info = cb.detect()
        self.can_back_var.set(self.CAN_BACK_LABEL.get(name, info))
        if name == "slcan":
            try:
                ports = cb.SlcanBackend.detect_ports()
                if ports:
                    self.can_port_var.set(ports[0])
            except Exception:
                pass
        if hasattr(self, "stat_left"):
            self.stat_left.configure(text=info)
        self._save_config()

    # ---------- 每页各自的报文规则 / 字段名 / 数据定义 ----------
    def _rules(self, src=None):
        """这一帧该用的规则：命中「按来源 IP」那一行就整份换成那一行的（规则 + 定义）
        没命中就用那一页自己的面板；面板已经不在界面上显示，但仍存着当兜底。
        """
        base = self._rules_base(src)
        row = getattr(self, "_prof_row", None)
        if row is None:
            return base
        return self._prof_merge(base, row)

    def _rules_base(self, src=None):
        """某一路「报文解析」的规则快照：当前页直接读界面，别的页读它存着的那份

        「按来源 IP 分流」那张表三页共用一份（每行自己写着 UDP / TCP / 两者），
        不再各页各抄一遍。
        """
        src = src or (self.comm if self.comm in RAW_CHANS else "udp")
        shared = [dict(x) for x in getattr(self, "ip_modes", [])]
        if src != self.comm and src in RAW_CHANS and self.ch_cfg.get(src):
            d = dict(self.ch_cfg[src])
            d["ip_modes"] = shared
            return d
        return {
            "head": self.head_var.get(), "head_hex": bool(self.head_hex.get()),
            "tail": self.tail_var.get(), "tail_hex": bool(self.tail_hex.get()),
            "sep": self.sep_var.get(), "sep_hex": bool(self.sep_hex.get()),
            "drop": self.drop_var.get(),
            "names": self.names_var.get(), "units": self.units_var.get(),
            "scales": self.scales_var.get(),
            "use_defs": bool(self.use_defs.get()),
            "defs_and_rule": bool(self.defs_and_rule.get()),
            "ip_modes": shared,
            "defs": [d.to_dict() for d in self.defs],
        }

    def _stash_rules(self, src):
        """离开一页之前，把它界面上的规则存回 ch_cfg（这一路后台照常按这份解析）"""
        if src in RAW_CHANS:
            self.ch_cfg[src] = self._rules(src)

    def _load_rules(self, src):
        """切到一页：把这一页存着的规则灌回界面（灌的时候不许回写配置）"""
        cfg = self.ch_cfg.get(src) or {}
        prev = getattr(self, "_loading", False)
        self._loading = True
        try:
            self.head_var.set(str(cfg.get("head", "68")))
            self.head_hex.set(bool(cfg.get("head_hex", True)))
            self.tail_var.set(str(cfg.get("tail", "0D 0A")))
            self.tail_hex.set(bool(cfg.get("tail_hex", True)))
            self.sep_var.set(str(cfg.get("sep", ",")))
            self.sep_hex.set(bool(cfg.get("sep_hex", False)))
            self.drop_var.set(str(cfg.get("drop", "0")))
            self.names_var.set(str(cfg.get("names", "")))
            self.units_var.set(str(cfg.get("units", "")))
            self.scales_var.set(str(cfg.get("scales", "")))
            self.use_defs.set(bool(cfg.get("use_defs", False)))
            self.defs_and_rule.set(bool(cfg.get("defs_and_rule", False)))
            self.defs = [up.DataDef.from_dict(d) for d in (cfg.get("defs") or [])
                         if isinstance(d, dict)]
        finally:
            self._loading = prev
        self._refresh_ip_mode_hint()
        self._refresh_defs_table()
        self._on_rule_change()
        self._show_ip_row(src != "can")     # CAN 帧没有来源 IP，那一行收起来

    def _show_ip_row(self, on):
        """「按来源 IP」这套设置只在有 IP 的页出现（UDP / TCP 客户端 / TCP 服务端）：
        UDP / TCP 页露出左栏「协议配置」卡片，Modbus / CAN 页整张收起"""
        card = getattr(self, "frame_ipcfg", None)
        try:
            if card is not None:
                if on:
                    if not card.winfo_ismapped():
                        card.pack(side="top", fill="x", pady=(0, GAP),
                                  before=getattr(self, "frame_cache", None))
                else:
                    card.pack_forget()
        except Exception:
            pass
        r = getattr(self, "ip_row", None)
        hint = getattr(self, "rule_hint", None)
        if r is None:
            return
        try:
            if on:
                if not r.winfo_ismapped() and hint is not None:
                    r.pack(fill="x", before=hint)
            else:
                r.pack_forget()
        except Exception:
            pass

    def _build_params_mb(self, row):
        """串口页顶栏：串口全在左栏「端口配置」里管，这里只显示现在哪几个口开着"""
        f = tk.Frame(row, bg=PANEL)
        self.mb_params = f
        # 这几个变量界面上不再露出（串口在「端口配置」里选），只给 _mb_params() 兜底用
        self.com_var = tk.StringVar(value="COM9")
        self.baud_var = tk.StringVar(value="9600")
        self.bits_var = tk.StringVar(value="8")
        self.parity_var = tk.StringVar(value="无 (N)")
        self.stopbits_var = tk.StringVar(value="1")
        self.sp_ports_var = tk.StringVar(value="无")
        _ui_field(f, "打开的端口", lambda p: tk.Label(
            p, textvariable=self.sp_ports_var, bg=PANEL2, fg=TEXT,
            font=("Consolas", 10), padx=10, pady=4, anchor="w", width=26))
        _ui_text(f, "口在左栏「端口配置」里加 / 开，一个口一套解析方式", font=TINY,
                 fg=SUBTEXT).pack(side="left", padx=(10, 0), pady=(0, 4), anchor="s")
        tk.Frame(f, bg=BORDER, width=1, height=34).pack(side="left", padx=(2, 0))

    def _build_params_mt(self, row):
        f = tk.Frame(row, bg=PANEL)
        self.mt_params = f
        self.tcp_ip_var = tk.StringVar(value="192.168.1.10")
        _ui_field(f, "目标 IP", lambda p: ttk.Entry(
            p, textvariable=self.tcp_ip_var, width=IP_COLS, font=("Consolas", 10)))
        self.tcp_port_var = tk.StringVar(value="502")
        _ui_field(f, "端口", lambda p: ttk.Entry(
            p, textvariable=self.tcp_port_var, width=6, font=("Consolas", 10),
            justify="center"))
        self.slave_var = tk.StringVar(value="1")      # 只显示，实际以报文首字节为准
        _ui_field(f, "单元号", lambda p: tk.Label(
            p, textvariable=self.slave_var, bg=PANEL2, fg=TEXT, font=("Consolas", 10),
            width=6, anchor="e", padx=6, pady=4))
        _ui_text(f, "Modbus TCP 轮询（功能码 01~04，端口一般 502）", font=TINY,
                 fg=SUBTEXT).pack(side="left", padx=(10, 0), pady=(0, 4), anchor="s")

    # ---------- Ping / 网段扫描（网络工具用；后台跑系统 ping，不弹黑框） ----------
    @staticmethod
    def _ping_host(ip, count=4, wait_ms=1000):
        """跑一次系统 ping，返回 {ok, loss, avg, err, raw}（不依赖第三方库）"""
        ip = (ip or "").strip()
        if not ip:
            return {"ok": False, "loss": count, "avg": None, "err": "没有 IP", "raw": ""}
        if os.name == "nt":
            cmd = ["ping", "-n", str(count), "-w", str(wait_ms), ip]
            flags = 0x08000000          # CREATE_NO_WINDOW：别弹黑框
        else:
            cmd = ["ping", "-c", str(count), "-W", str(max(1, wait_ms // 1000)), ip]
            flags = 0
        try:
            out = subprocess.run(cmd, capture_output=True,
                                 timeout=count * wait_ms / 1000.0 + 8,
                                 creationflags=flags)
        except Exception as e:
            return {"ok": False, "loss": count, "avg": None, "err": str(e), "raw": ""}
        raw = out.stdout or b""
        text = ""
        for enc in ("gbk", "utf-8"):
            try:
                text = raw.decode(enc)
                break
            except Exception:
                text = raw.decode(enc, "ignore")
        m = re.search(r"(\d+)\s*%", text)
        if m:
            loss = int(m.group(1))
        else:
            loss = 0 if out.returncode == 0 else 100
        avg = None
        for pat in (r"平均\s*=\s*([\d.]+)\s*ms", r"Average\s*=\s*([\d.]+)\s*ms",
                    r"avg[^\n=]*=\s*([\d.]+)"):
            mm = re.search(pat, text, re.I)
            if mm:
                try:
                    avg = float(mm.group(1))
                except Exception:
                    avg = None
                break
        ok = loss < 100
        return {"ok": ok, "loss": loss, "avg": avg, "raw": text,
                "err": "" if ok else (text.strip().splitlines()[-1] if text.strip() else "不通")}

    def _ping_go(self, ip, lbl, detail=None):
        """点 Ping：先占位，后台线程跑完再把结果写回标签（可选把明细贴到文本框）"""
        ip = (ip or "").strip()
        if not lbl or getattr(self, "_ping_busy", None) is not None:
            return
        if not ip:
            lbl.configure(text="先填 IP", fg=WARN)
            return
        self._ping_busy = lbl
        lbl.configure(text="Ping 中…", fg=SUBTEXT)
        if detail is not None:
            self._text_set(detail, "ping %s …\n" % ip)
        threading.Thread(target=self._ping_worker, args=(ip, lbl, detail),
                         daemon=True).start()

    def _ping_worker(self, ip, lbl, detail):
        res = self._ping_host(ip, count=4, wait_ms=800)
        self._ui_thread(self._ping_done, ip, res, lbl, detail)

    def _ping_done(self, ip, res, lbl, detail=None):
        self._ping_busy = None
        try:
            alive = bool(lbl.winfo_exists())
        except Exception:
            alive = False
        if alive:
            if res.get("ok"):
                avg = res.get("avg")
                txt = ("通 %.0f ms" % avg) if avg is not None else "通"
                if res.get("loss"):
                    txt += "（丢 %d%%）" % res["loss"]
                lbl.configure(text=txt, fg=ACCENT)
            else:
                lbl.configure(text="不通", fg=WARN)
        if detail is not None:
            self._text_set(detail, "ping %s\n%s" % (ip, (res.get("raw") or "").rstrip()))

    def _text_set(self, widget, text):
        """只读文本框：改内容时临时解锁"""
        try:
            widget.configure(state="normal")
            widget.delete("1.0", "end")
            widget.insert("end", text)
            widget.configure(state="disabled")
        except Exception:
            pass

    def _local_ip(self):
        """猜本机在用的那张网卡的地址（UDP connect 不发包，拿不到也不报错）"""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("8.8.8.8", 53))
                ip = s.getsockname()[0]
            finally:
                s.close()
            if ip and not ip.startswith("127."):
                return ip
        except Exception:
            pass
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"

    @staticmethod
    def _scan_targets(text):
        """把几种写法摊成 IP 列表：192.168.1 / 192.168.1.0/24 / 192.168.1.10-60 /
        192.168.1.10-192.168.1.60 / 单个 IP；多个用逗号或空格隔开，一次最多 4096 个"""
        text = (text or "").replace("，", ",").replace("；", ",").replace(";", ",")
        parts = [p for p in re.split(r"[,\s]+", text.strip()) if p]
        if not parts:
            raise ValueError("先填要扫的网段，比如 192.168.1")

        def _int(ip):
            a, b, c, d = (int(x) for x in ip.split("."))
            for v in (a, b, c, d):
                if not 0 <= v <= 255:
                    raise ValueError("IP 不合法：%s" % ip)
            return (a << 24) | (b << 16) | (c << 8) | d

        def _str(v):
            return "%d.%d.%d.%d" % ((v >> 24) & 255, (v >> 16) & 255,
                                    (v >> 8) & 255, v & 255)

        out = []
        for p in parts:
            m = re.match(r"^(\d{1,3}(?:\.\d{1,3}){3})/(\d{1,2})$", p)
            if m:
                ip, pre = m.group(1), int(m.group(2))
                if not 8 <= pre <= 30:
                    raise ValueError("掩码只支持 /8 ~ /30")
                bits = 32 - pre
                base = _int(ip) & (~((1 << bits) - 1) & 0xFFFFFFFF)
                out.extend(_str(base + i) for i in range((1 << bits) - 1))  # 掐掉广播
                continue
            m = re.match(r"^(\d{1,3}\.\d{1,3}\.\d{1,3})\.(\d{1,3})-(\d{1,3})$", p)
            if m:
                head, lo, hi = m.group(1), int(m.group(2)), int(m.group(3))
                if not 0 <= lo <= hi <= 255:
                    raise ValueError("区间写反了：%s" % p)
                out.extend("%s.%d" % (head, i) for i in range(lo, hi + 1))
                continue
            m = re.match(r"^(\d{1,3}(?:\.\d{1,3}){3})-(\d{1,3}(?:\.\d{1,3}){3})$", p)
            if m:
                a, b = _int(m.group(1)), _int(m.group(2))
                if b < a:
                    raise ValueError("区间写反了：%s" % p)
                out.extend(_str(x) for x in range(a, b + 1))
                continue
            if re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}$", p):
                _int(p + ".0")                      # 顺手校验每一段 0~255
                out.extend("%s.%d" % (p, i) for i in range(0, 255))
                continue
            if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", p):
                _int(p)
                out.append(p)
                continue
            raise ValueError("看不懂「%s」：可填 192.168.1、192.168.1.0/24、"
                             "192.168.1.10-60" % p)
        uniq = sorted({_int(x) for x in out})
        if len(uniq) > 4096:
            raise ValueError("一次最多扫 4096 个地址（现在是 %d 个），分几次扫" % len(uniq))
        return [_str(x) for x in uniq]

    def _onlink(self, ip):
        """这个地址是不是跟本机同一网段（同前三段）；不同就得走路由"""
        me = self._local_ip().split(".")
        t = ip.split(".")
        return len(me) == 4 and len(t) == 4 and me[:3] == t[:3]

    def _scan_net(self, spec, hi=None, lo=0, workers=40):
        """扫一段 / 多段地址

        spec：192.168.1（.0~.254）、192.168.1.0/24、192.168.1.10-60，逗号可写多段；
        hi/lo 只给测试用（固定前三段 + 末段区间）。
        本网段：快扫 + ARP + 补 ping；跨网段：ICMP 要穿路由器，每台发 2 个包。
        """
        if getattr(self, "_scan_busy", False):
            return
        try:
            if hi is not None:
                head = (spec or "").strip().rstrip(".")
                if not re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}$", head):
                    raise ValueError("网段要写成 192.168.1 这样（前三段）")
                if any(not 0 <= int(x) <= 255 for x in head.split(".")):
                    raise ValueError("IP 不合法：%s" % head)
                ips = ["%s.%d" % (head, i) for i in range(lo, hi + 1)]
            else:
                ips = self._scan_targets(spec)
        except ValueError as e:
            self._scan_note(str(e), WARN)
            return
        self._scan_busy = True
        self._scan_stop = False
        self._scan_list = []
        self._scan_me_ips(refresh=True)      # 每次开扫重新认一遍本机 IP（换网 / 插拔网线都能跟上）
        tree = getattr(self, "_scan_tree", None)
        if tree is not None:
            try:
                tree.delete(*tree.get_children())
            except Exception:
                pass
        self._scan_note("扫描 0/%d …" % len(ips), SUBTEXT)
        threading.Thread(target=self._scan_worker, args=(ips, workers),
                         daemon=True).start()

    def _scan_worker(self, ips, workers):
        found = {}                      # ip -> 平均延迟（ARP 捞到的记 None）
        lock = threading.Lock()
        onlink = self._onlink(ips[0])
        ipset = set(ips)

        def sweep(targets, count, wait_ms, conc, tag):
            """一轮：并发 ping 这批地址，期间回一个就立刻进表"""
            n = len(targets)
            if not n:
                return
            done = [0]

            def one(ip):
                if self._scan_stop:
                    return
                r = self._ping_host(ip, count=count, wait_ms=wait_ms)
                ok = bool(r.get("ok"))
                if ok:
                    with lock:
                        found[ip] = r.get("avg")
                    self._ui_thread(self._scan_hit, ip, r.get("avg"))
                with lock:
                    done[0] += 1
                    d = done[0]
                if d % 8 == 0 or d == n:
                    self._ui_thread(self._scan_note,
                                    "%s %d/%d · 已找到 %d 台" % (tag, d, n, len(found)),
                                    SUBTEXT)

            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=conc) as ex:
                list(ex.map(one, targets))

        try:
            if onlink:
                # 本网段：每台 1 个包（快），没回的靠 ARP 兜底
                sweep(ips, 1, 400, workers, "扫描")
            else:
                # 跨网段：ICMP 得穿路由器，丢一个包就整台漏，每台发 2 个包
                sweep(ips, 2, 450, min(96, max(48, workers)), "扫描")
            if not self._scan_stop and onlink and os.name == "nt":
                # 本网段才有 ARP 可查：看得见、但 ping 没回的先列「ARP 在线」，再补几个包
                arp = self._arp_ips(".".join(self._local_ip().split(".")[:3]))
                only = sorted((ip for ip in arp if ip in ipset and ip not in found),
                              key=lambda s: tuple(int(x) for x in s.split(".")))
                for ip in only:
                    found[ip] = None
                    self._ui_thread(self._scan_hit, ip, None, "ARP")
                if only:
                    self._ui_thread(self._scan_note,
                                    "补 ping %d 台 ARP 邻居 …" % len(only), SUBTEXT)
                    self._retry_hosts(only, found, lock)
            elif not self._scan_stop and onlink:
                # 没有 ARP 表可用（非 Windows）：把没回的按 2 个包补扫一遍
                miss = [ip for ip in ips if ip not in found]
                sweep(miss, 2, 500, max(8, workers // 2), "补扫")
        except Exception as e:
            self._ui_thread(self._scan_note, "扫描出错：%s" % e, WARN)

        cnt = len(found)
        msg = "扫描完成 · 找到 %d 台" % cnt
        if not onlink:
            msg += "（跨网段只能靠 ICMP，拦 ping 的会漏）"
        elif cnt:
            msg += "（标「ARP 在线」的只答 ARP、不回 ping）"
        self._ui_thread(self._scan_note, msg, ACCENT if cnt else SUBTEXT)
        self._ui_thread(self._scan_finish)

    def _retry_hosts(self, ips, found, lock):
        """对 ARP 里看见的机器再发 3 个包（等待 600 ms），拿到延迟就把「ARP」换成真实毫秒"""
        from concurrent.futures import ThreadPoolExecutor

        def one(ip):
            if self._scan_stop:
                return
            r = self._ping_host(ip, count=3, wait_ms=600)
            if r.get("ok"):
                with lock:
                    found[ip] = r.get("avg")
                self._ui_thread(self._scan_upd, ip, r.get("avg"))

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(ips)))) as ex:
            list(ex.map(one, ips))

    def _scan_upd(self, ip, avg):
        """某台从「ARP」升级成真实延迟：改已有那一行，不新增"""
        tree = getattr(self, "_scan_tree", None)
        if tree is None:
            return
        try:
            for k in tree.get_children():
                if self._scan_plain(tree.item(k, "values")[0]) == ip:
                    tree.set(k, "ms", ("%.0f ms" % avg) if avg is not None else "ARP 在线")
                    return
        except Exception:
            pass

    @staticmethod
    def _arp_ips(subnet):
        """从这个网段的 ARP 缓存里挑出邻居（答过 ARP 说明机器在，哪怕 ICMP 不回）"""
        ips = set()
        if os.name != "nt":
            return ips
        try:
            out = subprocess.run(["arp", "-a"], capture_output=True, timeout=10,
                                 creationflags=0x08000000)
        except Exception:
            return ips
        text = ""
        for enc in ("gbk", "utf-8"):
            try:
                text = out.stdout.decode(enc)
                break
            except Exception:
                text = out.stdout.decode(enc, "ignore")
        pat = re.compile(r"^\s*(\d{1,3}(?:\.\d{1,3}){3})\s+"
                         r"([0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2}){5})\s+(\S+)")
        for line in text.splitlines():
            m = pat.match(line)
            if not m:
                continue
            ip, mac, kind = m.groups()
            if not ip.startswith(subnet + "."):
                continue
            if mac.upper() == "00-00-00-00-00-00":
                continue
            if kind.lower() in ("static", "静态"):
                continue
            ips.add(ip)
        return ips

    def _scan_finish(self):
        self._scan_busy = False
        tree = getattr(self, "_scan_tree", None)
        if tree is None:
            return
        try:
            rows = []
            for k in tree.get_children():
                vals = tree.item(k, "values")
                try:
                    key = tuple(int(x) for x in self._scan_plain(vals[0]).split("."))
                except Exception:
                    key = (999,)
                rows.append((key, vals))
            for k in tree.get_children():
                tree.delete(k)
            for i, (_key, vals) in enumerate(sorted(rows, key=lambda r: r[0])):
                tree.insert("", "end", values=vals, tags=("odd",) if i % 2 else ())
        except Exception:
            pass

    def _scan_hit(self, ip, avg, via=""):
        """扫到一台就插一行；via 有值（如 ARP）时延迟列改成标出来源"""
        tree = getattr(self, "_scan_tree", None)
        if tree is None:
            return
        try:
            col = ("ARP 在线" if via == "ARP" else via) or (
                ("%.0f ms" % avg) if avg is not None else "—")
            tree.insert("", "end", values=(self._scan_ip_text(ip), col))
        except Exception:
            pass

    # ---------- 扫描结果里的 IP 文本：本机地址后面注「（本机）」 ----------
    ME_SUFFIX = "（本机）"
    ME_RE = re.compile(r"（本机[^）]*）")

    def _scan_me_ips(self, refresh=False):
        """{本机 IP: 网卡名}（缓存；每次开扫时刷新一次）"""
        if refresh or getattr(self, "_scan_me_cache", None) is None:
            try:
                m = dict(local_ipv4_adapters())
            except Exception:
                m = {}
            m.setdefault("127.0.0.1", "")
            self._scan_me_cache = m
        return self._scan_me_cache

    def _scan_ip_text(self, ip):
        """表格里显示的 IP：是本机自己就补一句（本机·网卡名）

        一台机器挂了两块网卡（比如有线 + VMware 虚拟网卡）都落在同一网段时，
        两条都是本机，靠后面的网卡名区分。
        """
        ip = str(ip or "").strip()
        me = self._scan_me_ips()
        if ip not in me:
            return ip
        nic = str(me.get(ip) or "").strip()
        if len(nic) > 14:
            nic = nic[:14] + "…"
        return "%s（本机·%s）" % (ip, nic) if nic else "%s%s" % (ip, self.ME_SUFFIX)

    def _scan_plain(self, text):
        """把「192.168.1.5（本机·以太网 3）」还原成纯 IP（复制 / 比对 / 排序都用它）"""
        return self.ME_RE.sub("", str(text or "")).strip()

    def _scan_note(self, text, color=None):
        lab = getattr(self, "_scan_lbl", None)
        self._scan_last_note = text
        if lab is None:
            return
        try:
            lab.configure(text=text, fg=color or SUBTEXT)
        except Exception:
            pass

    def _scan_flash(self, text):
        """复制完在进度行闪一下「已复制 … 」，1.8 秒后恢复原来的进度文字"""
        lab = getattr(self, "_scan_lbl", None)
        if lab is None:
            return
        prev = getattr(self, "_scan_last_note", "")
        try:
            lab.configure(text=text, fg=ACCENT)
        except Exception:
            return

        def _back():
            try:
                if lab.winfo_exists():
                    lab.configure(text=prev, fg=SUBTEXT)
            except Exception:
                pass
        try:
            self.root.after(1800, _back)
        except Exception:
            pass

    def _scan_menu(self, event):
        """右键：复制 IP / 复制 IP+延迟 / 复制全部"""
        tree = getattr(self, "_scan_tree", None)
        if tree is None:
            return
        try:
            row = tree.identify_row(event.y)
            if row:
                tree.selection_set(row)
                tree.focus(row)
            menu = getattr(self, "_scan_menu_obj", None)
            if menu is None or not menu.winfo_exists():
                menu = tk.Menu(tree, tearoff=0)
                menu.add_command(label="复制 IP", command=lambda: self._scan_copy("ip"))
                menu.add_command(label="复制 IP + 延迟",
                                 command=lambda: self._scan_copy("both"))
                menu.add_separator()
                menu.add_command(label="复制全部", command=lambda: self._scan_copy("all"))
                self._scan_menu_obj = menu
            menu.tk_popup(event.x_root, event.y_root)
        except Exception:
            pass

    def _scan_copy(self, mode="ip"):
        """把扫描结果放进剪贴板：ip=只要地址，both=地址+延迟，all=整表（制表符分隔）"""
        tree = getattr(self, "_scan_tree", None)
        if tree is None:
            return ""
        try:
            rows = [tree.item(k, "values") for k in tree.get_children()]
            if not rows:
                self._scan_flash("表里还没有结果，先扫一遍")
                return ""
            if mode == "all":
                text = "\n".join("%s\t%s" % (self._scan_plain(r[0]), r[1]) for r in rows)
                n = len(rows)
            else:
                sel = list(tree.selection())
                if not sel:
                    focus = tree.focus()
                    sel = [focus] if focus else []
                picked = [tree.item(k, "values") for k in sel] or rows[:1]
                if mode == "both":
                    text = "\n".join("%s\t%s" % (self._scan_plain(r[0]), r[1])
                                     for r in picked)
                else:
                    text = "\n".join(self._scan_plain(r[0]) for r in picked)
                n = len(picked)
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self._scan_flash("已复制 %d 个 IP%s" % (
                n, "" if mode == "ip" else "（含延迟）"))
            return text
        except Exception:
            return ""

    def _style_comm_buttons(self, mode):
        """页面下拉框跟着当前页走（彩色小竖条 = 这一页的色标）"""
        try:
            self.page_var.set(PAGE_NAME.get(mode, PAGE_NAME["udp"]))
            self.page_mark.configure(bg=CHAN_COLOR.get(mode, BORDER))
            self.page_tip.configure(text=CHIP_TIP.get(mode, ""))
        except Exception:
            pass

    def _on_page_pick(self, event=None):
        """下拉框选了哪一页就切到哪一页"""
        name = self.page_var.get()
        for k, t in PAGES:
            if t == name:
                if k != self.comm:
                    self._set_comm(k)
                return
        self._style_comm_buttons(self.comm)

    def _set_comm(self, mode):
        """切页：每页各有连接参数、报文规则、数据定义；数据 / 报文流 / 解析结果也各归各的

        后台照样可以几路一起跑（UDP 监听 + TCP 服务端 + RTU 轮询），只是数据显示在各自那一页。
        """
        mode = {"UDP": "udp", "Modbus RTU": "mb", "串口": "mb", "Modbus TCP": "mt"}.get(mode, mode)
        if mode not in CHAN_KEYS:
            mode = "udp"
        old = getattr(self, "comm", "udp")
        built = getattr(self, "_page_built", False)
        if mode == old and built:
            return
        self._page_built = True
        if old in RAW_CHANS and old != mode:
            self._stash_rules(old)          # 旧页的规则先存好，后台还要按它解析
        self.comm = mode
        if mode in RAW_CHANS:
            self.raw_mode = RAW_MODE_OF[mode]
        modbus = mode in MODBUS_CHANS

        self._style_comm_buttons(mode)
        self.udp_params.pack_forget()
        self.mb_params.pack_forget()
        self.mt_params.pack_forget()
        self.can_params.pack_forget()
        # PLC / OPC UA 这两页的连接参数都在左栏卡片里，顶栏这一行干脆收起来，
        # 别留一条空白带（以前这行空着还占着高度，看着像界面缺了一块）
        try:
            if mode in ("ind", "ua"):
                self.params_holder.pack_forget()
            elif not self.params_holder.winfo_ismapped():
                self.params_holder.pack(side="top", fill="x", padx=PAD + 2, pady=(0, 9))
        except Exception:
            pass
        if modbus:
            if mode == "mt":
                self.mt_params.pack(side="left", fill="y")
            else:
                self.mb_params.pack(side="left", fill="y")
            self.frame_rules.pack_forget()
            self.frame_sender.pack_forget()
            self.frame_can.pack_forget()
            self.frame_ipcfg.pack_forget()
            if getattr(self, "frame_ind", None) is not None:
                self.frame_ind.pack_forget()
            if getattr(self, "frame_ua", None) is not None:
                self.frame_ua.pack_forget()
            if mode == "mt":
                self.frame_mbrtu.pack_forget()
                self.frame_mbtcp.pack(side="top", fill="x", pady=(0, GAP),
                                      before=self.frame_cache)
                self.frame_port.pack_forget()
                self.stat_left.configure(text="Modbus TCP：填好目标 IP / 端口后点「开始轮询」")
            else:
                self.frame_mbtcp.pack_forget()
                self.frame_mbrtu.pack(side="top", fill="x", pady=(0, GAP),
                                      before=self.frame_cache)
                self.frame_port.pack(side="top", fill="x", pady=(0, GAP), before=self.frame_cache)
                self._sp_refresh_buttons()
                self.stat_left.configure(text="Serial Port：在左栏「端口配置」里点「打开」，一个口一套解析方式")
        elif mode == "ind":
            for _w in (self.udp_params, self.mb_params, self.mt_params, self.can_params):
                _w.pack_forget()
            self._build_ind_card()
            for _f in (self.frame_rules, self.frame_sender, self.frame_ipcfg,
                       self.frame_can, self.frame_mbrtu, self.frame_mbtcp, self.frame_port):
                _f.pack_forget()
            if getattr(self, "frame_ua", None) is not None:
                self.frame_ua.pack_forget()
            self.frame_ind.pack(side="top", fill="x", pady=(0, GAP), before=self.frame_cache)
            self._ind_refresh()
            self.stat_left.configure(text="PLC协议：左栏加设备 → 选协议 → 填地址表 → 开始轮询")
        elif mode == "ua":
            for _w in (self.udp_params, self.mb_params, self.mt_params, self.can_params):
                _w.pack_forget()
            self._build_ind_card("ua")
            for _f in (self.frame_rules, self.frame_sender, self.frame_ipcfg,
                       self.frame_can, self.frame_mbrtu, self.frame_mbtcp, self.frame_port):
                _f.pack_forget()
            if getattr(self, "frame_ind", None) is not None:
                self.frame_ind.pack_forget()
            self.frame_ua.pack(side="top", fill="x", pady=(0, GAP), before=self.frame_cache)
            self._ind_refresh("ua")
            self.stat_left.configure(
                text="OPC UA：左栏加服务端 → 填端点 / 账号 → 加 NodeId → 开始轮询")
        elif mode == "can":
            self.can_params.pack(side="left", fill="y")
            self.frame_mbrtu.pack_forget()
            self.frame_mbtcp.pack_forget()
            self.frame_sender.pack_forget()
            self.frame_ipcfg.pack_forget()
            self.frame_port.pack_forget()
            if getattr(self, "frame_ind", None) is not None:
                self.frame_ind.pack_forget()
            if getattr(self, "frame_ua", None) is not None:
                self.frame_ua.pack_forget()
            self.frame_can.pack(side="top", fill="x", pady=(0, GAP), before=self.frame_cache)
            if not getattr(self, "rules_hidden", False):
                self.frame_rules.pack(side="top", fill="x", pady=(0, GAP),
                                      before=self.frame_cache)
            self._load_rules("can")
            self._on_rule_change()
            if getattr(self, "can_backend", None) is not None:
                self.stat_left.configure(text="CAN 接收中 · %s" % self.can_backend.state_text())
            else:
                self.stat_left.configure(text="CAN：选好转换器 / 波特率后点「开始接收」")
        else:
            self.udp_params.pack(side="left", fill="y")
            self._show_raw_pane(mode)
            self.frame_mbrtu.pack_forget()
            self.frame_mbtcp.pack_forget()
            self.frame_can.pack_forget()
            self.frame_port.pack_forget()
            if getattr(self, "frame_ind", None) is not None:
                self.frame_ind.pack_forget()
            if getattr(self, "frame_ua", None) is not None:
                self.frame_ua.pack_forget()
            if not getattr(self, "rules_hidden", False):
                self.frame_rules.pack(side="top", fill="x", pady=(0, GAP),
                                      before=self.frame_cache)
            self.frame_sender.pack(side="top", fill="x", pady=(0, GAP), before=self.frame_cache)
            self.frame_ipcfg.pack(side="top", fill="x", pady=(0, GAP), before=self.frame_cache)
            self._load_rules(mode)          # 这一页自己的规则 / 字段名 / 数据定义
            self._raw_ready_text()
            self._on_rule_change()

        self._sec_order_apply()         # 左栏卡片按用户拖过的顺序摆
        self._update_run_state()
        self._fill_stream_from_buf()
        if hasattr(self, "parse_tree"):
            self._rebuild_view()            # 解析结果只列当前这一页的数据项
        # Modbus 界面下没有“自定义数据定义”那套，把该页藏起来（其它页照常在跑）
        self._modbus_page = modbus
        self._tab_apply()
        self._save_config()
        self.root.after_idle(self._resize_to_fit)

    def _chan_live(self):
        """各路当前在不在跑：src -> (状态文案, 是否运行, 颜色)

        胶囊只显示「在跑」的那几路：启动哪个协议，就出现哪个胶囊。
        """
        up_c = self._tcpc_up()
        return {
            "udp": ("● 监听中", bool(getattr(self, "sock", None)), ACCENT2),
            "tcpc": ("● 已连接" if up_c else "● 连接中",
                     self._alive(getattr(self, "tcpc_thread", None)), ACCENT2),
            "tcps": ("● 监听中", self._alive(getattr(self, "tcps_thread", None)), ACCENT2),
            "mb": ("● 轮询中", self._alive(getattr(self, "mb_thread", None)) or bool(
                [p for p in (getattr(self, "_sp_th", None) or {}) if self._sp_running(p)]),
                ACCENT),
            "mt": ("● 轮询中", self._alive(getattr(self, "mt_thread", None)), WARN),
            "can": ("● 接收中", getattr(self, "can_backend", None) is not None,
                    CHAN_COLOR["can"]),
            "ind": ("● 轮询中",
                    bool([t for t in (getattr(self, "ind_th", None) or {}).values()
                          if self._alive(t)]),
                    CHAN_COLOR["ind"]),
            "ua": ("● 轮询中",
                   bool([t for t in (self._plc_g("ua", "th", {}) or {}).values()
                         if self._alive(t)]),
                   CHAN_COLOR["ua"]),
        }

    def _refresh_pane_state(self):
        """解析结果上面那排胶囊：「● 监听中 / ● 已连接 / ● 轮询中 / ○ 未启用」"""
        labels = getattr(self, "pane_state", None)
        if not labels:
            return
        try:
            info = self._chan_live()
        except Exception:                   # 界面还没建全（启动早期）
            return
        for src, (txt, on, col) in info.items():
            lbls = []
            lbl = labels.get(src)
            if lbl is not None:
                lbls.append(lbl)
            lbls.extend((getattr(self, "pane_state_extra", None) or {}).get(src, []))
            text = txt if on else "○ 未启用"
            key = (text, col if on else SUBTEXT)
            for lbl in lbls:
                if getattr(lbl, "_last", None) == key:
                    continue                # 没变就不动，省 Tk 重排
                lbl._last = key
                lbl.configure(text=key[0], fg=key[1])
        # 当前这一页的胶囊描边加亮（点哪页看哪页，别串了）
        self._chip_hl(labels, getattr(self, "comm", "udp"))
        # 只留「在跑」的那几颗：启动哪个协议就出现哪个胶囊
        self._chips_sync()

    @staticmethod
    def _alive(th):
        """线程是否还在跑（线程对象留着不代表还在跑，比如串口没打开就退出了）"""
        return bool(th) and th.is_alive()

    def _update_run_state(self):
        """按钮文字与右上角状态：五路各自独立，可以同时监听 + 轮询"""
        running_here = self._page_running()
        if self.comm in MODBUS_CHANS or self.comm == "ua":
            self.btn_listen.configure(text="停止轮询" if running_here else "开始轮询")
        elif self.comm == "tcpc":
            self.btn_listen.configure(text="断开连接" if running_here else "连接")
        elif self.comm == "can":
            self.btn_listen.configure(text="停止接收" if running_here else "开始接收")
        else:
            self.btn_listen.configure(text="停止监听" if running_here else "开始监听")
        # 状态胶囊只写「当前这一页」那一路，别的通道不往后面接
        here, idle = "", "未运行"
        if self.comm == "udp":
            idle = "UDP 未监听"
            if self.sock:
                here = "UDP %s" % (self.port_var.get() or "?")
        elif self.comm == "tcpc":
            idle = "TCP 未连接"
            if self._alive(self.tcpc_thread):
                here = "TCP客户端→%s" % (self.tcpc_port_var.get() or "?")
        elif self.comm == "tcps":
            idle = "TCP 未监听"
            if self._alive(self.tcps_thread):
                with self._tcps_lock:
                    n = len(self.tcps_clients)
                here = "TCP服务端 %s%s" % (self.tcps_port_var.get() or "?",
                                          ("·%d 客户端" % n) if n else "")
        elif self.comm == "mt":
            idle = "Modbus TCP 未轮询"
            if self._alive(self.mt_thread):
                here = "Modbus TCP %s" % (self.tcp_port_var.get() or "502")
        elif self.comm == "mb":
            idle = "Serial Port 未打开"
            ports = [p for p in (getattr(self, "_sp_th", None) or {}) if self._sp_running(p)]
            if not ports and self._alive(self.mb_thread) and self._mb_live:
                ports = [self._mb_live.split()[0]]
            if ports:
                here = "Serial Port " + "、".join(ports)
        elif self.comm == "can":
            idle = "CAN 未打开"
            if getattr(self, "can_backend", None) is not None:
                here = "CAN %s" % (getattr(self, "_can_live", "") or self._can_back_key())
        elif self.comm == "ind":
            idle = "PLC协议 未连接"
            n_on = len([t for t in (getattr(self, "ind_th", None) or {}).values()
                        if self._alive(t)])
            if n_on:
                here = "PLC协议 · %d 台轮询中" % n_on
        elif self.comm == "ua":
            idle = "OPC UA 未连接"
            n_on = len([t for t in (self._plc_g("ua", "th", {}) or {}).values()
                        if self._alive(t)])
            if n_on:
                here = "OPC UA · %d 台轮询中" % n_on
        else:
            if self._alive(self.mb_thread):
                here = "Serial Port " + (self._mb_live.split()[0] if self._mb_live else "?")
        text = here or idle
        if len(text) > 52:                      # 状态胶囊不换行，太长就掐尾
            text = text[:51] + "…"
        self.badge.configure(text=text, fg=ACCENT if here else SUBTEXT)
        self._refresh_pane_state()

    def _page_running(self):
        """当前这一页对应的那一路是不是在跑"""
        if self.comm == "udp":
            return bool(self.sock)
        if self.comm == "tcpc":
            return self._alive(self.tcpc_thread)
        if self.comm == "tcps":
            return self._alive(self.tcps_thread)
        if self.comm == "mt":
            return self._alive(self.mt_thread)
        if self.comm == "can":
            return getattr(self, "can_backend", None) is not None
        if self.comm == "mb":
            return self._alive(self.mb_thread) or self._sp_any_running()
        if self.comm in ("ind", "ua"):
            return any(self._alive(t) for t in (self._plc_g(self.comm, "th", {}) or {}).values())
        return self._alive(self.mb_thread)

    def _build_main(self):
        main = tk.Frame(self.root, bg=BG)
        main.pack(side="top", fill="both", expand=True, padx=PAD + 2, pady=(GAP, 8))
        main.columnconfigure(0, weight=0, minsize=LEFT_W + 12)
        main.columnconfigure(1, weight=0)
        main.columnconfigure(2, weight=1)
        main.rowconfigure(0, weight=1)

        holder = tk.Frame(main, bg=BG, width=LEFT_W + 12)
        holder.grid(row=0, column=0, sticky="nsew")
        holder.grid_propagate(False)
        self.left_holder = holder
        self.left_canvas = tk.Canvas(holder, bg=BG, highlightthickness=0, bd=0,
                                     width=LEFT_W)
        vsb = ttk.Scrollbar(holder, orient="vertical", command=self.left_canvas.yview)
        self.left_vsb = vsb
        self.left_canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y", padx=(5, 0))
        self.left_canvas.pack(side="left", fill="both", expand=True)

        # 左右之间的分隔条：按住左右拖，左栏宽度跟着变（宽度记进配置）
        # 平时就是一条 2 px 的细线，鼠标扫过 / 拖动时才微微亮一点，别整根发绿
        split = tk.Frame(main, bg=BG, width=12, cursor="sb_h_double_arrow")
        split.grid(row=0, column=1, sticky="ns")
        self.left_split = split
        line = tk.Frame(split, bg=BORDER, width=2, cursor="sb_h_double_arrow")
        line.place(relx=0.5, y=0, relheight=1.0, anchor="n")
        self.left_split_line = line
        for w in (split, line):
            w.bind("<ButtonPress-1>", self._split_begin)
            w.bind("<B1-Motion>", self._split_move)
            w.bind("<ButtonRelease-1>", self._split_end)
            w.bind("<Enter>", self._split_hover_enter)
            w.bind("<Leave>", self._split_hover_leave)

        left = tk.Frame(self.left_canvas, bg=BG)
        self.left_frame = left
        self.left_window = self.left_canvas.create_window((0, 0), window=left, anchor="nw")
        left.bind("<Configure>", lambda e: self._on_left_configure())
        self.left_canvas.bind("<Configure>", lambda e: self.left_canvas.itemconfigure(
            self.left_window, width=e.width))
        for w in (self.left_canvas, left):
            w.bind("<Enter>", lambda e: self.left_canvas.bind_all(
                "<MouseWheel>", self._left_wheel))
            w.bind("<Leave>", lambda e: self.left_canvas.unbind_all("<MouseWheel>"))

        self._build_latest(left)        # 数据刷新放最上面：进来就能看到，不用滚到底
        self._build_rules(left)
        # 「报文规则」已经搬进「按来源 IP 设置…」那个小窗（每个 IP 各一份），
        # 主页面不再摆这张卡片：控件照样建好（老配置 / 内部逻辑还要用），只是不显示
        self.rules_hidden = True
        try:
            self.frame_rules.pack_forget()
        except Exception:
            pass
        self._build_sender(left)
        self._build_modbus_left(left)
        self._build_can_left(left)
        self._build_cache(left)
        self._build_ipcfg(left)         # 协议配置：每个来源 IP 一行（原「按来源 IP」那个窗）
        self._build_port_cfg(left)      # 端口配置：可以同时开多个串口（Modbus RTU 页显示）

        right = tk.Frame(main, bg=BG)
        right.grid(row=0, column=2, sticky="nsew")

        # 标签栏：选中项亮底 + 绿字 + 下方一条绿线，比 ttk 自带的那排干净
        self.tabbar = tk.Frame(right, bg=BG)
        self.tabbar.pack(side="top", fill="x")
        self._tab_cells = []
        self.tab_order = list(range(5))      # 标签显示顺序（可以拖动换），和页面索引分开存
        for i, name in enumerate(("报文流", "解析结果", "数据定义", "报警", "仪表板")):
            cell = tk.Frame(self.tabbar, bg=BG)
            cell.grid(row=0, column=i, padx=(0, 2), sticky="w")
            btn = tk.Button(cell, text=name, bd=0, relief="flat", padx=18, pady=6,
                            cursor="hand2", bg=BG, fg=SUBTEXT, font=SMALL,
                            activebackground=PANEL2, activeforeground=TEXT,
                            command=lambda k=i: self.notebook.select(k))
            btn.pack(side="top", fill="x")
            line = tk.Frame(cell, bg=BG, height=2)
            line.pack(side="top", fill="x")
            for w in (cell, btn):
                w.bind("<ButtonPress-1>", lambda e, k=i: self._tab_drag_begin(e, k), add="+")
                w.bind("<B1-Motion>", lambda e, k=i: self._tab_drag_move(e, k), add="+")
                w.bind("<ButtonRelease-1>", lambda e: self._tab_drag_end(e), add="+")
            self._tab_cells.append((cell, btn, line))

        self.notebook = TabHost(right)
        self.notebook.pack(side="top", fill="both", expand=True)
        try:
            self.notebook.bind("<<NotebookTabChanged>>", self._refresh_tabbar)
        except Exception:
            pass
        self._build_tab_stream()
        self._build_tab_parsed()
        self._build_tab_defs()
        self._build_tab_alarm()
        self._build_tab_dash()
        self.root.after(60, self._refresh_tabbar)

    def _on_left_configure(self):
        self.left_canvas.configure(scrollregion=self.left_canvas.bbox("all"))
        self.root.after_idle(self._sync_left_scroll)

    def _left_wheel(self, event):
        self.left_canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    # ---------- 左右分隔条：按住左右拖，左栏变宽 / 变窄 ----------
    def _split_hover(self, on):
        """分隔条：平时一条灰线，鼠标在它上面（或正拖着）时才亮一点"""
        line = getattr(self, "left_split_line", None)
        if line is None:
            return
        try:
            line.configure(bg=SPLIT_HL if on else BORDER)
        except Exception:
            pass

    def _split_hover_enter(self, event=None):
        self._split_hover(True)

    def _split_hover_leave(self, event=None):
        # 鼠标只是从条子挪到里面那根线（或反过来），不算离开
        try:
            w = self.root.winfo_containing(event.x_root, event.y_root)
        except Exception:
            w = None
        if w is not None and (w is getattr(self, "left_split", None)
                              or w is getattr(self, "left_split_line", None)):
            return
        self._split_hover(False)

    def _split_begin(self, event):
        self._split_drag = {"x0": event.x_root, "w0": getattr(self, "left_w", LEFT_W)}
        self._split_hover(True)

    def _split_move(self, event):
        d = getattr(self, "_split_drag", None)
        if not d:
            return
        self._apply_left_w(d["w0"] + (event.x_root - d["x0"]))

    def _split_end(self, event=None):
        if getattr(self, "_split_drag", None) is None:
            return
        self._split_drag = None
        self._apply_left_w(getattr(self, "left_w", LEFT_W), save=True)
        self._split_hover(False)

    def _apply_left_w(self, w, save=False):
        """把左栏宽度设成 w（夹在 320 与「窗口宽 - 右栏最少 420」之间）"""
        tot = self.root.winfo_width()
        if tot < 700:                       # 窗口还没排好版，按常用宽度算上限
            tot = 1240
        lo = 320
        hi = max(lo + 40, tot - 420)
        w = int(max(lo, min(hi, w or LEFT_W)))
        if w == getattr(self, "left_w", None) and not save:
            return
        self.left_w = w
        try:
            self.left_holder.master.columnconfigure(0, minsize=w + 12)
            self.left_holder.configure(width=w + 12)
            self.left_canvas.configure(width=w)
            self.left_canvas.itemconfigure(self.left_window, width=w)
        except Exception:
            pass
        self._left_reflow_wrap(w)
        try:
            self._on_left_configure()
        except Exception:
            pass
        if save and not getattr(self, "selftest", False):
            self._save_config()

    def _left_reflow_wrap(self, w=None):
        """左栏的说明文字按新宽度重新折行，别一拉宽就留一大片空白 / 拉窄就被切掉"""
        root = getattr(self, "left_frame", None)
        if root is None:
            return
        wrap = max(180, int(w or getattr(self, "left_w", LEFT_W)) - 2 * PAD - 20)

        def walk(par):
            for c in par.winfo_children():
                if isinstance(c, tk.Label):
                    try:
                        if int(c.cget("wraplength")) > 0:
                            c.configure(wraplength=wrap)
                    except Exception:
                        pass
                walk(c)

        walk(root)

    def _section(self, parent, title, pady=(0, GAP)):
        """左栏的一张卡片：标题行（点一下折叠）+ 细分隔线 + 内容区（内容往 f.body 里放）"""
        f = tk.Frame(parent, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        f.pack(side="top", fill="x", pady=pady)
        head = tk.Frame(f, bg=PANEL, cursor="hand2")
        head.pack(fill="x")
        arrow = tk.Label(head, text="▼", bg=PANEL, fg=SUBTEXT,
                         font=("Microsoft YaHei UI", 6), cursor="hand2")
        arrow.pack(side="left", padx=(PAD - 4, 7), pady=(9, 7))
        ttl = tk.Label(head, text=title, bg=PANEL, fg=TEXT, font=TITLE_FONT,
                       cursor="hand2")
        ttl.pack(side="left", pady=(8, 6))
        sep = tk.Frame(f, bg=BORDER, height=1)
        sep.pack(fill="x")
        body = tk.Frame(f, bg=PANEL)
        body.pack(fill="x", padx=PAD, pady=(6, 7))
        f.body = body
        f.title = title
        self._sec_rows[title] = {"head": head, "arrow": arrow, "sep": sep,
                                 "body": body, "frame": f, "pady": pady}

        def hover(on):
            col = PAL["active"] if on else PANEL
            for w in (head, arrow, ttl):
                try:
                    w.configure(bg=col)
                except Exception:
                    pass

        for w in (head, arrow, ttl):
            w.bind("<ButtonPress-1>", lambda e, t=title: self._sec_drag_begin(e, t))
            w.bind("<B1-Motion>", self._sec_drag_move)
            w.bind("<ButtonRelease-1>", self._sec_drag_end)
            w.bind("<Enter>", lambda e: hover(True))
            w.bind("<Leave>", lambda e: hover(False))
        self._sec_fold_apply(title)
        return f

    # ---------- 左栏卡片：点标题折叠，按住上下拖换位置 ----------
    def _sec_titles_in_order(self):
        """当前左栏从上到下的卡片标题（只算这一页显示出来的）"""
        if not self._sec_rows:
            return []
        f2t = {r["frame"]: t for t, r in self._sec_rows.items() if r.get("frame") is not None}
        packed = [f for f in f2t if f.winfo_manager() == "pack"]
        if not packed:
            return []
        master = packed[0].master
        return [f2t[w] for w in master.pack_slaves() if w in f2t]

    def _sec_order_apply(self):
        """按存下来的顺序把这一页的卡片重排；没存过的保持原样"""
        order = (getattr(self, "sec_order", None) or {}).get(getattr(self, "comm", "udp")) or []
        if not order:
            return
        now = self._sec_titles_in_order()
        if not now:
            return
        seq = [t for t in order if t in now] + [t for t in now if t not in order]
        if seq == now:
            return
        frames = [self._sec_rows[t]["frame"] for t in seq]
        if getattr(self, "rules_hidden", False):
            frames = [f for f in frames if f is not getattr(self, "frame_rules", None)]
        if getattr(self, "comm", "udp") not in RAW_CHANS:
            frames = [f for f in frames if f is not getattr(self, "frame_ipcfg", None)]
        for f in frames:
            f.pack_forget()
        for f in frames:
            f.pack(side="top", fill="x", pady=(0, GAP))
        try:
            self._on_left_configure()
        except Exception:
            pass

    def _sec_drag_begin(self, event, title):
        r = (getattr(self, "_sec_rows", None) or {}).get(title)
        if not r or r.get("frame") is None:
            return
        self._sec_drag = {"title": title, "frame": r["frame"], "y0": event.y_root,
                          "moved": False}

    def _sec_drag_move(self, event):
        d = getattr(self, "_sec_drag", None)
        if not d:
            return
        if not d["moved"]:
            if abs(event.y_root - d["y0"]) < 6:
                return                # 手没抖开：还是当点击折叠
            d["moved"] = True
            try:
                d["frame"].configure(cursor="fleur")
            except Exception:
                pass
        cur = d["frame"]
        f2t = {r["frame"]: t for t, r in self._sec_rows.items() if r.get("frame") is not None}
        siblings = [w for w in cur.master.pack_slaves()
                    if w in f2t and w.winfo_ismapped() and w is not cur]
        if not siblings:
            return
        before = None
        for w in siblings:
            if event.y_root < w.winfo_rooty() + w.winfo_height() / 2:
                before = w
                break
        try:
            if before is not None:
                cur.pack_configure(before=before)
            else:
                cur.pack_configure(after=siblings[-1])
        except Exception:
            pass

    def _sec_drag_end(self, event=None):
        d = getattr(self, "_sec_drag", None)
        self._sec_drag = None
        if not d:
            return
        try:
            d["frame"].configure(cursor="hand2")
        except Exception:
            pass
        if not d.get("moved"):
            self._sec_fold_toggle(d["title"])
            return
        seq = self._sec_titles_in_order()
        if seq:
            page = getattr(self, "comm", "udp")
            self.sec_order[page] = seq
            self._save_config()
        try:
            self._on_left_configure()
        except Exception:
            pass

    def _sec_fold_toggle(self, title):
        """点标题折叠 / 展开这张卡片，状态写进配置，下次打开还是一样"""
        self.sec_fold[title] = not bool(self.sec_fold.get(title, False))
        self._sec_fold_apply(title)
        self._save_config()

    def _sec_fold_apply(self, title):
        r = (getattr(self, "_sec_rows", None) or {}).get(title)
        if not r:
            return
        folded = bool((getattr(self, "sec_fold", None) or {}).get(title, False))
        r["arrow"].configure(text="▶" if folded else "▼")
        if folded:
            r["sep"].pack_forget()
            r["body"].pack_forget()
        else:
            if not r["sep"].winfo_ismapped():
                r["sep"].pack(fill="x")
            if not r["body"].winfo_ismapped():
                r["body"].pack(fill="x", padx=PAD, pady=(6, 7))
        try:
            self._on_left_configure()
        except Exception:
            pass

    def _sec_fold_apply_all(self):
        for t in list((getattr(self, "_sec_rows", None) or {}).keys()):
            self._sec_fold_apply(t)

    def _build_rules(self, parent):
        f = self._section(parent, "报文规则", pady=(0, GAP))
        self.frame_rules = f
        b = f.body

        def sym(label, svar, hvar):
            row = tk.Frame(b, bg=PANEL)
            row.pack(fill="x", pady=(0, 3))
            _ui_text(row, label).pack(side="left")
            ckbutton(row, text="十六进制", variable=hvar,
                     command=self._on_rule_change).pack(side="right")
            e = ttk.Entry(b, textvariable=svar, font=MONO)
            e.pack(fill="x", pady=(0, 6))
            return e

        self.head_hex = tk.BooleanVar(value=True)
        self.head_var = tk.StringVar(value="68")
        sym("帧头（报文开始）", self.head_var, self.head_hex)
        self.head_var.trace_add("write", lambda *a: self._on_rule_change())

        self.tail_hex = tk.BooleanVar(value=True)
        self.tail_var = tk.StringVar(value="0D 0A")
        sym("帧尾（报文结束）", self.tail_var, self.tail_hex)
        self.tail_var.trace_add("write", lambda *a: self._on_rule_change())

        self.sep_hex = tk.BooleanVar(value=False)
        self.sep_var = tk.StringVar(value=",")
        sym("字段分隔符（字段之间那个符号）", self.sep_var, self.sep_hex)
        self.sep_var.trace_add("write", lambda *a: self._on_rule_change())

        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x", pady=(0, 7))
        _ui_text(row, "帧头后跳过（字节）").pack(side="left")
        self.drop_var = tk.StringVar(value="0")
        ttk.Entry(row, textvariable=self.drop_var, width=5, font=MONO,
                  justify="center").pack(side="left", padx=(8, 8))
        _ui_text(row, "一般填 0", font=TINY).pack(side="left")
        self.drop_var.trace_add("write", lambda *a: self._on_rule_change())

        self.names_var = tk.StringVar(value="")
        _ui_stack(b, "字段名（可空，逗号分隔）",
                  lambda p: ttk.Entry(p, textvariable=self.names_var, font=SMALL))
        self.names_var.trace_add("write", lambda *a: self._on_rule_change())

        self.units_var = tk.StringVar(value="")
        _ui_stack(b, "单位（可空，逗号分隔，按字段顺序）",
                  lambda p: ttk.Entry(p, textvariable=self.units_var, font=SMALL))
        self.units_var.trace_add("write", lambda *a: self._on_units_change())

        self.scales_var = tk.StringVar(value="")
        _ui_stack(b, "系数（可空，如 0.1 则显示值 = 原值 × 0.1）",
                  lambda p: ttk.Entry(p, textvariable=self.scales_var, font=SMALL))
        self.scales_var.trace_add("write", lambda *a: self._on_scales_change())

        _ui_hr(b, (0, 7))

        self.use_defs = tk.BooleanVar(value=False)
        ckbutton(b, text="按「数据定义」逐项取值", variable=self.use_defs,
                 command=self._on_mode_change).pack(anchor="w")
        self.defs_and_rule = tk.BooleanVar(value=False)
        ckbutton(b, text="规则与「数据定义」同时生效", variable=self.defs_and_rule,
                 command=self._on_mode_change).pack(anchor="w")

        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x")
        self.ip_row = row                # CAN 这页没有 IP，切过去时整行收起来
        _ui_text(row, "按来源 IP 分流").pack(side="left")
        ttk.Button(row, text="设置", width=7,
                   command=self._edit_ip_modes).pack(side="left", padx=(8, 8))
        self.ip_mode_hint = tk.Label(row, text="", bg=PANEL, fg=SUBTEXT, font=TINY)
        self.ip_mode_hint.pack(side="left")
        self.ip_modes = []
        self._refresh_ip_mode_hint()

        self.rule_hint = tk.Label(b, text="", bg=PANEL, fg=SUBTEXT, font=TINY,
                                  wraplength=_dp(400), justify="left", anchor="w",
                                  height=2)
        self.rule_hint.pack(fill="x", pady=(6, 0))

    def _build_sender(self, parent):
        f = self._section(parent, "发送报文")
        self.frame_sender = f
        b = f.body
        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x", pady=(0, 7))
        self.send_hex = tk.BooleanVar(value=False)
        ckbutton(row, text="十六进制发送", variable=self.send_hex).pack(side="left")
        ttk.Button(row, text="发送", width=8, style="Accent.TButton",
                   command=self._send).pack(side="right")

        self.send_text = tk.Text(b, height=3, bg=PANEL2, fg=TEXT, insertbackground=TEXT,
                                 bd=0, highlightthickness=1, highlightbackground=BORDER,
                                 font=MONO, wrap="word", padx=8, pady=5)
        self.send_text.pack(fill="x")
        self.send_text.insert("1.0", "12.34,56.78,101.5")
        self.send_hex_hint = _ui_text(b, "HEX 用空格分隔，如 68 04",
                                      font=TINY, justify="left")
        self.send_hex_hint.pack(anchor="w", pady=(5, 0))

    # ---------- 左栏：写线圈 / 写保持寄存器 / 读一次 ----------
    @staticmethod
    def _wr_int(text, default=0, lo=None, hi=None, label="值"):
        """把输入框里的数转成整数：支持 10 进制、0x 开头 16 进制、负数"""
        s = str(text or "").strip().replace("，", ",")
        if not s:
            s = str(default)
        try:
            if s.lower().startswith("0x") or s.lower().startswith("-0x"):
                neg = s.startswith("-")
                v = int(s.lstrip("-"), 16)
                v = -v if neg else v
            else:
                v = int(float(s))
        except Exception:
            raise ValueError("「%s」不是数字（可填 12、0x0C、-1）" % s)
        if lo is not None and v < lo:
            raise ValueError("%s 太小，最小 %d" % (label, lo))
        if hi is not None and v > hi:
            raise ValueError("%s 太大，最大 %d" % (label, hi))
        return v

    @staticmethod
    def _wr_bit(text):
        """线圈值：1/0、开/关、ON/OFF、TRUE/FALSE 都认"""
        s = str(text or "").strip().lower()
        if s in ("1", "on", "true", "开", "合", "通", "yes", "y"):
            return 1
        if s in ("0", "off", "false", "关", "分", "断", "no", "n"):
            return 0
        raise ValueError("线圈值只能填 1 / 0（也认 开/关、ON/OFF）")

    # ---------- 卡片上的「读一次 / 持续读」：原左栏写面板的功能搬到这里 ----------
    def _wr_poll_frame(self, kind, slave, addr, num):
        """按卡片设定生成读报文文本：线圈 01、寄存器 03"""
        func = 1 if kind == "coil" else 3
        body = bytes([slave & 0xFF, func, (addr >> 8) & 0xFF, addr & 0xFF,
                      (num >> 8) & 0xFF, num & 0xFF])
        return " ".join("%02X" % x for x in body)

    def _wr_poll_ms(self):
        """持续读的周期：跟「数据刷新」间隔走，没填就用 200 ms"""
        try:
            ms = int(float(self.ui_ms.get() or 0))
        except Exception:
            ms = 0
        if ms <= 0:
            ms = 200
        return max(50, min(5000, ms))

    def _build_modbus_left(self, parent):
        """报文轮询拆成两张卡：RTU 那张只列「端口配置」里各口的标准报文（加删改在端口设置里做），
        TCP 那张照旧自己管报文表"""
        self._build_mb_tcp_card(parent)
        self._build_mb_rtu_card(parent)
        self._refresh_mb_summary()
        self.frame_mbrtu.pack_forget()
        self.frame_mbtcp.pack_forget()

    def _mb_make_tree(self, holder, cols, height=5):
        """报文表用的深色 Treeview + 竖滚动条（两张卡各一棵，样式共用）"""
        st = ttk.Style(self.root)       # 表里字比正文小一号，报文才不会被切
        st.configure("MB.Treeview", font=("Consolas", 8), rowheight=_dp(23),
                     bordercolor=BG, lightcolor=BG, darkcolor=BG)
        st.configure("MB.Treeview.Heading", font=TINY, padding=(_dp(4), _dp(4)))
        tree = ttk.Treeview(holder, columns=tuple(c[0] for c in cols), show="headings",
                            height=height, style="MB.Treeview")
        for c, t, w, a, sst, mn in cols:
            tree.heading(c, text=t, anchor=a)
            tree.column(c, width=w, minwidth=mn, anchor=a, stretch=sst)
        sb = ttk.Scrollbar(holder, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="x", expand=True)
        sb.pack(side="right", fill="y")
        tree.tag_configure("odd", background=ZEBRA)
        return tree

    def _build_mb_rtu_card(self, parent):
        f = self._section(parent, "Serial Port 报文轮询", pady=(0, GAP))
        self.frame_mbrtu = f
        self.frame_mb = f               # 老代码 / 老测试还认这个名字
        b = f.body
        _ui_text(b, "在「端口设置」里加 / 改。",
                 font=TINY).pack(anchor="w", pady=(0, 6))

        holder = tk.Frame(b, bg=BG)
        holder.pack(fill="x", pady=(0, 6))
        self.mb_rtu_tree = self._mb_make_tree(holder, (
            ("port", "端口", 74, "w", False, 60),
            ("frame", "请求报文（HEX）", 172, "w", True, 148),
            ("desc", "项", 36, "center", False, 36),
            ("poll", "周期ms", 66, "center", False, 66)), height=5)

        self.mb_hint = tk.Label(b, text="", bg=PANEL, fg=SUBTEXT, font=TINY,
                                wraplength=_dp(400), justify="left", anchor="w")
        self.mb_hint.pack(fill="x", pady=(5, 0))

    def _build_mb_tcp_card(self, parent):
        f = self._section(parent, "Modbus TCP 报文轮询", pady=(0, GAP))
        self.frame_mbtcp = f
        b = f.body
        _ui_text(b, "发往顶栏的目标 IP。",
                 font=TINY).pack(anchor="w", pady=(0, 6))

        holder = tk.Frame(b, bg=BG)
        holder.pack(fill="x", pady=(0, 6))
        self.mb_tree = self._mb_make_tree(holder, (
            ("on", "开", 30, "center", False, 30),
            ("frame", "请求报文（HEX）", 206, "w", True, 160),
            ("desc", "项", 40, "center", False, 40),
            ("poll", "周期ms", 62, "center", False, 62)), height=5)
        self.mb_tree.bind("<Double-1>", lambda e: self._edit_mb_item())

        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x", pady=(0, 7))
        for txt, wd, cmd in (("添加", 6, self._add_mb_item), ("修改", 6, self._edit_mb_item),
                             ("删除", 6, self._del_mb_item),
                             ("↑", 3, lambda: self._move_mb_item(-1)),
                             ("↓", 3, lambda: self._move_mb_item(1))):
            ttk.Button(row, text=txt, width=wd, command=cmd).pack(side="left", padx=(0, 6))

    @staticmethod
    def _parse_frame_text(text):
        """报文文本 → (字段字典 或 None, 报文字节, 错误说明)"""
        try:
            body = mb_frame_text_to_bytes(text)
            fd = mb_frame_fields(body)
        except ValueError as e:
            return None, b"", str(e)
        return fd, body, ""

    def _mb_resolved(self, items=None):
        """把轮询表每行整理成可直接轮询的字典（报文非法时 err 有值）
        items 给了就按这份表算（端口配置里每个串口各有自己的一张表）"""
        out = []
        for i, it in enumerate(self.mb_items if items is None else items):
            fd, body, err = self._parse_frame_text(it.get("frame", ""))
            kind = it.get("kind") or "u16"
            if kind not in MB_KINDS:
                kind = "u16"
            try:
                scale = float(it.get("scale") or 1)
            except Exception:
                scale = 1.0
            try:
                bias = float(it.get("bias") or 0)
            except Exception:
                bias = 0.0
            try:
                poll = max(20, int(float(it.get("poll") or 200)))
            except Exception:
                poll = 200
            words = MB_KINDS.get(kind, 1)
            names, units, count, resp_len = [], [], 0, 256
            if fd is not None:
                count = fd["num"]
                if fd["func"] in (3, 4):        # 读寄存器才拆成数据项
                    n = max(1, fd["num"] // words)
                    raw_n = [x.strip() for x in (it.get("names") or "").replace("，", ",").split(",") if x.strip()]
                    raw_u = [x.strip() for x in (it.get("units") or "").replace("，", ",").split(",") if x.strip()]
                    names = [raw_n[k] if k < len(raw_n) else "R%d" % (fd["start"] + k * words)
                             for k in range(n)]
                    units = [raw_u[k] if k < len(raw_u) else "" for k in range(n)]
                    resp_len = 5 + 2 * (n * words)
                elif fd["func"] in (1, 2):      # 读线圈 / 离散输入：一个点一项，值是 0 / 1
                    n = max(1, fd["num"])
                    raw_n = [x.strip() for x in (it.get("names") or "").replace("，", ",").split(",") if x.strip()]
                    names = [raw_n[k] if k < len(raw_n) else "C%d" % (fd["start"] + k)
                             for k in range(n)]
                    units = ["" for _ in range(n)]
                    resp_len = 5 + (n + 7) // 8
            ch = it.get("ch") or "both"
            if ch not in ("both", "rtu", "tcp"):
                ch = "both"
            order = str(it.get("order") or "ABCD").strip().upper()
            if order not in MB_ORDERS:
                order = "ABCD"
            out.append({"i": i, "fd": fd, "body": body, "err": err, "kind": kind,
                        "scale": scale, "bias": bias, "poll_ms": poll, "order": order,
                        "names": names, "units": units, "count": count, "ch": ch,
                        "resp_len": resp_len,
                        "frame": (it.get("frame") or "").strip(),
                        "on": bool(it.get("on", True)), "start": 0})
        return out

    def _mb_layout(self, transport=None):
        """数据项：启用且是 03/04 的报文按顺序拼起来 → (名称, 单位)
        transport=None 取两路并集；"rtu"/"tcp" 只算这一路会发的报文"""
        names, units = [], []
        if not hasattr(self, "mb_items"):
            return names, units
        for r in self._mb_resolved():
            if not r["on"] or r["fd"] is None or r["fd"]["func"] not in MB_READ_FUNCS:
                continue
            if transport and r["ch"] not in ("both", transport):
                continue
            names.extend(r["names"])
            units.extend(r["units"])
        return names, units

    def _refresh_poll_sig(self):
        """把报文表压成「轮询线程用的快照」（RTU / TCP 各一份，命令里有值）
        改表（加 / 删 / 改周期 / 勾启用）之后调它；正在跑的线程下一圈就换新，
        不用停线程重启，也就不会出现「表里加了读线圈、报文流里一直没有」"""
        for tr in ("rtu", "tcp"):
            items, names, units = [], [], []
            for r in self._mb_resolved():
                if not r["on"] or r["fd"] is None or r["err"]:
                    continue
                if r["ch"] not in ("both", tr):
                    continue
                r = dict(r)
                r["start"] = len(names)      # 这一条在整张数据表里的起始序号
                items.append(r)
                names.extend(r["names"])
                units.extend(r["units"])
            self._poll_sig[tr] = {"transport": tr, "items": items,
                                  "names": names, "units": units}

    @staticmethod
    def _func_short(func):
        return {1: "01 线圈", 2: "02 离散", 3: "03 保持", 4: "04 输入",
                5: "05 写线圈", 6: "06 写寄存器", 15: "0F 写多线圈", 16: "10 写多寄存器"}.get(
            func, "%02X 功能码" % func)

    def _refresh_mb_summary(self, select=None):
        """刷新两张报文表、提示行、以及解析结果表的数据项（名称/单位跟着报文表走）"""
        res = self._mb_resolved()
        if hasattr(self, "mb_tree"):
            self.mb_tree.delete(*self.mb_tree.get_children())
            for r in res:
                if r["ch"] == "rtu":
                    continue          # RTU 的行归「端口配置」那张表，这里只列 TCP
                if r["fd"] is None:
                    n_items = "!"
                else:
                    n_items = str(len(r["names"])) if r["names"] else "0"
                self.mb_tree.insert("", "end", iid="m%d" % r["i"],
                                    values=("✓" if r["on"] else "—",
                                            r["frame"], n_items, str(r["poll_ms"])),
                                    tags=("odd",) if r["i"] % 2 else ())
            if select is not None:
                iid = "m%d" % select
                if self.mb_tree.exists(iid):
                    self.mb_tree.selection_set(iid)
                    self.mb_tree.focus(iid)
        self._refresh_mb_rtu_tree()

        names, units = self._mb_layout()
        sp_rows = self._sp_rtu_rows()
        sp_live = [r for _p, r in sp_rows if r["on"]]
        live = [r for r in res if r["on"] and r["ch"] != "rtu"]
        reads = [r for r in live if r["fd"] is not None and r["fd"]["func"] in MB_READ_FUNCS]
        bad = [r for r in live if r["fd"] is None]
        if hasattr(self, "mb_hint"):
            if not res and not sp_rows:
                txt, color = "还没有报文：TCP 点「添加」填一条，Serial Port 的在「端口设置 → 报文表」里加", WARN
            elif not live and not sp_live:
                txt, color = "所有报文都没启用：勾上「启用」才会轮询", WARN
            elif bad:
                txt = "第 %s 条报文有误：%s" % ("、".join(str(r["i"] + 1) for r in bad), bad[0]["err"])
                color = ERR
            elif not reads and not (sp_live and "std" in self.SP_KEYS):
                txt, color = ("启用的报文都不是 03/04：只会原样收发、记报文流，不做数值解析", WARN)
            else:
                tcp_n, _u2 = self._mb_layout("tcp")
                txt = ("TCP %d 条 · 网口 %d 项 · Serial Port %d 个口 %d 条报文（在「端口配置」里改）"
                       % (len(live), len(tcp_n), len({p for p, _r in sp_rows}), len(sp_rows)))
                color = SUBTEXT
            self.mb_hint.configure(text=txt, fg=color)

        if hasattr(self, "slave_var"):
            slaves = sorted({str(r["fd"]["slave"]) for r in res if r["fd"]})
            if not slaves:
                self.slave_var.set("-")
            elif len(slaves) == 1:
                self.slave_var.set(slaves[0])
            else:
                self.slave_var.set("%s…（%d 个）" % (slaves[0], len(slaves)))

        # 两路都先按报文表把数据项摆进解析结果（值显示 —），跑没跑都摆：
        # 这样「表里有几项」一眼看得到，不用等回包
        # 注意：表被删空时也要照常下发空表，否则删光报文后解析结果还留着老行
        # RTU 这一路只认「端口配置」里各口的报文表（页面上那张老表不再往这里塞行，
        # 否则会多出一串没人轮询的 R0…R7）
        if not self._sp_any_running():
            n2, u2 = self._sp_all_layout()
            self._set_chan_items("mb", n2, u2)
        n3, u3 = self._mb_layout("tcp")
        self._set_chan_items("mt", n3, u3)

    def _sp_rtu_rows(self):
        """「端口配置」里每个口的标准报文（扁平成 [(端口, 整理后的行), …]，只含口里配了的）"""
        out = []
        for cfg in (getattr(self, "serial_ports", None) or []):
            port = str(cfg.get("port") or "").strip() or "—"
            items = self._sp_items(cfg.get("prof") or {})
            if not items:
                continue
            for r in self._mb_resolved(items):
                out.append((port, r))
        return out

    def _sp_all_layout(self):
        """所有勾了「标准报文」的端口合起来的项（还没开端口时也先摆在解析结果里，值 —）
        两个以上口带数据就按「COMx·项名」加前缀，跟跑起来以后的显示一致"""
        rows = []
        for cfg in (getattr(self, "serial_ports", None) or []):
            sel = self._sp_parsers((cfg or {}).get("prof") or {})
            if not ("std" in sel or "ascii" in sel):
                continue                # 只勾 NMEA / 罗盘 / 定义的被动口：数据项等收到帧再出
            sig = self._sp_poll_sig(cfg)
            if sig["names"]:
                rows.append((str(cfg.get("port") or "").strip(), sig["names"], sig["units"]))
        pre = len(rows) > 1
        names, units = [], []
        for p, ns, us in rows:
            for i, nm in enumerate(ns):
                names.append(("%s·%s" % (p, nm)) if pre else nm)
                units.append(us[i] if i < len(us) else "")
        return names, units

    def _refresh_mb_rtu_tree(self):
        """RTU 那张表：一行一条端口报文，前面标着是哪个口（● = 这个口正在收）"""
        t = getattr(self, "mb_rtu_tree", None)
        if t is None:
            return
        t.delete(*t.get_children())
        for k, (port, r) in enumerate(self._sp_rtu_rows()):
            if r["fd"] is None:
                n_items = "!"
            else:
                n_items = str(len(r["names"])) if r["names"] else "0"
            mark = " ●" if self._sp_running(port) else ""
            t.insert("", "end", iid="p%d" % k,
                     values=(port + mark, r["frame"], n_items, str(r["poll_ms"])),
                     tags=("odd",) if k % 2 else ())

    def _mb_selected(self):
        if not hasattr(self, "mb_tree"):
            return None
        sel = self.mb_tree.selection()
        if not sel:
            return None
        try:
            return int(sel[0][1:])
        except ValueError:
            return None

    def _add_mb_item(self):
        self._mb_item_dialog(None)

    def _edit_mb_item(self, event=None):
        i = self._mb_selected()
        if i is None:
            self._warn_box("先选一条", "点一下要修改的那行（或双击），再点「修改」")
            return
        self._mb_item_dialog(i)

    def _del_mb_item(self):
        i = self._mb_selected()
        if i is None:
            self._warn_box("先选一条", "点一下要删除的那行，再点「删除」")
            return
        del self.mb_items[i]
        self._after_mb_items_changed(select=min(i, len(self.mb_items) - 1))

    def _move_mb_item(self, step):
        i = self._mb_selected()
        if i is None:
            return
        j = i + step
        if not (0 <= j < len(self.mb_items)):
            return
        self.mb_items[i], self.mb_items[j] = self.mb_items[j], self.mb_items[i]
        self._after_mb_items_changed(select=j)

    def _after_mb_items_changed(self, select=None):
        self._refresh_mb_summary(select=select)
        self._refresh_poll_sig()        # 正在轮询的那一路也按新表走（否则会一直发老表）
        self._save_config()
        if hasattr(self, "left_canvas"):
            self._resize_to_fit()

    def _mb_item_dialog(self, index=None):
        """添加 / 修改一条报文：报文（或读线圈配置）、数据类型、系数、偏移、名称、单位、周期、启用"""
        it = dict(DEFAULT_MB_ITEM)
        if index is not None and 0 <= index < len(self.mb_items):
            it.update(self.mb_items[index])
        elif self.comm in ("mb", "mt"):
            it["ch"] = "tcp"   # 「添加」在 TCP 那张卡上；串口的报文在「端口设置」里加
        win = tk.Toplevel(self.root)
        win.withdraw()
        self._style_toplevel(win)
        win.title("修改报文 %d" % (index + 1) if index is not None else "添加报文")
        win.configure(bg=BG)
        win.transient(self.root)
        win.resizable(False, False)
        try:
            win.iconbitmap(default=self._asset(ICON_NAME))
        except Exception:
            pass

        pad = tk.Frame(win, bg=PANEL)
        pad.pack(fill="both", expand=True, padx=12, pady=10)

        frame_var = tk.StringVar(value=it["frame"])
        kind_var = tk.StringVar(value=it["kind"] if it["kind"] in MB_KINDS else "u16")
        order_var = tk.StringVar(
            value=it.get("order") if it.get("order") in MB_ORDERS else "ABCD")
        scale_var = tk.StringVar(value=str(it["scale"]))
        bias_var = tk.StringVar(value=str(it["bias"]))
        names_var = tk.StringVar(value=it["names"])
        units_var = tk.StringVar(value=it["units"])
        poll_var = tk.StringVar(value=str(it["poll"]))
        on_var = tk.BooleanVar(value=bool(it["on"]))

        fd0 = self._parse_frame_text(it["frame"])[0]
        coil_slave = tk.StringVar(value=str(fd0["slave"] if fd0 else 1))
        coil_start = tk.StringVar(value=str(fd0["start"] if fd0 else 0))
        coil_num = tk.StringVar(value=str(fd0["num"] if fd0 else 8))
        fcode = [fd0["func"] if fd0 and fd0["func"] in (1, 2) else 1]
        busy = [False]

        def lab(text, row, col=0, span=1):
            w = tk.Label(pad, text=text, bg=PANEL, fg=SUBTEXT, font=SMALL)
            w.grid(row=row, column=col, columnspan=span, sticky="w", pady=(6, 0))
            return w

        lab("请求报文（HEX：从站 功能码 参数…）", 0, 0, 6)
        ent = ttk.Entry(pad, textvariable=frame_var, font=MONO, width=44)
        ent.grid(row=1, column=0, columnspan=6, sticky="we", pady=(2, 0))

        brow = tk.Frame(pad, bg=PANEL)
        brow.grid(row=2, column=0, columnspan=6, sticky="w", pady=(4, 0))
        for txt, fr in (("01 读线圈", "01 01 00 00 00 08"),
                        ("02 读离散", "01 02 00 00 00 08"),
                        ("03 读保持", "01 03 00 00 00 08"),
                        ("04 读输入", "01 04 00 00 00 08")):
            ttk.Button(brow, text=txt, width=9,
                       command=lambda f=fr: frame_var.set(f)).pack(side="left", padx=(0, 4))

        # ---- 读线圈配置：只有 01/02 才出现；改这三格就自动拼出报文（反过来也行） ----
        crow = tk.Frame(pad, bg=PANEL)
        crow.grid(row=3, column=0, columnspan=6, sticky="w", pady=(4, 0))
        tk.Label(crow, text="读线圈配置", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        tk.Label(crow, text="从站", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(
            side="left", padx=(10, 4))
        ttk.Entry(crow, textvariable=coil_slave, width=4, font=MONO,
                  justify="center").pack(side="left")
        tk.Label(crow, text="起始地址", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(
            side="left", padx=(8, 4))
        ttk.Entry(crow, textvariable=coil_start, width=6, font=MONO,
                  justify="center").pack(side="left")
        tk.Label(crow, text="个数", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(
            side="left", padx=(8, 4))
        ttk.Entry(crow, textvariable=coil_num, width=5, font=MONO,
                  justify="center").pack(side="left")
        tk.Label(crow, text="（1~2000，每项 0/1）", bg=PANEL, fg=SUBTEXT,
                 font=TINY).pack(side="left", padx=(6, 0))

        prev = tk.Label(pad, text="", bg=PANEL, fg=SUBTEXT, font=SMALL,
                        wraplength=_dp(430), justify="left")
        prev.grid(row=4, column=0, columnspan=6, sticky="w", pady=(2, 0))

        lkind = lab("数据类型", 5)
        kind_box = ttk.Combobox(pad, textvariable=kind_var, width=6, font=MONO,
                                state="readonly", values=tuple(MB_KINDS.keys()))
        kind_box.grid(row=6, column=0, sticky="w", pady=(2, 0))
        lscale = tk.Label(pad, text="系数", bg=PANEL, fg=SUBTEXT, font=SMALL)
        lscale.grid(row=5, column=1, padx=(12, 0), sticky="w", pady=(6, 0))
        scale_ent = ttk.Entry(pad, textvariable=scale_var, width=7, font=MONO,
                              justify="center")
        scale_ent.grid(row=6, column=1, padx=(12, 0), sticky="w", pady=(2, 0))
        lbias = tk.Label(pad, text="偏移", bg=PANEL, fg=SUBTEXT, font=SMALL)
        lbias.grid(row=5, column=2, padx=(8, 0), sticky="w", pady=(6, 0))
        bias_ent = ttk.Entry(pad, textvariable=bias_var, width=7, font=MONO,
                             justify="center")
        bias_ent.grid(row=6, column=2, padx=(8, 0), sticky="w", pady=(2, 0))
        lpoll = tk.Label(pad, text="轮询周期", bg=PANEL, fg=SUBTEXT, font=SMALL)
        lpoll.grid(row=5, column=3, padx=(8, 0), sticky="w", pady=(6, 0))
        poll_ent = ttk.Entry(pad, textvariable=poll_var, width=6, font=MONO,
                             justify="center")
        poll_ent.grid(row=6, column=3, padx=(8, 0), sticky="w", pady=(2, 0))
        lms = tk.Label(pad, text="ms", bg=PANEL, fg=SUBTEXT, font=SMALL)
        lms.grid(row=6, column=4, sticky="w", padx=(2, 0), pady=(2, 0))
        ckbutton(pad, text="启用", variable=on_var).grid(
            row=6, column=5, padx=(8, 0), sticky="w", pady=(2, 0))

        tk.Label(pad, text="Serial Port 的报文在「端口设置」里加",
                 bg=PANEL, fg=SUBTEXT, font=TINY, wraplength=_dp(430),
                 justify="left").grid(
            row=7, column=0, columnspan=6, sticky="w", pady=(6, 0))

        # ---- 字序：只有 u32 / i32 / f32 才用得上（16 位只有 1 个寄存器，没得排） ----
        lorder = tk.Label(pad, text="字序", bg=PANEL, fg=SUBTEXT, font=SMALL)
        lorder.grid(row=8, column=0, sticky="w", pady=(8, 0))
        order_box = ttk.Combobox(pad, textvariable=order_var, width=7, font=MONO,
                                 state="readonly", values=MB_ORDERS)
        order_box.grid(row=8, column=1, padx=(12, 0), sticky="w", pady=(8, 0))
        lorderhint = tk.Label(pad, text="", bg=PANEL, fg=SUBTEXT, font=TINY,
                              wraplength=_dp(180), justify="left")
        lorderhint.grid(row=8, column=2, columnspan=4, padx=(8, 0),
                        sticky="w", pady=(8, 0))

        lnames = lab("数据名称（可空，逗号分隔）", 10, 0, 6)
        names_ent = ttk.Entry(pad, textvariable=names_var, font=SMALL, width=44)
        names_ent.grid(row=11, column=0, columnspan=6, sticky="we", pady=(2, 0))

        lunits = lab("单位（可空，逗号分隔，按上面的顺序）", 12, 0, 6)
        units_ent = ttk.Entry(pad, textvariable=units_var, font=SMALL, width=44)
        units_ent.grid(row=13, column=0, columnspan=6, sticky="we", pady=(2, 0))

        def build_frame(*_a):
            """读线圈配置 → 报文（01/02：从站 功能码 起始(2) 个数(2)）"""
            if busy[0]:
                return
            try:
                sl = int(float(str(coil_slave.get()).strip() or 1))
                ad = int(float(str(coil_start.get()).strip() or 0))
                nm = int(float(str(coil_num.get()).strip() or 1))
            except ValueError:
                return
            if not (1 <= sl <= 247 and 0 <= ad <= 65535 and 1 <= nm <= 2000):
                return
            body = bytes([sl, fcode[0], ad >> 8 & 0xFF, ad & 0xFF, nm >> 8 & 0xFF, nm & 0xFF])
            busy[0] = True
            try:
                frame_var.set(" ".join("%02X" % b for b in body))
            finally:
                busy[0] = False

        def sync_from_frame():
            """报文 → 读线圈配置（手改报文时这三格跟着走）"""
            if busy[0]:
                return
            fd, _body, _err = self._parse_frame_text(frame_var.get())
            if fd is None or fd["func"] not in (1, 2):
                return
            busy[0] = True
            try:
                fcode[0] = fd["func"]
                coil_slave.set(str(fd["slave"]))
                coil_start.set(str(fd["start"]))
                coil_num.set(str(fd["num"]))
            finally:
                busy[0] = False

        def sync_order(*_a):
            """一直是可点的（16 位类型也能选，只是解出来的值不受影响），下面那行说明跟着变"""
            two = MB_KINDS.get(kind_var.get(), 1) > 1
            try:
                if str(order_box.cget("state")) != "readonly":
                    order_box.configure(state="readonly")
            except Exception:
                pass
            if two:
                lorderhint.configure(
                    text="%s = %s" % (order_var.get(),
                                      MB_ORDER_HINT.get(order_var.get(), "")))
            else:
                lorderhint.configure(text="%s = %s" % (
                    order_var.get(), MB_ORDER_HINT16.get(order_var.get(), "")))

        def visible(fd):
            """读线圈：数据类型 / 系数 / 偏移 / 单位 都没意义，藏起来，位置让给读线圈配置"""
            coil = fd is not None and fd["func"] in (1, 2)
            for w in (lkind, kind_box, lscale, scale_ent, lbias, bias_ent):
                if coil:
                    w.grid_remove()
                else:
                    w.grid()
            for w in (lorder, order_box, lorderhint):
                if coil:
                    w.grid_remove()
                else:
                    w.grid()
            for w in (lunits, units_ent):
                if coil:
                    w.grid_remove()
                else:
                    w.grid()
            if coil:                    # 线圈：周期挪到最左边，跟上面几行对齐
                lpoll.grid_configure(column=0, padx=0)
                poll_ent.grid_configure(column=0, padx=0)
                lms.grid_configure(column=1)
            else:
                lpoll.grid_configure(column=3, padx=(8, 0))
                poll_ent.grid_configure(column=3, padx=(8, 0))
                lms.grid_configure(column=4)
            if coil:
                crow.grid()
                lnames.configure(text="数据名称（可空，逗号分隔）")
            else:
                crow.grid_remove()
                lnames.configure(text="数据名称（可空，逗号分隔）")

        def preview(*_a):
            fd, body, err = self._parse_frame_text(frame_var.get())
            visible(fd)
            sync_order()
            if fd is None:
                prev.configure(text="报文解析不了：%s" % err, fg=ERR)
            elif fd["func"] in MB_REG_FUNCS:
                w = MB_KINDS.get(kind_var.get(), 1)
                prev.configure(
                    text="从站 %d · %s · 地址 %d 起 %d 个 → 解析出 %d 项"
                         % (fd["slave"], self._func_text(fd["func"]), fd["start"],
                            fd["num"], max(1, fd["num"] // w)), fg=SUBTEXT)
            elif fd["func"] in (1, 2):
                n = max(1, fd["num"])
                prev.configure(
                    text="从站 %d · %s · 线圈 %d 起 %d 个 → 解析出 %d 项（每项 0/1，"
                         "解析结果里叫 C%d…C%d，可直接当仪表的「数据项」）"
                         % (fd["slave"], self._func_text(fd["func"]), fd["start"],
                            fd["num"], n, fd["start"], fd["start"] + n - 1),
                    fg=SUBTEXT)
            else:
                prev.configure(text="从站 %d · %s · 只收发、记报文流，不解析成数据"
                               % (fd["slave"], self._func_text(fd["func"])), fg=WARN)
            return fd

        def on_frame(*_a):
            sync_from_frame()
            preview()

        def on_coil(*_a):
            build_frame()
            preview()

        frame_var.trace_add("write", on_frame)
        kind_var.trace_add("write", preview)
        order_var.trace_add("write", sync_order)
        for v in (coil_slave, coil_start, coil_num):
            v.trace_add("write", on_coil)
        preview()

        def ok(_e=None):
            fd, body, err = self._parse_frame_text(frame_var.get())
            if fd is None:
                prev.configure(text="报文解析不了：%s" % err, fg=ERR)
                ent.focus_set()
                return
            if fd["func"] in MB_REG_FUNCS and not (1 <= fd["num"] <= 125):
                prev.configure(text="读寄存器数量范围 1~125（报文最后两字节）", fg=ERR)
                return
            if fd["func"] in (1, 2) and not (1 <= fd["num"] <= 2000):
                prev.configure(text="读线圈数量范围 1~2000（报文最后两字节）", fg=ERR)
                return
            if fd["func"] not in (1, 2):
                try:
                    float(scale_var.get() or 1)
                    float(bias_var.get() or 0)
                except Exception:
                    prev.configure(text="系数 / 偏移要填数字", fg=ERR)
                    return
            try:
                poll = max(20, int(float(poll_var.get() or 200)))
            except Exception:
                prev.configure(text="轮询周期要填数字（毫秒，最小 20）", fg=ERR)
                return
            coil = fd["func"] in (1, 2)
            item = {"frame": frame_var.get().strip(),
                    "kind": "u16" if coil else kind_var.get(),
                    "scale": "1" if coil else (scale_var.get().strip() or "1"),
                    "bias": "0" if coil else (bias_var.get().strip() or "0"),
                    "order": ("ABCD" if coil
                              else (order_var.get() if order_var.get() in MB_ORDERS
                                    else "ABCD")),
                    "names": names_var.get().strip(),
                    "units": "" if coil else units_var.get().strip(),
                    "poll": str(poll), "on": bool(on_var.get()),
                    "ch": "tcp"}       # 这张卡加的报文只发 Modbus TCP，不再选「用于」
            # 表里已经有了（同一条报文、而且两边的路有重叠）：提醒一下，不重复创建
            key = item["frame"].replace(" ", "").upper()
            for i, x in enumerate(self.mb_items):
                if index is not None and i == index:
                    continue
                if (x.get("frame") or "").replace(" ", "").upper() != key:
                    continue
                _ch0 = x.get("ch") or "both"
                if _ch0 != item["ch"] and "both" not in (_ch0, item["ch"]):
                    continue                    # 一个只发 R、一个只发 T，互不冲突
                self._warn_box("这条已经有啦",
                               "第 %d 条就是 %s（%s），这条报文已经在轮询了，不用再加一条。\n\n"
                               "要改周期 / 数据名称，直接双击表里那一条修改就行。"
                               % (i + 1, x.get("frame") or key,
                                  MB_CH_LABEL.get(_ch0, "R+T")),
                               parent=win)
                return
            if index is None:
                self.mb_items.append(item)
                sel = len(self.mb_items) - 1
            else:
                self.mb_items[index] = item
                sel = index
            win.destroy()
            self._after_mb_items_changed(select=sel)

        brow2 = tk.Frame(pad, bg=PANEL)
        brow2.grid(row=14, column=0, columnspan=6, sticky="e", pady=(10, 0))
        ttk.Button(brow2, text="取消", width=8, command=win.destroy).pack(side="right")
        ttk.Button(brow2, text="确定", width=8, command=ok).pack(side="right", padx=(0, 6))
        win.bind("<Return>", ok)
        win.bind("<Escape>", lambda e: win.destroy())
        ent.focus_set()
        win.update_idletasks()
        try:
            x = self.root.winfo_rootx() + 120
            y = self.root.winfo_rooty() + 90
            win.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        self._top_show(win)
        try:
            ent.focus_set()
        except Exception:
            pass

    def _mb_params(self, transport="rtu"):
        """把轮询表整理成轮询参数；有任何一条报文/数值不合法就弹框并返回 None"""
        res = [r for r in self._mb_resolved()
               if r["on"] and r["ch"] in ("both", transport)]
        if not res:
            self._warn_box(
                "没有报文",
                "左栏「Modbus 报文轮询」里没有发给 %s 的报文。\n"
                "点「添加」填一条，并把「用于」选成 %s（或「两路都发」）。"
                % ("Serial Port" if transport == "rtu" else "Modbus TCP",
                   "只 Serial Port" if transport == "rtu" else "只 Modbus TCP"))
            return None
        for r in res:
            if r["err"]:
                self._warn_box("报文有误",
                                     "第 %d 条：%s\n\n格式：从站地址 功能码 起始地址(2字节) 数量(2字节)，"
                                     "例：01 03 00 00 00 08" % (r["i"] + 1, r["err"]))
                return None
            if r["fd"]["func"] in MB_REG_FUNCS and not (1 <= r["fd"]["num"] <= 125):
                self._warn_box("报文有误",
                                     "第 %d 条：读寄存器数量范围 1~125（报文最后两字节）" % (r["i"] + 1))
                return None
            if r["fd"]["func"] in (1, 2) and not (1 <= r["fd"]["num"] <= 2000):
                self._warn_box("报文有误",
                                     "第 %d 条：读线圈数量范围 1~2000（报文最后两字节）" % (r["i"] + 1))
                return None
        try:
            baud = int(float(self.baud_var.get() or 9600))
            bytesize = int(self.bits_var.get() or 8)
        except Exception:
            self._warn_box("参数有误", "波特率、数据位都要填数字")
            return None
        if bytesize not in (5, 6, 7, 8):
            self._warn_box("参数有误", "数据位只能填 5、6、7、8")
            return None
        tcp_ip = ""
        tcp_port = 502
        if transport == "tcp":
            tcp_ip = self.tcp_ip_var.get().strip()
            try:
                tcp_port = int(float(self.tcp_port_var.get() or 502))
            except Exception:
                self._warn_box("参数有误", "TCP 端口需填数字（一般 502）")
                return None
            if not tcp_ip:
                self._warn_box("参数有误", "Modbus TCP 必须填目标 IP（从站设备/网关的地址）")
                return None
            if not (0 < tcp_port <= 65535):
                self._warn_box("参数有误", "TCP 端口范围 1~65535")
                return None
        parity = {"无 (N)": "N", "偶 (E)": "E", "奇 (O)": "O",
                  "标记 (M)": "M", "空格 (S)": "S"}.get(self.parity_var.get(), "N")

        items, names, units = [], [], []
        for r in res:
            r = dict(r)
            r["start"] = len(names)          # 这一条的数据在整张表里的起始序号
            items.append(r)
            names.extend(r["names"])
            units.extend(r["units"])
        first = items[0]
        return {"transport": transport,
                "port": self.com_var.get().strip(), "baud": baud,
                "bytesize": bytesize, "parity": parity,
                "stopbits": 2 if self.stopbits_var.get() == "2" else 1,
                "tcp_ip": tcp_ip, "tcp_port": tcp_port,
                "items": items, "names": names, "units": units,
                "func": first["fd"]["func"], "slave": first["fd"]["slave"],
                "frame_text": first["frame"],
                "poll_ms": max(20, sum(r["poll_ms"] for r in items)),
                "body": first["body"]}

    @staticmethod
    def _bind_choices():
        """监听地址下拉候选：0.0.0.0（所有网卡）+ 本机当前所有 IPv4"""
        ips = local_ipv4_list()
        return ["0.0.0.0"] + [ip for ip in ips if ip != "0.0.0.0"]

    def _refresh_bind_addrs(self):
        """重新扫一遍本机网卡地址（插拔网线、换网络后点这个刷新）"""
        if not hasattr(self, "bind_box"):
            return
        ips = local_ipv4_list()
        choices = ["0.0.0.0"] + [ip for ip in ips if ip != "0.0.0.0"]
        cur = self.bind_var.get().strip()
        if cur and cur not in choices:
            choices.append(cur)                 # 保留手填的值，不覆盖用户输入
        self.bind_box.configure(values=choices)
        self.stat_left.configure(
            text="已刷新网卡地址：%s（0.0.0.0 = 所有网口都收）"
                 % ("、".join([i for i in ips if not i.startswith("127.")]) or "没扫到网卡地址"))

    @staticmethod
    def _list_ports():
        try:
            return [p.device for p in list_ports.comports()]
        except Exception:
            return ["COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9"]

    def _refresh_ports(self):
        """重扫串口列表：「端口配置」每一行的端口候选跟着换（顶栏已经没有串口下拉了）"""
        ports = self._list_ports()
        for rec in (getattr(self, "_spcfg_rows", None) or []):
            cb = rec.get("box")
            if cb is not None:
                try:
                    cb.configure(values=ports)
                except Exception:
                    pass
        self.stat_left.configure(text="已刷新端口列表：%s" % ("、".join(ports) if ports else "无"))

    # ---------- 数据刷新 ----------
    def _build_latest(self, parent):
        """只留刷新间隔：「最新一帧」那排数值已去掉，数据统一看右栏「解析结果」三栏"""
        f = self._section(parent, "数据刷新")
        self.frame_latest = f
        b = f.body

        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x")
        _ui_text(row, "刷新间隔").pack(side="left")
        self.ui_ms = tk.StringVar(value="500")
        ttk.Entry(row, textvariable=self.ui_ms, width=5, font=MONO,
                  justify="center").pack(side="left", padx=(8, 6))
        _ui_text(row, "ms（0 = 每帧）", font=TINY).pack(side="left")
        self.ui_ms.trace_add("write", lambda *a: self._on_ui_ms_change())

        self.latest_keys = []
        self.latest_labels = []
        self.latest_ts = []
        self.latest_names = []

    def _rebuild_latest(self):
        """「最新一帧」卡片已去掉；保留空实现，供原来那些调用点复用（不重建任何控件）"""
        self.latest_keys = []
        self.latest_names = []
        self.latest_ts = []
        self.latest_labels = []

    # ---------- 历史缓存上限 ----------
    # ---------- 左栏：CAN 发送 / 总线状态 ----------
    def _build_can_left(self, parent):
        f = self._section(parent, "CAN 总线")
        self.frame_can = f
        b = f.body
        _ui_text(b, "虚拟回环不用硬件也能试。", font=TINY).pack(anchor="w", pady=(0, 6))

        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x", pady=(0, 5))
        _ui_text(row, "帧 ID").pack(side="left")
        self.can_id_var = tk.StringVar(value="123")
        ttk.Entry(row, textvariable=self.can_id_var, width=10, font=MONO,
                  justify="center").pack(side="left", padx=(6, 10))
        self.can_ext_var = tk.BooleanVar(value=False)
        ckbutton(row, text="扩展帧", variable=self.can_ext_var).pack(side="left")
        self.can_rtr_var = tk.BooleanVar(value=False)
        ckbutton(row, text="远程帧", variable=self.can_rtr_var).pack(
            side="left", padx=(8, 0))

        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x", pady=(0, 5))
        _ui_text(row, "数据").pack(side="left")
        self.can_data_var = tk.StringVar(value="11 22 33 44")
        ttk.Entry(row, textvariable=self.can_data_var, font=MONO).pack(
            side="left", fill="x", expand=True, padx=(6, 0))

        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x", pady=(0, 6))
        _ui_text(row, "周期 ms").pack(side="left")
        self.can_period_var = tk.StringVar(value="0")
        ttk.Entry(row, textvariable=self.can_period_var, width=6, font=MONO,
                  justify="center").pack(side="left", padx=(6, 4))
        _ui_text(row, "0 = 只发一次", font=TINY).pack(side="left", padx=(0, 8))
        self.can_cyc_btn = ttk.Button(row, text="周期发送", width=8,
                                      command=self._can_cycle_toggle)
        self.can_cyc_btn.pack(side="right")
        ttk.Button(row, text="发送", width=7, style="Accent.TButton",
                   command=self._can_send_once).pack(side="right", padx=(0, 5))

        self.can_hint = tk.Label(b, text="", bg=PANEL, fg=SUBTEXT, font=TINY,
                                 wraplength=_dp(400), justify="left", anchor="w")
        self.can_hint.pack(fill="x", pady=(2, 0))
        self._refresh_can_hint()
        f.pack_forget()          # 默认 UDP 模式，CAN 的设置先藏起来

    def _refresh_can_hint(self):
        lab = getattr(self, "can_hint", None)
        if lab is None:
            return
        if cb is None:
            lab.configure(text="can_bus.py 没找到：CAN 功能不可用", fg=ERR)
            return
        be = getattr(self, "can_backend", None)
        ch = self.chans.get("can") or {}
        n = ch.get("pkt", 0) if isinstance(ch, dict) else 0
        if be is None:
            lab.configure(text="未打开 · 已收 %d 帧（打开后这里显示后端与计数）" % n,
                          fg=SUBTEXT)
        else:
            lab.configure(text="%s · 已收 %d 帧%s" % (
                be.state_text(), n,
                (" · 周期发送中" if getattr(self, "_can_cyc_on", False) else "")),
                fg=(ERR if be.last_err else ACCENT))

    @staticmethod
    def _can_parse_id(text):
        s = str(text or "").strip().replace("，", ",").lower()
        if not s:
            raise ValueError("帧 ID 不能空")
        v = int(s[2:], 16) if s.startswith("0x") else int(s, 16)
        return v

    def _can_send_once(self):
        """按左栏填的内容发一帧（虚拟回环会立刻回给自己）"""
        be = getattr(self, "can_backend", None)
        if be is None:
            self._warn_box("还没打开", "先点右上角「开始接收」，把 CAN 打开再发。")
            return False
        try:
            fid = self._can_parse_id(self.can_id_var.get())
        except Exception:
            self._warn_box("帧 ID 有误", "帧 ID 填十六进制，例：123（标准帧）/ 18FF50E5（扩展帧）")
            return False
        ext = bool(self.can_ext_var.get())
        if (not ext and fid > 0x7FF) or (ext and fid > 0x1FFFFFFF):
            self._warn_box("帧 ID 超范围",
                           "标准帧 0~7FF；扩展帧 0~1FFFFFFF。要发大 ID 请勾「扩展帧」。")
            return False
        rtr = bool(self.can_rtr_var.get())
        try:
            data = b"" if rtr else up.symbol_from_text(
                (self.can_data_var.get() or "").strip(), True)
        except Exception as e:
            self._warn_box("数据有误", "数据按 HEX 填，字节之间空格分隔：\n%s" % e)
            return False
        if len(data) > 8:
            self._warn_box("数据太长", "经典 CAN 一帧最多 8 字节，现在 %d 字节。" % len(data))
            return False
        try:
            be.send(fid, ext, data, rtr)
        except Exception as e:
            self._warn_box("发送失败", str(e))
            return False
        self.stat_left.configure(text="已发送：%s %s" % (
            "0x%08X" % fid if ext else "0x%03X" % fid,
            "远程帧" if rtr else " ".join("%02X" % x for x in data)))
        return True

    def _can_cycle_toggle(self):
        if getattr(self, "_can_cyc_on", False):
            self._can_cycle_stop()
            return
        if getattr(self, "can_backend", None) is None:
            self._warn_box("还没打开", "先点右上角「开始接收」，把 CAN 打开再发。")
            return
        try:
            ms = int(float(self.can_period_var.get() or 0))
        except Exception:
            ms = 0
        if ms < 10:
            self._warn_box("周期太短", "周期至少 10 ms（填 0 表示只发一次）。")
            return
        if not self._can_send_once():
            return
        self._can_cyc_on = True
        self.can_cyc_btn.configure(text="停止发送")
        self._can_cycle_tick(ms)

    def _can_cycle_tick(self, ms=None):
        if not getattr(self, "_can_cyc_on", False):
            return
        if ms is None:
            try:
                ms = max(10, int(float(self.can_period_var.get() or 0)))
            except Exception:
                ms = 100
        self._can_cyc_job = self.root.after(max(10, int(ms)), lambda m=ms: self._can_cycle_step(m))

    def _can_cycle_step(self, ms):
        if not getattr(self, "_can_cyc_on", False):
            return
        self._can_send_once()
        self._refresh_can_hint()
        self._can_cycle_tick(ms)

    def _can_cycle_stop(self):
        self._can_cyc_on = False
        job, self._can_cyc_job = getattr(self, "_can_cyc_job", None), None
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        try:
            self.can_cyc_btn.configure(text="周期发送")
        except Exception:
            pass

    def _build_cache(self, parent):
        f = self._section(parent, "记录与缓存")
        self.frame_cache = f
        b = f.body

        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x", pady=(0, 4))
        _ui_text(row, "每路缓存").pack(side="left")
        self.hist_max_var = tk.StringVar(value=str(MAX_HISTORY))
        ttk.Entry(row, textvariable=self.hist_max_var, width=8, font=MONO,
                  justify="center").pack(side="left", padx=(8, 6))
        _ui_text(row, "帧").pack(side="left")
        _ui_text(row, "超出丢最早的", font=TINY).pack(side="right")
        self.hist_max_var.trace_add("write", lambda *a: self._apply_hist_max())
        self.cache_hint = tk.Label(b, text="", bg=PANEL, fg=SUBTEXT, font=TINY,
                                   wraplength=_dp(400), justify="left", anchor="w")
        self.cache_hint.pack(fill="x", pady=(0, 2))
        self._cache_hint_update()

        _ui_hr(b, (7, 8))

        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x", pady=(0, 2))
        _ui_text(row, "自动记录").pack(side="left", padx=(0, 8))
        self.rec_vars = {}
        for src in CHAN_KEYS[:3]:           # 报文三页一行
            var = tk.BooleanVar(value=True)
            self.rec_vars[src] = var
            ckbutton(row, text=CHAN_TITLE[src], variable=var,
                     command=lambda s=src: self._on_rec_toggle(s)).pack(
                side="left", padx=(0, 6))
        for _grp in (CHAN_KEYS[3:5], CHAN_KEYS[5:]):   # 轮询两路一行、其余再一行
            row = tk.Frame(b, bg=PANEL)
            row.pack(fill="x", pady=(0, 6))
            for src in _grp:
                var = tk.BooleanVar(value=True)
                self.rec_vars[src] = var
                ckbutton(row, text=CHAN_TITLE[src], variable=var,
                         command=lambda s=src: self._on_rec_toggle(s)).pack(
                    side="left", padx=(0, 16), pady=(2, 0))

        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x", pady=(0, 6))
        _ui_text(row, "目录").pack(side="left", padx=(0, 6))
        self.rec_path_var = tk.StringVar(value="")
        self.rec_dir_label = tk.Label(row, text="", bg=PANEL, fg=ACCENT2, font=TINY,
                                      anchor="w")
        self.rec_dir_label.pack(side="left")
        ttk.Button(row, text="默认", width=5,
                   command=self._reset_rec_path).pack(side="right", padx=(4, 0))
        ttk.Button(row, text="选择", width=4,
                   command=self._pick_rec_path).pack(side="right")

        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x", pady=(0, 3))
        _ui_text(row, "记录间隔").pack(side="left", padx=(0, 6))
        self.rec_iv_vars = {}
        for src in CHAN_KEYS[:3]:           # 报文三页一行
            _ui_text(row, CHAN_SHORT[src], font=TINY).pack(side="left", padx=(0, 3))
            var = tk.StringVar(value="0")
            self.rec_iv_vars[src] = var
            ttk.Entry(row, textvariable=var, width=4, font=MONO,
                      justify="center").pack(side="left", padx=(0, 8))
            var.trace_add("write", lambda *a, s=src: self._on_rec_iv_change(s))
        for _n, _grp in enumerate((CHAN_KEYS[3:5], CHAN_KEYS[5:])):
            row = tk.Frame(b, bg=PANEL)
            row.pack(fill="x", pady=(0, 4))
            for src in _grp:
                _ui_text(row, CHAN_SHORT[src], font=TINY).pack(side="left", padx=(0, 3))
                var = tk.StringVar(value="0")
                self.rec_iv_vars[src] = var
                ttk.Entry(row, textvariable=var, width=4, font=MONO,
                          justify="center").pack(side="left", padx=(0, 12))
                var.trace_add("write", lambda *a, s=src: self._on_rec_iv_change(s))
            if not _n:
                _ui_text(row, "ms", font=TINY).pack(side="left")

        _ui_text(b, "0 = 每帧都写；六路各管各的", font=TINY).pack(anchor="w")
        self.rec_hint = tk.Label(b, text="", bg=PANEL, fg=SUBTEXT, font=SMALL,
                                 wraplength=_dp(400), justify="left", height=2, anchor="w")
        self.rec_hint.pack(fill="x")

    @staticmethod
    def _app_dir():
        """软件所在目录（源码运行 = .py 所在目录，exe = exe 所在目录）
        用 __file__/sys.executable 而不是 argv[0]：换个工作目录、用相对路径启动也不会跑偏"""
        if getattr(sys, "frozen", False):
            return os.path.dirname(os.path.abspath(sys.executable))
        src = globals().get("__file__") or (sys.argv[0] if sys.argv else "")
        return os.path.dirname(os.path.abspath(src or "."))

    @staticmethod
    def _cfg_dir():
        """软件目录下的 config 文件夹：配置、记录、运行锁全放这儿，没有就建出来"""
        d = os.path.join(App._app_dir(), CFG_DIR_NAME)
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass
        return d

    @staticmethod
    def _migrate_into_config():
        """老版本把 udp_config.json、记录 丢在软件目录根下：第一次跑新版自动搬进 config，别丢配置和历史"""
        app_dir = App._app_dir()
        cfg_dir = App._cfg_dir()
        for name in (CONFIG_NAME, REC_DIR_NAME):
            src = os.path.join(app_dir, name)
            dst = os.path.join(cfg_dir, name)
            if not os.path.exists(src):
                continue
            if not os.path.exists(dst):
                try:
                    shutil.move(src, dst)
                    continue
                except Exception:
                    continue
            if os.path.isdir(src) and os.path.isdir(dst):
                # 两边都有记录文件夹：老位置剩下的并进 config（同名文件进 _旧\，绝不覆盖新数据）
                App._merge_dir_into(src, dst)
        src_lock = os.path.join(app_dir, LOCK_NAME)     # 老运行锁也清走，根目录别留垃圾
        try:
            if os.path.exists(src_lock):
                if os.path.exists(os.path.join(cfg_dir, LOCK_NAME)):   # 新的已经在用了，老的空壳直接删
                    os.remove(src_lock)
                else:
                    shutil.move(src_lock, os.path.join(cfg_dir, LOCK_NAME))
        except Exception:
            pass
        return cfg_dir

    @staticmethod
    def _merge_dir_into(src, dst):
        """把 src 目录里的东西并进 dst：同名文件夹递归并，同名文件挪到 dst\\_旧\\，不动已有数据"""
        try:
            items = os.listdir(src)
        except Exception:
            return
        for it in items:
            s2, d2 = os.path.join(src, it), os.path.join(dst, it)
            try:
                if os.path.isdir(s2) and os.path.isdir(d2):
                    App._merge_dir_into(s2, d2)
                elif not os.path.exists(d2):
                    shutil.move(s2, d2)
                else:
                    old = os.path.join(dst, "_旧")
                    os.makedirs(old, exist_ok=True)
                    stem, ext = os.path.splitext(it)
                    target = os.path.join(old, it)
                    k = 1
                    while os.path.exists(target):
                        target = os.path.join(old, "%s_%d%s" % (stem, k, ext))
                        k += 1
                    shutil.move(s2, target)
            except Exception:
                pass
        try:
            if not os.listdir(src):          # 搬空了就删掉老文件夹，根目录别留空壳
                os.rmdir(src)
        except Exception:
            pass

    def _rec_root(self):
        """记录根目录：用户填了就用填的，留空用「软件目录\\记录」"""
        raw = self.rec_path_var.get().strip() if hasattr(self, "rec_path_var") else ""
        if raw:
            base, ext = os.path.splitext(raw)
            if ext.lower() == ".csv":       # 老配置里填的是文件名，取它所在目录
                return os.path.dirname(base) or self._app_dir()
            return raw
        return os.path.join(self._cfg_dir(), REC_DIR_NAME)

    def _rec_dir(self, ts=None):
        """记录目录：就用根目录。不再按天分子文件夹，每路协议一个固定文件一直往下记"""
        return self._rec_root()

    def _rec_base(self, ts=None):
        """记录文件的基础路径（不含 _UDP/_RTU 后缀）；与日期无关，跨零点也不换文件"""
        return os.path.join(self._rec_dir(ts), REC_FILE_STEM + ".csv")

    def _rec_columns(self, src):
        """该通道记录文件的列（名称、单位）：报文三页各用自己那套规则，RTU/TCP 用报文表"""
        if src in RAW_CHANS:
            r = self._rules(src)
            defs = r.get("defs") or []
            if r.get("use_defs") and defs:
                names = [(str(d.get("name") or "").strip() or ("D%d" % (i + 1)))
                         for i, d in enumerate(defs)]
                units = [str(d.get("unit") or "") for d in defs]
                return names, units
            names = self._udp_names(r.get("use_defs"), src)
            live = self.chans[src]["names"]
            n = max(len(names), len(live))
            names = [names[i] if i < len(names) else live[i] for i in range(n)]
            return names, self._udp_units(n, r.get("use_defs"), src)
        names, units = self._mb_layout("rtu" if src == "mb" else "tcp")
        if not names:
            live = self.chans[src]["names"]
            names, units = list(live), list(self.chans[src]["units"])
        return names, units

    def _rec_header(self, names, units):
        return ["时间"] + [self._label_with_unit(nm, units[i]) if i < len(units) else nm
                           for i, nm in enumerate(names)]

    def _ensure_rec_files(self):
        """开机自检：记录目录和各路文件，缺哪个补哪个（带表头）"""
        for _src in CHAN_KEYS:                        # 老文件名先改过来，不管那一路开没开记录
            try:
                self._rec_absorb_legacy_name(_src)    # RTU / Serial Port → Serial
            except Exception:
                pass
        made, exist = [], []
        for src in CHAN_KEYS:
            if hasattr(self, "rec_vars") and not self.rec_vars[src].get():
                continue
            path = self._rec_file_of(src)
            try:
                folder = os.path.dirname(path)
                if folder and not os.path.isdir(folder):
                    os.makedirs(folder, exist_ok=True)
                if not os.path.exists(path) or os.path.getsize(path) == 0:
                    names, units = self._rec_columns(src)
                    with open(path, "a", newline="", encoding="utf-8-sig") as f:
                        csv.writer(f).writerow(self._rec_header(names, units))
                    made.append(os.path.basename(path))
                else:
                    col_names, col_units = self._rec_columns(src)
                    self._rec_merge_header(path, self._rec_header(col_names, col_units))
                    self._rec_absorb_extra(src)      # 旧版留下的 _2/_3… 并回这一张表
                    exist.append(os.path.basename(path))
            except Exception as e:
                if hasattr(self, "stat_left"):
                    self.stat_left.configure(text="建记录文件失败：%s" % e)
                return
        self._refresh_rec_hint()

    def _any_rec_on(self):
        return any(v.get() for v in getattr(self, "rec_vars", {}).values())

    def _rec_on_names(self):
        return "、".join(CHAN_LABEL[k] for k in CHAN_KEYS if self.rec_vars[k].get())

    def _refresh_rec_hint(self):
        """底部两行：哪些通道在记录 + 已写行数（固定两行，字多字少都不改高度）"""
        if not hasattr(self, "rec_hint"):
            return
        on = "、".join(CHAN_LABEL[k] for k in CHAN_KEYS
                       if self.rec_vars[k].get())
        if not on:
            self._set_rec_hint("八路都没在记录\n")
            return
        names = [os.path.basename(v[2]) for v in self._rec_files.values()]
        name = names[0] if names else "等第一帧"
        if len(name) > 21:                       # 太长就掐中间，保证不换行
            name = name[:9] + "…" + name[-11:]
        cnt = sum(1 for k in CHAN_KEYS if self.rec_vars[k].get())
        self._set_rec_hint("记录 %d 路 · 已写 %d 行\n文件：%s" % (cnt, self.rec_rows, name))

    def _set_rec_hint(self, text):
        """改记录提示行；和上次一样就跳过"""
        if getattr(self, "_rec_hint_text", None) == text:
            return
        self._rec_hint_text = text
        self.rec_hint.configure(text=text)

    def _refresh_rec_iv_hint(self):
        """记录间隔的实时回显（UDP 每帧 · RTU 500 ms · TCP 每帧），不占底部状态栏"""
        lab = getattr(self, "rec_iv_hint", None)
        if lab is None:
            return
        parts = []
        for src in CHAN_KEYS:
            n = self._rec_iv_value(src)
            parts.append("%s %s" % (CHAN_LABEL[src], "每帧" if n <= 0 else "%d ms" % n))
        lab.configure(text="当前：" + " · ".join(parts))

    def _rec_iv_value(self, src=None):
        """某一路的记录间隔（毫秒）；非法就按 0（每帧都写）"""
        var = None
        if src is not None:
            var = getattr(self, "rec_iv_vars", {}).get(src)
        if var is None:
            var = getattr(self, "rec_iv_var", None)
        try:
            return max(0, int(float((var.get() if var else "0") or 0)))
        except Exception:
            return 0

    def _on_rec_iv_change(self, src=None):
        if src is None:
            n = self._rec_iv_value()
            if hasattr(self, "rec_hint"):
                self.rec_hint.configure(
                    text="记录间隔：%s"
                         % ("每帧都写" if n <= 0 else "每 %d ms 写一条" % n))
        else:
            self._refresh_rec_iv_hint()     # 只在卡片里回显，别把底部状态栏顶掉
            self._refresh_rec_hint()
        self._save_config()

    def _rec_file_of(self, src, ts=None):
        base = self._rec_base(ts)
        root, ext = os.path.splitext(base)
        if ext.lower() != ".csv":
            root, ext = base, ".csv"
        return "%s_%s%s" % (root, REC_LABEL[src], ext or ".csv")

    def _rec_dir_text(self):
        """左栏那行目录文字：太长从中间省略，但始终能看到「记录」那个文件夹名"""
        if not self.rec_path_var.get().strip():
            return "软件目录\\%s\\%s" % (CFG_DIR_NAME, REC_DIR_NAME)
        path = self._rec_dir()
        if len(path) > 18:
            path = "…" + path[-17:]
        return path

    def _refresh_rec_dir(self):
        if hasattr(self, "rec_dir_label"):
            self.rec_dir_label.configure(text=self._rec_dir_text())

    def _reset_rec_path(self):
        self.rec_path_var.set("")
        self._rec_close_all()
        self._save_config()
        self._refresh_rec_dir()
        self._ensure_rec_files()

    def _pick_rec_path(self):
        path = filedialog.askdirectory(
            parent=self.root, title="选择记录根目录（里面会按日期自动建子文件夹）",
            initialdir=self._rec_root() if os.path.isdir(self._rec_root()) else self._app_dir())
        if not path:
            return
        self.rec_path_var.set(path)
        self._rec_close_all()
        self._save_config()
        self._refresh_rec_dir()
        self._ensure_rec_files()

    def _on_rec_toggle(self, src):
        """单个通道的记录开关：开就补建这一路的文件，关就只停这一路（已写的行还在文件里）"""
        if self.rec_vars[src].get():
            self._ensure_rec_files()
            self.stat_left.configure(
                text="%s 自动记录已开启：%s"
                     % (CHAN_LABEL[src], os.path.basename(self._rec_file_of(src))))
        else:
            self._rec_close(src)
            self.stat_left.configure(
                text="%s 自动记录已关闭（已经写的行都在文件里）" % CHAN_LABEL[src])
        self._refresh_rec_hint()
        self._save_config()

    def _rec_open(self, src, names, units):
        """按通道打开（或续写）这一路那一个 csv；表头变了就在原文件上补列，绝不另起文件"""
        item = self._rec_files.get(src)
        path = self._rec_file_of(src)
        head_now = self._rec_header(names, units)
        if item is not None and path == item[2] and item[3] == head_now:
            return item                       # 路径和表头都没变：直接续写
        self._rec_close(src)
        if not path:
            return None
        try:
            folder = os.path.dirname(path)
            if folder and not os.path.isdir(folder):
                os.makedirs(folder, exist_ok=True)
            new = (not os.path.exists(path)) or os.path.getsize(path) == 0
            head = head_now if new else self._rec_merge_header(path, head_now)
            f = open(path, "a", newline="", encoding="utf-8")
            fw = csv.writer(f)
            if new:
                f.write("\ufeff")             # 新文件带 BOM，Excel 打开不乱码
                fw.writerow(head)
                f.flush()
            self._rec_files[src] = (fw, f, path, head)   # (写器, 文件, 路径, 表头)
            return self._rec_files[src]
        except Exception as e:
            self.stat_left.configure(text="记录文件打不开：%s" % e)
            return None

    def _rec_merge_header(self, path, want):
        """文件已经存在：沿用它的列；新字段追加到末尾，老行补空。
        全程只有一个 csv，不会出现 _2.csv 那种分身。"""
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
        except Exception:
            return want
        if not rows or not rows[0]:
            return want
        head = [c.strip() for c in rows[0]]
        head[0] = "时间"
        if len(rows) <= 1:                  # 还只有表头：直接换成当前字段，不用累积
            try:
                with open(path, "w", encoding="utf-8-sig", newline="") as f:
                    csv.writer(f).writerow(want)
            except Exception:
                return want
            return want
        add = [c for c in want if c not in head]
        if not add:
            return head
        head2 = head + add
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(head2)
                for r in rows[1:]:
                    if len(r) < len(head2):
                        r = list(r) + [""] * (len(head2) - len(r))
                    w.writerow(r)
            os.replace(tmp, path)
        except Exception:
            try:
                os.remove(tmp)
            except Exception:
                pass
            return head
        return head2

    @staticmethod
    def _rec_head_of(path):
        """读一个记录文件的表头（没有就返回空）"""
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as f:
                first = f.readline()
            cols = [c.strip() for c in next(csv.reader([first]))] if first else []
            if cols and cols[0].lstrip("\ufeff") in ("时间", "time", "Time"):
                cols[0] = "时间"
                return cols
        except Exception:
            pass
        return []

    def _rec_absorb_extra(self, src):
        """旧版遗留的 数据记录_XXX_2.csv / _3.csv…：按列名并进主文件，然后删掉分身。
        用户要求一个文件夹里只留一张表，这里把历史分身一次性收编。"""
        base = self._rec_file_of(src)
        folder, name = os.path.dirname(base), os.path.basename(base)
        stem, ext = os.path.splitext(name)
        if not folder or not os.path.isdir(folder):
            return []
        pat = re.compile(r"^%s_\d{1,2}%s$" % (re.escape(stem), re.escape(ext)))
        parts = sorted(f for f in os.listdir(folder) if pat.match(f))
        done = []
        for fn in parts:
            if self._rec_absorb_one(base, os.path.join(folder, fn)):
                done.append(fn)
        return done

    def _rec_absorb_one(self, base, p):
        """把一个 csv 按列名并进 base，并进去就删掉它；成功返回 True"""
        try:
            with open(p, "r", encoding="utf-8-sig", newline="") as f:
                rows = [r for r in csv.reader(f) if r]
        except Exception:
            return False
        if len(rows) < 2:                    # 空壳，直接删
            try:
                os.remove(p)
                return True
            except Exception:
                return False
        cols = [c.strip() for c in rows[0]]
        if not cols or cols[0].lstrip("\ufeff") not in ("时间", "time", "Time"):
            return False
        cols[0] = "时间"
        if base and os.path.exists(base) and os.path.getsize(base) > 0:
            self._rec_merge_header(base, cols)          # 主文件先补上这些列
        else:
            with open(base, "w", encoding="utf-8-sig", newline="") as f:
                csv.writer(f).writerow(cols)
        head = self._rec_head_of(base) or cols
        idx = {c: i for i, c in enumerate(cols)}
        out = []
        for r in rows[1:]:
            vals = []
            for c in head[1:]:
                k = idx.get(c)
                vals.append(r[k] if k is not None and k < len(r) else "")
            out.append([r[0]] + vals)
        try:
            with open(base, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                for row in out:
                    w.writerow(row)
                f.flush()
        except Exception:
            return False
        try:
            os.remove(p)                     # 并进去了就删掉老文件
            return True
        except Exception:
            return False

    def _rec_absorb_legacy_name(self, src):
        """老版本的 数据记录_RTU.csv / 数据记录_Serial Port.csv → 数据记录_Serial.csv
        新名字还没有就直接改名（历史接着往下写）；两边都有就按列名并进新表再删老的。"""
        olds = REC_OLD_LABELS.get(src) or ()
        if not olds:
            return []
        base = self._rec_file_of(src)
        folder = os.path.dirname(base)
        if not folder or not os.path.isdir(folder):
            return []
        ext = os.path.splitext(base)[1] or ".csv"
        done = []
        for lab in olds:
            p = os.path.join(folder, "%s_%s%s" % (REC_FILE_STEM, lab, ext))
            if not os.path.isfile(p):
                continue
            if not os.path.exists(base) or os.path.getsize(base) == 0:
                try:
                    os.replace(p, base)
                    done.append(os.path.basename(p))
                except Exception:
                    pass
                continue
            if self._rec_absorb_one(base, p):
                done.append(os.path.basename(p))
        return done

    def _rec_close(self, src):
        item = self._rec_files.pop(src, None)
        if item:
            try:
                item[1].close()
            except Exception:
                pass

    def _rec_close_all(self):
        for src in list(self._rec_files):
            self._rec_close(src)

    def _rec_write(self, src, ts, names, units, vals):
        """把一帧追加到文件；按「记录间隔」抽稀时，每个间隔取到的那一帧写一条"""
        if not self.rec_vars[src].get():
            return
        with self._rec_lock:                 # 多线程写同一个 csv 时串行化，避免半行
            self._rec_write_locked(src, ts, names, units, vals)

    def _rec_write_locked(self, src, ts, names, units, vals):
        if not self.rec_vars[src].get():
            return
        iv = self._rec_iv_value(src)
        if iv > 0:
            last = self._rec_last.get(src)
            if last is not None and last <= ts and (ts - last) * 1000.0 < iv:
                return                      # 还没到下一个间隔，跳过这一帧
            self._rec_last[src] = ts
        item = self._rec_open(src, names, units)
        if not item:
            return
        head = item[3]
        lut = {}
        for i, nm in enumerate(names):
            v = vals[i] if i < len(vals) else ""
            lab = self._label_with_unit(nm, units[i] if i < len(units) else "")
            lut[lab] = v
            lut.setdefault(nm, v)
        row = [str(lut.get(c, "")) for c in head[1:]]
        try:
            item[0].writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))] + row)
            item[1].flush()                     # 立即落盘，断电也不丢
            self.rec_rows += 1
        except Exception as e:
            self.rec_vars[src].set(False)
            self._rec_close(src)
            self.stat_left.configure(text="写记录文件失败，已自动关闭记录：%s" % e)

    def _hist_max_value(self):
        """缓存上限（帧/路），非法就退回默认值"""
        try:
            n = int(float(self.hist_max_var.get() or MAX_HISTORY))
        except Exception:
            return MAX_HISTORY
        return max(10, min(2000000, n))

    @staticmethod
    def _fmt_dur(sec):
        if sec < 1:
            return "不到 1 秒"
        if sec < 60:
            return "%d 秒" % max(1, round(sec))
        if sec < 3600:
            return "%.1f 分钟" % (sec / 60.0)
        if sec < 86400:
            return "%.1f 小时" % (sec / 3600.0)
        return "%.1f 天" % (sec / 86400.0)

    def _chan_rate(self, src):
        """该通道最近的平均帧间隔（秒）；数据不够就返回 None"""
        h = self.chans[src]["hist"]
        if len(h) >= 3:
            span = h[-1][1] - h[0][1]
            if span > 0:
                return span / (len(h) - 1)
        return None

    def _cache_hint_update(self):
        if not hasattr(self, "cache_hint"):
            return
        n = self._hist_max_value()
        parts = []
        for src in CHAN_KEYS:
            rate = self._chan_rate(src)
            if src in ("mb", "mt") and rate is None:
                try:
                    res = [r for r in self._mb_resolved()
                           if r["on"] and r["fd"] is not None and r["fd"]["func"] in MB_READ_FUNCS]
                    rate = (sum(r["poll_ms"] for r in res) / len(res)) / 1000.0 if res else None
                except Exception:
                    rate = None
            if rate:
                parts.append("%s %s" % (CHAN_SHORT.get(src, CHAN_LABEL[src]),
                                        self._fmt_dur(n * rate)))
        text = "每路 %d 帧，满了丢最早的" % n
        if parts:
            text += "\n可存：%s" % " · ".join(parts)
        self.cache_hint.configure(text=text)

    def _apply_hist_max(self, save=True):
        """把新上限套到两路已有的 deque 上：保留最新 N 帧，其余丢弃"""
        n = self._hist_max_value()
        for src in CHAN_KEYS:
            ch = self.chans[src]
            old = list(ch["hist"])
            if len(old) > n:
                old = old[-n:]
            if ch["hist"].maxlen != n or len(old) != len(ch["hist"]):
                ch["hist"] = collections.deque(old, maxlen=n)
        self._cache_hint_update()
        if save:
            self._save_config()

    def _ui_ms_value(self):
        try:
            return max(0, int(float(self.ui_ms.get() or 0)))
        except Exception:
            return 500

    def _on_ui_ms_change(self):
        self._save_config()

    def _udp_iv(self, i, src=None):
        """第 i 项的刷新间隔（毫秒）：数据定义里有单独值就用它，否则跟随「数据刷新」"""
        src = src or self.comm
        if getattr(self, "_nmea_chans", {}).get(src):
            return self._ui_ms_value()      # NMEA 模式的行不套数据定义的间隔
        off = getattr(self, "_def_off", {}).get(src, 0)   # 两套同时生效时，定义项从第 off 行开始
        k = i - off
        r = self._rules(src)
        defs = r.get("defs") or []
        if r.get("use_defs") and 0 <= k < len(defs):
            try:
                ms = int(defs[k].get("refresh_ms", 0) or 0)
            except Exception:
                ms = 0
        else:
            ms = 0
        return ms if ms > 0 else self._ui_ms_value()

    # ---------- 报文流 ----------
    def _align_bar_right(self, bar, tree):
        """表格上方那排按钮：右端对齐到表头的右端

        表右边有一条竖滚动条，按钮栏按 PAD 收边时会比表头多探出来一条滚动条的宽度，
        看上去像悬在表格外面。这里按实际像素差补右侧内边距，窗口缩放 / 换 DPI 都会重新对一次。
        """
        state = {"busy": False}

        def _sync(_event=None):
            if state["busy"]:
                return
            try:
                if not (bar.winfo_exists() and tree.winfo_exists()):
                    return
                if tree.winfo_width() <= 1 or bar.winfo_width() <= 1:
                    return
                padx = bar.pack_info().get("padx", 0)
                if isinstance(padx, str):
                    parts = [p for p in padx.replace(",", " ").split() if p]
                    left = int(parts[0]) if parts else 0
                    right = int(parts[-1]) if parts else 0
                elif isinstance(padx, (tuple, list)):
                    left, right = int(padx[0]), int(padx[-1])
                else:
                    left = right = int(padx or 0)
                gap = ((bar.winfo_rootx() + bar.winfo_width())
                       - (tree.winfo_rootx() + tree.winfo_width()))
                if abs(gap) <= 1:          # 已经对齐，别再动，免得反复重排
                    return
                state["busy"] = True
                bar.pack_configure(padx=(left, max(0, right + gap)))
                bar.update_idletasks()
                state["busy"] = False
            except Exception:
                state["busy"] = False

        tree.bind("<Configure>", _sync, add="+")
        bar.after(300, _sync)              # 首帧布局完再对一次

    def _build_tab_stream(self):
        tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(tab, text="报文流")

        bar = tk.Frame(tab, bg=PANEL)
        bar.pack(side="top", fill="x")
        inner = tk.Frame(bar, bg=PANEL)
        inner.pack(fill="x", padx=PAD, pady=7)

        # 顶行：左边胶囊、右边按钮；标题竖着贴在「暂停接收」正下方。
        # 窗口够宽就同处一行；窄了（左栏拖宽）胶囊退回独占一行、按钮挪到它下面，
        # 这样 3+3 永远是 3+3，不会因为挤不下变成 2 列 3 行。
        btns = tk.Frame(inner, bg=PANEL)
        btns.pack(side="right", anchor="n")
        # 报文流的显示格式：HEX（十六进制字节）/ ASCII（当文本读）
        self.stream_fmt = tk.StringVar(value="HEX")
        seg = tk.Frame(btns, bg=PANEL2, highlightthickness=1,
                       highlightbackground=BORDER)
        seg.pack(side="left", padx=(0, 8), anchor="n")
        self.stream_fmt_btns = {}
        for _t in ("HEX", "ASCII"):
            _b = tk.Label(seg, text=_t, font=TINY, padx=7, pady=2, cursor="hand2")
            _b.pack(side="left")
            _b.bind("<Button-1>", lambda e, t=_t: self._set_stream_fmt(t))
            self.stream_fmt_btns[_t] = _b
        self.stream_paused = False      # 手动停止接收报文（只停报文流）
        pstack = tk.Frame(btns, bg=PANEL)
        pstack.pack(side="left", padx=(0, 6), anchor="n")
        self.pause_btn = ttk.Button(pstack, text="暂停接收", width=9,
                                    command=self._toggle_stream_pause)
        self.pause_btn.pack(side="top", anchor="e")
        # 标题不再占位（只留暂停按钮），但标签还在：HEX/ASCII 与「已暂停接收」的文字状态照旧写进它
        self.stream_title = tk.Label(pstack, text="报文", bg=PANEL, fg=SUBTEXT,
                                     font=SMALL, anchor="e")
        # 按钮统一从左边排：窄窗时这一排自己占一行，左端就跟第一颗胶囊对齐
        ttk.Button(btns, text="悬浮窗", width=6,
                   command=self._stream_float).pack(side="left", padx=(0, 6), anchor="n")
        ttk.Button(btns, text="清空", width=6,
                   command=self._clear).pack(side="left", anchor="n")
        # 六路协议胶囊挪到这一页顶行：点一下切页 / 按住拖动换顺序
        # （报文流只画当前这一页的报文）
        crow = tk.Frame(inner, bg=PANEL)
        crow.pack(side="left", fill="x", expand=True, anchor="n")
        # 顶行固定：左边胶囊、右边按钮，两边上沿齐平；窗口窄了胶囊自己少放几列，按钮不挪窝
        self._shead = {"inner": inner, "crow": crow, "btns": btns, "wide": True}
        self.pane_state = self._parse_chips(crow)

        tk.Frame(tab, bg=BORDER, height=1).pack(side="top", fill="x")

        # ---- 来源下拉：串口 / IP / 连接分开看 ----
        sbar = tk.Frame(tab, bg=PANEL)
        sbar.pack(side="top", fill="x", padx=PAD, pady=(5, 4))
        tk.Label(sbar, text="来源", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        self.stream_pick = getattr(self, "stream_pick", None) or {
            k: "全部来源" for k in CHAN_KEYS}
        self.stream_src_var = tk.StringVar(value="全部来源")
        self.stream_src_box = ttk.Combobox(sbar, textvariable=self.stream_src_var,
                                           width=24, font=SMALL, state="readonly",
                                           values=("全部来源",))
        self.stream_src_box.pack(side="left", padx=(5, 8))
        self.stream_src_box.bind("<<ComboboxSelected>>",
                                 lambda e: self._stream_src_apply())
        self.stream_src_note = tk.Label(sbar, text="", bg=PANEL, fg=SUBTEXT, font=TINY)
        self.stream_src_note.pack(side="left")

        holder = self._panel_slot(tab, "stream", fill="both", expand=True)
        cols = ("time", "src", "proto", "len", "hex")
        self.stream_tree = ttk.Treeview(holder, columns=cols, show="headings", height=10)
        for c, t, w, a, mn in (("time", "时间", 124, "center", 100),
                               ("src", "来源", 232, "center", 120),
                               ("proto", "协议", 240, "center", 110),
                               ("len", "字节", 52, "center", 40),
                               ("hex", "原始报文（HEX）", 360, "w", 160)):
            self.stream_tree.heading(c, text=t, anchor=a)
            # 四列都不设 stretch：设了 Tk 会把用户拖出来的宽度重新摊平，
            # 表现就是「分隔线拖不动」；多余宽度由 _stream_fit_cols 手动补给报文列
            self.stream_tree.column(c, width=w, anchor=a, stretch=False, minwidth=mn)
        sb = ttk.Scrollbar(holder, orient="vertical", command=self.stream_tree.yview)
        sbx = ttk.Scrollbar(holder, orient="horizontal", command=self.stream_tree.xview)
        self.stream_tree.configure(yscrollcommand=sb.set, xscrollcommand=sbx.set)
        sb.pack(side="right", fill="y")        # 滚动条先占位，否则会被表格挤掉
        sbx.pack(side="bottom", fill="x")      # 长报文可以左右拖看全
        self.stream_tree.pack(side="left", fill="both", expand=True)
        sbx.bind("<Button-1>", lambda e, b=sbx, t=self.stream_tree:
                 self._stream_hbar_page(b, t, e), add="+")
        for _ev in ("<Shift-MouseWheel>", "<Shift-Button-4>", "<Shift-Button-5>"):
            self.stream_tree.bind(_ev, lambda e, t=self.stream_tree:
                                  self._stream_hbar_wheel(t, e), add="+")
        self.stream_tree.tag_configure("odd", background=ZEBRA)
        self.stream_tree.bind("<Double-1>", self._on_stream_dbl)   # 双击看完整报文
        self.stream_tree.bind("<Button-3>", self._stream_menu)     # 右键复制
        self.stream_tree.bind("<Control-c>", lambda e: self._stream_copy("hex"))
        self.stream_tree.bind("<Control-C>", lambda e: self._stream_copy("hex"))
        self.stream_tree.bind("<Configure>", self._stream_fit_cols, add="+")
        self.stream_tree.bind("<ButtonRelease-1>", self._stream_col_pin, add="+")
        self.root.after_idle(lambda: self._stream_fit_cols(self.stream_tree))
        self.stream_hint = _ui_empty(holder, "等待报文…")
        # 底部一行操作提示：列宽怎么调、长报文怎么看全，别让人去猜那根线在哪
        tk.Label(tab, bg=BG, fg=SUBTEXT, font=TINY, anchor="w",
                 text="双击列头＝自适应宽度 ｜ 右键列头＝调宽 ｜ 双击一行＝看完整报文"
                 ).pack(side="top", fill="x", pady=(4, 0))
        self._align_bar_right(inner, self.stream_tree)   # 按钮右端与表头右端对齐
        self.stream_buf = {src: [] for src in CHAN_KEYS}   # 各路各留一份（原始字节），切页面时回填
        self._stream_drawn = {src: None for src in CHAN_KEYS}   # 各路已画到哪一条
        self._paint_stream_fmt()
        self._fill_stream_from_buf()

    def _tab_apply(self):
        """标签栏该显示哪几颗：Modbus 页不显示数据定义；已经在悬浮窗里看的那页也藏起来"""
        cells = getattr(self, "_tab_cells", None)
        if not cells:
            return
        floats = getattr(self, "_tab_float_pages", set())
        modbus = bool(getattr(self, "_modbus_page", False))
        for i in range(len(cells)):
            try:
                title = str(self.notebook.tab(i, "text")).strip()
            except Exception:
                continue
            # 数据定义已经跟着「按来源 IP 设置…」走（每个 IP 各一份），这页不再显示
            hide = (title in floats) or (title == "数据定义") or (modbus and title == "数据定义")
            try:
                self.notebook.tab(i, state="hidden" if hide else "normal")
            except Exception:
                pass
        self._tab_relayout()
        self._refresh_tabbar()

    def _tab_float(self, title, on):
        """某页弹成悬浮窗了：标签栏里先不留它的按钮，关掉悬浮窗再加回来"""
        if not title:
            return
        pages = getattr(self, "_tab_float_pages", None)
        if pages is None:
            pages = self._tab_float_pages = set()
        if on:
            pages.add(title)
            # 正停在这一页：先挪去别的页，否则内容区会空着
            try:
                cur = self.notebook.index(self.notebook.select())
                titles = [str(self.notebook.tab(i, "text")).strip()
                          for i in range(len(self._tab_cells))]
                if titles[cur] == title:
                    for i in self._tab_visible():
                        if i != cur:
                            self.notebook.select(i)
                            break
            except Exception:
                pass
        else:
            pages.discard(title)
        self._tab_apply()

    def _tab_hidden(self, i):
        try:
            return str(self.notebook.tab(i, "state")) == "hidden"
        except Exception:
            return False

    def _tab_visible(self):
        """按自定义顺序排出「现在看得见」的标签（隐藏的页跳过，不留空位）"""
        order = getattr(self, "tab_order", None) or list(range(len(self._tab_cells)))
        return [i for i in order if i < len(self._tab_cells) and not self._tab_hidden(i)]

    def _tab_relayout(self):
        """把标签按 tab_order 重新排到 grid 的 0,1,2… 列；被隐藏的页直接藏起来"""
        cells = getattr(self, "_tab_cells", None)
        if not cells:
            return
        pos = 0
        order = getattr(self, "tab_order", None) or list(range(len(cells)))
        for i in order:
            if i >= len(cells):
                continue
            cell = cells[i][0]
            if self._tab_hidden(i):
                cell.grid_remove()
                continue
            cell.grid_configure(row=0, column=pos)
            pos += 1

    def _tab_drag_begin(self, e, i):
        """按住标签：记下起点，松手时没移动就只是个普通点击"""
        self._drag_tab = i
        self._drag_moved = False
        self._drag_x0 = e.x_root

    def _tab_drag_move(self, e, i):
        """拖动中：看指针压在哪颗标签的中线左边，就把自己插到那儿，边拖边排"""
        if getattr(self, "_drag_tab", None) is None:
            return
        if abs(e.x_root - getattr(self, "_drag_x0", e.x_root)) < 3 and not getattr(self, "_drag_moved", False):
            return                                # 手抖几像素不算拖
        vis = [k for k in self._tab_visible() if k != i]     # 去掉自己后剩下的可见标签
        others = [k for k in self.tab_order if k != i]
        pos = len(vis)
        for j, k in enumerate(vis):
            cell = self._tab_cells[k][0]
            if e.x_root < cell.winfo_rootx() + cell.winfo_width() / 2.0:
                pos = j
                break
        if pos >= len(vis):
            at = len(others)
        else:
            at = others.index(vis[pos])
        order = list(others)
        order.insert(at, i)
        if order == list(self.tab_order):
            return
        self.tab_order = order
        self._drag_moved = True
        self._tab_relayout()

    def _tab_drag_end(self, e=None):
        moved = getattr(self, "_drag_moved", False)
        self._drag_tab = None
        self._drag_moved = False
        if moved:
            try:
                self._save_config()
            except Exception:
                pass

    def _refresh_tabbar(self, *_):
        """自绘标签栏：选中的亮底绿字 + 下面绿线；「数据定义」被隐藏时它那颗按钮也藏起来"""
        cells = getattr(self, "_tab_cells", None)
        if not cells:
            return
        try:
            cur = self.notebook.index(self.notebook.select())
        except Exception:
            cur = 0
        self._tab_relayout()          # 顺带把拖动后的顺序落到界面上
        for i, (cell, btn, line) in enumerate(cells):
            on = (i == cur)
            btn.configure(bg=PANEL2 if on else BG,
                          fg=ACCENT if on else SUBTEXT,
                          font=("Microsoft YaHei UI", 9, "bold") if on else SMALL)
            line.configure(bg=ACCENT if on else BG)

    # ---------- 报文流：复制报文 ----------
    def _stream_src_of(self, tree):
        """这棵表看的是哪一路（悬浮窗各看各的，主表跟当前页）"""
        f = getattr(self, "stream_float", None)
        if f and f.get("tree") is tree:
            return f.get("src")
        return self._cur_chan_key()

    def _stream_remember(self, tree, iid, item):
        """表格行 → 缓存里那条报文：按来源筛选后行号跟缓存下标不再一一对应，复制原文得靠这张表"""
        m = getattr(self, "_stream_rowmap", None)
        if m is None:
            m = self._stream_rowmap = {}
        m.setdefault(id(tree), {})[iid] = item

    def _stream_forget(self, tree, iid=None, all_rows=False):
        m = getattr(self, "_stream_rowmap", None)
        if not m:
            return
        d = m.get(id(tree))
        if d is None:
            return
        if all_rows:
            d.clear()
        elif iid is not None:
            d.pop(iid, None)

    def _stream_raw_at(self, tree, iid, src=None):
        """按行取这条报文的原始字节（表格里 HEX 截到 200 字，复制要拿全的）"""
        src = src or self._stream_src_of(tree)
        item = ((getattr(self, "_stream_rowmap", None) or {}).get(id(tree)) or {}).get(iid)
        if item is not None:
            return bytes(item[2])
        buf = (getattr(self, "stream_buf", None) or {}).get(src) or []
        try:
            idx = tree.index(iid)
        except Exception:
            return b""
        if 0 <= idx < len(buf):
            return bytes(buf[idx][2])
        return b""

    def _stream_copy(self, mode="hex", tree=None):
        """复制报文：hex=HEX（空格分隔）、hex2=HEX 连成一串、
        ascii=ASCII（跟表格显示一样，⏎ ␉ · 转义）、ascii2=ASCII 原文（保留换行）、
        row=整行、all=整表 HEX、all_ascii=整表 ASCII"""
        tree = tree or getattr(self, "_stream_menu_tree", None) or getattr(
            self, "stream_tree", None)
        if tree is None:
            return ""
        try:
            kids = list(tree.get_children())
            if not kids:
                self._flash_stat("还没有报文可复制")
                return ""
            if mode in ("all", "all_ascii"):
                use = kids
            else:
                sel = list(tree.selection())
                if not sel:
                    focus = tree.focus()
                    sel = [focus] if focus else kids[:1]
                use = [k for k in kids if k in sel] or kids[:1]
            src = self._stream_src_of(tree)
            cols = list(tree["columns"])
            hi = cols.index("hex") if "hex" in cols else 3
            lines = []
            for k in use:
                vals = tree.item(k, "values")
                raw = self._stream_raw_at(tree, k, src)
                shown = (str(vals[hi]).replace(" …", "").strip()
                         if len(vals) > hi else "")
                if mode == "hex":
                    lines.append(raw.hex(" ").upper() if raw else shown)
                elif mode == "hex2":
                    lines.append(raw.hex().upper() if raw else shown.replace(" ", ""))
                elif mode in ("ascii", "all_ascii"):
                    lines.append(self._ascii_view(raw) if raw else shown)
                elif mode == "ascii2":      # 原文：\r\n 原样保留，粘到别处能直接用
                    lines.append(bytes(raw).decode("utf-8", errors="replace")
                                 if raw else shown)
                else:                       # row / all：时间 来源 协议 字节 HEX
                    lines.append("%s\t%s" % (
                        "\t".join(str(vals[i]) for i in range(min(hi, len(vals)))),
                        raw.hex(" ").upper() if raw else shown))
            text = "\n".join(lines)
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self._flash_stat("已复制 %d 条报文" % len(lines))
            return text
        except Exception:
            return ""

    def _stream_menu(self, event, tree=None):
        """右键报文：复制 HEX / 连成一串 / 整行 / 全部；右键表头：调报文列宽"""
        tree = tree or getattr(self, "stream_tree", None)
        if tree is None:
            return
        try:
            if tree.identify_region(event.x, event.y) == "heading":
                self._stream_head_menu(event, tree)
                return
        except Exception:
            pass
        self._stream_menu_tree = tree
        try:
            row = tree.identify_row(event.y)
            if row:
                tree.selection_set(row)
                tree.focus(row)
            menu = getattr(self, "_stream_menu_obj", None)
            if menu is None or not menu.winfo_exists():
                menu = tk.Menu(tree, tearoff=0)
                menu.add_command(label="复制为 HEX（空格分隔）",
                                 command=lambda: self._stream_copy("hex"))
                menu.add_command(label="复制为 HEX（连成一串）",
                                 command=lambda: self._stream_copy("hex2"))
                menu.add_command(label="复制为 ASCII",
                                 command=lambda: self._stream_copy("ascii"))
                menu.add_command(label="复制为 ASCII（原文，保留换行）",
                                 command=lambda: self._stream_copy("ascii2"))
                menu.add_separator()
                menu.add_command(label="复制整行（时间 + 来源 + HEX）",
                                 command=lambda: self._stream_copy("row"))
                menu.add_command(label="复制全部（HEX）",
                                 command=lambda: self._stream_copy("all"))
                menu.add_command(label="复制全部（ASCII）",
                                 command=lambda: self._stream_copy("all_ascii"))
                self._stream_menu_obj = menu
            menu.tk_popup(event.x_root, event.y_root)
        except Exception:
            pass

    def _flash_stat(self, text):
        """状态栏左侧闪一句提示，1.8 秒后恢复原来的文字"""
        lab = getattr(self, "stat_left", None)
        if lab is None:
            return
        try:
            prev, prev_fg = lab.cget("text"), lab.cget("fg")
        except Exception:
            return
        try:
            lab.configure(text=text, fg=ACCENT)
        except Exception:
            return

        def _back():
            try:
                if lab.winfo_exists():
                    lab.configure(text=prev, fg=prev_fg)
            except Exception:
                pass
        try:
            self.root.after(1800, _back)
        except Exception:
            pass

    def _cur_chan_key(self):
        """当前页面就是通道：udp / tcpc / tcps / mb（RTU）/ mt（TCP）"""
        return self.comm if getattr(self, "comm", None) in CHAN_KEYS else "udp"

    def _should_show(self, src):
        """两路各自的数据刷新节流（避免一路高频把另一路挤掉）"""
        now = time.monotonic()
        gate = self._next_table_ts
        if now < gate.get(src, 0.0):
            return False
        gate[src] = now + self._ui_ms_value() / 1000.0
        return True

    def _refresh_stream_head(self, src=None):
        """标题和「原始报文」列头都跟着 HEX / ASCII 走"""
        if src is None:
            src = self._cur_chan_key() if hasattr(self, "stream_buf") else "udp"
        view = "ASCII" if self.stream_fmt.get() == "ASCII" else "HEX"
        if hasattr(self, "stream_tree"):
            self.stream_tree.heading("hex", text="原始报文（%s）" % view)
        if getattr(self, "stream_title", None) is not None:
            if src in RAW_CHANS:
                text = "%s · %s" % (CHIP_TITLE[src], view)
            elif src == "mb":
                text = "Serial Port · %s" % view
            else:
                text = "Modbus TCP · %s" % view
            if getattr(self, "stream_paused", False):
                text += " · 已暂停接收"
            self.stream_title.configure(text=text)
        # 悬浮窗：暂停状态写在窗口标题上（顶行让给胶囊），列头跟着 HEX / ASCII
        fl = getattr(self, "stream_float", None)
        if fl:
            try:
                fl["win"].title("报文流" + (" · 已暂停接收"
                                            if getattr(self, "stream_paused", False) else ""))
                fl["tree"].heading("hex", text="原始报文（%s）" % view)
            except Exception:
                pass

    def _paint_stream_fmt(self):
        """把 HEX / ASCII 两个小按钮画成选中态"""
        btns = getattr(self, "stream_fmt_btns", None)
        if not btns:
            return
        cur = self.stream_fmt.get()
        for text, lab in btns.items():
            on = (text == cur)
            lab.configure(bg=ACCENT2 if on else PANEL2,
                          fg="#ffffff" if on else SUBTEXT,
                          font=(TINY[0], 8, "bold") if on else TINY)

    def _set_stream_fmt(self, fmt):
        fmt = "ASCII" if str(fmt).upper() == "ASCII" else "HEX"
        if self.stream_fmt.get() == fmt:
            return
        self.stream_fmt.set(fmt)
        self._paint_stream_fmt()
        self._fill_stream_from_buf()        # 已经收到的报文按新格式重画
        self._refresh_stream_head()
        self._save_config()

    def _stream_tree_of(self, tree=None, event=None):
        """绑定时 Tk 会把 Event 当第一个位置参数塞进来，这里统一取出真正的表格"""
        if tree is not None and not hasattr(tree, "column"):
            event, tree = tree, None
        if tree is None:
            tree = getattr(event, "widget", None)
        if tree is None or not hasattr(tree, "column"):
            return None
        return tree

    def _stream_hbar_page(self, bar, tree, event):
        """横向滚动条：按在空槽上就翻一页（ttk 滚动条默认点空槽啥也不干，
        看着就像「拖不动」）；按在滑块上照旧交给 ttk 自己拖"""
        try:
            lo, hi = tree.xview()
            w = max(1, bar.winfo_width())
            x = event.x
        except Exception:
            return
        if lo * w <= x <= hi * w:          # 按在滑块上，别抢原生拖动
            return
        span = max(0.02, hi - lo)
        new = lo - span if x < lo * w else lo + span
        new = max(0.0, min(max(0.0, 1.0 - span), new))
        try:
            tree.xview_moveto(new)
        except Exception:
            return
        return "break"

    def _stream_hbar_wheel(self, tree, event):
        """Shift + 滚轮 / 横向滚轮：表格左右滚（鼠标没横向滚轮也能挪）"""
        try:
            delta = int(getattr(event, "delta", 0) or 0)
        except Exception:
            delta = 0
        if not delta:
            delta = -1 if getattr(event, "num", 0) == 5 else 1
        try:
            tree.xview_scroll(-3 if delta > 0 else 3, "units")
        except Exception:
            pass
        return "break"

    def _stream_hex_fit(self, tree, mode="fit"):
        """调「报文（HEX）」列宽：fit=按最长报文自适应，wide/narrow=加宽/变窄，reset=回到铺满"""
        try:
            cols = list(tree["columns"])
            if "hex" not in cols:
                return
            mn = int(tree.column("hex", "minwidth"))
            avail = tree.winfo_width()
            others = sum(int(tree.column(c, "width")) for c in cols if c != "hex")
            fill = max(mn, avail - others - 2)
            kids = list(tree.get_children())
            if mode == "reset":
                self._stream_extra[id(tree)] = 0
                tree.column("hex", width=fill)
                self._stream_fit_cols(tree)
                tree.xview_moveto(0)
                return
            if mode in ("wide", "narrow"):
                step = 120 if mode == "wide" else -120
                tree.column("hex", width=max(mn, int(tree.column("hex", "width")) + step))
            else:                          # fit：按最长的那条报文量一遍
                import tkinter.font as tkfont
                f = tkfont.Font(family=MONO[0], size=MONO[1])
                need = 0
                hi = cols.index("hex")
                for k in kids[:120]:
                    vals = tree.item(k, "values")
                    if len(vals) > hi:
                        need = max(need, f.measure(str(vals[hi])))
                if not need:
                    return
                tree.column("hex", width=max(mn, min(4000, need + 34)))
                tree.xview_moveto(0)
            self._stream_col_pin(tree)     # 记成「用户拖出来的宽度」，窗口缩放后照样留着
        except Exception:
            pass

    def _stream_head_menu(self, event, tree):
        """右键表头：报文列加宽 / 变窄 / 自适应 / 恢复默认"""
        try:
            menu = getattr(self, "_stream_head_obj", None)
            if menu is None or not menu.winfo_exists():
                menu = tk.Menu(tree, tearoff=0)
                menu.add_command(label="报文列自适应（按最长报文）",
                                 command=lambda: self._stream_hex_fit(tree, "fit"))
                menu.add_command(label="报文列加宽 +120",
                                 command=lambda: self._stream_hex_fit(tree, "wide"))
                menu.add_command(label="报文列变窄 −120",
                                 command=lambda: self._stream_hex_fit(tree, "narrow"))
                menu.add_separator()
                menu.add_command(label="报文列恢复铺满",
                                 command=lambda: self._stream_hex_fit(tree, "reset"))
                self._stream_head_obj = menu
            menu.tk_popup(event.x_root, event.y_root)
        except Exception:
            pass

    def _stream_fit_cols(self, tree=None, event=None):
        """报文列不吃 stretch（设了 Tk 会把用户拖出来的宽度重新摊平，分隔线就白拖了）；
        窗口变宽变窄时手动算报文列的宽度 = 剩余空间 + 用户自己多拖出来的那点（_stream_extra）。
        用户把报文列拖得比窗口还宽时，横向滚动条才有行程，才能左右拖着看长报文"""
        tree = self._stream_tree_of(tree, event)
        if tree is None:
            return
        try:
            cols = list(tree["columns"])
            if "hex" not in cols:
                return
            avail = tree.winfo_width()
            if avail < 80:
                return
            if "proto" in cols:        # 协议列：按最长的那句量一遍，别截字
                import tkinter.font as tkfont
                f = tkfont.Font(family=MONO[0], size=MONO[1])
                pw = getattr(self, "_stream_proto_w", 0)
                if not pw:
                    need = 0
                    for t in (list(self.STREAM_PROTO.values())
                              + list(CHAN_TITLE.values())):
                        need = max(need, f.measure(t))
                    pw = self._stream_proto_w = max(120, min(340, need + 20))
                if int(tree.column("proto", "width")) != pw:
                    tree.column("proto", width=pw)
            others = sum(int(tree.column(c, "width")) for c in cols if c != "hex")
            mn = int(tree.column("hex", "minwidth"))
            extra = getattr(self, "_stream_extra", {}).get(id(tree), 0)
            want = max(mn, avail - others - 2 + extra)
            if int(tree.column("hex", "width")) != want:
                tree.column("hex", width=want)
        except Exception:
            pass

    def _stream_col_pin(self, tree=None, event=None):
        """拖完分隔线：记住「报文列比自动填满多拖了多少」，窗口缩放后照这个比例留着"""
        tree = self._stream_tree_of(tree, event)
        if tree is None:
            return
        try:
            cols = list(tree["columns"])
            avail = tree.winfo_width()
            others = sum(int(tree.column(c, "width")) for c in cols if c != "hex")
            hw = int(tree.column("hex", "width"))
            if not hasattr(self, "_stream_extra"):
                self._stream_extra = {}
            self._stream_extra[id(tree)] = hw - (avail - others - 2)
        except Exception:
            pass

    def _ascii_view(self, raw):
        """ASCII 视图的可见写法：\\r 丢掉、\\n→⏎、\\t→␉、其余不可见字节→·（表格与复制共用）"""
        out = []
        for ch in bytes(raw or b"").decode("utf-8", errors="replace"):
            if ch == "\r":
                continue
            out.append("⏎" if ch == "\n" else "␉" if ch == "\t"
                       else "·" if (ord(ch) < 32 or ord(ch) == 127) else ch)
        return "".join(out)

    def _fmt_stream(self, raw):
        """报文里「原始报文」这一列：HEX 视图或 ASCII 视图
        只给超大帧留个上限（2000 字），正常帧一律整条显示——
        以前截到 200 字，列拖宽了也只会多出一片空白，看着就像「拖不动」"""
        raw = bytes(raw or b"")
        if self.stream_fmt.get() == "ASCII":
            text = self._ascii_view(raw)
        else:
            text = raw.hex(" ").upper()
        return text[:2000] + " …" if len(text) > 2000 else text

    # 报文流「协议」列的叫法：通信方式-协议
    STREAM_PROTO = {"rtu": "MODBUS RTU", "ascii": "MODBUS ASCII",
                    "nmea": "NMEA（GPS）", "rf": "瑞芬罗盘", "fx": "三菱 FX",
                     "ql": "三菱 Q/L", "defs": "数据定义"}

    def _stream_proto_text(self, src, proto=None, cfg=None):
        """「协议」列：Serial Port 页只写协议名（MODBUS RTU / MODBUS ASCII / NMEA…），
        别的通道写通信方式的长名（UDP 报文 / Modbus TCP …）
        proto 不给就按这个口勾的解析方式推"""
        if src == "ind":
            # PLC协议页：协议列写这台设备实际用的协议（西门子 S7 / 三菱 MC 3E…），
            # 不再一律写「PLC协议」
            return str(proto or "") or CHAN_TITLE.get("ind", "PLC协议")
        if src != "mb":
            return CHAN_TITLE.get(src, CHAN_PICK.get(src, ""))
        key = str(proto or "").lower()
        if not key and cfg is not None:
            sel = self._sp_parsers((cfg or {}).get("prof") or {})
            for k in ("ascii", "std", "nmea", "rf", "defs"):
                if k in sel:
                    key = k
                    break
        name = self.STREAM_PROTO.get(key, "")
        return name or "未选解析方式"

    def _stream_row(self, item):
        """缓冲里存的是原始字节，显示时才按当前格式生成"""
        tstr, label, raw = item[0], item[1], item[2]
        proto = item[3] if len(item) > 3 else ""
        if not proto:
            proto = CHAN_PICK.get(self._cur_chan_key(), "")
        return (tstr, label, proto, len(raw), self._fmt_stream(raw))

    def _stream_add(self, src, tstr, label, raw, draw=True, proto=""):
        """报文流：每条都进缓存（最多 MAX_ROWS 条），表格按数据刷新间隔补齐
        draw=False 只缓存不画，避免高频报文把界面拖死，但列表不会再漏帧"""
        buf = getattr(self, "stream_buf", None)
        if buf is None:
            return
        if getattr(self, "stream_paused", False):     # 手动停止接收：新报文一律不进列表
            return
        item = (tstr, label, bytes(raw or b""),
                self._stream_proto_text(src, proto))
        lst = buf[src]
        lst.insert(0, item)
        if len(lst) > MAX_ROWS:
            del lst[MAX_ROWS:]
        tree = getattr(self, "stream_tree", None)
        if not draw or tree is None or src != self._cur_chan_key():
            return
        self._stream_draw_pending()

    def _stream_restripe(self, tree):
        """斑马纹重排：第一行深、第二行浅（补帧以后也不会花）"""
        for i, k in enumerate(tree.get_children()):
            tree.item(k, tags=("odd",) if i % 2 else ())

    def _stream_draw_pending(self):
        """把缓存里上次没画出来的报文一次补进表格（旧的在下、新的在上）"""
        tree = getattr(self, "stream_tree", None)
        buf = getattr(self, "stream_buf", None)
        if tree is None or buf is None:
            return
        src = self._cur_chan_key()
        lst = buf[src]
        shown = self._stream_drawn.get(src)
        new = []
        for it in lst:
            if it is shown:
                break
            new.append(it)
        if new:
            pick = self._stream_pick_get(src)
            at_top = tree.yview()[0] <= 0.001
            for it in reversed(new):            # 恢复时间顺序：先生成的先插
                if not self._stream_src_ok(it, pick):
                    continue                    # 来源没选中：进缓存，不上表
                iid = tree.insert("", 0, values=self._stream_row(it))
                self._stream_remember(tree, iid, it)
            kids = tree.get_children()
            for k in kids[MAX_ROWS:]:
                self._stream_forget(tree, k)
                tree.delete(k)
            self._stream_restripe(tree)
            if at_top:
                tree.yview_moveto(0)
        self._stream_drawn[src] = lst[0] if lst else None
        _ui_empty_sync(tree, getattr(self, "stream_hint", None))
        self._refresh_stream_src_box(src)

    def _stream_pick_get(self, src=None):
        """这一页报文流现在选的来源（默认「全部来源」）"""
        src = src or self._cur_chan_key()
        return (getattr(self, "stream_pick", None) or {}).get(src, "全部来源")

    @staticmethod
    def _stream_src_key(label):
        """标签 → 来源名：把收发方向（TX / RX）和后面的动作说明切掉，只留端口 / IP"""
        lab = str(label or "")
        for mark in (" TX", " RX"):
            i = lab.find(mark)
            if i > 0:
                return lab[:i]
        return lab

    def _stream_src_labels(self, src, items=None):
        """这一路收到过的来源名（去重，新的在前）"""
        lst = (self.stream_buf.get(src) if items is None else items) or []
        out = []
        for it in lst:
            lab = self._stream_src_key(it[1])
            if lab and lab not in out:
                out.append(lab)
        return out

    @classmethod
    def _stream_src_ok(cls, item, pick):
        return ((not pick) or pick == "全部来源"
                or cls._stream_src_key(item[1]) == pick)

    def _refresh_stream_src_box(self, src=None):
        """来源下拉的选项跟着实际收到的报文走；选过的那项没了就退回「全部来源」"""
        box = getattr(self, "stream_src_box", None)
        if box is None:
            return
        src = src or self._cur_chan_key()
        labels = ["全部来源"] + self._stream_src_labels(src)
        cur = self._stream_pick_get(src)
        if cur not in labels:
            cur = "全部来源"
            self.stream_pick[src] = cur
        try:
            if list(box.cget("values")) != labels:
                box.configure(values=labels)
            if self.stream_src_var.get() != cur:
                self.stream_src_var.set(cur)
        except Exception:
            pass
        note = getattr(self, "stream_src_note", None)
        if note is not None:
            lst = self.stream_buf.get(src) or []
            if cur == "全部来源":
                note.configure(text="共 %d 条" % len(lst))
            else:
                n = sum(1 for it in lst
                        if self._stream_src_key(it[1]) == cur)
                note.configure(text="这一路 %d 条 · 共 %d 条" % (n, len(lst)))

    def _stream_src_apply(self):
        """换了来源：按新来源把这一页的报文流重画一遍"""
        src = self._cur_chan_key()
        self.stream_pick[src] = self.stream_src_var.get() or "全部来源"
        self._fill_stream_from_buf()

    def _fill_stream_from_buf(self):
        """按当前标签把报文流重建一遍"""
        tree = getattr(self, "stream_tree", None)
        if tree is None or not hasattr(self, "stream_buf"):
            return
        tree.delete(*tree.get_children())
        self._stream_forget(tree, all_rows=True)
        src = self._cur_chan_key()
        self._refresh_stream_src_box(src)       # 先让来源选项跟上缓存（选的那项没了就退回全部）
        pick = self._stream_pick_get(src)
        i = 0
        for item in self.stream_buf[src]:
            if not self._stream_src_ok(item, pick):
                continue
            iid = tree.insert("", "end", values=self._stream_row(item),
                              tags=("odd",) if i % 2 else ())
            self._stream_remember(tree, iid, item)
            i += 1
        self._stream_drawn[src] = self.stream_buf[src][0] if self.stream_buf[src] else None
        _ui_empty_sync(tree, getattr(self, "stream_hint", None))
        self._refresh_stream_head(src)
        self._refresh_stream_src_box(src)

    def _toggle_stream_pause(self):
        """手动停止 / 恢复接收报文：只停报文流列表，解析、记录、曲线照常跑"""
        self.stream_paused = not getattr(self, "stream_paused", False)
        txt = "继续接收" if self.stream_paused else "暂停接收"
        if getattr(self, "pause_btn", None) is not None:
            self.pause_btn.configure(text=txt)
        fl = getattr(self, "stream_float", None)     # 悬浮窗那颗按钮跟着一起换字
        if fl and fl.get("pause_btn") is not None:
            try:
                fl["pause_btn"].configure(text=txt)
            except Exception:
                pass
        self._refresh_stream_head()

    def _on_stream_dbl(self, event, tree=None):
        tree = tree or getattr(self, "stream_tree", None)
        if tree is None:
            return
        try:
            if tree.identify_region(event.x, event.y) == "heading":
                # 双击「原始报文」列头 = 按最长报文自适应列宽（比抓分隔线好点）
                cols = list(tree["columns"])
                col = tree.identify_column(event.x)
                if "hex" in cols and col == "#%d" % (cols.index("hex") + 1):
                    self._stream_hex_fit(tree, "fit")
                return
        except Exception:
            pass
        iid = tree.identify_row(event.y)
        if not iid:
            return
        self._show_packet(tree.index(iid), self._stream_src_of(tree))

    def _packet_texts(self, idx, src=None):
        """第 idx 条报文的两份完整文本（不截断）：HEX 每行 16 字节，ASCII 带转义"""
        src = src or self._cur_chan_key()
        buf = self.stream_buf.get(src) or []
        if not (0 <= idx < len(buf)):
            return None
        raw = bytes(buf[idx][2])
        lines = []
        for i in range(0, len(raw), 12):
            lines.append(" ".join("%02X" % b for b in raw[i:i + 12]))
        hex_text = "\n".join(lines) or "（空报文）"
        out = []
        for ch in raw.decode("utf-8", errors="replace"):
            o = ord(ch)
            if ch == "\r":
                out.append("\\r")
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\t":
                out.append("\\t")
            elif o < 32 or o == 127:
                out.append("\\x%02X" % o)
            else:
                out.append(ch)
        ascii_text = "".join(out) or "（空报文）"
        return hex_text, ascii_text

    def _hex_dump_segments(self, raw, width=16):
        """HEX 一行、ASCII 一行，上下逐字节对齐（每组 width 个字节）

        返回 [(文本, 标签), ...]，交给 Text 一段段插进去就能上色。
        每组两行：
            00000000  24 47 4E 47 47 20 41 2C  30 38 30 32 33 34 2E 36
                      $  G  N  G  G     A  ,  0  8  0  2  3  4  .  6
        下行第 i 个字符正好落在上行第 i 个字节的起始列，竖着看一一对应。
        标签：off 偏移 / hexp 可打印 / hexc 控制符 / hexh 非 ASCII(≥0x80)
              ascp 可打印 / ascc 控制符 / asch 非 ASCII
        """
        raw = bytes(raw)
        segs = []
        for base in range(0, max(len(raw), 1), width):
            chunk = raw[base:base + width]
            if base:
                segs.append(("\n", ""))
            segs.append(("%08X  " % base, "off"))
            for i in range(width):
                if i:
                    segs.append(("  " if i == 8 else " ", ""))
                if i < len(chunk):
                    b = chunk[i]
                    tag = "hexp" if 32 <= b < 127 else ("hexh" if b >= 128 else "hexc")
                    segs.append(("%02X" % b, tag))
                else:
                    segs.append(("  ", ""))
            segs.append(("\n", ""))
            segs.append((" " * 10, ""))
            for i in range(width):
                if i:
                    segs.append(("   " if i == 8 else "  ", ""))
                if i < len(chunk):
                    b = chunk[i]
                    if 32 <= b < 127:
                        segs.append((chr(b), "ascp"))
                    elif b >= 128:
                        segs.append(("\u00b7", "asch"))
                    else:
                        segs.append(("\u00b7", "ascc"))
                else:
                    segs.append((" ", ""))
        return segs

    def _show_packet(self, idx, src=None):
        """双击报文弹出的小窗口：HEX 与 ASCII 左右逐字节对照，可整段复制"""
        src = src or self._cur_chan_key()
        buf = self.stream_buf.get(src) or []
        if not (0 <= idx < len(buf)):
            return None
        tstr, label, raw = buf[idx][0], buf[idx][1], buf[idx][2]
        texts = self._packet_texts(idx, src)
        if not texts:
            return None
        hex_text, ascii_text = texts
        segs = self._hex_dump_segments(raw)
        dump_text = "".join(s for s, _ in segs)

        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        top.title("报文详情 · %s" % tstr)
        top.configure(bg=BG)
        top.transient(self.root)
        top.geometry("%dx%d" % (_dp(780), _dp(600)))
        top.minsize(_dp(560), _dp(420))

        tk.Label(top, text="%s      %s      %d 字节" % (tstr, label, len(raw)),
                 bg=BG, fg=SUBTEXT, font=SMALL, anchor="w").pack(
            fill="x", padx=12, pady=(10, 4))
        tk.Label(top, text="每两行一组：上一行是 HEX，下一行是同一批字节的 ASCII，竖着对下来第 i 个字符就是第 i 个字节",
                 bg=BG, fg=SUBTEXT, font=SMALL, anchor="w").pack(
            fill="x", padx=12, pady=(0, 6))

        bar = tk.Frame(top, bg=BG)
        bar.pack(side="bottom", fill="x", padx=12, pady=(0, 10))

        def box(title, height, expand=True, wrap="none"):
            wrapf = tk.Frame(top, bg=BG)
            wrapf.pack(fill="both", expand=expand, padx=12, pady=(0, 8))
            tk.Label(wrapf, text=title, bg=BG, fg=SUBTEXT, font=SMALL,
                     anchor="w").pack(fill="x")
            holder = tk.Frame(wrapf, bg=PANEL, highlightbackground=BORDER,
                              highlightthickness=1)
            holder.pack(fill="both", expand=True, pady=(2, 0))
            txt = tk.Text(holder, bg=PANEL, fg=TEXT, font=MONO, bd=0, padx=8, pady=6,
                          height=height, wrap=wrap, insertbackground=TEXT,
                          selectbackground=SEL, selectforeground=TEXT)
            sb = ttk.Scrollbar(holder, orient="vertical", command=txt.yview)
            txt.configure(yscrollcommand=sb.set)
            sb.pack(side="right", fill="y")
            sbx = ttk.Scrollbar(holder, orient="horizontal", command=txt.xview)
            txt.configure(xscrollcommand=sbx.set)
            sbx.pack(side="bottom", fill="x")
            txt.pack(side="left", fill="both", expand=True)
            txt.configure(state="disabled")
            return txt

        dump = box("HEX / ASCII 上下对照（每 16 字节一组：上一行 HEX、下一行 ASCII）", 12)
        dump.configure(state="normal")
        dump.tag_configure("off", foreground=ACCENT2)
        dump.tag_configure("hexp", foreground=TEXT)
        dump.tag_configure("hexc", foreground=SUBTEXT)
        dump.tag_configure("hexh", foreground="#5a9df8")
        dump.tag_configure("ascp", foreground=ACCENT)
        dump.tag_configure("ascc", foreground=SUBTEXT)
        dump.tag_configure("asch", foreground="#5a9df8")
        for seg_txt, seg_tag in segs:
            if seg_tag:
                dump.insert("end", seg_txt, seg_tag)
            else:
                dump.insert("end", seg_txt)
        dump.configure(state="disabled")

        tk.Label(top, text="绿=可打印字符　蓝=非 ASCII 字节（≥0x80，中文等多字节）　灰=控制符 / \\r \\n \\t",
                 bg=BG, fg=SUBTEXT, font=TINY, anchor="w").pack(fill="x", padx=12)

        txt = box("整段文本（UTF-8 解码，\\r \\n \\t 与不可见字节用转义显示）", 3, expand=False, wrap="word")
        txt.configure(state="normal")
        txt.insert("1.0", ascii_text)
        txt.configure(state="disabled")

        def copy_text(text):
            self.root.clipboard_clear()
            self.root.clipboard_append(text)

        ttk.Button(bar, text="复制对照表", width=12,
                   command=lambda: copy_text(dump_text)).pack(side="left")
        ttk.Button(bar, text="复制 HEX", width=10,
                   command=lambda: copy_text(hex_text)).pack(side="left", padx=(8, 0))
        ttk.Button(bar, text="复制文本", width=10,
                   command=lambda: copy_text(ascii_text)).pack(side="left", padx=(8, 0))
        ttk.Button(bar, text="关闭", width=8, command=top.destroy).pack(side="right")
        top.bind("<Escape>", lambda e: top.destroy())
        self.pkt_dump = dump

        top.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - 780) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - 600) // 3
        top.geometry("+%d+%d" % (max(0, x), max(0, y)))
        self.pkt_win = top
        self._top_show(top)
        return top

    # ---------- 解析结果 ----------
    def _parse_chips(self, parent, on_pick=None):
        """一路一个协议胶囊（色条 + 名称 + 状态）：点一下切页，按住可左右/上下拖换位置

        位置按用户拖过的顺序记在配置里（chip_order），主界面和悬浮窗共用同一份顺序；
        一行放不下时自动折行（3+3，窄了退成两列），不会把最后一个挤出可视区。
        on_pick 给了就只回调、不切页（报文流悬浮窗用它「只看这一路」）。
        """
        out = {}
        chips = []
        by_src = {}
        # 胶囊单独放一个内层框：外层还要 pack 别的控件（悬浮窗那排按钮），
        # 同一个容器里 pack 和 grid 不能混用
        try:
            strip = tk.Frame(parent, bg=parent.cget("bg"))
        except Exception:
            strip = tk.Frame(parent, bg=PANEL)
        strip.pack(fill="x")
        view = {"strip": strip, "by_src": by_src, "list": chips, "reflow": None,
                "sync": None, "drag": None, "need3": 440}
        strip._view = view
        for src in self._chip_order():
            chip = tk.Frame(strip, bg=PANEL2, highlightthickness=1,
                            highlightbackground=BORDER, cursor="fleur")
            mark = tk.Frame(chip, bg=CHAN_COLOR[src], width=3, height=12)
            mark.pack(side="left")
            mark.pack_propagate(False)
            name = tk.Label(chip, text=CHIP_TITLE[src], bg=PANEL2, fg=TEXT,
                            font=TINY, cursor="fleur")
            name.pack(side="left", padx=(5, 3), pady=3)
            st = tk.Label(chip, text="○ 未启用", bg=PANEL2, fg=SUBTEXT, font=TINY,
                          cursor="fleur")
            st.pack(side="left", padx=(0, 4))
            chip._src = src
            for w in (chip, mark, name, st):     # 点名字、点状态、点空白都能拖动 / 跳页
                w.bind("<ButtonPress-1>", lambda e, s=src: _press(e, s))
                w.bind("<B1-Motion>", lambda e, s=src: _motion(e, s))
                w.bind("<ButtonRelease-1>", lambda e, s=src: _release(e, s))
            st._chip = chip                  # 当前这一页高亮一下，免得看错页
            st._name = name
            chip._st = st                    # 窄窗时把这句状态文字收掉
            chip._name = name                # 窄窗时名字换成短名
            try:                             # 「完整名字」下这颗多宽：换个说法不重算，避免抖动
                chip.update_idletasks()
                chip._wfull = chip.winfo_reqwidth()
            except Exception:
                chip._wfull = 0
            out[src] = st
            chips.append(chip)
            by_src[src] = chip

        def _reflow(_event=None):
            # 拖窗口时 <Configure> 会连着来一串：合并成一次排版，也顺便避免重入死循环
            try:
                if view.get("_ref") is not None:
                    strip.after_cancel(view["_ref"])
            except Exception:
                pass
            try:
                view["_ref"] = strip.after(1, _reflow_do)
            except Exception:
                pass

        def _reflow_do():
            view["_ref"] = None
            # 只排「在跑」的那几路：没启动的协议胶囊不占位置
            for c in chips:
                if not getattr(c, "_live", True):
                    try:
                        c.grid_remove()
                    except Exception:
                        pass
            vis = [c for c in chips if getattr(c, "_live", True)]
            # 默认固定排成上下两行（3 + 3）；窗口窄到放不下时退成两列，
            # 宁可多占一行高，也别让最后一个协议被按钮挡住
            n = len(vis)
            if not n:
                view["need3"] = 0
                return
            try:
                avail = strip.winfo_width()
            except Exception:
                avail = 0

            def _row_need(k, gap=6):
                # 按每行 k 个算，整行要多少像素：按列取最宽那颗 + 列间 gap
                # （最后一列不留右间距，窄窗时就是靠这点余量不溢出）
                total = 0
                for col in range(k):
                    w = max((c.winfo_reqwidth() for c in vis[col::k]), default=0)
                    total += w + (gap if col < k - 1 else 0)
                return total

            def _set_compact(flag):
                """窄窗时收掉状态文字、名字也换成短名（只留色条 + 短名），宽了再放回来"""
                if all(getattr(c, "_compact", None) == flag for c in vis):
                    return
                for c in vis:
                    c._compact = flag
                    nm = getattr(c, "_name", None)
                    if nm is not None:      # 名字跟着长 / 短，省出来的宽度留给列数
                        try:
                            nm.configure(text=(CHIP_SHORT.get(c._src, "")
                                               if flag else
                                               CHIP_TITLE.get(c._src, "")))
                        except Exception:
                            pass
                    st_lbl = getattr(c, "_st", None)
                    if st_lbl is None:
                        continue
                    try:
                        if flag:
                            st_lbl.pack_forget()
                        elif not st_lbl.winfo_manager():
                            st_lbl.pack(side="left", padx=(0, 4))
                    except Exception:
                        pass
                try:
                    strip.update_idletasks()
                except Exception:
                    pass

            def _pick():
                """一排最多能放几列：先按 3 列试，放不下就减列，间距从 6 收到 0"""
                most = max(1, (n + 1) // 2) if n >= 3 else max(1, n)
                if avail <= 1:
                    return most, 6
                for k in range(most, 0, -1):
                    for g in (6, 4, 2, 0):
                        if _row_need(k, g) <= avail:
                            return k, g
                return 1, 0

            # 要不要换短名：只看「完整名字排三列」放不放得下——这个判断跟当前摆法无关，
            # 所以不会压缩 / 还原来回抖；放得下就用全名，放不下才收成短名多挤一列
            widest_full = max([(getattr(c, "_wfull", 0) or 0) for c in vis], default=0)
            compact = bool(avail > 1 and widest_full and widest_full * 3 + 12 > avail)
            _set_compact(compact)
            cols, gap = _pick()
            for i, c in enumerate(vis):
                col = i % cols
                c.grid(row=i // cols, column=col, sticky="w",
                       padx=(0, 0 if col == cols - 1 else gap),
                       # 第一行不留上间距：这一排上沿要和同一行的按钮齐平
                       pady=(0 if i < cols else CHIP_ROW_GAP // 2,
                             CHIP_ROW_GAP // 2))
            # 给外层排版用：三列一行到底要多少像素（顶栏要不要折行看这个）
            view["need3"] = _row_need(min(3, n), 6)

        view["reflow"] = _reflow

        def _sync():
            """哪一路在跑就留哪一颗胶囊（跑起来出现、停了就收起）"""
            try:
                live = self._chan_live()
            except Exception:                 # 界面还没建全
                return
            on = {k for k, v in live.items() if v[1]}
            for c in chips:
                c._live = c._src in on
            try:
                _reflow()
            except Exception:
                pass

        view["sync"] = _sync

        # ---------- 拖动换位：手抖几像素算点击，拖过 5 px 才换位置 ----------
        def _press(e, src):
            view["drag"] = {"chip": by_src[src], "x": e.x_root, "y": e.y_root,
                            "moved": False}

        def _motion(e, src):
            d = view.get("drag")
            if not d:
                return
            if (not d["moved"] and abs(e.x_root - d["x"]) < 5
                    and abs(e.y_root - d["y"]) < 5):
                return
            d["moved"] = True
            c = d["chip"]
            others = [ch for ch in chips if ch is not c and ch.winfo_ismapped()]
            # 指针落在哪一颗胶囊的前半边，就插到它前面
            at = len(others)
            for i, ch in enumerate(others):
                top = ch.winfo_rooty()
                if e.y_root < top:
                    at = i
                    break
                if (e.y_root <= top + ch.winfo_height()
                        and e.x_root < ch.winfo_rootx() + ch.winfo_width() / 2.0):
                    at = i
                    break
            new = list(others)
            new.insert(at, c)
            if new != chips:
                chips[:] = new
                _reflow()

        def _release(e, src):
            d = view.get("drag")
            view["drag"] = None
            if d and d.get("moved"):
                # 顺序变了：写进 chip_order，其它几套胶囊（悬浮窗）跟着一起换
                self._chip_apply_order([c._src for c in chips], persist=True)
            elif on_pick is not None:
                on_pick(src)                # 悬浮窗：只换这一窗看哪一路，不切页
            else:
                self._set_comm(src)          # 没拖，就是普通点击：切到那一页

        strip.bind("<Configure>", _reflow, add="+")
        strip.after_idle(_reflow)
        strip.after_idle(_sync)
        view["press"], view["motion"], view["release"] = _press, _motion, _release
        self._chip_views.append(view)
        return out

    def _chip_order(self):
        """胶囊的显示顺序（没配过就是默认顺序；坏配置里缺的、多的都补全）"""
        got = [k for k in getattr(self, "chip_order", []) if k in CHAN_KEYS]
        for k in CHIP_ORDER:
            if k not in got:
                got.append(k)
        for k in CHAN_KEYS:
            if k not in got:
                got.append(k)
        return got

    def _chip_apply_order(self, order, persist=False):
        """按给定顺序重排所有胶囊（主界面 + 开着的悬浮窗），可选写盘"""
        order = [k for k in order if k in CHAN_KEYS]
        for k in CHIP_ORDER:
            if k not in order:
                order.append(k)
        for k in CHAN_KEYS:
            if k not in order:
                order.append(k)
        self.chip_order = list(order)
        alive = []
        for v in getattr(self, "_chip_views", []):
            try:
                if not v["strip"].winfo_exists():
                    continue
            except Exception:
                continue
            alive.append(v)
            v["list"][:] = [v["by_src"][k] for k in order if k in v["by_src"]]
            try:
                v["reflow"]()
            except Exception:
                pass
        self._chip_views = alive
        if persist:
            self._save_config()
        self._refresh_pane_state()

    def _chips_sync(self):
        """所有胶囊条按「哪一路在跑」刷显隐（主界面 + 开着的悬浮窗）"""
        for v in list(getattr(self, "_chip_views", [])):
            try:
                if not v["strip"].winfo_exists():
                    continue
            except Exception:
                continue
            fn = v.get("sync")
            if not fn:
                continue
            try:
                fn()
            except Exception:
                pass

    def _chip_hl(self, labels, cur):
        """把当前这一路那颗胶囊描边加亮（主界面按当前页，悬浮窗按自己选的那一路）"""
        for src, lbl in (labels or {}).items():
            chip = getattr(lbl, "_chip", None)
            if chip is None:
                continue
            want = CHAN_COLOR[src] if src == cur else BORDER
            if getattr(chip, "_hl", None) == want:
                continue
            chip._hl = want
            try:
                chip.configure(highlightbackground=want, highlightcolor=want,
                               highlightthickness=2 if src == cur else 1)
            except Exception:
                pass

    def _pane_extra_add(self, chips):
        """悬浮窗那套胶囊也让它跟着显示「● 监听中 / ○ 未启用」（多窗一起开也不打架）"""
        if not chips:
            return
        ex = getattr(self, "pane_state_extra", None)
        if ex is None:
            ex = self.pane_state_extra = {}
        for src, lbl in chips.items():
            ex.setdefault(src, []).append(lbl)

    def _pane_extra_drop(self, chips):
        ex = getattr(self, "pane_state_extra", None) or {}
        for src, lbl in (chips or {}).items():
            lst = ex.get(src) or []
            if lbl in lst:
                lst.remove(lbl)
            if not lst:
                ex.pop(src, None)       # 这一路没有悬浮窗胶囊了就把键也摘掉

    def _parse_table(self, parent):
        """「协议 / # / 数据 / 单位 / 当前值」这张表，主界面和悬浮窗共用一个造法

        列宽可以拖表头分隔线改（松手就记住，下次开软件还是这个宽度）；只有最后一列
        吃剩余空间，所以「数据」列不会被拉得老长、把「单位 / 当前值」挤到最右边。
        操作：左键单击只选中；左键双击「数据」列改显示名称、双击「单位」列改单位；
        右键单击弹这一项的实时曲线。
        """
        cols = ("proto", "idx", "name", "unit", "value")
        box = tk.Frame(parent, bg=BG)
        box.pack(side="left", fill="both", expand=True)
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        tree = ttk.Treeview(box, columns=cols, show="headings", height=14,
                            selectmode="browse")
        for c, t, w, a, stretch, mn in (("proto", "协议", DEFAULT_PARSE_COLS["proto"], "center", False, 110),
                                        ("idx", "#", DEFAULT_PARSE_COLS["idx"], "center", False, 28),
                                        ("name", "数据", DEFAULT_PARSE_COLS["name"], "center", False, 90),
                                        ("unit", "单位", DEFAULT_PARSE_COLS["unit"], "center", False, 42),
                                        ("value", "当前值", DEFAULT_PARSE_COLS["value"],
                                         "center", True, 80)):
            tree.heading(c, text=t, anchor=a)
            tree.column(c, width=w, anchor=a, minwidth=mn, stretch=stretch)
        tree.bind("<ButtonRelease-1>",
                  lambda e, tr=tree: self._on_parse_col_drag(e, tr), add="+")
        sb = ttk.Scrollbar(box, orient="vertical", command=tree.yview)
        sbh = ttk.Scrollbar(box, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=sb.set, xscrollcommand=sbh.set)
        tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        sbh.grid(row=1, column=0, sticky="ew")
        sbh.grid_remove()        # 列宽没超出窗口时不占地方
        self.parse_hbars[id(tree)] = sbh
        tree.bind("<Configure>",
                  lambda e, tr=tree, b=sbh: self._parse_hbar_sync(tr, b), add="+")
        tree.tag_configure("odd", background=ZEBRA)
        tree.tag_configure("bad", foreground=ERR)                  # 报警超限：红字
        tree.tag_configure("bad_odd", foreground=ERR, background=ZEBRA)
        tree.bind("<Button-1>", lambda e, tr=tree: self._on_parse_click(e, None, tr))
        tree.bind("<Double-1>", lambda e, tr=tree: self._on_parse_dbl(e, tr))
        tree.bind("<Button-3>", lambda e, tr=tree: self._on_parse_right(e, tr))
        tree._sel_style = "Treeview"
        tree.bind("<<TreeviewSelect>>",
                  lambda e, tr=tree: self._parse_sel_style(tr), add="+")
        self._apply_parse_cols(tree)
        return tree

    def _parse_hbar_sync(self, tree, bar):
        """「当前值」列吃掉剩余宽度；固定列加起来超过表宽才把横向滚动条露出来"""
        try:
            avail = tree.winfo_width()
            if avail < 60:
                return
            fixed = sum(int(tree.column(c, "width")) for c in tree["columns"] if c != "value")
            wv = avail - fixed
            mn = int(tree.column("value", "minwidth"))
            if wv >= mn and int(tree.column("value", "width")) != wv:
                tree.column("value", width=wv)
            total = fixed + int(tree.column("value", "width"))
            need = total > avail + 2
            mapped = bool(bar.winfo_ismapped())
            if need and not mapped:
                bar.grid()
            elif not need and mapped:
                bar.grid_remove()
        except Exception:
            pass

    def _apply_parse_cols(self, tree=None):
        """把记住的列宽套到表上（主界面和悬浮窗用同一套宽度；没改过就用默认那套）"""
        cols = getattr(self, "parse_cols", None) or DEFAULT_PARSE_COLS
        for tr in (tree, getattr(self, "parse_tree", None),
                   ((getattr(self, "parse_float", None) or {}).get("tree"))):
            if not tr:
                continue
            try:
                if not tr.winfo_exists():
                    continue
            except Exception:
                continue
            for c, w in cols.items():
                if c == "value":        # 这一列自己吃剩余宽度，钉死反而会挤出横向滚动条
                    continue
                try:
                    mn = int(tr.column(c, "minwidth"))
                    tr.column(c, width=max(mn, int(w)))
                except Exception:
                    pass
            bar = getattr(self, "parse_hbars", {}).get(id(tr))
            if bar is not None:
                self._parse_hbar_sync(tr, bar)

    def _on_parse_col_reset(self, event, tree):
        """右键表头：列宽恢复默认"""
        try:
            if tree.identify_region(event.x, event.y) not in ("separator", "heading"):
                return
        except Exception:
            return
        self.parse_cols = {}
        self._apply_parse_cols(tree)
        if not self.selftest:
            self._save_config()

    def _on_parse_col_drag(self, event, tree):
        """拖完表头分隔线：记下这套宽度，另一张表（悬浮窗 / 主表）也跟着变"""
        try:
            if tree.identify_region(event.x, event.y) not in ("separator", "heading"):
                return
        except Exception:
            return
        widths = {}
        for c in ("proto", "idx", "name", "unit", "value"):
            try:
                widths[c] = int(tree.column(c, "width"))
            except Exception:
                pass
        if not widths:
            return
        # 别把表拖得比窗口还宽（没横向滚动条，超出部分会被切掉）：超了就把刚拖那列收回来
        try:
            avail = tree.winfo_width()
            excess = sum(widths.values()) - avail
            if avail > 50 and excess > 0:
                col = tree.identify_column(event.x)
                names = list(tree.cget("columns"))
                key = names[int(col[1:]) - 1] if col.startswith("#") else "name"
                mn = int(tree.column(key, "minwidth"))
                widths[key] = max(mn, widths[key] - excess)
        except Exception:
            key = "name"
        self.parse_cols = widths
        self._apply_parse_cols()
        if not self.selftest:
            self._save_config()

    def _build_tab_parsed(self):
        tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(tab, text="解析结果")

        bar = tk.Frame(tab, bg=PANEL)
        bar.pack(side="top", fill="x")
        # 一条横带：三颗按钮贴右（协议胶囊已经挪到「报文流」页了）
        brow = tk.Frame(bar, bg=PANEL)
        brow.pack(fill="x", padx=PAD, pady=(6, 6))
        # 数据转发放最右：勾几项解析结果发给子软件 / 别的软件（跑起来按钮上挂个圆点）
        self.fwd_btn = ttk.Button(brow, text="数据转发", width=10,
                                  command=self._open_forward)
        self.fwd_btn.pack(side="right", padx=(6, 0), anchor="n")
        ttk.Button(brow, text="复制数值", width=8,
                   command=self._copy_values).pack(side="right", padx=(6, 0), anchor="n")
        ttk.Button(brow, text="记录导出", width=10,
                   command=self._export_from_record).pack(side="right", padx=(6, 0), anchor="n")
        ttk.Button(brow, text="弹出悬浮窗", width=11,
                   command=self._open_parse_float).pack(side="right", padx=(6, 0), anchor="n")
        ttk.Button(brow, text="删无效行", width=10,
                   command=self._drop_invalid_rows).pack(side="right", padx=(6, 0), anchor="n")
        # 左边留一句「已删除 N 项 · 点此恢复」：删错了能一键找回来（没删时是空白的）
        self.parse_restore_lbl = tk.Label(brow, text="", bg=PANEL, fg=ACCENT, font=SMALL,
                                          cursor="hand2")
        self.parse_restore_lbl.pack(side="left", padx=(2, 0), anchor="n")
        self.parse_restore_lbl.bind("<Button-1>", self._restore_dropped)

        tk.Frame(tab, bg=BORDER, height=1).pack(side="top", fill="x")

        holder = self._panel_slot(tab, "parse", fill="both", expand=True,
                                  padx=9, pady=9)

        # 一张表装三路：协议列在最前，读的时候先知道这行来自哪条链路
        tree = self._parse_table(holder)
        self.parse_tree = tree
        self._align_bar_right(brow, tree)     # 按钮右端与表头右端对齐
        # 三路共用同一张表：旧的按通道取表的代码照样能跑
        self.ptrees = {src: tree for src in CHAN_KEYS}
        self._parse_empty = _ui_empty(holder, "等待数据…")
        self.pane_hint = {src: self._parse_empty for src in CHAN_KEYS}
        self.ppanes = {}
        self.parse_rows = []        # 表里当前的数据名称列表
        self.parse_units = []       # 对应的单位列表
        self._refresh_drop_hint()   # 上次删掉的项：把「已删除 N 项 · 点此恢复」显示出来

    # ---------- 解析结果悬浮窗 ----------
    def _open_parse_float(self):
        """把解析结果弹成独立窗口：能拖到主界面外，主界面缩放 / 最小化都不影响它"""
        f = getattr(self, "parse_float", None)
        if f:
            try:
                if f["win"].winfo_exists():
                    f["win"].deiconify()
                    f["win"].lift()
                    f["win"].focus_force()
                    return
            except Exception:
                pass
            self.parse_float = None

        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        top.title("解析结果")
        top.configure(bg=BG)
        top.geometry("%dx%d" % (_dp(620), _dp(420)))
        top.minsize(_dp(460), _dp(240))
        # 不设 transient：它是独立顶层窗口，主界面最小化不会把它一起收走

        hdr = tk.Frame(top, bg=PANEL)
        hdr.pack(side="top", fill="x")
        hrow = tk.Frame(hdr, bg=PANEL)
        hrow.pack(fill="x", padx=PAD, pady=6)
        # 按钮先占右边，胶囊再占左边剩下的宽度：反过来的话胶囊 fill="x" 把整行吃满，
        # 「复制数值」会被挤到第二行，窗口一窄更明显
        ttk.Button(hrow, text="复制数值", width=8,
                   command=self._copy_values).pack(side="right", padx=(6, 0), anchor="n")
        crow = tk.Frame(hrow, bg=PANEL)
        crow.pack(side="left", fill="x", expand=True)
        chips = self._parse_chips(crow)
        tk.Frame(top, bg=BORDER, height=1).pack(side="top", fill="x")

        # 这句先 pack 到 bottom：body 是 fill=both + expand，后 pack 的会被它挤掉
        tip = tk.Label(top, text="右键一行＝看曲线 ｜ 左双击「数据」＝改名 ｜ 左双击「单位」＝改单位",
                       bg=BG, fg=SUBTEXT, font=SMALL)
        tip.pack(side="bottom", pady=(0, 6))

        body = tk.Frame(top, bg=BG)
        body.pack(fill="both", expand=True, padx=9, pady=(9, 4))
        tree = self._parse_table(body)
        empty = _ui_empty(body, "等待数据…")

        self.parse_float = {"win": top, "tree": tree, "empty": empty, "chips": chips,
                            "tip": tip, "tip0": tip.cget("text")}
        # 让状态刷新同时照顾到悬浮窗那几颗胶囊（报文流窗也开着时两边各记各的）
        self._pane_extra_add(chips)
        top.protocol("WM_DELETE_WINDOW", self._close_parse_float)
        self._panel_fold("parse", True)      # 本体那张表先收起来
        self._float_rebuild()
        self._refresh_pane_state()
        self._top_show(top)

    def _close_parse_float(self):
        f = getattr(self, "parse_float", None)
        self.parse_float = None
        if f:
            self._pane_extra_drop(f.get("chips"))   # 只摘自己那几颗，别动报文流窗的
        self._panel_fold("parse", False)
        if f:
            try:
                f["win"].destroy()
            except Exception:
                pass

    def _float_alive(self):
        """悬浮窗还在不在（关掉之后所有同步都跳过）"""
        f = getattr(self, "parse_float", None)
        if not f:
            return None
        try:
            if not f["tree"].winfo_exists():
                self._close_parse_float()
                return None
        except Exception:
            self.parse_float = None
            return None
        return f

    def _float_tip_flash(self, text, secs=2600):
        """悬浮窗底部那行提示临时换成 text，过几秒自己换回去（主窗最小化时的反馈）"""
        f = self._float_alive()
        if not f:
            return
        lab = f.get("tip")
        if lab is None:
            return
        try:
            if f.get("_tip_job"):
                self.root.after_cancel(f["_tip_job"])
        except Exception:
            pass
        try:
            lab.configure(text=text, fg=ACCENT)
        except Exception:
            return

        def _back():
            try:
                if lab.winfo_exists():
                    lab.configure(text=f.get("tip0") or "", fg=SUBTEXT)
            except Exception:
                pass
            f["_tip_job"] = None

        try:
            f["_tip_job"] = self.root.after(secs, _back)
        except Exception:
            pass

    def _float_rebuild(self):
        """悬浮窗整表重建（数据项增减、改单位时跟着主界面一起变）"""
        f = self._float_alive()
        if not f:
            return
        tree = f["tree"]
        try:
            tree.delete(*tree.get_children())
            for it in self.view:
                src, i = it["src"], it["i"]
                ch = self.chans[src]
                v = ch["vals"][i] if i < len(ch["vals"]) else "—"
                tree.insert("", "end", iid="%s%d" % (IID_PREFIX[src], i),
                            values=(CHAN_TITLE[src], i + 1, it["name"], it["unit"], v),
                            tags=("odd",) if i % 2 else ())
            _ui_empty_sync(tree, f["empty"])
        except Exception:
            pass

    def _float_set(self, src, iid, val):
        """和主界面同一个节拍地改一格「当前值」"""
        f = self._float_alive()
        if not f:
            return
        tree = f["tree"]
        try:
            if not tree.exists(iid):
                return
            cur = list(tree.item(iid, "values"))
            if len(cur) >= 5:
                tree.item(iid, values=(cur[0], cur[1], cur[2], cur[3], val))
        except Exception:
            pass

    def _on_float_click(self, event):
        """兼容老写法：悬浮窗的点选也在 _parse_table 里绑，和主界面同一套"""
        f = self._float_alive()
        if f:
            self._on_parse_click(event, None, tree=f["tree"])

    # ---------- 数据项显示名（左双击改名） ----------
    def _alias_map(self, src):
        """这一路的改名表 {原名: 显示名}；没改过就是空表"""
        m = getattr(self, "name_alias", None)
        if m is None:
            m = self.name_alias = {}
        return m.setdefault(src, {})

    def _alias_name(self, src, nm):
        """原名 → 显示名（没改过原样返回）"""
        try:
            return self._alias_map(src).get(nm, nm)
        except Exception:
            return nm

    def _alias_origin(self, src, disp):
        """显示名 → 原名（拿回来当改名表的键，重复改名才不会越改越套）"""
        try:
            for k, v in self._alias_map(src).items():
                if v == disp:
                    return k
        except Exception:
            pass
        return disp

    def _set_alias(self, src, orig, new):
        """记一条改名；改成和原名一样就是恢复原名"""
        m = self._alias_map(src)
        if not orig or new == orig:
            m.pop(orig, None)
        else:
            m[orig] = new

    # ---------- 数据项单位（左双击「单位」列） ----------
    def _unit_map(self, src):
        """这一路的单位改写表 {原名: 单位}；没改过就是空表"""
        m = getattr(self, "unit_alias", None)
        if m is None:
            m = self.unit_alias = {}
        return m.setdefault(src, {})

    def _unit_of(self, src, orig):
        """原名对应的自定义单位；没改过返回 None"""
        try:
            return self._unit_map(src).get(orig)
        except Exception:
            return None

    def _set_unit(self, src, orig, unit):
        """记一条单位改写；给空字符串就是恢复默认单位"""
        m = self._unit_map(src)
        unit = (unit or "").strip()
        if not orig or not unit:
            m.pop(orig, None)
        else:
            m[orig] = unit

    # ---------- 删掉不想要的解析项（点「协议」列，或一键删无效数据） ----------
    def _del_map(self, src):
        """这一路被删掉的原名列表；删了就不在解析结果里显示（报文照收、别的项不受影响）"""
        m = getattr(self, "del_items", None)
        if m is None:
            m = self.del_items = {}
        return m.setdefault(src, [])

    def _del_has(self, src, orig):
        try:
            return bool(orig) and orig in self._del_map(src)
        except Exception:
            return False

    def _del_count(self):
        try:
            return sum(len(v) for v in getattr(self, "del_items", {}).values())
        except Exception:
            return 0

    def _del_add(self, src, orig):
        if not orig:
            return False
        lst = self._del_map(src)
        if orig in lst:
            return False
        lst.append(orig)
        return True

    def _refresh_drop_hint(self):
        """左边那句「已删除 N 项 · 点此恢复」跟着删/恢复变"""
        lab = getattr(self, "parse_restore_lbl", None)
        if lab is None:
            return
        n = self._del_count()
        try:
            lab.configure(text=("已删除 %d 项 · 点此恢复" % n) if n else "")
        except Exception:
            pass

    def _restore_dropped(self, *_a):
        """把删掉的项全找回来"""
        n = self._del_count()
        self.del_items = {}
        self._rebuild_view()
        self._refresh_drop_hint()
        if not self.selftest:
            self._save_config()
        self._flash_stat("已恢复 %d 项被删掉的数据" % n if n else "没有被删掉的数据")

    def _drop_item(self, idx):
        """删掉解析结果里的第 idx 项（只不显示，报文照常解析）"""
        if not (0 <= idx < len(self.view)):
            return False
        it = self.view[idx]
        src = it["src"]
        self._del_add(src, self._alias_origin(src, it["name"]))
        self._rebuild_view()
        self._refresh_drop_hint()
        if not self.selftest:
            self._save_config()
        self._flash_stat("已删除「%s · %s」，点左边「点此恢复」能找回来"
                         % (self._chan_title(src), it["name"]))
        return True

    def _confirm_drop_item(self, idx, owner=None):
        """左键单击「协议」列：问一句这条数据要不要删"""
        if not (0 <= idx < len(self.view)):
            return False
        it = self.view[idx]
        ok = self._ask_box(
            "删除这条数据",
            "要把「%s · %s」从解析结果里删掉吗？\n\n"
            "只是这一项不再显示：报文照收，别的项不受影响。\n"
            "删掉后点左边「已删除 N 项 · 点此恢复」还能找回来。"
            % (self._chan_title(it["src"]), it["name"]),
            parent=owner, ok_text="删除", cancel_text="保留")
        if not ok:
            return False
        return self._drop_item(idx)

    def _drop_invalid_rows(self):
        """一键删掉当前值为「—」的行（一直没解析出值的那几项）"""
        bad = []
        for k, it in enumerate(list(self.view)):
            src, i = it["src"], it["i"]
            vals = self.chans[src]["vals"]
            v = str(vals[i]).strip() if i < len(vals) else "—"
            if v in ("", "—", "-"):
                bad.append(k)
        if not bad:
            self._flash_stat("解析结果里没有无效数据：每一项都有值")
            return
        n = 0
        for k in bad:
            it = self.view[k]
            if self._del_add(it["src"], self._alias_origin(it["src"], it["name"])):
                n += 1
        self._rebuild_view()
        self._refresh_drop_hint()
        if not self.selftest:
            self._save_config()
        self._flash_stat("已删掉 %d 项没有值的数据，点左边「点此恢复」能找回来" % n)

    def _rename_item(self, idx, owner=None):
        """左键双击「数据」列：改这一项的显示名称"""
        return self._item_edit_win(idx, "name", owner)

    def _edit_unit(self, idx, owner=None):
        """左键双击「单位」列：改这一项的单位"""
        return self._item_edit_win(idx, "unit", owner)

    def _item_edit_win(self, idx, key, owner=None):
        """改名 / 改单位共用的一扇小窗（key = name / unit）

        owner 是点下去的那张表所在的窗口：主界面上点就挂在主窗，悬浮窗上点就挂在
        悬浮窗。主窗最小化时不能挂主窗（Windows 会把附属窗一起藏掉），改挂悬浮窗
        或者干脆独立显示并把窗口抬到最前。
        """
        if not (0 <= idx < len(self.view)):
            return None
        it = self.view[idx]
        src, i = it["src"], it["i"]
        cur = it["name"] if key == "name" else it["unit"]
        orig = self._alias_origin(src, it["name"])
        is_name = key == "name"

        try:
            par = (owner or self.root).winfo_toplevel()
        except Exception:
            par = self.root
        try:
            hidden = par.state() == "iconic"        # 主窗最小化了
        except Exception:
            hidden = False
        if hidden:
            f = self._float_alive()
            if f:
                par, hidden = f["win"], False

        top = tk.Toplevel(par)
        top.withdraw()               # 先藏起来：搭好、算好位置再一次性显示，不会「闪一下再跳到中间」
        self._style_toplevel(top)
        top.title("修改数据名称" if is_name else "修改单位")
        top.configure(bg=BG)
        top.geometry("%dx%d" % (_dp(440), _dp(212)))
        top.resizable(False, False)
        if not hidden:
            try:
                top.transient(par)
            except Exception:
                pass

        tk.Label(top, text="%s · 第 %d 项" % (self._chan_title(src), i + 1),
                 bg=BG, fg=SUBTEXT, font=SMALL, anchor="w").pack(
            fill="x", padx=14, pady=(12, 0))
        var = tk.StringVar(value=cur or "")
        ent = ttk.Entry(top, textvariable=var, font=UI_FONT)
        ent.pack(fill="x", padx=14, pady=(6, 2))
        tk.Label(top, text=("只改显示名称：解析结果、悬浮窗、曲线标题、记录文件表头跟着换；"
                           "报文规则和数据定义本身不动。" if is_name else
                           "只改显示单位：解析结果、悬浮窗、曲线标题、记录文件表头跟着换；"
                           "报文字段、数据定义里的原单位不动。清空＝恢复默认单位。"),
                 bg=BG, fg=SUBTEXT, font=TINY, justify="left", wraplength=_dp(406),
                 anchor="w").pack(fill="x", padx=14)

        bar = tk.Frame(top, bg=BG)
        bar.pack(side="bottom", fill="x", padx=14, pady=(6, 12))

        def _set_cell(val):
            ch = self.chans[src]
            if is_name:
                if 0 <= i < len(ch["names"]):
                    ch["names"][i] = val
            else:
                if 0 <= i < len(ch["units"]):
                    ch["units"][i] = val
            self._rebuild_view()
            self._save_config()

        def _apply(val):
            val = (val or "").strip()
            if is_name:
                if not val:
                    return
                self._set_alias(src, orig, val)
                _set_cell(val)
                msg = "已改名为「%s」" % val
            else:
                self._set_unit(src, orig, val)
                _set_cell(val)
                msg = ("单位已改为「%s」" % val) if val else "已恢复默认单位"
            self._flash_stat(msg)
            self._float_tip_flash(msg)      # 主窗最小化时，在悬浮窗底部也能看到结果
            top.destroy()

        def _restore():
            if is_name:
                self._set_alias(src, orig, orig)
                _set_cell(orig)
                msg = "已恢复原名「%s」" % orig
            else:
                self._set_unit(src, orig, "")
                _set_cell("")
                msg = "已恢复默认单位"
            self._flash_stat(msg)
            self._float_tip_flash(msg)
            top.destroy()

        ttk.Button(bar, text="确定", width=8, style="Accent.TButton",
                   command=lambda: _apply(var.get())).pack(side="right")
        ttk.Button(bar, text="取消", width=8, command=top.destroy).pack(
            side="right", padx=(0, 8))
        ttk.Button(bar, text="恢复原名" if is_name else "恢复默认", width=10,
                   command=_restore).pack(side="left")
        top.bind("<Return>", lambda e: _apply(var.get()))
        top.bind("<Escape>", lambda e: top.destroy())
        ent.focus_set()
        ent.select_range(0, "end")

        # 定位：跟着点它的那个窗口摆（主窗最小化时用悬浮窗的位置，都没有就摆屏幕中间）
        top.update_idletasks()
        tw, th = 440, 212                   # 固定尺寸，别等几何管理器算（藏着的窗算不准）
        try:
            if par.state() == "iconic":
                raise RuntimeError
            bx, by = par.winfo_rootx(), par.winfo_rooty()
            bw, bh = par.winfo_width(), par.winfo_height()
        except Exception:
            bx = (top.winfo_screenwidth() - tw) // 2
            by = (top.winfo_screenheight() - th) // 3
            bw = bh = 0
        x = bx + (bw - tw) // 2
        y = by + (bh - th) // 3
        # 尺寸 + 位置一次给全，然后才显示：不会先出现在默认位置再跳过来
        top.geometry("%dx%d+%d+%d" % (tw, th, max(0, x), max(0, y)))
        top.deiconify()
        top.lift()
        try:
            ent.focus_force()
        except Exception:
            pass
        if hidden:                                   # 主窗最小化：抬到最前，别被别的窗挡住
            try:
                top.attributes("-topmost", True)
                top.after(600, lambda w=top: self._drop_topmost(w))
            except Exception:
                pass
            try:
                top.focus_force()
            except Exception:
                pass
        self.rename_win = top
        return top

    @staticmethod
    def _drop_topmost(win):
        """顶置只维持一下，免得关掉主窗后这扇窗一直压在最上面"""
        try:
            if win.winfo_exists():
                win.attributes("-topmost", False)
        except Exception:
            pass

    def _on_parse_dbl(self, event, tree=None):
        """左键双击：点在「单位」列改单位，点在其它列改显示名称"""
        tree = tree or self.parse_tree
        try:
            row = tree.identify_row(event.y)
            region = tree.identify_region(event.x, event.y)
            col = tree.identify_column(event.x)
        except Exception:
            return
        if not row or region in ("heading", "separator"):
            return
        if col == "#1":                     # 「协议」列单击就是删除确认，双击不再改名
            return
        idx = self._iid_index(row)
        if idx is None:
            return
        owner = tree.winfo_toplevel()        # 点在悬浮窗上就挂悬浮窗，主窗最小化也弹得出来
        self._edit_unit(idx, owner) if col == "#4" else self._rename_item(idx, owner)

    def _on_parse_right(self, event, tree=None):
        """右键单击：行上=弹这一项的实时曲线；列头上还是列宽菜单"""
        tree = tree or self.parse_tree
        try:
            region = tree.identify_region(event.x, event.y)
        except Exception:
            region = ""
        if region == "heading":
            self._on_parse_col_reset(event, tree)
            return
        try:
            row = tree.identify_row(event.y)
        except Exception:
            row = ""
        if not row:
            return
        try:
            tree.selection_set(row)
            tree.focus(row)
        except Exception:
            pass
        idx = self._iid_index(row)
        if idx is not None:
            self._open_curve(idx)

    @staticmethod
    def _new_chan(maxlen=None):
        """一个通道的数据容器：数据项 / 单位 / 当前值 / 每行刷新时刻 / 历史帧 / 计数"""
        return {"names": [], "units": [], "vals": [], "rowts": [], "rowtitle": [],
                "hist": collections.deque(maxlen=maxlen or MAX_HISTORY),
                "pkt": 0, "frame": 0, "drop": 0}

    def _row_key(self, k):
        """第 k 项在页面上对应的 (表格, 行 iid)"""
        it = self.view[k]
        return self.ptrees[it["src"]], "%s%d" % (IID_PREFIX[it["src"]], it["i"])

    def _row_set(self, k, values):
        tree, iid = self._row_key(k)
        if tree.exists(iid):
            tree.item(iid, values=values)

    def _row_get(self, k):
        tree, iid = self._row_key(k)
        return list(tree.item(iid, "values"))

    def _rebuild_view(self):
        """解析结果：五路的数据项合成一张表全列出来，用「协议」列区分来源

        各页收各页的，但不再按页裁剪 —— 同一条 R+T 报文两路都有项，
        以前要切页才看得到另一路，看着像少了一半。
        """
        tree = self.parse_tree
        tree.delete(*tree.get_children())
        items = []
        for src in CHAN_KEYS:
            ch = self.chans[src]
            vals = ch["vals"]
            for i, nm in enumerate(ch["names"]):
                if self._del_has(src, self._alias_origin(src, nm)):
                    continue                     # 用户点「协议」列删掉的那几项不再摆出来
                unit = ch["units"][i] if i < len(ch["units"]) else ""
                ttls = ch.get("rowtitle") or []
                ttl = (ttls[i] if i < len(ttls) and ttls[i] else "") or self._chan_title(src)
                items.append({"src": src, "i": i, "name": nm, "unit": unit})
                v = vals[i] if i < len(vals) else "—"
                tree.insert("", "end", iid="%s%d" % (IID_PREFIX[src], i),
                            values=(ttl, i + 1, nm, unit, v),
                            tags=("odd",) if i % 2 else ())
        _ui_empty_sync(tree, self._parse_empty)
        self.view = items
        self.view_map = {(it["src"], it["i"]): k for k, it in enumerate(items)}
        self.parse_rows = [it["name"] for it in items]
        self.parse_units = [it["unit"] for it in items]
        self._float_rebuild()       # 悬浮窗开着就整表跟着重建
        self._rebuild_latest()
        self._alarm_repaint()       # 行重建了：超限的项重新上色

    def _set_chan_items(self, src, names, units, titles=None):
        """更新某个通道的数据项（名称 / 单位 / 协议列变化时重建行，已有数值不清）

        titles：每行在「协议」列显示的名字（不给就用这个通道的默认名；
                PLC协议多台设备各写自己实际跑的协议名，不再都写「PLC协议」）
        """
        ch = self.chans[src]
        orig_names = list(names)                            # 改名/改单位都以原名为键
        names = [self._alias_name(src, n) for n in names]   # 用户改过的显示名在这里生效
        units = [(units[i] if i < len(units) else "") for i in range(len(names))]
        um = self._unit_map(src)
        if um:                                              # 用户改过的单位在这里生效
            for i, o in enumerate(orig_names):
                u = um.get(o)
                if u:
                    units[i] = u
        if titles is None:
            titles = [""] * len(names)
        else:
            titles = [(str(titles[i]) if (i < len(titles) and titles[i]) else "")
                      for i in range(len(names))]
        old_titles = list(ch.get("rowtitle") or [])
        if len(old_titles) != len(names):
            old_titles = [""] * len(names)
        if names == ch["names"] and units == ch["units"] and titles == old_titles:
            return
        old_vals = list(ch["vals"])
        old_ts = list(ch["rowts"])
        n = len(names)
        ch["names"] = names
        ch["units"] = units
        ch["rowtitle"] = titles
        if len(old_vals) == n and len(old_ts) == n:
            # 只是改名 / 改单位：行还是那几行，数值留着别闪
            ch["vals"] = list(old_vals)
            ch["rowts"] = list(old_ts)
        else:
            # 行数变了＝换了另一套数据项（换报文表 / 改配置）：老值跟新名字对不上，
            # 一律回「—」，等下一帧（或下一次轮询）再填，别让 C0 底下挂着上一套的读数
            ch["vals"] = ["—"] * n
            ch["rowts"] = [0.0] * n
        self._rebuild_view()

    def _apply_values(self, src, vals):
        """把一帧（或一次轮询）的数值写进该通道：缓存立刻更新，表格按各自间隔跳动"""
        ch = self.chans[src]
        ch["vals"] = [str(v) for v in vals]
        now = time.monotonic()
        self._chan_rx[src] = now            # 记下这一路最近一次真的收到数据
        gms = self._ui_ms_value()
        tree = self.ptrees[src]
        for i, v in enumerate(ch["vals"]):
            iv = (self._udp_iv(i, src) if src in RAW_CHANS else gms) / 1000.0
            if i < len(ch["rowts"]) and now - ch["rowts"][i] < iv:
                continue
            k = self.view_map.get((src, i))
            if k is None:
                continue
            iid = "%s%d" % (IID_PREFIX[src], i)
            if not tree.exists(iid):
                continue
            cur = list(tree.item(iid, "values"))
            if len(cur) >= 5:
                tree.item(iid, values=(cur[0], cur[1], cur[2], cur[3], v))
            self._float_set(src, iid, v)     # 悬浮窗在同一拍跟着跳，不各走各的节流
            if i < len(ch["rowts"]):
                ch["rowts"][i] = now
        self._alarm_eval(src)            # 每来一帧都判一次报警（超限的行变红 + 响铃）

    def _both_sources(self):
        """两路以上都有数据项时，名称前加来源前缀（三路已合成一张表，复制/曲线标题要能分清）"""
        return sum(1 for s in CHAN_KEYS if self.chans[s]["names"]) >= 2

    def _view_label(self, k, with_unit=True):
        if not (0 <= k < len(self.view)):
            return ""
        it = self.view[k]
        txt = it["name"]
        if with_unit and it["unit"]:
            txt = "%s (%s)" % (txt, it["unit"])
        if self._both_sources():
            head = CHAN_LABEL[it["src"]]
            txt = "%s · %s" % (head, txt)
        return txt

    def _hint(self, text):
        """解析结果页顶部那行说明文字已去掉，这里留一个空实现，避免其它地方调用报错"""
        if getattr(self, "parse_hint", None) is not None:
            self.parse_hint.configure(text=text)

    def _tick_clock(self):
        """电脑实时时间，每 0.5 秒对齐刷新一次（记录文件不按天换，跨零点照旧写同一张表）"""
        try:
            self.clock_var.set(time.strftime("%H:%M:%S"))
            # 记录文件不按天切：跨零点继续写同一张表，这里不用换文件
            self._clock_job = self.root.after(500, self._tick_clock)
        except Exception:
            self._clock_job = None

    # ---------- GPS 校时：NMEA 里带 UTC 日期+时间就自动对系统时钟 ----------
    def _paint_gps_btn(self):
        """顶栏那个小按钮的文字/颜色跟着状态走"""
        btn = getattr(self, "gps_btn", None)
        if btn is None:
            return
        on = bool(getattr(self, "gps_clock_on", True))
        st = getattr(self, "_gps_state", "idle" if on else "off")
        if not on:
            txt, fg = " GPS 校时 关 ", SUBTEXT
        elif st == "ok":
            txt, fg = " GPS 校时 已同步 ", PAL["ok"]
        elif st == "admin":
            txt, fg = " GPS 校时 需管理员 ", WARN
        elif st == "err":
            txt, fg = " GPS 校时 失败 ", ERR
        else:
            txt, fg = " GPS 校时 开 ", SUBTEXT
        try:
            btn.configure(text=txt, fg=fg)
        except Exception:
            pass

    def _toggle_gps_clock(self):
        """点顶栏按钮：开 / 关 自动校时（关掉不动系统时间，只停止校时）"""
        self.gps_clock_on = not bool(getattr(self, "gps_clock_on", True))
        self._gps_state = "idle" if self.gps_clock_on else "off"
        self._paint_gps_btn()
        self._save_config()
        if self.gps_clock_on:
            self._gps_try_at = 0.0
            self._gps_apply_clock(force=True)

    def _gps_clock_from(self, data):
        """收到一帧 NMEA：记下里面的 UTC 日期 / 时间，凑齐了就校时

        日期一般只在 RMC / ZDA 里出现、时间每秒都有，所以日期和时间分开记，
        后到的补上前缺的那个再动手。
        """
        try:
            got = up.nmea_utc(data)
        except Exception:
            return
        if not got:
            return
        p = getattr(self, "_gps_parts", None)
        if p is None:
            p = self._gps_parts = {"date": None, "time": None, "at": 0.0}
        if got.get("date"):
            p["date"] = got["date"]
        if got.get("time"):
            p["time"] = got["time"]
        if p["date"] and p["time"]:
            p["at"] = time.time()
            self._gps_apply_clock()

    def _gps_apply_clock(self, force=False):
        """按最近收到的 UTC 日期+时间改本机时间（UTC → 本地时区；限流 20 秒一次）"""
        if not bool(getattr(self, "gps_clock_on", True)):
            self._gps_state = "off"
            self._paint_gps_btn()
            return
        p = getattr(self, "_gps_parts", None) or {}
        if not (p.get("date") and p.get("time")):
            self._gps_state = "idle"
            self._paint_gps_btn()
            return
        if time.time() - float(p.get("at") or 0) > 600:      # 十分钟没新数据：别拿旧值乱改
            return
        if not force and time.time() - float(getattr(self, "_gps_try_at", 0) or 0) < 20:
            return
        self._gps_try_at = time.time()
        import datetime as _dt
        y, mo, d = p["date"]
        h, mi, sec = p["time"]
        whole = int(sec)
        try:
            utc = _dt.datetime(y, mo, d, h, mi, whole,
                               int(round((sec - whole) * 1000000)) % 1000000)
        except Exception:
            self._gps_state = "err"
            self._paint_gps_btn()
            return
        try:
            off = _dt.datetime.now().astimezone().utcoffset() or _dt.timedelta(0)
        except Exception:
            off = _dt.timedelta(0)
        target = utc + off                      # NMEA 给的是 UTC，系统时间要本地时
        diff = (target - _dt.datetime.now()).total_seconds()
        if abs(diff) < 1.0:                     # 已经准了：只更新状态，不去改系统时间
            self._gps_state = "ok"
            self._paint_gps_btn()
            return
        ok, err = _set_system_time(target)
        if ok:
            self._gps_state = "ok"
        elif err in (1314, 1300):
            self._gps_state = "admin"
        else:
            self._gps_state = "err"
        self._paint_gps_btn()

    # ---------- 整表镜像悬浮窗（报文流 / 报警）：主表怎么跳，悬浮窗就怎么跳 ----------
    def _panel_slot(self, parent, key, **pack_kw):
        """给某页的表留个位置：悬浮窗开着就把这块收掉，关掉再还回来"""
        wrap = tk.Frame(parent, bg=BG)
        wrap.pack(**pack_kw)
        holder = tk.Frame(wrap, bg=BG)
        holder.pack(fill="both", expand=True)
        ph = tk.Label(wrap, bg=BG, fg=SUBTEXT, font=SMALL,
                      text="这块已经在悬浮窗里显示了 · 关掉悬浮窗就回到这里")
        self._panels[key] = {"wrap": wrap, "holder": holder, "ph": ph}
        return holder

    def _panel_fold(self, key, on):
        """on=True：本体这块收起来（内容看悬浮窗）；on=False：还原"""
        p = getattr(self, "_panels", {}).get(key)
        if not p:
            self._tab_float(PANEL_TAB.get(key), on)
            return
        try:
            if on and not p["ph"].winfo_manager():
                p["holder"].pack_forget()
                p["ph"].pack(padx=12, pady=12)
                p["wrap"].pack_configure(fill="x", expand=False)
            elif (not on) and p["ph"].winfo_manager():
                p["ph"].pack_forget()
                p["holder"].pack(fill="both", expand=True)
                p["wrap"].pack_configure(fill="both", expand=True)
        except Exception:
            pass
        self._tab_float(PANEL_TAB.get(key), on)

    def _mirror_make(self, key, title, src, extra=None, size="820x420", below=None,
                     panel=None):
        ent = getattr(self, "_mirrors", {}).get(key)
        if ent:
            win = ent.get("win")
            try:
                if win is not None and win.winfo_exists():
                    win.deiconify()
                    win.lift()
                    win.focus_set()
                    return win
            except Exception:
                pass
            self._mirrors.pop(key, None)
        win = tk.Toplevel(self.root)
        win.withdraw()
        self._style_toplevel(win)
        win.title(title)
        win.configure(bg=BG)
        win.geometry(size)
        try:
            win.iconbitmap(default=self._asset(ICON_NAME))
        except Exception:
            pass
        top = tk.Frame(win, bg=PANEL)
        top.pack(side="top", fill="x")
        tk.Label(top, text=title, bg=PANEL, fg=TEXT, font=SMALL).pack(side="left",
                                                                   padx=10, pady=6)
        if extra is not None:
            extra(top)                       # 右上角额外按钮（比如「关掉响声」）
        if below is not None:
            foot = tk.Frame(win, bg=BG)
            foot.pack(side="bottom", fill="x")   # 先占住底部，表格让出高度
            below(foot)
        holder = tk.Frame(win, bg=BG)
        holder.pack(fill="both", expand=True)
        cols = list(src["columns"])
        dst = ttk.Treeview(holder, columns=cols, show="headings", height=12,
                          selectmode="browse")
        for c in cols:
            dst.heading(c, text=src.heading(c)["text"])
            dst.column(c, width=int(src.column(c, "width")),
                       anchor=src.column(c, "anchor"), stretch=False)
        sb = ttk.Scrollbar(holder, orient="vertical", command=dst.yview)
        dst.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        dst.pack(side="left", fill="both", expand=True)
        seen = ["odd", "bad", "bad_odd"]     # 斑马纹 / 超限红字一起搬过来
        try:
            for iid in src.get_children():
                for tg in (src.item(iid, "tags") or ()):
                    if tg not in seen:
                        seen.append(tg)
        except Exception:
            pass
        for tg in seen:
            try:
                opt = src.tag_configure(tg) or {}
            except Exception:
                continue
            keep = {k: opt[k] for k in ("foreground", "background") if opt.get(k)}
            if keep:
                dst.tag_configure(tg, **keep)
        self._mirrors[key] = {"win": win, "src": src, "dst": dst, "panel": panel}
        if panel:
            self._panel_fold(panel, True)

        def _close(*_a):
            self._mirrors.pop(key, None)
            if panel:
                self._panel_fold(panel, False)
            try:
                win.destroy()
            except Exception:
                pass
        win.protocol("WM_DELETE_WINDOW", _close)
        self._mirror_tick()
        self._top_show(win, focus=False)
        return win

    def _mirror_sync(self, ent):
        """把主表这一拍的行走值/行色照搬到悬浮窗（行数没变就只改动过的格）"""
        src, dst = ent["src"], ent["dst"]
        try:
            if not (src.winfo_exists() and dst.winfo_exists()):
                return False
            a, b = list(src.get_children()), list(dst.get_children())
            if a == b:
                for iid in a:
                    v = list(src.item(iid, "values"))
                    if list(dst.item(iid, "values")) != v:
                        dst.item(iid, values=tuple(v))
                    t = list(src.item(iid, "tags"))
                    if list(dst.item(iid, "tags")) != t:
                        dst.item(iid, tags=tuple(t))
            else:
                dst.delete(*b)
                for iid in a:
                    dst.insert("", "end", iid=iid,
                               values=src.item(iid, "values"),
                               tags=src.item(iid, "tags"))
            f1, l1 = src.yview()
            f2, l2 = dst.yview()
            if (f1, l1) != (f2, l2) and (l1 - f1) < 1.0:
                dst.yview_moveto(f1)        # 滚动位置跟着
        except Exception:
            return False
        return True

    def _mirror_tick(self):
        self._mirror_job = None
        alive = {}
        for key, ent in list(getattr(self, "_mirrors", {}).items()):
            if self._mirror_sync(ent):
                alive[key] = ent
            elif ent.get("panel"):
                self._panel_fold(ent["panel"], False)
        self._mirrors = alive
        for ent in alive.values():
            lbl = ent.get("hint")
            if lbl is not None:                 # 数据定义那句话跟着主页面变
                try:
                    t = self.def_hint.cget("text")
                    if lbl.cget("text") != t:
                        lbl.configure(text=t)
                except Exception:
                    pass
        if alive:
            self._mirror_job = self.root.after(250, self._mirror_tick)

    def _defs_float(self):
        """数据定义：表 + 名称/单位/起始… 编辑区 + 按钮一起弹成悬浮窗"""
        box = {}

        def _below(foot):
            self._def_editor_build(foot, tight=True)
            lbl = tk.Label(foot, text=self.def_hint.cget("text"), bg=BG, fg=SUBTEXT,
                           font=SMALL, wraplength=_dp(800), justify="left")
            lbl.pack(anchor="w", padx=8, pady=(0, 6))
            box["hint"] = lbl

        win = self._mirror_make("defs", "数据定义", self.def_tree,
                                size="880x430", below=_below, panel="defs")
        ent = getattr(self, "_mirrors", {}).get("defs")
        if ent is None:
            return win
        ent["hint"] = box.get("hint")
        dst = ent.get("dst")
        if dst is not None:
            # 在悬浮窗里点一行 = 选中主表那一行，下面「更新/删除/上移」直接可用
            dst.bind("<<TreeviewSelect>>", lambda e: self._defs_pick(ent))
            dst.bind("<Double-1>", lambda e: self._def_load_selected())
        return win

    def _defs_pick(self, ent):
        try:
            s = ent["dst"].selection()
            if s and self.def_tree.exists(s[0]):
                self.def_tree.selection_set(s[0])
                self.def_tree.see(s[0])
        except Exception:
            pass

    def _stream_float(self):
        """报文流：弹成独立窗口，自带一排协议胶囊——点哪颗就只看那一路的报文，
        主界面不跟着切页（主表、当前协议都保持原样）"""
        f = getattr(self, "stream_float", None)
        if f:
            try:
                if f["win"].winfo_exists():
                    f["win"].deiconify()
                    f["win"].lift()
                    f["win"].focus_set()
                    return f["win"]
            except Exception:
                pass
            self.stream_float = None

        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        top.title("报文流")
        top.configure(bg=BG)
        top.geometry("%dx%d" % (_dp(820), _dp(470)))
        top.minsize(_dp(520), _dp(260))
        try:
            top.iconbitmap(default=self._asset(ICON_NAME))
        except Exception:
            pass

        # 胶囊和按钮同在顶行：胶囊贴窗口顶端，按钮 anchor=n 顶对齐，两者上沿齐平
        hdr = tk.Frame(top, bg=PANEL)
        hdr.pack(side="top", fill="x", padx=PAD, pady=(6, 4))
        c_clear = ttk.Button(hdr, text="清空", width=6, command=self._clear)
        c_clear.pack(side="right", anchor="n")
        f_pause = ttk.Button(hdr, text="继续接收" if getattr(self, "stream_paused", False)
                             else "暂停接收", width=9,
                             command=self._toggle_stream_pause)
        f_pause.pack(side="right", padx=(0, 6), anchor="n")
        crow = tk.Frame(hdr, bg=PANEL)
        crow.pack(side="left", fill="x", expand=True)
        src0 = self._cur_chan_key()
        chips = self._parse_chips(crow, on_pick=self._stream_float_pick)
        tk.Frame(top, bg=BORDER, height=1).pack(side="top", fill="x")

        holder = tk.Frame(top, bg=BG)
        holder.pack(fill="both", expand=True, padx=9, pady=9)
        cols = ("time", "src", "proto", "len", "hex")
        tree = ttk.Treeview(holder, columns=cols, show="headings", height=10)
        for c, t, w, a, mn in (("time", "时间", 106, "center", 92),
                               ("src", "来源", 190, "center", 110),
                               ("proto", "协议", 176, "center", 120),
                               ("len", "字节", 62, "center", 44),
                               ("hex", "原始报文（HEX）", 420, "w", 160)):
            tree.heading(c, text=t, anchor=a)
            tree.column(c, width=w, anchor=a, stretch=False, minwidth=mn)
        sb = ttk.Scrollbar(holder, orient="vertical", command=tree.yview)
        sbx = ttk.Scrollbar(holder, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=sb.set, xscrollcommand=sbx.set)
        sb.pack(side="right", fill="y")
        sbx.pack(side="bottom", fill="x")
        tree.pack(side="left", fill="both", expand=True)
        sbx.bind("<Button-1>", lambda e, b=sbx, t=tree:
                 self._stream_hbar_page(b, t, e), add="+")
        for _ev in ("<Shift-MouseWheel>", "<Shift-Button-4>", "<Shift-Button-5>"):
            tree.bind(_ev, lambda e, t=tree: self._stream_hbar_wheel(t, e), add="+")
        tree.bind("<Double-1>", lambda e: self._on_stream_dbl(e, tree))
        tree.tag_configure("odd", background=ZEBRA)
        tree.bind("<Button-3>", lambda e: self._stream_menu(e, tree))
        tree.bind("<Control-c>", lambda e: self._stream_copy("hex", tree))
        tree.bind("<Control-C>", lambda e: self._stream_copy("hex", tree))
        tree.bind("<Configure>", self._stream_fit_cols, add="+")
        tree.bind("<ButtonRelease-1>", self._stream_col_pin, add="+")
        empty = _ui_empty(holder, "等待报文…")

        self.stream_float = {"win": top, "tree": tree, "chips": chips,
                             "src": src0, "drawn": None, "empty": empty,
                             "pause_btn": f_pause, "clear_btn": c_clear}
        self._pane_extra_add(chips)
        self._stream_float_fill()
        self._chip_hl(chips, src0)
        top.protocol("WM_DELETE_WINDOW", self._close_stream_float)
        # 注意：不再像老镜像窗那样把「报文流」页折叠掉——这扇窗自己会筛协议，
        # 主界面留在原页（标签、表格都不动），两边各看各的
        self._refresh_stream_head()
        self._refresh_pane_state()
        self._top_show(top)
        return top

    def _stream_float_fill(self):
        """按悬浮窗自己选的那一路，把报文流整表重建一遍"""
        f = getattr(self, "stream_float", None)
        if not f:
            return
        tree = f["tree"]
        try:
            tree.delete(*tree.get_children())
        except Exception:
            return
        self._stream_forget(tree, all_rows=True)
        lst = self.stream_buf.get(f["src"]) or []
        for i, item in enumerate(lst):
            iid = tree.insert("", "end", values=self._stream_row(item),
                              tags=("odd",) if i % 2 else ())
            self._stream_remember(tree, iid, item)
        f["drawn"] = lst[0] if lst else None
        _ui_empty_sync(tree, f.get("empty"))

    def _stream_float_pick(self, src):
        """悬浮窗里的胶囊：只换这一窗看哪一路，软件界面不动"""
        f = getattr(self, "stream_float", None)
        if not f:
            return
        f["src"] = src
        self._stream_float_fill()
        self._chip_hl(f["chips"], src)
        self._refresh_pane_state()

    def _stream_float_sync(self):
        """主循环每一拍：把这窗选中那一路的新报文补进去（跟主表一样只补新的）"""
        f = getattr(self, "stream_float", None)
        if not f:
            return
        try:
            if not f["win"].winfo_exists():
                self.stream_float = None
                return
        except Exception:
            self.stream_float = None
            return
        lst = self.stream_buf.get(f["src"]) or []
        shown = f.get("drawn")
        new = []
        for it in lst:
            if it is shown:
                break
            new.append(it)
        if not new:
            return
        tree = f["tree"]
        try:
            at_top = tree.yview()[0] <= 0.001
            for it in reversed(new):          # 恢复时间顺序：先生成的先插
                iid = tree.insert("", 0, values=self._stream_row(it))
                self._stream_remember(tree, iid, it)
            for k in tree.get_children()[MAX_ROWS:]:
                tree.delete(k)
            self._stream_restripe(tree)
            if at_top:
                tree.yview_moveto(0)
        except Exception:
            return
        f["drawn"] = lst[0] if lst else None
        _ui_empty_sync(tree, f.get("empty"))

    def _close_stream_float(self):
        f = getattr(self, "stream_float", None)
        self.stream_float = None
        if f:
            self._pane_extra_drop(f.get("chips"))
            try:                       # 表格没了，拖出来的列宽记录一起丢掉，别留给下一扇窗
                getattr(self, "_stream_extra", {}).pop(id(f.get("tree")), None)
            except Exception:
                pass
            try:
                f["win"].destroy()
            except Exception:
                pass

    # ==================== 网络工具：Ping IP / 扫同网段 ====================
    def _cur_target_ip(self):
        """当前页面的对端 IP，网络工具里当默认值（CAN 页没有就用最后填的 UDP 目标）"""
        try:
            if self.comm == "tcpc":
                return self.tcpc_ip_var.get().strip()
            if self.comm == "mt":
                return self.tcp_ip_var.get().strip()
        except Exception:
            pass
        return getattr(self, "tip_var", None).get().strip() if getattr(
            self, "tip_var", None) is not None else ""

    def _open_toolbox(self):
        """右下角「网络工具」：弹出一个小窗，Ping 一台机器 + 扫同网段在线设备"""
        f = getattr(self, "tool_float", None)
        if f:
            try:
                if f["win"].winfo_exists():
                    f["win"].deiconify()
                    f["win"].lift()
                    f["win"].focus_set()
                    return f["win"]
            except Exception:
                pass
            self.tool_float = None

        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        top.title("网络工具")
        top.configure(bg=BG)
        top.geometry("%dx%d" % (_dp(680), _dp(580)))
        top.minsize(_dp(560), _dp(460))
        try:
            top.iconbitmap(default=self._asset(ICON_NAME))
        except Exception:
            pass

        # ---- Ping：标题 / 输入框 / 按钮 / 结果挤在一行，明细贴下面 ----
        c1 = tk.Frame(top, bg=PANEL)
        c1.pack(fill="x", padx=9, pady=(9, 0))
        r1 = tk.Frame(c1, bg=PANEL)
        r1.pack(fill="x", padx=10, pady=(10, 6))
        tk.Label(r1, text="Ping", bg=PANEL, fg=TEXT,
                 font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        ip_var = tk.StringVar(value=self._cur_target_ip() or "127.0.0.1")
        ttk.Entry(r1, textvariable=ip_var, width=IP_COLS,
                  font=("Consolas", 10)).pack(side="left", padx=(10, 6))
        res_lbl = tk.Label(r1, text="", bg=PANEL, fg=SUBTEXT, font=SMALL, anchor="w")
        det = tk.Text(c1, height=4, bg=PANEL2, fg=TEXT, font=("Consolas", 9),
                      bd=0, highlightthickness=1, highlightbackground=BORDER,
                      wrap="none", padx=8, pady=6, state="disabled")
        ttk.Button(r1, text="Ping", width=6,
                   command=lambda: self._ping_go(ip_var.get(), res_lbl, det)).pack(
            side="left")
        res_lbl.pack(side="left", padx=(10, 0))
        det.pack(fill="x", padx=10, pady=(0, 9))

        # ---- 扫网段：标题行右侧放按钮，网段框拉满，格式说明缩成一行小字 ----
        c2 = tk.Frame(top, bg=PANEL)
        c2.pack(fill="both", expand=True, padx=9, pady=9)
        me = self._local_ip()
        base0 = ".".join(me.split(".")[:3]) if me.count(".") == 3 else "192.168.1"
        base_var = tk.StringVar(value=base0)
        self._scan_busy = False
        self._scan_stop = False
        self._scan_list = []
        h2 = tk.Frame(c2, bg=PANEL)
        h2.pack(fill="x", padx=10, pady=(10, 0))
        tk.Label(h2, text="扫描在线设备", bg=PANEL, fg=TEXT,
                 font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        ttk.Button(h2, text="停止", width=6,
                   command=lambda: setattr(self, "_scan_stop", True)).pack(side="right")
        ttk.Button(h2, text="扫描", width=7,
                   command=lambda: self._scan_net(base_var.get())).pack(
            side="right", padx=(0, 6))
        r2 = tk.Frame(c2, bg=PANEL)
        r2.pack(fill="x", padx=10, pady=(6, 0))
        tk.Label(r2, text="网段", bg=PANEL, fg=SUBTEXT, font=TINY).pack(side="left")
        ttk.Entry(r2, textvariable=base_var,
                  font=("Consolas", 10)).pack(side="left", fill="x", expand=True,
                                              padx=(6, 8))
        tk.Label(r2, text="192.168.1 / .0/24 / .10-60", bg=PANEL, fg=SUBTEXT,
                 font=TINY).pack(side="left")
        # 进度单独占一行：文字长（「扫描完成 · 找到 N 台」）也不会被右边按钮挤掉
        self._scan_lbl = tk.Label(c2, text="", bg=PANEL, fg=SUBTEXT, font=TINY,
                                  anchor="w")
        self._scan_lbl.pack(fill="x", padx=10, pady=(6, 0))
        self._scan_note("本机 %s" % me, SUBTEXT)

        holder = tk.Frame(c2, bg=BG)
        holder.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        tree = ttk.Treeview(holder, columns=("ip", "ms"), show="headings", height=9)
        tree.heading("ip", text="IP", anchor="w")
        tree.heading("ms", text="延迟", anchor="center")
        tree.column("ip", width=220, anchor="w", stretch=True)
        tree.column("ms", width=90, anchor="center", stretch=False)
        sb = ttk.Scrollbar(holder, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        tree.tag_configure("odd", background=ZEBRA)
        self._scan_tree = tree
        # 复制：右键菜单 / 双击一行 / Ctrl+C
        tree.bind("<Button-3>", self._scan_menu)
        tree.bind("<Double-1>", lambda e: self._scan_copy("ip"))
        tree.bind("<Control-c>", lambda e: self._scan_copy("ip"))
        tree.bind("<Control-C>", lambda e: self._scan_copy("ip"))
        tk.Label(c2, text="双击或右键复制 IP", bg=PANEL, fg=SUBTEXT,
                 font=TINY).pack(anchor="w", padx=10, pady=(6, 8))

        self.tool_float = {"win": top, "ip_var": ip_var, "res": res_lbl, "det": det,
                           "base": base_var}
        top.protocol("WM_DELETE_WINDOW", self._close_toolbox)
        self._top_show(top)
        return top

    def _close_toolbox(self):
        f = getattr(self, "tool_float", None)
        self.tool_float = None
        self._scan_stop = True                  # 正在扫的话让后台线程早点收工
        if f:
            try:
                f["win"].destroy()
            except Exception:
                pass

    # ============ 数据转发：勾几项解析结果，按周期 UDP / TCP 发出去 ============
    FWD_TARGET_KEY = {v: k for k, v in FWD_TARGETS}

    def _fwd_state(self):
        """转发状态（配置里那一份）：缺键补齐、勾选项洗一遍，配置写坏了也不炸"""
        st = getattr(self, "fwd_cfg", None)
        if not isinstance(st, dict):
            st = dict(FWD_DEF, items=[])
            self.fwd_cfg = st
        for k, v in FWD_DEF.items():
            if k not in st:
                st[k] = list(v) if isinstance(v, list) else v
        items = []
        for it in (st.get("items") or []):
            if isinstance(it, dict) and it.get("src") and it.get("name"):
                items.append({"src": str(it["src"]), "name": str(it["name"])})
        st["items"] = items
        if st.get("target") not in FWD_TARGET_LABEL:
            st["target"] = "sub"
        st["proto"] = "TCP" if str(st.get("proto")) == "TCP" else "UDP"
        return st

    def _fwd_pairs(self):
        """按勾选顺序取「名称 + 当前值」：名称对不上（被删掉 / 改了名）就跳过"""
        out = []
        for it in list(self._fwd_state().get("items") or []):
            ch = self.chans.get(it["src"])
            if not ch:
                continue
            idx = -1
            for i, nm in enumerate(ch["names"]):
                if nm == it["name"]:
                    idx = i
                    break
            if idx < 0:
                continue
            vals = ch["vals"]
            out.append((it["name"], vals[idx] if idx < len(vals) else "—"))
        return out

    def _fwd_running(self):
        th = getattr(self, "fwd_thread", None)
        return bool(th and th.is_alive())

    def _fwd_sync_button(self):
        """解析结果页那颗按钮跟着运行状态走：跑起来就挂个圆点，不用点进去看"""
        b = getattr(self, "fwd_btn", None)
        if b is None:
            return
        try:
            b.configure(text="数据转发 ●" if self._fwd_running() else "数据转发")
        except Exception:
            pass

    def _fwd_win_ok(self):
        w = getattr(self, "fwd_win", None)
        if not w:
            return None
        try:
            if not w["win"].winfo_exists():
                self.fwd_win = None
                return None
        except Exception:
            self.fwd_win = None
            return None
        return w

    def _open_forward(self):
        """「数据转发」窗：选目标 / 方式 / 周期 + 勾数据项"""
        w = self._fwd_win_ok()
        if w:
            try:
                w["win"].deiconify()
                w["win"].lift()
                w["win"].focus_force()
            except Exception:
                pass
            self._fwd_refresh()
            return

        st = self._fwd_state()
        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        top.title("数据转发")
        top.configure(bg=BG)
        top.geometry("%dx%d" % (_dp(780), _dp(690)))
        top.minsize(_dp(660), _dp(520))
        try:
            top.iconbitmap(default=self._asset(ICON_NAME))
        except Exception:
            pass

        # ---- 底部「开始 / 停止」先占住：窗口再矮也不会被挤出去 ----
        foot = tk.Frame(top, bg=PANEL)
        foot.pack(side="bottom", fill="x", padx=9, pady=(0, 9))
        frow = tk.Frame(foot, bg=PANEL)
        frow.pack(fill="x", padx=10, pady=9)
        status = tk.Label(frow, text="未开始", bg=PANEL, fg=SUBTEXT, font=SMALL,
                          anchor="w", justify="left")
        status.pack(side="left", padx=(0, 8))
        start_btn = ttk.Button(frow, text="开始转发", width=10, style="Accent.TButton")
        start_btn.pack(side="right", padx=(6, 0))
        stop_btn = ttk.Button(frow, text="停止", width=6, command=self._fwd_stop)
        stop_btn.pack(side="right", padx=(6, 0))
        ttk.Button(frow, text="预览", width=6,
                   command=lambda: self._fwd_preview(top)).pack(side="right")

        # ---- 顶部说明 ----
        head = tk.Frame(top, bg=PANEL)
        head.pack(side="top", fill="x", padx=9, pady=(9, 0))
        tk.Label(head, text="把解析结果勾几项，按周期发给别的机器", bg=PANEL, fg=TEXT,
                 font=TITLE_FONT).pack(anchor="w", padx=10, pady=(9, 2))
        hint = tk.Label(head, text="", bg=PANEL, fg=SUBTEXT, font=TINY,
                        justify="left", anchor="w")
        hint.pack(fill="x", padx=10, pady=(0, 9))
        head.bind("<Configure>",
                  lambda e: hint.configure(wraplength=max(200, e.width - 24)))

        # ---- 发送参数：两行 ----
        c1 = tk.Frame(top, bg=PANEL)
        c1.pack(side="top", fill="x", padx=9, pady=(9, 0))
        r1 = tk.Frame(c1, bg=PANEL)
        r1.pack(fill="x", padx=10, pady=(9, 2))
        tk.Label(r1, text="发给", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        tgt_var = tk.StringVar(value=FWD_TARGET_LABEL.get(st.get("target"), "子软件"))
        tgt_box = ttk.Combobox(r1, textvariable=tgt_var, width=10, state="readonly",
                               values=[v for _, v in FWD_TARGETS], font=SMALL)
        tgt_box.pack(side="left", padx=(8, 16))
        tk.Label(r1, text="方式", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        proto_var = tk.StringVar(value="TCP" if st.get("proto") == "TCP" else "UDP")
        proto_box = ttk.Combobox(r1, textvariable=proto_var, width=6, state="readonly",
                                 values=list(FWD_PROTOS), font=SMALL)
        proto_box.pack(side="left", padx=(8, 16))
        tk.Label(r1, text="IP", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ip_var = tk.StringVar(value=str(st.get("ip") or "127.0.0.1"))
        ttk.Entry(r1, textvariable=ip_var, width=IP_COLS,
                  font=("Consolas", 10)).pack(side="left", padx=(8, 16))
        r2 = tk.Frame(c1, bg=PANEL)
        r2.pack(fill="x", padx=10, pady=(2, 9))
        tk.Label(r2, text="端口", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        port_var = tk.StringVar(value=str(st.get("port") or "6100"))
        ttk.Entry(r2, textvariable=port_var, width=8,
                  font=("Consolas", 10)).pack(side="left", padx=(8, 16))
        tk.Label(r2, text="周期", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ms_var = tk.StringVar(value=str(st.get("ms") or "500"))
        ttk.Entry(r2, textvariable=ms_var, width=7,
                  font=("Consolas", 10)).pack(side="left", padx=(8, 4))
        tk.Label(r2, text="ms", bg=PANEL, fg=SUBTEXT, font=TINY).pack(side="left")
        cnt = tk.Label(r2, text="", bg=PANEL, fg=ACCENT, font=SMALL)
        cnt.pack(side="right")

        # ---- 勾选表 ----
        body = tk.Frame(top, bg=PANEL)
        body.pack(side="top", fill="both", expand=True, padx=9, pady=9)
        brow = tk.Frame(body, bg=PANEL)
        brow.pack(fill="x", padx=10, pady=(9, 4))
        tk.Label(brow, text="要发出去的数据", bg=PANEL, fg=TEXT,
                 font=TITLE_FONT).pack(side="left")
        ttk.Button(brow, text="刷新", width=6,
                   command=self._fwd_refresh).pack(side="right")
        ttk.Button(brow, text="全不选", width=7,
                   command=lambda: self._fwd_pick_all(False)).pack(side="right",
                                                                    padx=(6, 0))
        ttk.Button(brow, text="全选", width=6,
                   command=lambda: self._fwd_pick_all(True)).pack(side="right",
                                                                  padx=(6, 0))

        holder = tk.Frame(body, bg=BG)
        holder.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        tree = ttk.Treeview(holder, columns=("pick", "proto", "name", "value", "unit"),
                            show="headings", height=10, selectmode="browse")
        for cid, txt, wd, anc in (("pick", "选", 36, "center"),
                                  ("proto", "协议", 150, "w"),
                                  ("name", "数据名称", 200, "w"),
                                  ("value", "当前值", 150, "e"),
                                  ("unit", "单位", 70, "w")):
            tree.heading(cid, text=txt, anchor=anc)
            tree.column(cid, width=wd, anchor=anc, stretch=(cid in ("name", "value")))
        sb = ttk.Scrollbar(holder, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        tree.tag_configure("odd", background=ZEBRA)
        empty = _ui_empty(holder, "还没有解析数据：先让上面几页连上、出值")
        tree.bind("<Button-1>", self._fwd_click)
        tree.bind("<Double-1>", lambda e: self._fwd_click(e, force=True))

        self.fwd_win = {"win": top, "tree": tree, "empty": empty, "rows": [],
                        "status": status, "count": cnt, "hint": hint,
                        "tgt_var": tgt_var, "proto_var": proto_var,
                        "ip_var": ip_var, "port_var": port_var, "ms_var": ms_var,
                        "start": start_btn, "job": None}

        def _hint_of(*_a):
            sub = tgt_var.get() == FWD_TARGET_LABEL["sub"]
            hint.configure(text=(
                "子软件：每行「名称=值」，每行末尾加回车 —— 名称就是子软件里显示的那一项。"
                if sub else
                "其他软件：只发数值，逗号隔开，末尾加回车（例：12.3,45,0.8 + 回车）。"))
        tgt_box.bind("<<ComboboxSelected>>", lambda e: (self._fwd_save_ui(), _hint_of()))
        proto_box.bind("<<ComboboxSelected>>", lambda e: self._fwd_save_ui())
        tgt_var.trace_add("write", _hint_of)      # 程序里改（读配置 / 预览前）也要跟着换
        _hint_of()

        start_btn.configure(command=lambda: self._fwd_start())
        top.protocol("WM_DELETE_WINDOW", self._fwd_close)
        self._fwd_refresh()
        self._top_show(top)
        self._fwd_live()

    def _fwd_close(self):
        """关窗只是收掉界面：正在发的话后台照发（工具条那颗按钮上看得到）"""
        w = self._fwd_win_ok()
        self._fwd_save_ui()
        self.fwd_win = None
        if not w:
            return
        try:
            if w.get("job"):
                self.root.after_cancel(w["job"])
        except Exception:
            pass
        try:
            w["win"].destroy()
        except Exception:
            pass

    def _fwd_save_ui(self):
        """把界面上的参数抄进状态（勾选以外的一切）"""
        w = self._fwd_win_ok()
        if not w:
            return
        st = self._fwd_state()
        st["target"] = self.FWD_TARGET_KEY.get(w["tgt_var"].get(), st.get("target", "sub"))
        st["proto"] = "TCP" if w["proto_var"].get() == "TCP" else "UDP"
        st["ip"] = (w["ip_var"].get() or "").strip()
        st["port"] = (w["port_var"].get() or "").strip()
        st["ms"] = (w["ms_var"].get() or "").strip()
        self._save_config()

    def _fwd_refresh(self):
        """按当前解析结果重建勾选表（勾过的项保持勾着）"""
        w = self._fwd_win_ok()
        if not w:
            return
        tree = w["tree"]
        picked = {(it["src"], it["name"]) for it in self._fwd_state()["items"]}
        tree.delete(*tree.get_children())
        w["rows"] = []
        for it in list(getattr(self, "view", []) or []):
            ch = self.chans.get(it["src"])
            if not ch:
                continue
            v = ch["vals"][it["i"]] if it["i"] < len(ch["vals"]) else "—"
            key = (it["src"], it["name"])
            iid = tree.insert("", "end",
                              values=("☑" if key in picked else "☐",
                                      self._chan_title(it["src"]), it["name"], v,
                                      it["unit"]),
                              tags=("odd",) if len(w["rows"]) % 2 else ())
            w["rows"].append({"iid": iid, "src": it["src"], "name": it["name"]})
        _ui_empty_sync(tree, w["empty"])
        w["count"].configure(text="已勾 %d 项" % len(picked))
        # 协议列按最长标题自适应：高 DPI 下写死像素会把「Serial Port」截成半截
        try:
            import tkinter.font as tkfont
            fnt = ttk.Style().lookup("Treeview", "font") or "TkDefaultFont"
            f = tkfont.Font(font=fnt)
            titles = [self._chan_title(r["src"]) for r in w["rows"]] or ["协议"]
            pw = max(f.measure(t) for t in titles) + 26
            tree.column("proto", width=max(90, min(260, pw)))
        except Exception:
            pass

    def _fwd_click(self, event, force=False):
        """点「选」这一列（或双击任意一列）＝勾上 / 取消"""
        w = self._fwd_win_ok()
        if not w:
            return
        tree = w["tree"]
        try:
            iid = tree.identify_row(event.y)
            col = tree.identify_column(event.x)
        except Exception:
            return
        if not iid:
            return
        if not force and col != "#1":
            return
        st = self._fwd_state()
        rec = None
        for r in w["rows"]:
            if r["iid"] == iid:
                rec = r
                break
        if not rec:
            return
        key = (rec["src"], rec["name"])
        items = [it for it in st["items"] if (it["src"], it["name"]) != key]
        was = len(items) != len(st["items"])        # 过滤掉了一项＝原来就勾着
        if was:
            st["items"] = items                     # 再点一次＝取消
        else:
            items.append({"src": rec["src"], "name": rec["name"]})
            st["items"] = items
        try:
            cur = list(tree.item(iid, "values"))
            tree.item(iid, values=(("☐" if was else "☑"), cur[1], cur[2], cur[3],
                                   cur[4]))
        except Exception:
            pass
        w["count"].configure(text="已勾 %d 项" % len(st["items"]))
        self._save_config()

    def _fwd_pick_all(self, on):
        w = self._fwd_win_ok()
        if not w:
            return
        st = self._fwd_state()
        st["items"] = ([{"src": r["src"], "name": r["name"]} for r in w["rows"]]
                       if on else [])
        for r in w["rows"]:
            try:
                cur = list(w["tree"].item(r["iid"], "values"))
                w["tree"].item(r["iid"],
                               values=(("☑" if on else "☐"), cur[1], cur[2], cur[3], cur[4]))
            except Exception:
                pass
        w["count"].configure(text="已勾 %d 项" % len(st["items"]))
        self._save_config()

    def _fwd_live(self):
        """窗口开着时每 0.4 秒刷一次：当前值列 + 状态行（线程那边只改数字，界面全在主线程动）"""
        w = self._fwd_win_ok()
        if not w:
            return
        try:
            st = self._fwd_state()
            for r in list(w.get("rows") or []):
                ch = self.chans.get(r["src"])
                if not ch or not w["tree"].exists(r["iid"]):
                    continue
                v = "—"
                for i, nm in enumerate(ch["names"]):
                    if nm == r["name"]:
                        v = ch["vals"][i] if i < len(ch["vals"]) else "—"
                        break
                cur = list(w["tree"].item(r["iid"], "values"))
                if len(cur) >= 5 and cur[3] != v:
                    w["tree"].item(r["iid"], values=(cur[0], cur[1], cur[2], v, cur[4]))
            run = self._fwd_running()
            s = st.get("stat") or {}
            if run:
                txt = "发送中 · %s · %s:%s · 每 %s ms · 已发 %d 帧 · 最近 %s" % (
                    FWD_TARGET_LABEL.get(st.get("target"), ""), st.get("ip"),
                    st.get("port"), st.get("ms"), s.get("sent", 0),
                    s.get("last") or "—")
                if s.get("err"):
                    txt += " · 连不上：" + str(s.get("err"))[:50]
                w["status"].configure(text=txt, fg=ERR if s.get("err") else ACCENT)
            else:
                w["status"].configure(
                    text="未开始 · 已勾 %d 项" % len(st.get("items") or []), fg=SUBTEXT)
            w["job"] = self.root.after(400, self._fwd_live)
        except Exception:
            pass

    def _fwd_preview(self, host=None):
        """预览这一拍会发出去的原文（末尾的回车换行单独说明，不塞乱码占位符）"""
        st = self._fwd_state()
        pairs = self._fwd_pairs()
        data = fwd_payload(st.get("target"), pairs)
        if not data:
            self._warn_box("数据转发", "还没有可发的数据：先勾几项，等解析结果里出值。",
                           parent=host)
            return
        txt = data.decode("utf-8", "replace")
        lines = txt.split("\r\n")
        if lines and lines[-1] == "":
            lines = lines[:-1]
        more = ""
        if len(lines) > 12:
            more = "\n…（共 %d 行）" % len(lines)
            lines = lines[:12]
        body = "\n".join(lines) + more
        if st.get("target") == "sub":
            tail = "\n（每行结尾都带 CRLF 回车换行）"
        else:
            tail = "\n（一整行数值，逗号隔开，结尾 CRLF 回车换行）"
        self._warn_box("预览 · %s" % FWD_TARGET_LABEL.get(st.get("target"), ""),
                       body + tail, parent=host)

    def _fwd_start(self, silent=False):
        """开始转发：校验参数 → 起一条发送线程（UDP 直接发，TCP 断了每拍自动重连）"""
        w = self._fwd_win_ok()
        st = self._fwd_state()
        if w:
            self._fwd_save_ui()          # 界面上的参数先抄进状态
        ip = str(st.get("ip") or "").strip()
        port = str(st.get("port") or "").strip()
        ms = str(st.get("ms") or "").strip()
        err = ""
        parts = ip.split(".")
        if len(parts) != 4 or not all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
            err = "IP 要按 xxx.xxx.xxx.xxx 填（现在是「%s」）" % ip
        elif not port.isdigit() or not (0 < int(port) < 65536):
            err = "端口要填 1~65535（现在是「%s」）" % port
        elif not ms.isdigit() or not (50 <= int(ms) <= 3600000):
            err = "周期要填 50~3600000 毫秒（现在是「%s」）" % ms
        elif not st.get("items"):
            err = "先在下面勾几项要发的数据"
        if err:
            if silent:
                return False
            self._warn_box("数据转发", err, parent=w["win"] if w else None)
            return False
        if self._fwd_running():
            self._fwd_stop()
        st["on"] = True
        st["stat"] = {"sent": 0, "err": "", "last": ""}
        st["stop"] = threading.Event()
        self.fwd_thread = threading.Thread(target=self._fwd_loop, daemon=True)
        self.fwd_thread.start()
        self._fwd_sync_button()
        self._save_config()
        return True

    def _fwd_stop(self, save=True):
        st = self._fwd_state()
        ev = st.get("stop")
        if ev is not None:
            ev.set()
        th = getattr(self, "fwd_thread", None)
        if th and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.5)
        self.fwd_thread = None
        st["on"] = False
        self._fwd_sync_button()
        if save:
            self._save_config()
        return True

    def _fwd_loop(self):
        """发送线程：按周期拼一帧发一帧；TCP 断开就丢掉 socket，下一拍自己重连"""
        st = self._fwd_state()
        stop = st.get("stop")
        proto = "TCP" if st.get("proto") == "TCP" else "UDP"
        try:
            ip = str(st.get("ip"))
            port = int(st.get("port") or 0)
            gap = max(0.05, int(st.get("ms") or 500) / 1000.0)
        except Exception:
            return
        sock = None
        while stop is not None and not stop.is_set():
            t0 = time.monotonic()
            data = None
            try:
                if proto == "TCP":
                    if sock is None:
                        sock = socket.create_connection((ip, port), timeout=2.0)
                        sock.settimeout(2.0)
                    data = fwd_payload(st.get("target"), self._fwd_pairs())
                    if data:
                        sock.sendall(data)
                else:
                    if sock is None:
                        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    data = fwd_payload(st.get("target"), self._fwd_pairs())
                    if data:
                        sock.sendto(data, (ip, port))
                if data:
                    s = st.get("stat") or {}
                    s["sent"] = int(s.get("sent", 0)) + 1
                    s["last"] = time.strftime("%H:%M:%S")
                    s["err"] = ""
                    st["stat"] = s
            except Exception as e:
                s = st.get("stat") or {}
                s["err"] = str(e) or e.__class__.__name__
                st["stat"] = s
                try:
                    if sock is not None:
                        sock.close()
                except Exception:
                    pass
                sock = None
            rest = gap - (time.monotonic() - t0)
            if rest > 0 and stop is not None:
                stop.wait(rest)          # 用 Event.wait 当 sleep：点停止立刻醒来
        try:
            if sock is not None:
                sock.close()
        except Exception:
            pass

    # ============ 进制转换：进制互转 / 十六进制↔浮点 / 进制↔ASCII ============
    CONV_BASE = {"十进制": 10, "十六进制": 16, "二进制": 2, "八进制": 8}

    @staticmethod
    def _conv_int(text, base):
        """文本 → 整数：容忍空格 / 逗号 / 下划线，认 0x 0b 0o 前缀，允许负号"""
        s = (text or "").strip()
        for ch in (" ", "\t", ",", "，", "_"):
            s = s.replace(ch, "")
        if not s:
            raise ValueError("先填一个数值")
        neg = s.startswith("-")
        if neg:
            s = s[1:]
        for pre, b in (("0x", 16), ("0b", 2), ("0o", 8)):
            if s.lower().startswith(pre):
                s, base = s[2:], b
                break
        if not s:
            raise ValueError("先填一个数值")
        ok = {2: "01", 8: "01234567", 10: "0123456789",
              16: "0123456789abcdefABCDEF"}.get(base, "0123456789")
        bad = [c for c in s if c not in ok]
        if bad:
            raise ValueError("「%s」不是%s的数字"
                             % (bad[0], {2: "二进制", 8: "八进制", 10: "十进制",
                                         16: "十六进制"}.get(base, "这个进制")))
        n = int(s, base)
        return -n if neg else n

    @staticmethod
    def _conv_hex_bytes(text):
        """十六进制文本 → bytes：容忍空格 / 逗号 / 0x 前缀 / 41-48 这种横杠写法"""
        raw = (text or "").replace("0x", "").replace("0X", "")
        s = "".join(c for c in raw if not c.isspace() and c not in ",，-_")
        if not s:
            raise ValueError("先填十六进制")
        bad = [c for c in s if c not in "0123456789abcdefABCDEF"]
        if bad:
            raise ValueError("有非十六进制字符「%s」" % bad[0])
        if len(s) % 2:
            raise ValueError("位数是奇数（%d 位），每个字节要两位，如 41 48" % len(s))
        return bytes.fromhex(s)

    def _conv_copy(self, text):
        """「复制」：把结果放进剪贴板"""
        text = (text or "").strip()
        if not text:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
        except Exception:
            pass

    def _open_conv(self):
        """状态栏「进制转换」：进制互转 + 十六进制↔浮点数 + 进制↔ASCII"""
        f = getattr(self, "conv_float", None)
        if f:
            try:
                if f["win"].winfo_exists():
                    f["win"].deiconify()
                    f["win"].lift()
                    f["win"].focus_set()
                    return f["win"]
            except Exception:
                pass
            self.conv_float = None

        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        top.title("进制转换")
        top.configure(bg=BG)
        top.minsize(_dp(600), _dp(0))
        top.resizable(True, False)
        try:
            top.iconbitmap(default=self._asset(ICON_NAME))
        except Exception:
            pass

        def card(title):
            c = tk.Frame(top, bg=PANEL)
            c.pack(fill="x", padx=9, pady=(8, 0))
            tk.Label(c, text=title, bg=PANEL, fg=TEXT, font=TITLE_FONT,
                     anchor="w").pack(fill="x", padx=10, pady=(5, 3))
            return c

        def row_of(c):
            r = tk.Frame(c, bg=PANEL)
            r.pack(fill="x", padx=10, pady=(0, 4))
            return r

        def tag(parent, text):
            lab = tk.Label(parent, text=text, bg=PANEL, fg=SUBTEXT, font=SMALL,
                           width=7, anchor="w")
            lab.pack(side="left")
            return lab

        def out_row(grid, i, name, var, lw=7):
            """只读结果行：标签 + 值 + 复制"""
            tk.Label(grid, text=name, bg=PANEL, fg=SUBTEXT, font=SMALL, width=lw,
                     anchor="w").grid(row=i, column=0, sticky="w")
            ttk.Entry(grid, textvariable=var, font=("Consolas", 10),
                      state="readonly").grid(row=i, column=1, sticky="ew",
                                             padx=(0, 6))
            ttk.Button(grid, text="复制", width=4,
                       command=lambda vv=var: self._conv_copy(vv.get())).grid(
                row=i, column=2)

        # ---- 1. 进制互转：填一个数，二 / 八 / 十 / 十六一起给 ----
        c1 = card("进制互转")
        r1 = row_of(c1)
        tag(r1, "数值")
        src_var = tk.StringVar(value="255")
        src = ttk.Entry(r1, textvariable=src_var, width=28, font=("Consolas", 10))
        src.pack(side="left", padx=(4, 8))
        base_var = tk.StringVar(value="十进制")
        base_cb = ttk.Combobox(r1, textvariable=base_var, width=7, state="readonly",
                               values=("十进制", "十六进制", "二进制", "八进制"),
                               font=SMALL)
        base_cb.pack(side="left")

        g1 = tk.Frame(c1, bg=PANEL)
        g1.pack(fill="x", padx=10, pady=(0, 2))
        g1.columnconfigure(1, weight=1)
        outs = {}
        for i, key, name in ((0, "dec", "十进制"), (1, "hex", "十六进制"),
                             (2, "bin", "二进制"), (3, "oct", "八进制")):
            outs[key] = tk.StringVar()
            out_row(g1, i, name, outs[key])
        note1 = tk.Label(c1, text="", bg=PANEL, fg=SUBTEXT, font=TINY, anchor="w")
        note1.pack(fill="x", padx=10, pady=(2, 5))

        def conv_upd(*_a):
            for v in outs.values():
                v.set("")
            try:
                n = self._conv_int(src_var.get(), self.CONV_BASE.get(base_var.get(), 10))
            except ValueError as ex:
                note1.configure(text=str(ex), fg=ERR)
                return
            note1.configure(text="改数值或换进制都实时算；可带 0x / 0b / 0o 前缀，负数也行",
                            fg=SUBTEXT)
            m = -n if n < 0 else n
            sign = "-" if n < 0 else ""
            outs["dec"].set(str(n))
            outs["hex"].set(sign + format(m, "X"))
            outs["bin"].set(sign + format(m, "b"))
            outs["oct"].set(sign + format(m, "o"))

        src.bind("<KeyRelease>", conv_upd)
        base_cb.bind("<<ComboboxSelected>>", conv_upd)
        conv_upd()

        # ---- 2. 十六进制 ↔ 浮点数：原地互转，结果直接写进另一个框 ----
        c2 = card("十六进制 ↔ 浮点数")
        r2 = row_of(c2)
        tag(r2, "十六进制")
        hex_var = tk.StringVar(value="41 48 00 00")
        ttk.Entry(r2, textvariable=hex_var, width=24,
                  font=("Consolas", 10)).pack(side="left", padx=(4, 8))
        prec_var = tk.StringVar(value="单精度")
        ttk.Combobox(r2, textvariable=prec_var, width=6, state="readonly",
                     values=("单精度", "双精度"),
                     font=SMALL).pack(side="left", padx=(0, 6))
        ord_var = tk.StringVar(value="大端")
        ttk.Combobox(r2, textvariable=ord_var, width=5, state="readonly",
                     values=("大端", "小端"), font=SMALL).pack(side="left")
        ttk.Button(r2, text="转成浮点数", width=11,
                   command=lambda: hex2flt()).pack(side="left", padx=(8, 0))

        r3 = row_of(c2)
        tag(r3, "浮点数")
        flt_var = tk.StringVar(value="12.5")
        ttk.Entry(r3, textvariable=flt_var, width=24,
                  font=("Consolas", 10)).pack(side="left", padx=(4, 8))
        ttk.Button(r3, text="转成十六进制", width=12,
                   command=lambda: flt2hex()).pack(side="left")

        note2 = tk.Label(c2, text="", bg=PANEL, fg=SUBTEXT, font=TINY, anchor="w")
        note2.pack(fill="x", padx=10, pady=(2, 5))

        def _need_bytes():
            return 4 if prec_var.get() == "单精度" else 8

        def _fmt_float(x, sig):
            if x != x:
                return "NaN"
            if x in (float("inf"), float("-inf")):
                return "∞" if x > 0 else "-∞"
            return ("%." + str(sig) + "g") % x

        def hex2flt():
            """把十六进制框里的字节按精度 / 字节序解成浮点，直接写进浮点数框"""
            try:
                data = self._conv_hex_bytes(hex_var.get())
            except ValueError as ex:
                note2.configure(text=str(ex), fg=ERR)
                return
            need = _need_bytes()
            if len(data) != need:
                note2.configure(text="%s要 %d 字节，现在填了 %d 字节"
                                % (prec_var.get(), need, len(data)), fg=ERR)
                return
            g = data[::-1] if ord_var.get() == "小端" else data
            x = struct.unpack(">f" if need == 4 else ">d", g)[0]
            flt_var.set(_fmt_float(x, 7 if need == 4 else 15))
            note2.configure(text="%d 字节 · %s · %s → 结果已写进下面的浮点数框"
                            % (need, prec_var.get(), ord_var.get()), fg=SUBTEXT)

        def flt2hex():
            """把浮点数框里的数按精度 / 字节序排成字节，直接写进十六进制框"""
            try:
                x = float(str(flt_var.get()).strip())
            except Exception:
                note2.configure(text="浮点数填错了：%s" % str(flt_var.get()).strip(),
                                fg=ERR)
                return
            need = _need_bytes()
            try:
                b = struct.pack(">f" if need == 4 else ">d", x)
            except (OverflowError, ValueError):
                note2.configure(text="这个数单精度装不下，精度换成「双精度」再试", fg=ERR)
                return
            hex_var.set(" ".join("%02X" % c for c in (b[::-1] if ord_var.get() == "小端" else b)))
            note2.configure(text="%s · %s → 结果已写进上面的十六进制框（%d 字节）"
                            % (prec_var.get(), ord_var.get(), need), fg=SUBTEXT)

        # ---- 3. 进制 ↔ ASCII：两边原地互转，进制下拉管「数值」框怎么写 ----
        c3 = card("进制 ↔ ASCII")
        r5 = row_of(c3)
        tag(r5, "数值")
        a_in = tk.StringVar(value="48 65 6C 6C 6F")
        ttk.Entry(r5, textvariable=a_in, font=("Consolas", 10),
                  width=26).pack(side="left", padx=(4, 8))
        a_base = tk.StringVar(value="十六进制")
        ttk.Combobox(r5, textvariable=a_base, width=7, state="readonly",
                     values=("十六进制", "十进制", "二进制", "八进制"),
                     font=SMALL).pack(side="left")
        ttk.Button(r5, text="转 ASCII", width=9,
                   command=lambda: num2ascii()).pack(side="left", padx=(8, 0))

        r6 = row_of(c3)
        tag(r6, "文本")
        a_txt = tk.StringVar(value="Hello")
        ttk.Entry(r6, textvariable=a_txt, font=("Consolas", 10)).pack(
            side="left", fill="x", expand=True, padx=(4, 6))
        ttk.Button(r6, text="转成进制", width=10,
                   command=lambda: txt2num()).pack(side="left")

        note3 = tk.Label(c3, text="", bg=PANEL, fg=SUBTEXT, font=TINY, anchor="w")
        note3.pack(fill="x", padx=10, pady=(2, 5))

        def _disp_byte(b, base):
            """一个字节按进制怎么写：十六进制两位、二进制八位补齐、八进制三位"""
            if base == 16:
                return "%02X" % b
            if base == 8:
                return "%03o" % b
            if base == 2:
                return "%08d" % int(bin(b)[2:])
            return "%d" % b

        def _read_bytes():
            """按选中的进制把「数值」框读成字节：一个总数字、或每字节空格 / 逗号分开都认"""
            base = self.CONV_BASE.get(a_base.get(), 16)
            text = (a_in.get() or "").strip()
            if base == 16:
                return self._conv_hex_bytes(text)      # 按字节对读，奇数位会提示
            toks = [t for t in re.split(r"[\s,，]+", text) if t]
            if not toks:
                raise ValueError("先填一个数值")
            vals = []
            for t in toks:
                n = self._conv_int(t, base)
                if n < 0:
                    raise ValueError("负数没有 ASCII 码，先填正数")
                if n > 255:
                    if len(toks) == 1:                 # 一个总数字：整段按大端拆字节
                        return n.to_bytes(max(1, (n.bit_length() + 7) // 8), "big")
                    raise ValueError("「%s」超过一个字节（最大 255）" % t)
                vals.append(n)
            return bytes(vals)

        def num2ascii():
            """数值框 → 文本框"""
            try:
                raw = _read_bytes()
            except ValueError as ex:
                note3.configure(text=str(ex), fg=ERR)
                return
            a_txt.set("".join(chr(b) if 32 <= b < 127 else "[%02X]" % b for b in raw))
            note3.configure(text="%d 字节 → 已写进下面的文本框（控制字符写成 [0D] 这样）"
                            % len(raw), fg=SUBTEXT)

        def txt2num():
            """文本框 → 数值框，按上面选的进制写（十 / 十六 / 二 / 八都行）"""
            s = a_txt.get()
            if not s:
                note3.configure(text="先填要转的文本", fg=ERR)
                return
            base = self.CONV_BASE.get(a_base.get(), 16)
            raw = s.encode("utf-8", "replace")
            a_in.set(" ".join(_disp_byte(b, base) for b in raw))
            note3.configure(text="按 UTF-8 编码 %d 字节 → 已写进上面的数值框（%s）"
                            % (len(raw), a_base.get()), fg=SUBTEXT)

        note3.configure(text="「转 ASCII」把数值写进文本框；「转成进制」把文本按上面选的进制写进数值框",
                        fg=SUBTEXT)
        note2.configure(text="算出来直接写进另一个框；精度 / 字节序按上面的下拉框",
                        fg=SUBTEXT)
        tk.Label(top, text="「复制」把结果放进剪贴板；十六进制可带空格，如 41 48 00 00",
                 bg=BG, fg=SUBTEXT, font=TINY).pack(anchor="w", padx=12, pady=(5, 8))

        self.conv_float = {"win": top, "src": src_var, "outs": outs, "base": base_var,
                           "hex": hex_var, "flt": flt_var, "prec": prec_var,
                           "ord": ord_var, "a_in": a_in, "a_base": a_base,
                           "a_txt": a_txt}
        top.protocol("WM_DELETE_WINDOW", self._close_conv)
        self._top_show(top)
        return top

    def _close_conv(self):
        f = getattr(self, "conv_float", None)
        self.conv_float = None
        if f:
            try:
                f["win"].destroy()
            except Exception:
                pass

    def _alarm_float(self):
        """报警：整表弹成悬浮窗，右上角带「关掉响声」"""
        def _extra(top):
            b = ttk.Button(top, text="静音·去红", width=11,
                           command=self._alarm_toggle_mute)
            b.pack(side="right", padx=8, pady=4)

            def _sync():
                try:
                    b.configure(text="恢复·标红" if getattr(self, "_alarm_muted", False)
                                else "静音·去红")
                    top.after(400, _sync)
                except Exception:
                    pass
            _sync()
        return self._mirror_make("alarm", "报警", self.alarm_tree, extra=_extra,
                                 size="660x340", panel="alarm")

    # ---------- 报警：数据项超出上下限就变红 + 响铃 ----------
    def _build_tab_alarm(self):
        tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(tab, text="报警")
        self.tab_alarm = tab

        bar = tk.Frame(tab, bg=PANEL)
        bar.pack(side="top", fill="x")
        brow = tk.Frame(bar, bg=PANEL)
        brow.pack(fill="x", padx=PAD, pady=(6, 6))
        ttk.Button(brow, text="添加", width=6,
                   command=lambda: self._alarm_item_dialog(None)).pack(side="left")
        ttk.Button(brow, text="修改", width=6,
                   command=self._alarm_edit_selected).pack(side="left", padx=(6, 0))
        ttk.Button(brow, text="删除", width=6,
                   command=self._alarm_del_selected).pack(side="left", padx=(6, 0))
        ttk.Button(brow, text="弹出悬浮窗", width=10,
                   command=self._alarm_float).pack(side="left", padx=(6, 0))

        self._alarm_sound_on = True
        self.alarm_sound = tk.BooleanVar(master=self.root, value=True)
        ckbutton(brow, text="超限响铃", variable=self.alarm_sound,
                 command=self._alarm_sound_toggle).pack(side="left", padx=(16, 0))
        self.alarm_mute_btn = ttk.Button(brow, text="静音·去红", width=11,
                                        command=self._alarm_toggle_mute)
        self.alarm_mute_btn.pack(side="left", padx=(8, 0))

        self.alarm_state = tk.Label(brow, text="无报警", bg=PANEL, fg=SUBTEXT,
                                    font=SMALL)
        self.alarm_state.pack(side="right")

        tk.Frame(tab, bg=BORDER, height=1).pack(side="top", fill="x")
        holder = self._panel_slot(tab, "alarm", fill="both", expand=True,
                                  padx=9, pady=(9, 2))
        cols = ("state", "proto", "name", "val", "lo", "hi")
        tree = ttk.Treeview(holder, columns=cols, show="headings", height=12,
                            selectmode="browse")
        for c, t, w, a, st in (("state", "状态", 88, "center", False),
                               ("proto", "协议", 120, "center", False),
                               ("name", "数据项", 130, "w", True),
                               ("val", "当前值", 82, "center", False),
                               ("lo", "下限", 76, "center", False),
                               ("hi", "上限", 76, "center", False)):
            tree.heading(c, text=t, anchor=a)
            tree.column(c, width=w, anchor=a, stretch=st, minwidth=64)
        sb = ttk.Scrollbar(holder, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        tree.tag_configure("odd", background=ZEBRA)
        tree.tag_configure("bad", foreground=ERR)
        tree.tag_configure("bad_odd", foreground=ERR, background=ZEBRA)
        tree.bind("<Double-1>", lambda e: self._alarm_edit_selected())
        self.alarm_tree = tree
        self.alarm_empty = _ui_empty(holder, "还没有报警项：点「添加」选数据项，填下限 / 上限")

        tk.Label(tab, text="到上下限即报警：变红 + 响铃；「静音·去红」把响声和红字一起收掉",
                 bg=BG, fg=SUBTEXT, font=SMALL).pack(anchor="w", padx=11, pady=(0, 8))
        self._refresh_alarm_table()

    @staticmethod
    def _fmt_limit(v):
        if v is None:
            return "—"
        try:
            return "%g" % float(v)
        except Exception:
            return str(v)

    def _alarm_tags(self, bad, i):
        """超限的行走红色，没超就维持原来的斑马纹；点了「静音·去红」就连红字一起收掉"""
        if bad and not getattr(self, "_alarm_muted", False):
            return ("bad_odd",) if i % 2 else ("bad",)
        return ("odd",) if i % 2 else ()

    def _alarm_verdict(self, rule, text):
        """一条规则判一个值 → (是否超限, 说明)"""
        try:
            x = float(str(text).strip())
        except Exception:
            return False, "无数据"
        lo, hi = rule.get("lo"), rule.get("hi")
        if lo is not None and x <= lo:      # 等于设定值就算超限（边界含在报警侧）
            return True, "超下限"
        if hi is not None and x >= hi:
            return True, "超上限"
        return False, "正常"

    def _alarm_rules(self, src):
        """这一路配了报警的数据项：名称 -> [规则]"""
        out = {}
        for a in self.alarms:
            if a.get("src") == src:
                out.setdefault(a.get("name"), []).append(a)
        return out

    def _parse_sel_style(self, tr):
        """选中的行如果是超限（红字）行，选中态也别变白：切到红色选中样式"""
        bad = False
        try:
            for iid in tr.selection():
                tg = tr.item(iid, "tags") or ()
                if "bad" in tg or "bad_odd" in tg:
                    bad = True
                    break
        except Exception:
            return
        want = "Alarm.Treeview" if bad else "Treeview"
        if getattr(tr, "_sel_style", "Treeview") != want:
            tr._sel_style = want
            try:
                tr.configure(style=want)
            except Exception:
                pass

    def _alarm_rows_now(self, iid, tags, value=None):
        """主表 / 悬浮窗同一行一起上色（顺手把最新值写上，别让红色的行还挂着旧数字）"""
        ft = (getattr(self, "parse_float", None) or {}).get("tree")
        for tr in (getattr(self, "parse_tree", None), ft):
            if tr is None:
                continue
            try:
                if not tr.exists(iid):
                    continue
                if value is None:
                    tr.item(iid, tags=tags)
                    continue
                cur = list(tr.item(iid, "values"))
                if len(cur) >= 5:
                    cur[4] = value
                    tr.item(iid, values=tuple(cur), tags=tags)
                else:
                    tr.item(iid, tags=tags)
            except Exception:
                pass
            self._parse_sel_style(tr)

    def _alarm_eval(self, src):
        """新数据到了：判这一路的报警，超限的行变红，并统计超限个数（给响铃线程用）"""
        rules = self._alarm_rules(src)
        if not rules:
            return
        ch = self.chans[src]
        names, vals = ch["names"], ch["vals"]
        for i, nm in enumerate(names):
            rs = rules.get(nm)
            if not rs:
                continue
            v = vals[i] if i < len(vals) else "—"
            bad = any(self._alarm_verdict(r, v)[0] for r in rs)
            iid = "%s%d" % (IID_PREFIX[src], i)
            if self._alarm_prev.get((src, i)) == bad:
                if bad:                        # 还超着：把实际判定的值写上，别让红行挂着旧数字
                    self._alarm_rows_now(iid, self._alarm_tags(True, i), v)
                continue                       # 状态没变，不重复设标签
            self._alarm_prev[(src, i)] = bad
            self._alarm_rows_now(iid, self._alarm_tags(bad, i), v)
        self._alarm_count()

    def _alarm_count(self):
        """数一下现在有几项超限（只算还在表里的项），再刷新状态与按钮文字"""
        hot = 0
        for (src, i), bad in self._alarm_prev.items():
            if not bad:
                continue
            ch = self.chans.get(src) or {}
            if i < len(ch.get("names") or []):
                hot += 1
        self._alarm_hot = hot
        self._alarm_refresh_state()
        self._alarm_table_sync()

    def _alarm_table_sync(self):
        """只改报警表的「状态」列（不重排行），数据一跳状态就跟着变"""
        tree = getattr(self, "alarm_tree", None)
        if tree is None:
            return
        try:
            for k, a in enumerate(self.alarms):
                iid = "al%d" % k
                if not tree.exists(iid):
                    continue
                ch = self.chans.get(a.get("src")) or {}
                names = ch.get("names") or []
                if a.get("name") not in names:
                    txt, bad, v = "数据项不在表里", False, "—"
                else:
                    i = names.index(a.get("name"))
                    v = ch["vals"][i] if i < len(ch["vals"]) else "—"
                    bad, txt = self._alarm_verdict(a, v)
                cur = list(tree.item(iid, "values"))
                if len(cur) >= 6 and (cur[0] != txt or str(cur[3]) != str(v)):
                    cur[0], cur[3] = txt, v
                    tree.item(iid, values=cur, tags=self._alarm_tags(bad, k))
        except Exception:
            pass

    def _alarm_refresh_state(self):
        lab = getattr(self, "alarm_state", None)
        if lab is None:
            return
        n = getattr(self, "_alarm_hot", 0)
        if n <= 0:
            txt, fg = "无报警", SUBTEXT
        elif self._alarm_muted:
            txt, fg = "%d 项超限 · 已静音（不标红）" % n, WARN
        elif not self._alarm_sound_on:
            txt, fg = "%d 项超限 · 响铃已关" % n, WARN
        else:
            txt, fg = "%d 项超限 · 响铃中" % n, ERR
        try:
            lab.configure(text=txt, fg=fg)
            btn = getattr(self, "alarm_mute_btn", None)
            if btn is not None:
                btn.configure(text="恢复·标红" if self._alarm_muted else "静音·去红")
        except Exception:
            pass

    def _alarm_sound_toggle(self):
        try:
            self._alarm_sound_on = bool(self.alarm_sound.get())
        except Exception:
            pass
        self._alarm_refresh_state()

    def _alarm_toggle_mute(self):
        """一键静音 / 恢复：静音时连红字一起收掉，恢复时重新标红（报警本身照旧在判）"""
        self._alarm_muted = not self._alarm_muted
        self._alarm_repaint()
        self._alarm_refresh_state()

    def _alarm_beep_worker(self):
        """独立线程：有超限、没静音就每秒「滴」一声（Beep 会阻塞，不能放主线程）"""
        while not self._alarm_stop.is_set():
            try:
                if (self._alarm_hot > 0 and self._alarm_sound_on
                        and not self._alarm_muted):
                    winsound.Beep(1700, 140)
            except Exception:
                pass
            self._alarm_stop.wait(0.8)

    def _alarm_repaint(self):
        """整表重来（改名单、切页面、改规则后）：清掉旧标签再按当前值重新上色"""
        self._alarm_prev.clear()
        for src in CHAN_KEYS:
            self._alarm_eval(src)
        self._alarm_count()
        self._refresh_alarm_table()

    def _refresh_alarm_table(self):
        tree = getattr(self, "alarm_tree", None)
        if tree is None:
            return
        try:
            tree.delete(*tree.get_children())
            for k, a in enumerate(self.alarms):
                src, nm = a.get("src"), a.get("name")
                ch = self.chans.get(src) or {}
                names = ch.get("names") or []
                has = nm in names
                txt, v = "数据项不在表里", "—"
                if has:
                    i = names.index(nm)
                    v = ch["vals"][i] if i < len(ch["vals"]) else "—"
                    txt = self._alarm_verdict(a, v)[1]
                bad = txt in ("超上限", "超下限")
                tree.insert("", "end", iid="al%d" % k,
                            values=(txt, CHAN_PICK.get(src, src or ""), nm, v,
                                    self._fmt_limit(a.get("lo")),
                                    self._fmt_limit(a.get("hi"))),
                            tags=self._alarm_tags(bad, k))
            _ui_empty_sync(tree, getattr(self, "alarm_empty", None))
        except Exception:
            pass

    def _alarm_sel(self):
        tree = getattr(self, "alarm_tree", None)
        sel = tree.selection() if tree is not None else ()
        if not sel:
            return None
        try:
            k = int(str(sel[0])[2:])
        except Exception:
            return None
        return k if 0 <= k < len(self.alarms) else None

    def _alarm_edit_selected(self):
        k = self._alarm_sel()
        if k is None:
            self._warn_box("先选一条", "在报警表里点一条，再点「修改」。")
            return
        self._alarm_item_dialog(k)

    def _alarm_del_selected(self):
        k = self._alarm_sel()
        if k is None:
            self._warn_box("先选一条", "在报警表里点一条，再点「删除」。")
            return
        del self.alarms[k]
        self._alarm_repaint()
        self._save_config()

    def _alarm_item_dialog(self, index=None):
        """添加 / 修改一条报警：选数据项 + 下限 + 上限（留空 = 这一侧不限）"""
        it = {"src": "", "name": "", "lo": None, "hi": None}
        if index is not None and 0 <= index < len(self.alarms):
            it.update(self.alarms[index])

        labels, opts = [], []
        for x in self.view:                 # 解析结果现在是五路合成一张表，报警项也全列
            u = (" (%s)" % x["unit"]) if x.get("unit") else ""
            labels.append("%s · %s%s" % (CHAN_PICK.get(x["src"], x["src"]),
                                         x["name"], u))
            opts.append((x["src"], x["name"]))
        if not labels and it["name"]:
            labels.append("%s · %s" % (CHAN_PICK.get(it["src"], it["src"]), it["name"]))
            opts.append((it["src"], it["name"]))

        cur = ""
        if it["name"]:
            want = "%s · %s" % (CHAN_PICK.get(it["src"], it["src"]), it["name"])
            hit = [l for l in labels if l == want or l.startswith(want + " ")]
            cur = hit[0] if hit else want
        if not cur and labels:
            cur = labels[0]
        if cur and cur not in labels:
            labels.insert(0, cur)
            opts.insert(0, (it["src"], it["name"]))

        win = tk.Toplevel(self.root)
        win.withdraw()
        self._style_toplevel(win)
        win.title("修改报警 %d" % (index + 1) if index is not None else "添加报警")
        win.configure(bg=BG)
        win.transient(self.root)
        win.resizable(False, False)
        try:
            win.iconbitmap(default=self._asset(ICON_NAME))
        except Exception:
            pass

        pad = tk.Frame(win, bg=PANEL)
        pad.pack(fill="both", expand=True, padx=10, pady=8)
        item_var = tk.StringVar(value=cur)
        lo_var = tk.StringVar(value="" if it["lo"] is None else ("%g" % it["lo"]))
        hi_var = tk.StringVar(value="" if it["hi"] is None else ("%g" % it["hi"]))

        tk.Label(pad, text="数据项", bg=PANEL, fg=SUBTEXT,
                 font=TINY).grid(row=0, column=0, columnspan=4, sticky="w")
        box = ttk.Combobox(pad, textvariable=item_var, width=28, font=SMALL,
                           state="readonly", values=tuple(labels))
        box.grid(row=1, column=0, columnspan=4, sticky="we", pady=(2, 0))

        tk.Label(pad, text="下限", bg=PANEL, fg=SUBTEXT, font=TINY).grid(
            row=2, column=0, sticky="w", pady=(8, 0))
        tk.Label(pad, text="上限", bg=PANEL, fg=SUBTEXT, font=TINY).grid(
            row=2, column=1, sticky="w", padx=(8, 0), pady=(8, 0))
        now_lbl = tk.Label(pad, text="", bg=PANEL, fg=ACCENT2, font=TINY)
        now_lbl.grid(row=2, column=2, columnspan=2, sticky="w", padx=(10, 0),
                     pady=(8, 0))

        def _sync_now(*_a):
            lbl = item_var.get()
            if lbl not in labels:
                now_lbl.configure(text="")
                return
            src, nm = opts[labels.index(lbl)]
            ch = self.chans.get(src) or {}
            names = ch.get("names") or []
            v = "—"
            if nm in names:
                i = names.index(nm)
                if i < len(ch.get("vals") or []):
                    v = ch["vals"][i]
            now_lbl.configure(text="当前值：%s" % v)

        box.bind("<<ComboboxSelected>>", _sync_now)
        _sync_now()
        ttk.Entry(pad, textvariable=lo_var, width=8, font=MONO,
                  justify="center").grid(row=3, column=0, sticky="w", pady=(2, 0))
        ttk.Entry(pad, textvariable=hi_var, width=8, font=MONO,
                  justify="center").grid(row=3, column=1, sticky="w", padx=(8, 0),
                                         pady=(2, 0))
        tk.Label(pad, text="留空 = 这一侧不限", bg=PANEL,
                 fg=SUBTEXT, font=TINY).grid(row=3, column=2, columnspan=2, sticky="w",
                                             padx=(10, 0))

        msg = tk.Label(pad, text="", bg=PANEL, fg=ERR, font=TINY, anchor="w",
                       wraplength=_dp(300), justify="left")
        msg.grid(row=4, column=0, columnspan=4, sticky="w", pady=(6, 0))
        if not labels:      # 这一页还没数据项：下拉就是空的，只在框里提一句，不弹窗
            msg.configure(text="这一页还没有数据项，先收报文 / 轮询", fg=SUBTEXT)

        def ok(*_a):
            lbl = item_var.get()
            if lbl not in labels:
                msg.configure(text="先选一个数据项")
                return
            k = labels.index(lbl)
            src, nm = opts[k]
            raw_lo, raw_hi = lo_var.get().strip(), hi_var.get().strip()
            if not raw_lo and not raw_hi:
                msg.configure(text="下限 / 上限 至少填一个")
                return
            try:
                lo = float(raw_lo) if raw_lo else None
                hi = float(raw_hi) if raw_hi else None
            except Exception:
                msg.configure(text="下限 / 上限要填数字")
                return
            if lo is not None and hi is not None and lo >= hi:
                msg.configure(text="下限要小于上限")
                return
            for i2, x in enumerate(self.alarms):
                if index is not None and i2 == index:
                    continue
                if x.get("src") == src and x.get("name") == nm:
                    self._warn_box("这项已经有了",
                                   "第 %d 条就是「%s」，双击它改上下限就行，不用再加一条。"
                                   % (i2 + 1, nm), parent=win)
                    return
            rule = {"src": src, "name": nm, "lo": lo, "hi": hi}
            if index is None:
                self.alarms.append(rule)
            else:
                self.alarms[index] = rule
            win.destroy()
            self._alarm_repaint()
            self._save_config()

        brow = tk.Frame(pad, bg=PANEL)
        brow.grid(row=5, column=0, columnspan=4, sticky="e", pady=(8, 0))
        ttk.Button(brow, text="取消", width=6, command=win.destroy).pack(side="right")
        ttk.Button(brow, text="确定", width=6, command=ok).pack(side="right", padx=(0, 6))
        win.bind("<Return>", ok)
        win.bind("<Escape>", lambda e: win.destroy())
        win.update_idletasks()
        try:
            x = self.root.winfo_rootx() + 140
            y = self.root.winfo_rooty() + 110
            win.geometry("+%d+%d" % (x, y))
        except Exception:
            pass
        self._top_show(win)
        box.focus_set()

    # ---------- 数据定义（一帧多项数据） ----------
    def _build_tab_defs(self):
        tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(tab, text=" 数据定义 ")
        self.tab_defs = tab
        defbar = tk.Frame(tab, bg=BG)
        defbar.pack(fill="x", padx=8, pady=(6, 4))
        ttk.Button(defbar, text="弹出悬浮窗", width=10,
                   command=self._defs_float).pack(side="right")
        self.def_intro = tk.Label(
            defbar, text="起始字节从数据域开头算；长度 0 = 到末尾；刷新 ms 0 = 跟整表",
            bg=BG, fg=SUBTEXT, font=SMALL, wraplength=_dp(620), justify="left")
        self.def_intro.pack(side="left")

        holder = self._panel_slot(tab, "defs", fill="both", expand=True, padx=8)
        cols = ("idx", "name", "unit", "off", "len", "kind", "scale", "bias", "ref")
        self.def_tree = ttk.Treeview(holder, columns=cols, show="headings",
                                     height=8, selectmode="browse")
        for c, t, w, a, sst in (("idx", "#", 34, "center", False), ("name", "名称", 100, "w", True),
                                ("unit", "单位", 62, "center", False),
                                ("off", "起始字节", 72, "center", False),
                                ("len", "长度", 50, "center", False),
                                ("kind", "类型", 88, "center", False),
                                ("scale", "系数", 56, "center", False),
                                ("bias", "偏移", 56, "center", False),
                                ("ref", "刷新 ms", 84, "center", False)):
            self.def_tree.heading(c, text=t, anchor=a)
            self.def_tree.column(c, width=w, anchor=a, stretch=sst)
        sb = ttk.Scrollbar(holder, orient="vertical", command=self.def_tree.yview)
        self.def_tree.configure(yscrollcommand=sb.set)
        self.def_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.def_tree.bind("<Double-1>", self._def_load_selected)

        self.d_name = tk.StringVar(value="")
        self.d_unit = tk.StringVar(value="")
        self.d_off = tk.StringVar(value="0")
        self.d_len = tk.StringVar(value="0")
        self.d_kind = tk.StringVar(value=up.KINDS["auto"])
        self.d_scale = tk.StringVar(value="1")
        self.d_bias = tk.StringVar(value="0")
        self.d_refresh = tk.StringVar(value="0")
        self._def_editor_build(tab)

        self.def_hint = tk.Label(tab, text="", bg=BG, fg=SUBTEXT, font=SMALL,
                                 wraplength=_dp(740), justify="left")
        self.def_hint.pack(anchor="w", padx=8, pady=(0, 8))

    def _def_editor_build(self, parent, tight=False):
        """名称/单位/起始… 那一排输入框 + 一排按钮；主页面与悬浮窗共用 self.d_* 变量"""
        edit = tk.Frame(parent, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        edit.pack(fill="x", padx=(0 if tight else 8), pady=(6, 4))

        row = tk.Frame(edit, bg=PANEL)
        row.pack(fill="x", padx=8, pady=(6, 2))
        tk.Label(row, text="名称", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(row, textvariable=self.d_name, width=9, font=SMALL).pack(side="left", padx=(4, 10))
        tk.Label(row, text="单位", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(row, textvariable=self.d_unit, width=6, font=SMALL).pack(side="left", padx=(4, 10))
        tk.Label(row, text="起始", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(row, textvariable=self.d_off, width=4, font=MONO,
                  justify="center").pack(side="left", padx=(4, 10))
        tk.Label(row, text="长度", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(row, textvariable=self.d_len, width=4, font=MONO,
                  justify="center").pack(side="left", padx=(4, 10))
        tk.Label(row, text="类型", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Combobox(row, textvariable=self.d_kind, width=10, state="readonly",
                     values=list(up.KINDS.values())).pack(side="left", padx=(4, 10))
        tk.Label(row, text="系数", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(row, textvariable=self.d_scale, width=5, font=MONO,
                  justify="center").pack(side="left", padx=(4, 10))
        tk.Label(row, text="偏移", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(row, textvariable=self.d_bias, width=5, font=MONO,
                  justify="center").pack(side="left", padx=(4, 10))
        tk.Label(row, text="刷新ms", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(row, textvariable=self.d_refresh, width=5, font=MONO,
                  justify="center").pack(side="left", padx=(4, 0))

        btns = tk.Frame(edit, bg=PANEL)
        btns.pack(fill="x", padx=8, pady=(2, 5))
        ttk.Button(btns, text="添加", width=7, style="Accent.TButton",
                   command=self._def_add).pack(side="left")
        ttk.Button(btns, text="更新选中", width=9, command=self._def_update).pack(side="left", padx=6)
        ttk.Button(btns, text="删除选中", width=9, command=self._def_delete).pack(side="left")
        ttk.Button(btns, text="上移", width=6, command=lambda: self._def_move(-1)).pack(side="left", padx=(6, 0))
        ttk.Button(btns, text="下移", width=6, command=lambda: self._def_move(1)).pack(side="left", padx=6)
        ttk.Button(btns, text="清空", width=6, command=self._def_clear).pack(side="left")
        ttk.Button(btns, text="载入示例", width=8, command=self._def_example).pack(side="right")
        return edit

    # ==================== 仪表板（自定义数据仪表） ====================
    def _build_tab_dash(self):
        tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(tab, text=" 仪表板 ")
        self.tab_dash = tab

        bar = tk.Frame(tab, bg=BG)
        bar.pack(fill="x", padx=8, pady=(8, 2))
        self.dash_btn_add = ttk.Button(bar, text="添加仪表", width=9, style="Accent.TButton",
                                       command=lambda: self._dash_dialog(None))
        self.dash_btn_add.pack(side="left")
        # 主操作（加仪表）和「针对选中块」的操作之间拉一条竖线，别混成一排
        tk.Frame(bar, bg=BORDER, width=1, height=20).pack(side="left", fill="y",
                                                          padx=10, pady=1)
        self.dash_btn_edit = ttk.Button(bar, text="修改选中", width=9,
                                        command=lambda: self._dash_dialog(self._dash_sel))
        self.dash_btn_edit.pack(side="left")
        self.dash_btn_float = ttk.Button(bar, text="悬浮选中", width=9,
                                         command=self._dash_float_selected)
        self.dash_btn_float.pack(side="left", padx=(6, 0))
        self.dash_btn_del = ttk.Button(bar, text="删除选中", width=9, command=self._dash_del)
        self.dash_btn_del.pack(side="left", padx=(6, 0))
        self.dash_btn_clear = ttk.Button(bar, text="清空", width=6, command=self._dash_clear)
        self.dash_btn_clear.pack(side="left", padx=(6, 0))
        self._dash_tool_state()

        self.dash_hint = tk.Label(tab, text="", bg=BG, fg=SUBTEXT, font=SMALL, anchor="w")
        self.dash_hint.pack(fill="x", padx=10, pady=(0, 4))

        wrap = tk.Frame(tab, bg=BG)
        wrap.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.dash_canvas = tk.Canvas(wrap, bg=PANEL, highlightthickness=0, bd=0)
        self.dash_canvas.pack(side="left", fill="both", expand=True)
        # 仪表摆满一屏后要能看出「下面还有」：给画布配一根竖滚动条（滚轮也照样能用）
        self.dash_vsb = ttk.Scrollbar(wrap, orient="vertical",
                                      command=self.dash_canvas.yview)
        self.dash_vsb.pack(side="right", fill="y")
        self.dash_canvas.configure(yscrollcommand=self._dash_vsb_sync)
        self.dash_canvas.bind("<Configure>", lambda e: self._dash_draw_soon())
        self.dash_canvas.bind("<Button-1>", self._dash_click)
        self.dash_canvas.bind("<Double-1>", self._dash_dbl)
        self.dash_canvas.bind("<Button-3>", self._dash_rclick)
        self.dash_canvas.bind("<Motion>", self._dash_motion)
        self.dash_canvas.bind("<ButtonRelease-1>", self._dash_release)
        # 仪表多了会超出一屏，滚轮可以上下翻（滚一格 40 像素）
        for _w in (wrap, self.dash_canvas):
            _w.bind("<MouseWheel>", self._dash_wheel)
        self._dash_draw()
        self._dash_tick()

    def _dash_tool_state(self):
        """工具条跟着选中状态走：没选中就别让「修改 / 删除 / 悬浮」看着能点"""
        n = len(getattr(self, "dash_items", []) or [])
        sel = 0 <= getattr(self, "_dash_sel", -1) < n
        for name, ok in (("dash_btn_edit", sel), ("dash_btn_del", sel),
                         ("dash_btn_float", sel), ("dash_btn_clear", n > 0)):
            b = getattr(self, name, None)
            if b is None:
                continue
            try:
                b.state(["!disabled"] if ok else ["disabled"])
            except Exception:
                pass
        # 按钮跟着状态换字：选中那块已经弹在外面了，这颗按钮就是「收回」
        b = getattr(self, "dash_btn_float", None)
        if b is not None:
            fl = self._dash_float_of(self.dash_items[self._dash_sel]) if sel else None
            try:
                b.configure(text="收回" if fl else "悬浮选中")
            except Exception:
                pass

    def _dash_vsb_sync(self, first, last):
        """滚动条跟着画布走；一屏放得下就自动藏起来，别白占地方"""
        vsb = getattr(self, "dash_vsb", None)
        if vsb is None:
            return
        try:
            if float(first) <= 0.0 and float(last) >= 1.0:
                if vsb.winfo_ismapped():
                    vsb.pack_forget()
            elif not vsb.winfo_ismapped():
                vsb.pack(side="right", fill="y")
            vsb.set(first, last)
        except Exception:
            pass

    def _dash_wheel(self, event):
        """仪表板滚轮翻页（姿态模型那几块比较高，一屏放不下）"""
        c = getattr(self, "dash_canvas", None)
        if c is None:
            return
        step = -1 if getattr(event, "delta", 0) > 0 else 1
        try:
            c.yview_scroll(step * 2, "units")
        except Exception:
            pass

    def _dash_val(self, chan, idx):
        """从「解析结果」的缓存里取一项：(数值或 None, 原文字, 项名)"""
        ch = self.chans.get(chan) or {}
        vals = ch.get("vals") or []
        names = ch.get("names") or []
        txt = str(vals[idx]) if isinstance(idx, int) and 0 <= idx < len(vals) else "—"
        nm = names[idx] if isinstance(idx, int) and 0 <= idx < len(names) else ""
        try:
            num = float(txt.replace(",", "").strip())
        except Exception:
            num = None
        return num, txt, nm

    def _dash_unit(self, chan, idx):
        """单位不单独配置：一律取「解析结果」里那一项的单位"""
        ch = self.chans.get(chan) or {}
        units = ch.get("units") or []
        if isinstance(idx, int) and 0 <= idx < len(units):
            return str(units[idx] or "")
        return ""

    @staticmethod
    def _dash_num(v):
        """数值 → 好看一点的文字（最多 3 位小数）"""
        if v is None:
            return "—"
        t = ("%.3f" % v)
        if "." in t:
            t = t.rstrip("0").rstrip(".")
        return t or "0"

    def _dash_ratio(self, it, v, kmin="min", kmax="max", dlo=0.0, dhi=100.0):
        """值 → 0~1 的比例；姿态模型的三个轴各用自己的一组最小/最大"""
        try:
            lo = float(it.get(kmin, dlo))
            hi = float(it.get(kmax, dhi))
        except (TypeError, ValueError):
            lo, hi = dlo, dhi
        if hi <= lo:
            hi = lo + 1
        if v is None:
            return 0.0
        return max(0.0, min(1.0, (v - lo) / (hi - lo)))

    def _dash_draw_soon(self, delay=90):
        """拖动窗口改大小会连发几十个 Configure，攒一下再画：每来一个就全量重画会卡成幻灯片"""
        if getattr(self, "_closing", False):
            return
        job = getattr(self, "_dash_soon_job", None)
        if job:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        try:
            self._dash_soon_job = self.root.after(delay, self._dash_draw_after_resize)
        except Exception:
            self._dash_soon_job = None

    def _dash_draw_after_resize(self):
        self._dash_soon_job = None
        self._dash_draw()

    def _dash_draw(self):
        c = getattr(self, "dash_canvas", None)
        if c is None:
            return
        if getattr(self, "_closing", False):      # 正在关窗，别再往画布塞东西
            return
        job = getattr(self, "_dash_soon_job", None)
        if job:                                   # 已经要画了，把排队那次撤掉
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
            self._dash_soon_job = None
        try:
            yv = c.yview()
        except Exception:
            yv = (0.0, 1.0)
        c.delete("all")
        self._dash_pic_used = set()          # 抗锯齿贴图的「这一轮用到过」清单，超量时按它清理
        edits = getattr(self, "_dash_edits", None)
        if edits is not None:
            live = getattr(self, "_dash_edit_live", None)
            if live is not None:
                live[id(c)] = set()       # 本轮的输入框清单，重画前清空
        w = max(c.winfo_width(), 40)
        cols = max(1, (w - DASH_GAP) // (DASH_W + DASH_GAP))
        # 卡片跟着可用宽度伸展（最多 DASH_MAX_W），整排水平居中：
        # 宽屏上不再是一排小卡挤在左边、右边空一大片；窄屏退回 DASH_W 不挤压内容
        cw = min(DASH_MAX_W, max(DASH_W, (w - (cols + 1) * DASH_GAP) // cols))
        row_w = cols * cw + (cols - 1) * DASH_GAP
        x0 = max(DASH_GAP, (w - row_w) // 2)
        boxes = []
        used = set()
        bottom = 0
        for i, it in enumerate(self.dash_items):
            if self._dash_float_of(it) is not None:
                continue                      # 这块已经弹成悬浮窗，本体先不画
            sc, sr = self._dash_span(it, cols)
            pos = None
            for row in range(0, 400):
                for col in range(0, cols - sc + 1):
                    cells = [(row + dr, col + dc) for dr in range(sr) for dc in range(sc)]
                    if not any(cl in used for cl in cells):
                        pos = (row, col, cells)
                        break
                if pos:
                    break
            row, col, cells = pos or (0, 0, [(0, 0)])
            used.update(cells)
            x = x0 + col * (cw + DASH_GAP)
            y = DASH_GAP + row * (DASH_H + DASH_GAP)
            tw = sc * cw + (sc - 1) * DASH_GAP
            th = sr * DASH_H + (sr - 1) * DASH_GAP
            boxes.append((x, y, tw, th, i))
            self._dash_tile(c, x, y, it, i == self._dash_sel, tw, th)
            bottom = max(bottom, y + th)
        self._dash_boxes = boxes
        c.configure(scrollregion=(0, 0, w, max(bottom + DASH_GAP, c.winfo_height())))
        try:
            c.yview_moveto(yv[0])
        except Exception:
            pass
        if not self.dash_items:
            c.create_text(w // 2, 90,
                          text="还没有仪表：点左上「添加仪表」，选类型、通道和数据项",
                          fill=SUBTEXT, font=("Microsoft YaHei UI", 10))
        self._dash_edits_gc(c)
        self._dash_hint()
        self._dash_tool_state()

    @staticmethod
    def _dash_span(it, cols):
        """这块仪表占几格：全是 1 格（姿态模型也不再单独占 2×2，跟别的表一样大）"""
        return (1, 1)

    def _dash_hint(self):
        if not hasattr(self, "dash_hint"):
            return
        if not self.dash_items:
            self.dash_hint.configure(text="还没有仪表")
            return
        self.dash_hint.configure(text="共 %d 块" % len(self.dash_items))

    def _dash_tile(self, c, x, y, it, sel, w=None, h=None, room=0, frame=True):
        w = w or DASH_W
        h = h or DASH_H
        # Web 风格卡片：实底圆角 + 1px 描边；选中换成 2px 主色描边（不再有渐变/投影）
        # 圆角走 Pillow 抗锯齿，不然高分屏上描边一圈台阶（就是之前的「毛刺」）。
        # frame=False：弹出的悬浮窗自己就是容器，不再套一层卡片外框（窗口背景即底色）。
        if frame:
            if not self._dash_card_bg(c, x, y, w, h, 14, DASH_CARD,
                                      DASH_ACC if sel else BORDER, 2 if sel else 1):
                self._dash_rrect(c, x + 0.5, y + 0.5, x + w - 0.5, y + h - 0.5, 14,
                                 fill=DASH_CARD, outline=DASH_ACC if sel else BORDER,
                                 width=2 if sel else 1)
        kind = it.get("kind", "dial")
        title = it.get("name") or "仪表"
        chan = CHAN_PICK.get(it.get("chan"), "-")
        # 悬浮窗（frame=False）比卡片大：字、线、贴图都按放大倍数同步变精细，
        # 否则表盘撑大了、读数和刻度还是小卡那一套，看着就「糊、不精细」。
        # 本体卡片保持 1.0，不受影响。
        prev_zf = getattr(self, "_dash_zf", 1.0)
        zf = 1.0 if frame else max(1.0, min(2.4, min(w / float(DASH_W), h / float(DASH_H))))
        self._dash_zf = zf
        try:
            if frame:
                c.create_text(x + _dp(14), y + _dp(17), text=title, anchor="w",
                              fill=TEXT, font=TITLE_FONT)
                c.create_text(x + w - _dp(14) - room, y + _dp(17), text=chan,
                              anchor="e", fill=SUBTEXT, font=TINY)
            else:
                # 名称和通道都写在系统标题栏里；画布内只留一个淡色通道小标签，
                # 不再跟标题栏重复一遍「仪表」，也不再自己画一颗关闭 X。
                self._dash_chan_tag(c, x, y, w, chan, zf)
            v, txt, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
            unit = self._dash_unit(it.get("chan"), it.get("idx", -1))
            if kind == "dial":
                self._dash_dial(c, x, y, w, h, it, v, unit)
            elif kind == "ring":
                self._dash_ring(c, x, y, w, h, it, v, unit)
            elif kind == "thermo":
                self._dash_thermo(c, x, y, w, h, it, v, unit)
            elif kind == "liquid":
                self._dash_liquid(c, x, y, w, h, it, v, unit)
            elif kind == "minimal":
                self._dash_minimal(c, x, y, w, h, it, v, unit)
            elif kind == "skin":
                self._dash_skin(c, x, y, w, h, it, v, unit)
            elif kind == "attitude":
                self._dash_attitude(c, x, y, w, h, it)
            elif kind == "num":
                self._dash_num_card(c, x, y, w, h, it, v, txt, unit)
            elif kind == "lamp":
                self._dash_lamp(c, x, y, w, h, it, v, txt, unit)
            elif kind == "btn":
                self._dash_btn(c, x, y, w, h, it)
            elif kind == "card":
                self._dash_wcard(c, x, y, w, h, it, v, txt, unit)
        finally:
            self._dash_zf = prev_zf

    def _dash_f(self, font):
        """按当前仪表的放大倍数缩放字号（只在悬浮窗里 > 1）"""
        z = getattr(self, "_dash_zf", 1.0)
        if z <= 1.01:
            return font
        f = tuple(font)
        if len(f) >= 2 and isinstance(f[1], (int, float)):
            return (f[0], max(8, int(round(f[1] * z)))) + tuple(f[2:])
        return font

    def _dash_chan_tag(self, c, x, y, w, chan, zf):
        """悬浮窗右上角的淡色通道小标签：比一行裸文字安静，也不抢表盘"""
        fs = max(8, int(round(7 * zf)))
        try:
            tw = self._dash_text_w(chan, "Microsoft YaHei UI", fs)
        except Exception:
            tw = len(chan) * fs
        pw = int(round(tw + 12 * zf))
        ph = int(round(16 * zf))
        px, py = x + w - _dp(14) - pw, y + _dp(10)

        def paint(d, ss, img):
            d.rounded_rectangle([0, 0, pw * ss - 1, ph * ss - 1],
                                radius=ph * ss / 2.0, fill=PANEL2,
                                outline=BORDER, width=max(1, int(ss)))

        self._dash_pic(c, ("chantag", pw, ph, PANEL2, BORDER),
                       pw, ph, paint, px, py)
        c.create_text(px + pw / 2.0, py + ph / 2.0, text=chan,
                      fill=SUBTEXT, font=("Microsoft YaHei UI", fs))

    # ---------- 指示灯 / 按钮 / 读写卡片 ----------
    @staticmethod
    def _dash_mix(c1, c2, t):
        """两个 #rrggbb 颜色按 t 混一混（做高光 / 暗边用，不用图片）"""
        t = max(0.0, min(1.0, t))
        a = [int(c1[k:k + 2], 16) for k in (1, 3, 5)]
        b = [int(c2[k:k + 2], 16) for k in (1, 3, 5)]
        return "#%02x%02x%02x" % tuple(int(a[k] + (b[k] - a[k]) * t) for k in range(3))

    def _dash_rrect(self, c, x1, y1, x2, y2, r, **kw):
        """圆角矩形（Canvas 版，边缘有台阶；能贴图的场合优先走 _dash_card_bg）"""
        import math
        r = max(0.0, min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
        if r < 0.6:
            return c.create_rectangle(x1, y1, x2, y2, **kw)
        pts = []
        for cx, cy, a0 in ((x2 - r, y1 + r, -90), (x2 - r, y2 - r, 0),
                           (x1 + r, y2 - r, 90), (x1 + r, y1 + r, 180)):
            for k in range(7):
                a = math.radians(a0 + 90.0 * k / 6.0)
                pts.extend((cx + r * math.cos(a), cy + r * math.sin(a)))
        return c.create_polygon(pts, **kw)

    # ---------- 抗锯齿贴图（Pillow 超采样） ----------
    # Tk 的 arc / oval / line / polygon 都不做抗锯齿：在 200% 缩放的屏幕上，
    # 卡片描边、表盘弧、圆环全是「台阶」，看着像一圈毛刺。这几块改成 Pillow 画，
    # 3 倍画完缩回 1 倍（LANCZOS），边缘就干净了；悬浮窗放大时再提一档超采样，
    # 免得表盘撑大了、线条和刻度还是按小卡那份分辨率画出来。
    _DASH_SS = 2
    _DASH_SS_FLOAT = 4

    def _dash_pic(self, c, key, w, h, painter, x, y, ss=None):
        """把 painter 画出来的图超采样后缩回 1× 贴到画布 (x,y)；同样的 key 复用同一张图。

        painter(draw, ss, img)：在 ss 倍坐标系里画，img 方便打圆角遮罩。
        返回 False 表示 Pillow 不可用，调用方自己退回 Canvas 画法。
        """
        if not _PIL_AIR:
            return False
        w, h = max(2, int(round(w))), max(2, int(round(h)))
        zf = getattr(self, "_dash_zf", 1.0)
        ss = int(ss or (self._DASH_SS_FLOAT if zf > 1.01 else self._DASH_SS))
        cache = getattr(self, "_dash_pics", None)
        if cache is None:
            cache = self._dash_pics = {}
        used = getattr(self, "_dash_pic_used", None)
        if used is None:
            used = self._dash_pic_used = set()
        ck = (key, w, h, ss)            # 悬浮窗那份 4× 超采样别和本体 2× 的共用一张
        pic = cache.get(ck)
        if pic is None:
            try:
                img = _PILImage.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
                painter(_PILDraw.Draw(img), ss, img)
                # LANCZOS 比 BOX 锐利：放大后的弧线 / 刻度边缘不发虚
                _res = getattr(_PILImage, "Resampling", _PILImage).LANCZOS
                # 先转预乘 alpha（RGBa）再缩：直接缩 RGBA 会把透明区的黑当成颜色平均进去，
                # 弧线和刻度的边缘就多出一圈发灰的毛边（原来「仪表发虚」的元凶之一）
                try:
                    img = img.convert("RGBa")
                except Exception:
                    pass
                small = img.resize((w, h), _res)
                try:
                    small = small.convert("RGBA")
                except Exception:
                    pass
                pic = _PILImageTk.PhotoImage(small)
            except Exception:
                return False
            cache[ck] = pic
            if len(cache) > 96:               # 数值一直在跳：把这一轮没用到的清掉，别把内存吃光
                for k in [k for k in cache if k not in used]:
                    cache.pop(k, None)
        used.add(ck)
        c.create_image(int(round(x)), int(round(y)), image=pic, anchor="nw")
        return True

    def _dash_cap(self, d, C, R, phi, w, col):
        """圆头弧的端帽：在弧的端点补一个小圆，弧线看着才像 Web 里的圆头进度条"""
        import math
        a = math.radians(phi)
        px, py = C[0] + R * math.cos(a), C[1] + R * math.sin(a)
        rr = w / 2.0
        d.ellipse([px - rr, py - rr, px + rr, py + rr], fill=col)

    def _dash_card_bg(self, c, x, y, w, h, r=14, fill=None, outline=None, ow=1):
        """卡片 / 内面板 / 输入槽的底：实色圆角 + 细描边，圆角走抗锯齿"""
        fill = DASH_CARD if fill is None else fill
        w, h = max(2, int(round(w))), max(2, int(round(h)))
        ow = max(0, int(ow or 0))

        def paint(d, ss, img):
            d.rounded_rectangle([0, 0, w * ss - 1, h * ss - 1], radius=r * ss,
                                fill=fill, outline=outline or None,
                                width=max(1, int(round(ow * ss))) if (outline and ow) else 0)

        return self._dash_pic(c, ("card", int(r), fill, outline, ow), w, h, paint, x, y)

    def _dash_vgrad(self, c, x1, y1, x2, y2, r, c_top, c_bot):
        """圆角矩形内的竖直渐变：一行一行画，边缘按圆角收进去（比色块像真按钮）"""
        h = max(1.0, y2 - y1)
        r = max(1.0, min(r, (x2 - x1) / 2.0, h / 2.0))
        yy = y1
        while yy < y2:
            t = (yy - y1) / h
            col = self._dash_mix(c_top, c_bot, t * t * 0.78 + t * 0.22)
            inset = 0.0
            if yy < y1 + r:
                dy = r - (yy + 0.5 - y1)
                inset = r - (r * r - min(r * r, dy * dy)) ** 0.5
            elif yy > y2 - r:
                dy = r - (y2 - (yy + 0.5))
                inset = r - (r * r - min(r * r, dy * dy)) ** 0.5
            c.create_line(x1 + inset, yy + 0.5, x2 - inset, yy + 0.5,
                          fill=col, width=2)
            yy += 1.0

    def _dash_face(self, c, x1, y1, x2, y2, base, pressed=False, r=8,
                   label="", font=None, sub="", fg="#ffffff"):
        """按钮面（Web 风格）：一块实色圆角，按下时颜色压深一档；无投影无高光"""
        font = self._dash_f(font or ("Microsoft YaHei UI", 12, "bold"))
        fill = self._dash_mix(base, "#000000", 0.12) if pressed else base
        bw = max(2, int(round(x2 - x1)))
        bh = max(2, int(round(y2 - y1)))

        def paint(d, ss, img):
            d.rounded_rectangle([0, 0, bw * ss - 1, bh * ss - 1], radius=r * ss, fill=fill)

        if not self._dash_pic(c, ("face", int(r), fill), bw, bh, paint, x1, y1):
            self._dash_rrect(c, x1, y1, x2, y2, r, fill=fill, outline="")
        cy = (y1 + y2) / 2
        if label:
            c.create_text(x1 + (x2 - x1) / 2, cy, text=label, fill=fg, font=font)
        if sub:
            c.create_text(x1 + (x2 - x1) / 2, y2 + 17, text=sub,
                          fill=SUBTEXT, font=self._dash_f(TINY), width=(x2 - x1) - 6)
    def _dash_wkey(self, it):
        return "dash:%d" % id(it)

    def _dash_wstate(self, it):
        return self._dash_wres.get(self._dash_wkey(it)) or {}

    def _dash_wtarget_text(self, it):
        """仪表上的写入目标说明：RTU 01 · 线圈 12 ×2 ← 1"""
        short = "TCP" if it.get("wchan") == "mt" else "Serial Port"
        kind = "线圈" if it.get("kind") == "btn" else "寄存器"
        vals = it.get("wval", "1")
        try:
            num = max(1, int(float(str(it.get("wnum", 1)).strip() or 1)))
        except ValueError:
            num = 1
        more = (" ×%d" % num) if num > 1 else ""
        return "%s %s · %s %s%s ← %s" % (short, it.get("wslave", 1), kind,
                                         it.get("waddr", 0), more, vals)

    def _dash_wtime_text(self, it):
        st = self._dash_wstate(it)
        if not st:
            return "", SUBTEXT
        if st.get("pending"):
            return "写入中…" if not st.get("read") else "读取中…", WARN
        if st.get("info"):
            return st.get("text") or "", ACCENT
        t = time.strftime("%H:%M:%S", time.localtime(st.get("ts", 0)))
        if st.get("read"):
            if st.get("ok"):
                vals = self._wr_vals_text({"kind": st.get("kind", "reg")},
                                          st.get("values") or [])
                return "读回 %s" % vals, ACCENT
            return "✘ %s 读失败 %s" % (t, (st.get("msg") or "")[:20]), ERR
        if st.get("ok"):
            return "✔ %s 写入成功" % t, ACCENT
        return "✘ %s %s" % (t, (st.get("msg") or "失败")[:28]), ERR

    def _dash_wr_area(self, w, h, y0=None):
        """仪表上那颗「写入」按钮的位置（画图和点击判定共用，改一处就同步）"""
        bw = max(_dp(96), min(_dp(200), w - _dp(60)))
        bh = 30
        by = (y0 if y0 is not None else h - 92)
        return ((w - bw) // 2, by, bw, bh)

    def _dash_lamp(self, c, x, y, w, h, it, v, txt, unit):
        """指示灯：值 ≥ 阈值就亮（可反相），亮灭颜色可配"""
        try:
            thr = float(it.get("thr", 0.5))
        except (TypeError, ValueError):
            thr = 0.5
        on = (v is not None and v >= thr)
        if it.get("linv"):
            on = (v is not None and not on) if v is not None else False
        col = DASH_LAMP_COLOR.get(it.get("lcolor", "绿"), ACCENT)
        top = y + _dp(40)
        bot = y + h - _dp(78)
        cy = (top + bot) / 2
        cx = x + w / 2
        rad = max(_dp(18), min(_dp(56), (bot - top) / 2 - _dp(8), w / 2 - _dp(30)))
        rr = rad + _dp(10)                # 外圈灰底比自己大一圈
        sz = int(round(rr * 2))

        def paint(d, ss, img):
            d.ellipse([0, 0, sz * ss - 1, sz * ss - 1], fill=DASH_TRACK)
            a, b = (rr - rad) * ss, (rr + rad) * ss - 1
            if on:                        # 亮：一块实色圆片（无光晕）
                d.ellipse([a, a, b, b], fill=col)
            else:                          # 灭：卡片底 + 细描边
                d.ellipse([a, a, b, b], fill=DASH_CARD, outline=BORDER,
                          width=max(1, int(2 * ss)))

        if not self._dash_pic(c, ("lamp", int(rad), on, col), sz, sz, paint,
                              cx - rr, cy - rr):
            c.create_oval(cx - rr, cy - rr, cx + rr, cy + rr, fill=DASH_TRACK, outline="")
            if on:
                c.create_oval(cx - rad, cy - rad, cx + rad, cy + rad, fill=col, outline="")
            else:
                c.create_oval(cx - rad, cy - rad, cx + rad, cy + rad,
                              fill=DASH_CARD, outline=BORDER, width=2)
        c.create_text(cx, cy + rad + _dp(30), text="亮" if on else "灭",
                      fill=col if on else SUBTEXT, font=self._dash_f(("Microsoft YaHei UI", 11, "bold")))
        c.create_text(cx, cy + rad + _dp(52),
                      text="%s %s（%s %.2f）" % (self._dash_num(v), unit,
                                                "≤" if it.get("linv") else "≥", thr),
                      fill=TEXT, font=self._dash_f(("Consolas", 10, "bold")), width=w - 16)
        _, _, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        c.create_text(cx, y + h - _dp(14), text=nm or "（未绑定数据项）", fill=SUBTEXT, font=self._dash_f(TINY))

    def _dash_btn(self, c, x, y, w, h, it):
        """按钮：点一下就把预设值写到从站的线圈 / 保持寄存器"""
        bx0, by0, bw, bh = self._dash_btn_rect(w, h)
        bx0, by0 = x + bx0, y + by0
        st = self._dash_wstate(it)
        pending = bool(st and st.get("pending"))
        mode = self._dash_btn_mode(it)
        on = self._dash_btn_on(it, pending)
        # 1 态走主色、0 态走"安静"的淡色：一眼能看出按钮现在是 1 还是 0
        base = DASH_ACC if on else self._dash_mix(PANEL2, DASH_ACC, 0.16)
        self._dash_face(c, bx0, by0, bx0 + bw, by0 + bh, base, pressed=pending,
                        label=self._dash_btn_label(it, on),
                        fg="#ffffff" if on else TEXT,
                        font=self._dash_f(("Microsoft YaHei UI", 14, "bold")),
                        sub=self._dash_wtarget_text(it))
        ttxt, tcol = self._dash_wtime_text(it)
        c.create_text(x + w / 2, by0 + bh + 42, text=ttxt or self._dash_btn_tip(it, on),
                      fill=tcol, font=self._dash_f(TINY), width=w - 24)

    def _dash_btn_on(self, it, pending=False):
        """这颗按钮现在算 1 态还是 0 态：复位看按没按着，自锁看当前电平，单次写永远是主色"""
        mode = self._dash_btn_mode(it)
        if mode == "pulse":
            return bool(getattr(self, "_dash_pulse", None) is it)
        if mode == "latch":
            lv = getattr(self, "_btn_lv", None) or {}
            return bool(lv.get(self._dash_wkey(it), 0))
        return True

    def _dash_btn_label(self, it, on):
        """按钮面文字：1 态 / 0 态各有一份可自定义的文字，没填就按方式给默认"""
        mode = self._dash_btn_mode(it)
        if mode == "single":
            return str(it.get("t1") or ("写入 %s" % it.get("wval", "1")))
        if mode == "latch":
            dft = "写 0" if on else "写 1"          # 点一下要写哪个电平
        else:
            dft = "松手写 0" if on else "按住写 1"   # 复位：按着是 1，松开回 0
        return str(it.get("t1" if on else "t0") or dft)

    def _dash_btn_tip(self, it, on):
        mode = self._dash_btn_mode(it)
        if mode == "latch":
            return "当前 %d，点一下写 %d" % (1 if on else 0, 0 if on else 1)
        if mode == "pulse":
            return "复位：按住写 1、松手写 0"
        return "点一下按钮就写下去"

    def _dash_card_geom(self, w, h):
        """读写卡片的各个位置：画、放输入框、点哪儿算哪个按钮，全用这一份"""
        g = {}
        rw = max(90, w - 48)
        rx = (w - rw) // 2
        # 从下往上钉：结果行、目标行、按钮行、输入框；剩下的高度给大字和单位，居中
        g["target"] = h - 52
        g["result"] = h - 26
        iy = g["target"] - 48          # 输入框直接在目标行上方，卡片上不再有读按钮
        g["input"] = (rx, iy, rw, 32)
        g["value"] = max(46, (34 + iy) / 2 + 4)
        g["unit"] = min(g["value"] + 26, iy - 14)
        return g

    def _dash_fs(self, size):
        """基准字号按当前仪表放大倍数走（悬浮窗里表盘大、读数也要大）"""
        return max(8, int(round(size * getattr(self, "_dash_zf", 1.0))))

    def _dash_fit_size(self, text, maxw, family, size, weight="bold", floor=11):
        """量一下字宽，太宽就把字号往小调，别把数字撑出卡片"""
        try:
            import tkinter.font as tkfont
        except Exception:
            return size
        cache = getattr(self, "_dash_fonts", None)
        if cache is None:
            cache = self._dash_fonts = {}
        s = size
        while s > floor:
            key = (family, s, weight)
            f = cache.get(key)
            if f is None:
                f = cache[key] = tkfont.Font(family=family, size=s, weight=weight)
            if f.measure(str(text)) <= maxw:
                break
            s -= 1
        return s

    def _dash_text_w(self, text, family, size, weight="normal"):
        """量字宽（带缓存的 tkfont），用来把「数值 + 单位」摆成一行居中"""
        try:
            import tkinter.font as tkfont
        except Exception:
            return len(str(text)) * size * 0.6
        cache = getattr(self, "_dash_fonts", None)
        if cache is None:
            cache = self._dash_fonts = {}
        key = (family, size, weight)
        f = cache.get(key)
        if f is None:
            f = cache[key] = tkfont.Font(family=family, size=size, weight=weight)
        try:
            return f.measure(str(text))
        except Exception:
            return len(str(text)) * size * 0.6

    def _dash_wcard(self, c, x, y, w, h, it, v, txt, unit):
        """读写卡片：大字实时值 + 单位 + 输入框（回车写）；读一次 / 持续读挪到按钮仪表的参数框里"""
        show = self._dash_num(v) if v is not None else (txt or "—")
        g = self._dash_card_geom(w, h)
        # 卡片内面板：比卡片底再暗/浅一档的圆角块（Web 里就是卡里再套一个 card）
        self._dash_card_bg(c, x + _dp(8), y + _dp(34), w - _dp(16), h - _dp(42), _dp(10), DASH_TRACK, None, 0)
        size = min(_dp(24), self._dash_fit_size(show, w - _dp(34), "Consolas", _dp(24)))
        if unit:                                  # 数值和单位排一行居中，单位小一号跟在后面
            tw = self._dash_text_w(show, "Consolas", size, "bold")
            ux = x + w / 2 - (tw + 6) / 2
            c.create_text(ux, y + g["value"], text=show, anchor="w", fill=TEXT,
                          font=("Consolas", size, "bold"))
            c.create_text(ux + tw + 6, y + g["value"], text=unit, anchor="w",
                          fill=SUBTEXT, font=self._dash_f(SMALL))
        else:
            c.create_text(x + w / 2, y + g["value"], text=show, fill=TEXT,
                          font=("Consolas", size, "bold"))
        rx, ry, rw, rh = g["input"]
        # 输入框：浅槽 + 1px 描边（里面放的是真 Entry，见 _dash_card_entry）
        self._dash_card_bg(c, x + rx, y + ry, rw, rh, 7, DASH_CARD, BORDER, 1)
        self._dash_card_entry(c, x, y, w, h, it)
        ttxt, tcol = self._dash_wtime_text(it)
        c.create_text(x + w / 2, y + g["target"], text=self._dash_wtarget_text(it),
                      fill=SUBTEXT, font=self._dash_f(TINY), width=w - 12)
        c.create_text(x + w / 2, y + g["result"], text=ttxt or "输入数值后按回车",
                      fill=tcol, font=self._dash_f(TINY), width=w - 12)

    def _dash_card_entry(self, c, x, y, w, h, it):
        """在卡片上摆一个真输入框：重画时复用同一个 Entry，别把用户打的字弄丢"""
        key = self._dash_wkey(it)
        cid = id(c)
        edits = getattr(self, "_dash_edits", None)
        if edits is None:
            edits = self._dash_edits = {}
        live = getattr(self, "_dash_edit_live", None)
        if live is None:
            live = self._dash_edit_live = {}
        live.setdefault(cid, set()).add(key)
        rec = edits.get((cid, key))
        e = rec.get("entry") if rec else None
        try:
            alive = e is not None and e.winfo_exists()
        except Exception:
            alive = False
        if not alive:
            if rec:
                try:
                    rec["entry"].destroy()
                except Exception:
                    pass
            e = tk.Entry(c, bg=DASH_CARD, fg=TEXT, insertbackground=DASH_ACC,
                         relief="flat", bd=0, highlightthickness=1,
                         highlightbackground=BORDER, highlightcolor=DASH_ACC,
                         font=self._dash_f(("Consolas", 13, "bold")), justify="center",
                         selectbackground=PAL["selected"], selectforeground=TEXT)
            e.insert(0, str(it.get("wval", "1")))
            e.bind("<Return>", lambda ev, t=it, wd=e: self._dash_card_write(t, wd))
            e.bind("<KP_Enter>", lambda ev, t=it, wd=e: self._dash_card_write(t, wd))
            e.bind("<Escape>", lambda ev, t=it, wd=e: self._dash_card_reset(t, wd))
            e.bind("<FocusIn>", lambda ev, wd=e: wd.select_range(0, "end"))
            rec = {"entry": e, "src": str(it.get("wval", "1"))}
            edits[(cid, key)] = rec
        elif str(it.get("wval", "1")) != rec.get("src"):
            # 参数框里改了预设值：没在输入的时候同步过来
            try:
                if e.focus_get() is not e:
                    e.delete(0, "end")
                    e.insert(0, str(it.get("wval", "1")))
                    rec["src"] = str(it.get("wval", "1"))
            except Exception:
                pass
        rx, ry, rw, rh = self._dash_card_geom(w, h)["input"]
        try:
            c.create_window(x + rx + 4, y + ry + 2, window=e, anchor="nw",
                            width=rw - 8, height=rh - 4)
        except Exception:
            pass

    def _dash_card_write(self, it, e):
        """在输入框里敲回车：把框里的值写下去"""
        try:
            txt = (e.get() or "").strip()
        except Exception:
            return "break"
        if not txt:
            return "break"
        it["wval"] = txt                      # 写下去的就是框里的值，目标那一行也跟着变
        try:
            num = max(1, int(float(str(it.get("wnum", 1)).strip() or 1)))
        except (TypeError, ValueError):
            num = 1
        send = txt
        if num > 1 and "," not in txt and "，" not in txt:
            send = ",".join([txt] * num)      # 个数 >1：同一个值连写 num 个地址（0F / 10）
        self._dash_fire(it, quiet=True, val=send)
        return "break"

    def _dash_card_reset(self, it, e):
        """Esc：把输入框恢复成配置里的预设值"""
        try:
            e.delete(0, "end")
            e.insert(0, str(it.get("wval", "1")))
        except Exception:
            pass
        return "break"

    def _dash_edits_gc(self, c):
        """重画之后：这块画布上已经没有对应仪表的输入框，销毁掉"""
        edits = getattr(self, "_dash_edits", None)
        live = getattr(self, "_dash_edit_live", None)
        if not edits:
            return
        cid = id(c)
        keep = (live or {}).get(cid) or set()
        for k, rec in list(edits.items()):
            if k[0] != cid or k[1] in keep:
                continue
            try:
                rec["entry"].destroy()
            except Exception:
                pass
            edits.pop(k, None)

    def _dash_edits_free(self, c):
        """这块画布要没了：把上面的输入框一起收掉"""
        edits = getattr(self, "_dash_edits", None)
        if not edits:
            return
        cid = id(c)
        for k, rec in list(edits.items()):
            if k[0] != cid:
                continue
            try:
                rec["entry"].destroy()
            except Exception:
                pass
            edits.pop(k, None)
        live = getattr(self, "_dash_edit_live", None)
        if live is not None:
            live.pop(cid, None)

    def _dash_arc_pt(self, cx, cy, rad, ang):
        """角度（0° = 右，逆时针为正）→ 画布坐标；画布 y 朝下，所以正弦取负"""
        import math
        a = math.radians(ang)
        return cx + rad * math.cos(a), cy - rad * math.sin(a)

    def _dash_dial(self, c, x, y, w, h, it, v, unit):
        """指针表盘（Web 风格）：灰色底轨 + 一段主色弧 + 细针 + 中心大读数"""
        r = self._dash_ratio(it, v)
        cx, cy = x + w / 2, y + h / 2 + 2
        rad = max(_dp(46), min(w / 2 - _dp(22), h / 2 - _dp(30)))
        zf = getattr(self, "_dash_zf", 1.0)
        th = _dp(11) * zf                     # 表盘放大了，弧也跟着变粗，别细成一根线
        col = DASH_ACC if r < 0.70 else (WARN if r < 0.90 else ERR)
        pad = th + _dp(5)
        size = int(round((rad + pad) * 2))
        # 刻度线细了在半屏上是「灰雾」，用更实的颜色 + 更粗的线，缩放后还能看清
        tk_major = self._dash_mix(SUBTEXT, TEXT, 0.50)
        tk_minor = self._dash_mix(DASH_TRACK, SUBTEXT, 0.55)
        # 底轨整条先铺满，再按比例压上主色弧：一眼能看出「走了多少」
        # 全部走 Pillow 画（弧、刻度、针），高分屏上弧线才没有台阶
        def paint(d, ss, img):
            import math
            C = (size * ss / 2.0, size * ss / 2.0)
            R = rad * ss
            W = max(2, int(round(th * ss)))
            box = [C[0] - R, C[1] - R, C[0] + R, C[1] + R]
            d.arc(box, 135, 405, fill=DASH_TRACK, width=W)          # 底轨（顺时针 270°）
            if r > 0.004:
                d.arc(box, 135, 135 + 270.0 * r, fill=col, width=W)
                self._dash_cap(d, C, R, 135, W, col)
                self._dash_cap(d, C, R, 135 + 270.0 * r, W, col)
            nt = 11 if zf <= 1.01 else 21     # 放大后补刻度，稀疏的 11 格看着糙
            for k in range(nt):
                t = k / float(nt - 1)
                major = (k % (5 if zf <= 1.01 else 10) == 0)
                a = math.radians(135 + 270.0 * t)
                inner = rad - th / 2.0            # 刻度贴着弧的内沿走，弧变粗也不会脱开
                r0 = (inner - (_dp(16) if major else _dp(11))) * ss
                r1 = (inner - _dp(4)) * ss
                d.line([(C[0] + r0 * math.cos(a), C[1] + r0 * math.sin(a)),
                        (C[0] + r1 * math.cos(a), C[1] + r1 * math.sin(a))],
                       fill=tk_major if major else tk_minor,
                       width=max(2, int(round((_dp(2.2) if major else _dp(1.8)) * ss))))
            a = math.radians(135 + 270.0 * r)                       # 指针
            nw = max(_dp(4), int(round(_dp(4) * zf * ss)))
            tip = (C[0] + rad * 0.74 * ss * math.cos(a),
                   C[1] + rad * 0.74 * ss * math.sin(a))
            a2 = a + math.pi
            tail = (C[0] + _dp(10) * ss * math.cos(a2), C[1] + _dp(10) * ss * math.sin(a2))
            d.line([tail, tip], fill=col, width=nw)
            h5 = _dp(5) * ss
            d.ellipse([C[0] - h5, C[1] - h5, C[0] + h5, C[1] + h5], fill=col)

        if not self._dash_pic(c, ("dial", int(rad), int(th), int(round(r * 200)), col),
                              size, size, paint, cx - rad - pad, cy - rad - pad):
            c.create_arc(cx - rad, cy - rad, cx + rad, cy + rad, style="arc",
                         start=225, extent=-270, outline=DASH_TRACK, width=th)
            if r > 0.004:
                c.create_arc(cx - rad, cy - rad, cx + rad, cy + rad, style="arc",
                             start=225, extent=-270 * r, outline=col, width=th)
            ang = 225 - 270 * r
            tip = self._dash_arc_pt(cx, cy, rad * 0.74, ang)
            tail = self._dash_arc_pt(cx, cy, 10, ang + 180)
            c.create_line(tip[0], tip[1], tail[0], tail[1], fill=col, width=3,
                          capstyle="round")
            c.create_oval(cx - _dp(5), cy - _dp(5), cx + _dp(5), cy + _dp(5), fill=col, outline="")
        # 中心读数放下半圈里：字号按卡宽收，别顶到左右的 min / max 刻度字
        show = "%s %s" % (self._dash_num(v), unit)
        c.create_text(cx, cy + rad * 0.44, text=show, fill=TEXT,
                      font=("Consolas",
                            self._dash_fit_size(show, rad * 1.5, "Consolas", self._dash_fs(15)), "bold"))
        c.create_text(cx, cy + rad * 0.44 + _dp(21), text="%d%%" % round(r * 100),
                      fill=SUBTEXT, font=self._dash_f(SMALL))
        _, _, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        c.create_text(x + w / 2, y + h - _dp(14),
                      text=("数据项 %s" % nm) if nm else "（未绑定数据项）",
                      fill=SUBTEXT, font=self._dash_f(SMALL))

    def _dash_ring(self, c, x, y, w, h, it, v, unit):
        """圆环表（Web 风格）：一圈灰色底轨 + 主色进度，中间百分比"""
        r = self._dash_ratio(it, v)
        cx, cy = x + w / 2, y + h / 2 + 2
        rad = max(_dp(40), min(w / 2 - _dp(26), h / 2 - _dp(30)))
        th = max(_dp(11), min(_dp(17), rad * 0.20))
        col = DASH_ACC if r < 0.70 else (WARN if r < 0.90 else ERR)
        pad = th + _dp(5)
        size = int(round((rad + pad) * 2))

        def paint(d, ss, img):
            C = (size * ss / 2.0, size * ss / 2.0)
            R = rad * ss
            W = max(2, int(round(th * ss)))
            box = [C[0] - R, C[1] - R, C[0] + R, C[1] + R]
            d.ellipse(box, outline=DASH_TRACK, width=W)          # 一圈灰底轨
            if r > 0.004:                                        # 从正上方顺时针压进度
                d.arc(box, 270, 270 + 359.9 * r, fill=col, width=W)
                self._dash_cap(d, C, R, 270, W, col)
                self._dash_cap(d, C, R, 270 + 359.9 * r, W, col)

        if not self._dash_pic(c, ("ring", int(rad), int(th), int(round(r * 200)), col),
                              size, size, paint, cx - rad - pad, cy - rad - pad):
            c.create_oval(cx - rad, cy - rad, cx + rad, cy + rad,
                          outline=DASH_TRACK, width=th)
            if r > 0.004:
                c.create_arc(cx - rad, cy - rad, cx + rad, cy + rad, style="arc",
                             start=90, extent=-359.9 * r, outline=col, width=th)
        c.create_text(cx, cy - _dp(8), text="%d%%" % round(r * 100), fill=TEXT,
                      font=self._dash_f(("Consolas", 22, "bold")))
        c.create_text(cx, cy + _dp(23), text="%s %s" % (self._dash_num(v), unit),
                      fill=SUBTEXT, font=self._dash_f(("Consolas", 12, "bold")))
        _, _, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        c.create_text(x + w / 2, y + h - _dp(14),
                      text=("数据项 %s" % nm) if nm else "（未绑定数据项）",
                      fill=SUBTEXT, font=self._dash_f(SMALL))

    # ---------- 开源仪表：波浪液位 / 极简环形 / 贴图工业表盘 ----------
    def _dash_paste_img(self, c, key, im, x, y):
        """缓存并贴一张已经画好的 PIL RGBA 图（开源仪表内核共用）"""
        if not _PIL_AIR or im is None:
            return False
        cache = getattr(self, "_dash_pics", None)
        if cache is None:
            cache = self._dash_pics = {}
        used = getattr(self, "_dash_pic_used", None)
        if used is None:
            used = self._dash_pic_used = set()
        ck = (key, im.size)
        pic = cache.get(ck)
        if pic is None:
            try:
                pic = _PILImageTk.PhotoImage(im)
            except Exception:
                return False
            cache[ck] = pic
            if len(cache) > 96:
                for k in [k for k in cache if k not in used]:
                    cache.pop(k, None)
        used.add(ck)
        c.create_image(int(round(x)), int(round(y)), image=pic, anchor="nw")
        return True

    def _dash_oss_ready(self):
        return bool(_PIL_AIR and _OGG is not None)

    def _dash_liquid(self, c, x, y, w, h, it, v, unit):
        """波浪液位表（MIT：react-liquid-gauge-typescript，圆形裁剪 + 正弦波动画）"""
        r = self._dash_ratio(it, v)
        cx, cy = x + w / 2, y + h / 2 + 2
        rad = max(_dp(44), min(w / 2 - _dp(30), h / 2 - _dp(44)))
        size = int(round(rad * 2))
        col = DASH_ACC if r < 0.70 else (WARN if r < 0.90 else ERR)
        phase = 0
        if self._dash_oss_ready():
            # 相位量化 16 帧：波浪持续缓慢流动，又不会每 40 ms 重画贴图
            phase = int((time.monotonic() / 3.0 % 1.0) * 16)
            ss = 4 if getattr(self, "_dash_zf", 1.0) > 1.01 else 2
            im = _OGG.liquid_fill(r, size, col, phase=phase / 16.0, ss=ss)
            self._dash_paste_img(c, ("liquid", int(round(r * 200)), col, phase),
                                 im, cx - size / 2, cy - size / 2)
        else:
            c.create_oval(cx - rad, cy - rad, cx + rad, cy + rad,
                          outline=col, width=4)
            fill_h = 2 * rad * r
            c.create_rectangle(cx - rad + _dp(6), cy + rad - fill_h,
                               cx + rad - _dp(6), cy + rad - _dp(6),
                               fill=col, outline="")
        c.create_text(cx, cy - _dp(10), text="%d%%" % round(r * 100), fill=TEXT,
                      font=self._dash_f(("Consolas", 22, "bold")))
        show = "%s %s" % (self._dash_num(v), unit)
        submerged = r > 0.5 - 30.0 / (2.0 * max(1.0, rad))
        c.create_text(cx, cy + _dp(20), text=show,
                      fill=("#ffffff" if submerged else SUBTEXT),
                      font=("Consolas", self._dash_fit_size(show, rad * 1.5, "Consolas", self._dash_fs(11)), "bold"))
        _, _, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        c.create_text(x + w / 2, y + h - _dp(14),
                      text=("数据项 %s" % nm) if nm else "（未绑定数据项）",
                      fill=SUBTEXT, font=self._dash_f(SMALL))

    def _dash_minimal(self, c, x, y, w, h, it, v, unit):
        """极简环形表（MIT：naikus/svg-gauge，270° 细弧 + 中心读数）"""
        r = self._dash_ratio(it, v)
        cx, cy = x + w / 2, y + h / 2 + 2
        rad = max(_dp(46), min(w / 2 - _dp(26), h / 2 - _dp(42)))
        size = int(round(rad * 2 / 0.80))       # svg-gauge 的 dialRadius 占 viewBox 80%
        col = DASH_ACC if r < 0.70 else (WARN if r < 0.90 else ERR)
        if self._dash_oss_ready():
            ss = 4 if getattr(self, "_dash_zf", 1.0) > 1.01 else 2
            im = _OGG.minimal_arc(r, size, col, track=DASH_TRACK, ss=ss)
            self._dash_paste_img(c, ("minimal", int(round(r * 200)), col),
                                 im, cx - size / 2, cy - size / 2)
        else:
            rr = rad
            c.create_arc(cx - rr, cy - rr, cx + rr, cy + rr, style="arc",
                         start=225, extent=-270, outline=DASH_TRACK, width=3)
            if r > 0.004:
                c.create_arc(cx - rr, cy - rr, cx + rr, cy + rr, style="arc",
                             start=225, extent=-270 * r, outline=col, width=4)
        show = "%s %s" % (self._dash_num(v), unit)
        c.create_text(cx, cy - _dp(6), text=show, fill=TEXT,
                      font=("Consolas", self._dash_fit_size(show, rad * 1.5, "Consolas", self._dash_fs(20)), "bold"))
        c.create_text(cx, cy + _dp(22), text="%d%%" % round(r * 100),
                      fill=SUBTEXT, font=self._dash_f(TINY))
        _, _, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        c.create_text(x + w / 2, y + h - _dp(14),
                      text=("数据项 %s" % nm) if nm else "（未绑定数据项）",
                      fill=SUBTEXT, font=self._dash_f(SMALL))

    def _dash_skin_base(self, skin, theme, size):
        """开源表盘底图（GitHub MIT 内核，按当前尺寸超采样实时画）

        以前是把 300×300 的 PNG 拉伸到 size：悬浮窗一放大，弧线和刻度全糊成一片。
        现在按实际尺寸用 6× / 4× 超采样重画，任意放大都保持锐利；
        仪表皮肤/*.png 只作为离线预览和许可留存，运行时不再依赖它们的分辨率。
        """
        cache = getattr(self, "_dash_skin_imgs", None)
        if cache is None:
            cache = self._dash_skin_imgs = {}
        ck = (skin, theme, size)
        if ck in cache:
            return cache[ck]
        track = DASH_TRACK
        major = SUBTEXT
        minor = self._dash_mix(track, major, 0.45)
        im = None
        if self._dash_oss_ready():
            try:
                if skin == "hmi":
                    ticks = 40 if size < 460 else 60
                    im = _OGG.HmiArcRenderer.base(size, track, minor, major,
                                                  ss=6, ticks=ticks)
                else:
                    ticks = 11 if size < 320 else (21 if size < 520 else 31)
                    im = _OGG.industrial_face(size, track, major, major,
                                              ss=6, ticks=ticks)
            except Exception:
                im = None
        if im is None:                       # 内核没加载成功：退回皮肤 PNG
            fname = ("开源工业刻度表盘" if skin == "industrial" else "开源HMI圆弧表盘") + "_%s.png" % theme
            path = self._asset(os.path.join("仪表皮肤", fname))
            if os.path.exists(path):
                try:
                    im = _PILImage.open(path).convert("RGBA").resize(
                        (size, size), _PILImage.LANCZOS)
                except Exception:
                    im = None
        cache[ck] = im
        return im

    def _dash_skin(self, c, x, y, w, h, it, v, unit):
        """贴图工业表盘（MIT：nextion-arc-gauge-png-generator + justgage 底图 + 动态指针/值弧）"""
        r = self._dash_ratio(it, v)
        skin = str(it.get("skin") or "hmi")
        if skin not in ("hmi", "industrial"):
            skin = "hmi"
        theme = "深色" if THEME_MODE == "dark" else "浅色"
        cx, cy = x + w / 2, y + h / 2 + 2
        rad = max(_dp(46), min(w / 2 - _dp(26), h / 2 - _dp(42)))
        size = int(round(rad * 2 / 0.80))
        col = DASH_ACC if r < 0.70 else (WARN if r < 0.90 else ERR)
        base = self._dash_skin_base(skin, theme, size) if self._dash_oss_ready() else None
        if base is not None:
            self._dash_paste_img(c, ("skin_bg", skin, theme, size),
                                 base, cx - size / 2, cy - size / 2)
            if skin == "hmi":
                val_im = _OGG.HmiArcRenderer.value(size, r, col)
                if val_im is not None:
                    self._dash_paste_img(c, ("skin_val", skin, size, int(round(r * 200)), col),
                                         val_im, cx - size / 2, cy - size / 2)
            else:
                # 工业刻度表盘：外圈短指针（避开中心读数），底图分区色带常驻
                ang = math.radians(135 + 270 * r)
                r0, tip_len = size * 0.18, size * 0.34
                x0, y0 = cx - size / 2, cy - size / 2
                c.create_line(x0 + size / 2 + r0 * math.cos(ang),
                              y0 + size / 2 + r0 * math.sin(ang),
                              x0 + size / 2 + tip_len * math.cos(ang),
                              y0 + size / 2 + tip_len * math.sin(ang),
                              fill=col, width=max(3, int(round(3 * getattr(self, "_dash_zf", 1.0)))))
                px, py = x0 + size / 2 + tip_len * math.cos(ang), \
                         y0 + size / 2 + tip_len * math.sin(ang)
                pr = 3 * getattr(self, "_dash_zf", 1.0)
                c.create_oval(px - pr, py - pr, px + pr, py + pr,
                              fill=col, outline="")
        else:
            c.create_arc(cx - rad, cy - rad, cx + rad, cy + rad, style="arc",
                         start=225, extent=-270, outline=DASH_TRACK, width=12)
            if r > 0.004:
                c.create_arc(cx - rad, cy - rad, cx + rad, cy + rad, style="arc",
                             start=225, extent=-270 * r, outline=col, width=12)
        show = "%s %s" % (self._dash_num(v), unit)
        c.create_text(cx, cy - _dp(6), text=show, fill=TEXT,
                      font=("Consolas", self._dash_fit_size(show, rad * 1.5, "Consolas", self._dash_fs(19)), "bold"))
        c.create_text(cx, cy + _dp(22), text="%d%%" % round(r * 100),
                      fill=SUBTEXT, font=self._dash_f(TINY))
        _, _, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        c.create_text(x + w / 2, y + h - _dp(14),
                      text=("数据项 %s" % nm) if nm else "（未绑定数据项）",
                      fill=SUBTEXT, font=self._dash_f(SMALL))

    def _dash_thermo(self, c, x, y, w, h, it, v, unit):
        """液位柱 / 温度计（Web 风格）：灰槽 + 主色填充，右边跟读数"""
        r = self._dash_ratio(it, v)
        cx = x + w * 0.36
        top = y + _dp(44)
        bot = y + h - _dp(56)
        tw = _dp(34)
        br = _dp(17)
        col = DASH_ACC if r < 0.60 else (WARN if r < 0.85 else ERR)
        # 一根液位柱整块交给 Pillow 画（槽、液面、底部圆球、右侧刻度），边缘才不毛
        gx0, gy0 = cx - tw / 2 - 4, top - 4
        gw = int(round(tw + 24))
        gh = int(round(bot + br + 8 - gy0))

        def paint(d, ss, img):
            def X(vx):
                return (vx - gx0) * ss
            def Y(vy):
                return (vy - gy0) * ss
            def rr(a, b, cc, dd, rad_, fill):
                d.rounded_rectangle([X(a), Y(b), X(cc) - 1, Y(dd) - 1],
                                    radius=rad_ * ss, fill=fill)
            br0 = br * ss
            d.ellipse([X(cx) - br0, Y(bot) - br0, X(cx) + br0 - 1, Y(bot) + br0 - 1],
                      fill=DASH_TRACK)
            rr(cx - tw / 2, top, cx + tw / 2, bot, tw / 2, DASH_TRACK)
            if r > 0.004:                          # 液面
                yv = bot - (bot - top) * r
                rr(cx - tw / 2 + 5, yv, cx + tw / 2 - 5, bot - 2, 4, col)
                bi = (br - 5) * ss
                d.ellipse([X(cx) - bi, Y(bot) - bi, X(cx) + bi - 1, Y(bot) + bi - 1],
                          fill=col)
            for k in range(5):                     # 右侧刻度
                t = k / 4.0
                yy = bot - (bot - top) * t
                d.line([(X(cx + tw / 2 + 6), Y(yy)),
                        (X(cx + tw / 2 + (14 if k % 2 == 0 else 10)), Y(yy))],
                       fill=self._dash_mix(SUBTEXT, TEXT, 0.5) if k % 2 == 0
                       else self._dash_mix(DASH_TRACK, SUBTEXT, 0.75),
                       width=max(2, int(round(1.7 * ss))))

        if not self._dash_pic(c, ("thermo", int(tw), int(br), int(round(r * 200)), col),
                              gw, gh, paint, gx0, gy0):
            self._dash_rrect(c, cx - tw / 2, top, cx + tw / 2, bot, tw / 2,
                             fill=DASH_TRACK, outline="")
            c.create_oval(cx - br, bot - br, cx + br, bot + br,
                          fill=DASH_TRACK, outline="")
            if r > 0.004:
                yv = bot - (bot - top) * r
                self._dash_rrect(c, cx - tw / 2 + 5, yv, cx + tw / 2 - 5, bot - 2, 4,
                                 fill=col, outline="")
                c.create_oval(cx - br + 5, bot - br + 5, cx + br - 5, bot + br - 5,
                              fill=col, outline="")
            for k in range(5):
                t = k / 4.0
                yy = bot - (bot - top) * t
                c.create_line(cx + tw / 2 + 6, yy,
                              cx + tw / 2 + (12 if k % 2 == 0 else 8), yy,
                              fill=SUBTEXT if k % 2 == 0 else DASH_TRACK)
        c.create_text(cx + tw / 2 + 16, top, text=self._dash_num(it.get("max")),
                      anchor="w", fill=SUBTEXT, font=self._dash_f(TINY))
        c.create_text(cx + tw / 2 + 16, bot, text=self._dash_num(it.get("min")),
                      anchor="w", fill=SUBTEXT, font=self._dash_f(TINY))
        # 右边读数：按剩下的宽度收字号，220.4 这种长数字也不会顶到卡片外
        rvx = x + w * 0.74
        rmax = max(_dp(46), (x + w - _dp(14)) - (cx + tw / 2 + _dp(14)))
        show = self._dash_num(v)
        c.create_text(rvx, (top + bot) / 2 - 10, text=show, fill=TEXT,
                      font=("Consolas",
                            min(20, self._dash_fit_size(show, rmax, "Consolas", 20)),
                            "bold"))
        c.create_text(rvx, (top + bot) / 2 + 14, text=unit, fill=SUBTEXT, font=self._dash_f(SMALL))
        c.create_text(rvx, (top + bot) / 2 + 34, text="%d%%" % round(r * 100),
                      fill=SUBTEXT, font=self._dash_f(TINY))
        _, _, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        c.create_text(x + w / 2, y + h - _dp(14),
                      text=("数据项 %s" % nm) if nm else "（未绑定数据项）",
                      fill=SUBTEXT, font=self._dash_f(SMALL))

    def _dash_num_card(self, c, x, y, w, h, it, v, txt, unit):
        """数值卡片（Web 风格）：大数字 + 小单位 + 灰色数据项名，字宽自适应不撑出卡片"""
        show = self._dash_num(v) if v is not None else (txt or "—")
        size = min(self._dash_fs(26), self._dash_fit_size(show, w - _dp(30), "Consolas", self._dash_fs(26)))
        c.create_text(x + w / 2, y + h / 2 - 14, text=show, fill=TEXT,
                      font=("Consolas", size, "bold"))
        if unit:
            c.create_text(x + w / 2, y + h / 2 + 22, text=unit, fill=SUBTEXT, font=self._dash_f(SMALL))
        _, _, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        c.create_text(x + w / 2, y + h - _dp(16), text=nm or "（未绑定数据项）", fill=SUBTEXT, font=self._dash_f(SMALL))

    def _dash_attitude(self, c, x, y, w, h, it):
        """姿态模型：天地背景固定不动，3D 飞机按横滚 / 俯仰 / 航向转（跟读数严格对应）"""
        import math
        r_v, _, _ = self._dash_val(it.get("chan"), it.get("idx", -1))     # 横滚
        p_v, _, _ = self._dash_val(it.get("chan"), it.get("p2", -1))      # 俯仰
        h_v, _, _ = self._dash_val(it.get("chan"), it.get("p3", -1))      # 航向
        # 三个轴各自的范围：横滚 → ±90°、俯仰 → ±45°、航向 → 0~360°
        rr = self._dash_ratio(it, r_v, "rlo", "rhi", -90.0, 90.0)
        pr = self._dash_ratio(it, p_v, "plo", "phi", -90.0, 90.0)
        hr = self._dash_ratio(it, h_v, "hlo", "hhi", 0.0, 360.0)
        roll = -90.0 + 180.0 * rr if r_v is not None else 0.0
        pitch = -90.0 + 180.0 * pr if p_v is not None else 0.0
        head = 360.0 * hr if h_v is not None else 0.0
        # 取反：把算出来的角度直接改号（地平线、飞机、下方读数一起跟着变）
        if it.get("rinv"):
            roll = -roll
        if it.get("pinv"):
            pitch = -pitch

        top = y + _dp(34)
        bot = y + h - _dp(48)                  # 下面给两行读数留位置（1 格高也不挤出去）
        side = max(_dp(64), min(w - _dp(24), bot - top))
        cx = x + w / 2
        cy = top + (bot - top) / 2
        b0x, b0y, b1x, b1y = cx - side / 2, cy - side / 2, cx + side / 2, cy + side / 2

        # 相机是固定的外部视角：天地背景不动，全部姿态都由 3D 飞机表达。
        # （以前地平线跟着横滚转、还跟着俯仰平移，等于和飞机重复算了一遍，看着就「跟数值不符」）
        ang = 0.0
        ux, uy = math.cos(ang), math.sin(ang)          # 地平线方向
        nx, ny = -math.sin(ang), math.cos(ang)         # 地平线的法向（向下为正）
        off = 0.0
        pcx, pcy = cx, cy

        # 天地背景：天顶暗 → 地平线亮 → 地面渐深，整块交给 Pillow 画（渐变 + 刻度 + 圆角裁切），
        # 逐行铺 Canvas 线在高分屏上会一条条看出台阶
        rad_c = 12.0                      # 天地窗口也做成圆角，跟别的卡片一个观感
        bw = int(round(b1x - b0x))
        bh = int(round(b1y - b0y))

        def paint(d, ss, img):
            W2, H2 = bw * ss, bh * ss
            mid = (pcy - b0y) * ss
            up = max(1.0, mid)
            dn = max(1.0, H2 - mid)
            for yy in range(H2):
                if yy < mid:
                    col = _rgb_hex(_lerp_rgb(DASH_SKY_TOP, DASH_SKY_HOR, yy / up))
                else:
                    col = _rgb_hex(_lerp_rgb(DASH_GND_HOR, DASH_GND_BOT, (yy - mid) / dn))
                d.line([(0, yy), (W2, yy)], fill=col)
            for k in (-30, -20, -10, 10, 20, 30):          # 俯仰刻度（每 10° 一条）
                yy = (pcy + k * (side / 90.0) - b0y) * ss
                if yy < 0 or yy > H2:
                    continue
                frac = 1.0 if k % 20 == 0 else 0.62
                half = (b1x - b0x) / 2.0 * frac * ss
                d.line([(W2 / 2.0 - half, yy), (W2 / 2.0 + half, yy)], fill=SUBTEXT,
                       width=max(1, int(round(ss))))
            d.line([(0, mid), (W2, mid)], fill=DASH_ACC,          # 地平线
                   width=max(2, int(round(2 * ss))))
            mask = _PILImage.new("L", (W2, H2), 0)                # 圆角遮罩：四角裁掉
            _PILDraw.Draw(mask).rounded_rectangle([0, 0, W2 - 1, H2 - 1],
                                                  radius=rad_c * ss, fill=255)
            img.putalpha(mask)
            _PILDraw.Draw(img).rounded_rectangle([0, 0, W2 - 1, H2 - 1],
                                                 radius=rad_c * ss, outline=BORDER,
                                                 width=max(1, int(round(ss))))

        if not self._dash_pic(c, ("sky", bw, bh), bw, bh, paint, b0x, b0y, ss=3):
            # 没有 Pillow：退回逐行铺（边缘略硬）
            span_up = max(1.0, pcy - b0y)
            span_dn = max(1.0, b1y - pcy)
            for yy in range(int(b0y), int(b1y) + 1):
                if yy < pcy:
                    col = _rgb_hex(_lerp_rgb(DASH_SKY_TOP, DASH_SKY_HOR,
                                             (yy - b0y) / span_up))
                else:
                    col = _rgb_hex(_lerp_rgb(DASH_GND_HOR, DASH_GND_BOT,
                                             (yy - pcy) / span_dn))
                c.create_line(b0x, yy, b1x, yy, fill=col)
            c.create_line(b0x, pcy, b1x, pcy, fill=DASH_ACC, width=2)
            self._dash_rrect(c, b0x, b0y, b1x, b1y, rad_c, fill="", outline=BORDER)
        # 方位参照：机头朝屏幕里侧 = 正北（N 在上边），向右 = 正东，用来对比航向读数
        c.create_text(cx, b0y + 13, text="N", fill=SUBTEXT, font=self._dash_f(TINY))
        c.create_text(b1x - _dp(13), cy - _dp(14), text="E", fill=PAL["muted"], font=self._dash_f(TINY))
        c.create_text(cx, b1y - 13, text="S", fill=PAL["muted"], font=self._dash_f(TINY))
        c.create_text(b0x + _dp(13), cy - _dp(14), text="W", fill=PAL["muted"], font=self._dash_f(TINY))
        # 3D 飞机（跟着三轴转）；模型文件缺失时退回老的平面飞机符号
        if not self._dash_air(c, cx, cy, side * 0.352, roll, pitch, head,
                              box=(b0x, b0y, b1x, b1y), q=it.get("q") or "high"):
            c.create_line(b0x + side * 0.12, cy, cx - _dp(10), cy, fill=WARN, width=_dp(2))
            c.create_line(cx + _dp(10), cy, b1x - side * 0.12, cy, fill=WARN, width=_dp(2))
            c.create_line(cx, cy - _dp(6), cx, cy + _dp(6), fill=WARN, width=_dp(2))
            c.create_oval(cx - _dp(2), cy - _dp(2), cx + _dp(2), cy + _dp(2), fill=WARN, outline="")

        # 下方读数：卡片只占 1 格，宽 240 上下，用 TINY 才塞得下三轴
        ty = b1y + 12
        u_r = self._dash_unit(it.get("chan"), it.get("idx", -1)) or "°"
        u_p = self._dash_unit(it.get("chan"), it.get("p2", -1)) or "°"
        u_h = self._dash_unit(it.get("chan"), it.get("p3", -1)) or "°"
        if r_v is None and p_v is None:
            # 没绑项：提示写在读数那一行，别压在天地窗口上挡飞机
            c.create_text(cx, ty, text="没绑横滚 / 俯仰项", fill=SUBTEXT, font=self._dash_f(TINY))
        else:
            c.create_text(cx, ty, text="横滚 %s%s   俯仰 %s%s" % (
                self._dash_num(roll), u_r, self._dash_num(pitch), u_p), fill=TEXT, font=self._dash_f(TINY))
            if h_v is not None:
                c.create_text(cx, ty + 13, text="航向 %s%s" % (self._dash_num(head), u_h),
                              fill=SUBTEXT, font=self._dash_f(TINY))

    def _dash_air(self, c, cx, cy, half, roll, pitch, head, box=None, q="high"):
        """把低模飞机按三轴转起来画到 Canvas 上：先转姿态，再用固定相机做正交投影。

        q: 渲染质量 —— high 3× 超采样 / std 2× / fast 不用 Pillow，直接逐面画三角形。
        （fast 也照样有渐变天地和逐面连续着色，只是边缘硬一点）

        模型坐标：+X 机头、+Y 机背、+Z 右翼。
        姿态就是三次旋转：横滚绕机身轴（右翼下沉为正）、俯仰绕翼展轴（抬头为正）、
        航向绕竖轴（右转为正）；相机固定在机尾正后方略高一点（方位角 0），是独立的第二个变换。
        方位角取 0 是为了「0° 0° 0°」就是标准姿态：机头正对屏幕里侧（正北）、左右对称、
        俯仰 / 横滚都在中间——相机偏一点，静止状态看着就是歪的，读数再对也对不上。
        返回 False 表示没有模型可用。
        """
        if not DASH_AIR_V or not DASH_AIR_F:
            return False
        cr, sr = math.cos(math.radians(roll)), math.sin(math.radians(roll))
        cp, sp = math.cos(math.radians(pitch)), math.sin(math.radians(pitch))
        ch, sh = math.cos(math.radians(head)), math.sin(math.radians(head))

        def rot(x, y, z):
            y, z = y * cr - z * sr, y * sr + z * cr          # 横滚：绕机身轴（+X）
            x, y = x * cp - y * sp, x * sp + y * cp          # 俯仰：绕翼展轴（+Z）
            x, z = x * ch - z * sh, x * sh + z * ch          # 航向：绕竖轴（+Y）
            return x, y, z

        # 相机方向（从飞机指向相机）：正后方 + 略高，方位角 0 → 0°,0°,0° 就是标准姿态
        cd = (-0.97, 0.243, 0.0)                             # 约 14° 俯视，左右完全对称
        cl = math.sqrt(sum(v * v for v in cd)) or 1.0
        cd = (cd[0] / cl, cd[1] / cl, cd[2] / cl)
        rg = (cd[2], 0.0, -cd[0])                            # 屏幕右 = 上 × 相机方向
        rl = math.sqrt(rg[0] * rg[0] + rg[2] * rg[2]) or 1.0
        rg = (rg[0] / rl, 0.0, rg[2] / rl)
        up = (cd[1] * rg[2] - cd[2] * rg[1],                  # 屏幕上 = 相机方向 × 右
              cd[2] * rg[0] - cd[0] * rg[2],
              cd[0] * rg[1] - cd[1] * rg[0])

        def proj(p):
            sx = p[0] * rg[0] + p[1] * rg[1] + p[2] * rg[2]
            sy = p[0] * up[0] + p[1] * up[1] + p[2] * up[2]
            dz = p[0] * cd[0] + p[1] * cd[1] + p[2] * cd[2]  # 越大越靠近相机
            return cx + sx * s, cy - sy * s, dz

        px = [rot(*v) for v in DASH_AIR_V]
        lx, ly, lz = -0.38, 0.78, 0.50                       # 光从左上前方打过来
        ln = math.sqrt(lx * lx + ly * ly + lz * lz) or 1.0
        lx, ly, lz = lx / ln, ly / ln, lz / ln
        # 高光用「光 + 视线」的半角向量（Blinn-Phong）：机身上沿才会有一条细亮边
        hx, hy, hz = lx + cd[0], ly + cd[1], lz + cd[2]
        hn = math.sqrt(hx * hx + hy * hy + hz * hz) or 1.0
        hx, hy, hz = hx / hn, hy / hn, hz / hn
        s = half * 2.0
        faces = []
        for k, f in enumerate(AIR_FACES):
            nx, ny, nz = rot(*AIR_NORMALS[k])
            facing = nx * cd[0] + ny * cd[1] + nz * cd[2]
            # 背面剔除只对封闭件做：封闭壳的背面一定被正面挡住，剔了才不会透过机身看到另一侧机翼。
            # 开边薄片（整流罩、天线、起落架小件）没有里外，剔了就会在某些角度整块消失，两个面都画。
            if facing <= 0.02 and AIR_CULL[k]:
                continue
            if facing < 0.0:                  # 薄片翻到背面时把法向掉个头再打光，免得一片死黑
                nx, ny, nz = -nx, -ny, -nz
                facing = -facing
            d = nx * lx + ny * ly + nz * lz
            if d < 0.0:
                d = 0.0
            # 半球环境光 + 方向光 + 一点高光：朝上的面亮、侧面中等、肚子暗。
            # 环境项抬高到 0.30，再用 0.78 次幂把阴面提一档：
            # 彩色涂装的背光面既不会黑成一团丢色相，白色机身也不会灰得发脏
            kk = (0.30 + 0.26 * max(0.0, ny) + 0.40 * d) ** 0.78
            spc = nx * hx + ny * hy + nz * hz
            if spc > 0.0:
                kk += 0.20 * (spc ** 28)
            base = (AIR_BASE[k] if AIR_BASE
                    else AIR_RGB[min(len(AIR_RGB) - 1, int(AIR_FLAT[k] or 0))])
            rgb = (min(255, int(base[0] * kk)), min(255, int(base[1] * kk)),
                   min(255, int(base[2] * kk)))
            pts = []
            depth = 0.0
            for i in f:
                q = proj(px[i])
                depth += q[2]
                pts.append((q[0], q[1]))
            # 投影后面积太小的面直接丢掉，不然小块零件在缩略图上就是一堆噪点
            area = 0.0
            n_pt = len(pts)
            for j in range(n_pt):
                x1, y1 = pts[j]
                x2, y2 = pts[(j + 1) % n_pt]
                area += x1 * y2 - x2 * y1
            if abs(area) * 0.5 < 0.8:
                continue
            faces.append((depth / len(f), pts, rgb))
        faces.sort(key=lambda t: t[0])                        # 远的先画，近的压上去

        # 渲染质量：高清 / 标准用 Pillow 超采样出图（斜边没有锯齿），快速直接逐面画三角形。
        # 同一块仪表、同一姿态、同一尺寸的图直接复用上一帧，别每 400 ms 重新光栅化一遍
        ss = DASH_AIR_SS.get(str(q or "high"), 3)
        if box and _PIL_AIR and ss and not getattr(self, "_closing", False):
            bkey = tuple(int(round(v)) for v in box)
            key = (bkey, round(cx, 1), round(cy, 1), round(half, 1), ss,
                   round(roll, 2), round(pitch, 2), round(head, 2))
            cache = getattr(self, "_att_cache", None)
            if cache is None:
                cache = self._att_cache = {}
            hit = cache.get(id(c))
            if hit is not None and hit[0] == key:
                c.create_image(bkey[0], bkey[1], image=hit[1], anchor="nw")
                return True
            try:
                tkimg = self._dash_air_img(c, bkey, faces, ss)
            except Exception:
                tkimg = None                                  # 出图失败就退回逐面画三角形
            if tkimg is not None:
                cache[id(c)] = (key, tkimg)
                c.create_image(bkey[0], bkey[1], image=tkimg, anchor="nw")
                return True
        cache = getattr(self, "_att_cache", None)
        if cache is not None:
            cache.pop(id(c), None)                            # 改回逐面画，旧图顺手扔掉

        for _, pts, rgb in faces:
            if box:
                pts = _clip_rect(pts, *box)
                if len(pts) < 3:
                    continue
            coords = []
            for pt in pts:
                coords.append(pt[0])
                coords.append(pt[1])
            col = _rgb_hex(rgb)
            c.create_polygon(coords, fill=col, outline=col)
        return True

    def _dash_air_img(self, c, box, faces, ss=3):
        """把算好的三角面画进一张 ss 倍大图再缩回 1×，返回 ImageTk.PhotoImage（失败返回 None）。

        只画飞机本体，天地背景仍由 Canvas 逐行铺渐变；图片按方框大小生成，
        超出的部分天然被裁掉，不用逐面做多边形裁剪。
        """
        x0, y0, x1, y1 = box
        w = int(round(x1 - x0))
        h = int(round(y1 - y0))
        if w < 8 or h < 8:
            return None
        ss = max(1, int(ss))
        # 大悬浮窗别硬上 3×：光栅图控制在 300 万像素以内，否则一帧几十 MB 会把界面拖死
        while ss > 1 and (w * ss) * (h * ss) > 3000000:
            ss -= 1
        img = _PILImage.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
        dr = _PILDraw.Draw(img)
        for _, pts, rgb in faces:
            if len(pts) < 3:
                continue
            poly = [((px - x0) * ss, (py - y0) * ss) for px, py in pts]
            fill = rgb + (255,)
            dr.polygon(poly, fill=fill, outline=fill)         # 带同色描边，消掉三角形之间的细缝
        if ss > 1:
            img = img.resize((w, h), _PILImage.LANCZOS)
        return _PILImageTk.PhotoImage(img)

    # ---------- 选中 / 增删改 ----------
    def _dash_at(self, ex, ey):
        for x, y, w, h, i in getattr(self, "_dash_boxes", ()):
            if x <= ex <= x + w and y <= ey <= y + h:
                return i
        return -1

    def _dash_xy(self, event):
        """鼠标位置换成画布坐标（仪表多了能滚动，滚过之后必须以画布坐标算，否则点哪都不是那块）"""
        c = getattr(self, "dash_canvas", None)
        try:
            return c.canvasx(event.x), c.canvasy(event.y)
        except Exception:
            return event.x, event.y

    def _dash_snap_to(self, i):
        """把第 i 块仪表滚进可视区（新加的仪表别停在屏幕外面点不到）"""
        c = getattr(self, "dash_canvas", None)
        if c is None:
            return
        box = next((b for b in getattr(self, "_dash_boxes", ()) if b[4] == i), None)
        if not box:
            return
        y, h = box[1], box[3]
        try:
            reg = str(c.cget("scrollregion")).split()
            total = float(reg[3]) if len(reg) == 4 else 0.0
            if total <= 0:
                return
            top = c.canvasy(0)
            view = c.winfo_height()
            if y < top + 4 or y + h > top + view - 4:
                c.yview_moveto(max(0.0, min(1.0, (y - 8) / total)))
        except Exception:
            pass

    def _dash_click(self, event):
        ex, ey = self._dash_xy(event)
        i = self._dash_at(ex, ey)
        if i >= 0:
            box = next((bx for bx in getattr(self, "_dash_boxes", ()) if bx[4] == i), None)
            act = ""
            if box:
                act = self._dash_hot_hit(self.dash_items[i], box[2], box[3],
                                         ex - box[0], ey - box[1])
            if act:
                self._dash_sel = i
                self._dash_draw()
                it = self.dash_items[i]
                self._dash_cancel_pending()
                if act == "btn" and self._dash_btn_mode(it) == "pulse":
                    self._dash_btn_press(it)      # 复位：按下马上写 1，抬手再写 0
                    return
                # 等一小会儿再动手：如果紧接着来了双击（要改参数），就把这次动作取消掉
                self._dash_pending = self.root.after(260,
                                                     lambda a=act, t=it: self._dash_act(a, t))
                return
        if i != self._dash_sel:
            self._dash_sel = i
            self._dash_draw()

    def _dash_cancel_pending(self):
        job = getattr(self, "_dash_pending", None)
        self._dash_pending = None
        if job:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass

    def _dash_motion(self, event):
        """落在可点区域上就变成小手，让「这里能点」一眼看得出来"""
        cur = ""
        ex, ey = self._dash_xy(event)
        i = self._dash_at(ex, ey)
        if i >= 0:
            box = next((bx for bx in getattr(self, "_dash_boxes", ()) if bx[4] == i), None)
            if box and self._dash_hot_hit(self.dash_items[i], box[2], box[3],
                                          ex - box[0], ey - box[1]):
                cur = "hand2"
        try:
            self.dash_canvas.configure(cursor=cur)
        except Exception:
            pass

    def _dash_btn_rect(self, w, h):
        """按钮仪表那颗按钮的位置：画和点击判定共用这一套数字，改一处就够了"""
        bh = max(54, min(88, h - 172))
        room = (h - 40) - (bh + 56)
        by0 = 40 + max(0, room / 2.0)
        return 16, by0, w - 32, bh

    def _dash_hot_hit(self, it, w, h, ex, ey):
        """这块仪表上这个点算哪个动作：只有按钮仪表有 "btn"；读写卡片写靠输入框，没有可点区域"""
        kind = it.get("kind")
        if kind == "btn":
            bx, by, bw, bh = self._dash_btn_rect(w, h)
            if bx <= ex <= bx + bw and by <= ey <= by + bh:
                return "btn"
            return ""
        return ""

    def _dash_act(self, act, it):
        """点下去要干的事：按钮写线圈；读一次 / 持续读从参数框里点，也走这里"""
        if act == "btn":
            mode = self._dash_btn_mode(it)
            if mode == "latch":
                self._dash_btn_latch(it)
            elif mode == "single":
                self._dash_fire(it, quiet=True)
            # pulse（复位）的 1 / 0 在按下、抬起时已经各写了一条
        elif act == "read":
            self._dash_card_read(it)
        elif act == "poll":
            self._dash_card_poll(it)

    # ---------- 按钮的三种动作：单次写 / 自锁 / 复位 ----------
    def _dash_btn_mode(self, it):
        """按钮方式：single 单次写 / latch 自锁 / pulse 复位"""
        m = str(it.get("bmode") or "single")
        return m if m in ("single", "latch", "pulse") else "single"

    def _dash_btn_latch(self, it):
        """自锁：按一下写 1，再按一下写 0（按一次翻一次）"""
        lv = getattr(self, "_btn_lv", None)
        if lv is None:
            lv = self._btn_lv = {}
        key = self._dash_wkey(it)
        now = 0 if lv.get(key, 0) else 1
        lv[key] = now
        self._dash_fire(it, quiet=True, val=str(now))

    def _dash_btn_press(self, it):
        """复位按钮：按下先写 1"""
        if self._dash_btn_mode(it) != "pulse":
            return
        self._dash_pulse = it
        self._dash_fire(it, quiet=True, val="1")

    def _dash_btn_release(self, it):
        """复位按钮：抬起补一条 0"""
        if getattr(self, "_dash_pulse", None) is not it:
            return
        self._dash_pulse = None
        self._dash_fire(it, quiet=True, val="0")

    def _dash_release(self, event):
        """主界面松手：复位按钮补一条 0（点完拖出按钮区也照样复位）"""
        it = getattr(self, "_dash_pulse", None)
        if it is not None:
            self._dash_btn_release(it)

    def _dash_float_release(self, rec):
        """悬浮窗里松手：同上"""
        it = rec.get("item")
        if it is not None:
            self._dash_btn_release(it)

    # ---------- 卡片上的读：读一次 / 持续读（原来左栏那块面板的功能） ----------
    def _dash_card_rd(self, it):
        """卡片对应的读参数：按钮 → 线圈，读写卡片 → 保持寄存器"""
        kind = "coil" if it.get("kind") == "btn" else "reg"
        src = "mt" if it.get("wchan") == "mt" else "mb"
        slave = int(float(str(it.get("wslave", 1)).strip() or 1))
        addr = int(float(str(it.get("waddr", 0)).strip() or 0))
        try:
            num = int(float(str(it.get("wnum", 1)).strip() or 1))
        except (TypeError, ValueError):
            num = 1
        num = max(1, min(num, 2000 if kind == "coil" else 125))
        return {"kind": kind, "src": src, "slave": slave, "addr": addr, "num": num}

    def _dash_card_poll_on(self, it):
        """这张卡片的读命令现在在轮询表里吗？"""
        try:
            t = self._dash_card_rd(it)
        except (TypeError, ValueError):
            return False
        key = self._wr_poll_frame(t["kind"], t["slave"], t["addr"], t["num"])
        key = key.replace(" ", "").upper()
        return any((x.get("frame") or "").replace(" ", "").upper() == key
                   for x in getattr(self, "mb_items", []))

    def _dash_card_read(self, it):
        """读一次：把这张卡片地址上的值读回来，结果显示在卡片底部"""
        try:
            t = self._dash_card_rd(it)
        except (TypeError, ValueError):
            return
        self._dash_wres[self._dash_wkey(it)] = {"pending": True, "read": True,
                                                "kind": t["kind"]}
        self._dash_draw()
        self._dash_float_draw_all()
        self.mb_send_op(t["src"], {"op": "read", "kind": t["kind"], "slave": t["slave"],
                                   "addr": t["addr"], "num": t["num"],
                                   "key": self._dash_wkey(it)})

    def _dash_poll_set(self, it, on):
        """把这台仪表的读命令加进（on=True）/ 撤出（on=False）轮询表；返回有没有真的改动"""
        try:
            t = self._dash_card_rd(it)
        except (TypeError, ValueError):
            return False
        frame = self._wr_poll_frame(t["kind"], t["slave"], t["addr"], t["num"])
        key = frame.replace(" ", "").upper()
        same = [x for x in getattr(self, "mb_items", [])
                if (x.get("frame") or "").replace(" ", "").upper() == key]
        ch = "tcp" if t.get("src") == "mt" else "rtu"    # 路跟着仪表的写通道走，别一律 R+T
        ms = self._wr_poll_ms()
        try:                                   # 仪表自己存了周期就用它（「读线圈」格里填的）
            _p = int(float(str(it.get("wpoll") or "").strip()))
            if 20 <= _p <= 60000:
                ms = _p
        except (TypeError, ValueError):
            pass
        if on and same:
            # 已经有了：只把「仪表自己挂的」那条的路 / 周期对齐一下，别的（用户手加的）不动
            fixed = False
            for x in same:
                if x.get("auto") == "dash":
                    if x.get("ch") != ch:
                        x["ch"] = ch
                        fixed = True
                    if str(x.get("poll")) != str(ms):
                        x["poll"] = str(ms)
                        fixed = True
            if fixed:
                self._after_mb_items_changed()      # 换快照就够了，不用重启轮询
            return False
        if on:
            self.mb_items.append({"frame": frame, "kind": "u16", "scale": "1", "bias": "0",
                                  "order": "ABCD",
                                  "names": "", "units": "", "poll": str(ms),
                                  "on": True, "ch": ch, "auto": "dash"})
            msg = "每 %d ms 读一次 %s" % (ms, frame)
        elif same:
            drop = [x for x in same if x.get("auto") == "dash"]
            if not drop:                    # 表里那条是用户手加的，别替他删
                return False
            self.mb_items = [x for x in self.mb_items if x not in drop]
            msg = "已停止：不再轮询 %s" % frame
        else:
            return False
        self._dash_wres[self._dash_wkey(it)] = {"info": True, "ts": time.time(),
                                                "text": msg}
        self._after_mb_items_changed()          # 正在轮询就按新表走（换快照，不重启线程）
        self._dash_draw()
        self._dash_float_draw_all()
        return True

    def _dash_card_poll(self, it):
        """切换：不在轮询表里就加进去，已经在就撤掉"""
        return self._dash_poll_set(it, not self._dash_card_poll_on(it))

    def _dash_fire(self, it, quiet=False, val=None):
        """按下按钮 / 卡片输入框回车：把值真的写到从站上去"""
        if it.get("kind") not in DASH_WRITE_KINDS:
            return
        src = "mt" if it.get("wchan") == "mt" else "mb"
        kind = "coil" if it.get("kind") == "btn" else "reg"
        try:
            slave = int(float(str(it.get("wslave", 1)).strip() or 1))
            addr = int(float(str(it.get("waddr", 0)).strip() or 0))
            _v = it.get("wval", "1") if val is None else val
            raw = [s.strip() for s in str(_v).replace("，", ",").split(",")
                   if s.strip()]
            if kind == "coil":
                vals = [self._wr_bit(s) for s in raw]
            else:
                vals = [self._wr_int(s, 0, -32768, 65535, "寄存器值") for s in raw]
            if not vals:
                raise ValueError("预设值是空的")
        except ValueError as e:
            self._dash_wres[self._dash_wkey(it)] = {"ok": False, "msg": str(e),
                                                    "ts": time.time()}
            self._dash_draw()
            if not quiet:
                self._warn_box("写入参数有误", str(e))
            return
        self._dash_wres[self._dash_wkey(it)] = {"pending": True}
        self._dash_draw()
        try:                                   # 悬浮窗里的按钮跟着换色（0 态 / 1 态）
            self._dash_float_draw_all()
        except Exception:
            pass
        self.mb_send_op(src, {"op": "write", "kind": kind, "slave": slave, "addr": addr,
                              "values": vals, "key": self._dash_wkey(it)})

    def _dash_dbl(self, event):
        self._dash_cancel_pending()          # 双击是「改参数」，别顺带把值写下去
        ex, ey = self._dash_xy(event)
        i = self._dash_at(ex, ey)
        if i >= 0:
            self._dash_sel = i
            self._dash_dialog(i)

    def _dash_del(self):
        i = self._dash_sel
        if not (0 <= i < len(self.dash_items)):
            self._warn_box("提示", "先点一块仪表选中，再点「删除选中」")
            return
        del self.dash_items[i]
        self._dash_sel = min(i, len(self.dash_items) - 1)
        self._save_config()
        self._dash_float_prune()
        self._dash_draw()

    def _dash_clear(self):
        if self.dash_items and not self._ask_box(
                "清空仪表", "清空全部 %d 块仪表？" % len(self.dash_items), ok_text="清空"):
            return
        self.dash_items = []
        self._dash_sel = -1
        self._save_config()
        self._dash_float_prune()
        self._dash_draw()

    # ---------- 仪表的悬浮窗：一块仪表一个独立窗口 ----------
    def _dash_float_selected(self):
        i = self._dash_sel
        if not (0 <= i < len(self.dash_items)):
            self._warn_box("提示", "先点一块仪表选中（或直接右键那块仪表），再点「悬浮选中」")
            return
        fl = self._dash_float_of(self.dash_items[i])
        if fl:                                    # 已经弹在外面了：再点一次就收回来
            self._dash_float_close(fl)
            return
        self._dash_float_open(i)

    def _dash_rclick(self, event):
        ex, ey = self._dash_xy(event)
        i = self._dash_at(ex, ey)
        if i >= 0:
            self._dash_sel = i
            self._dash_draw()
            self._dash_float_open(i)

    def _dash_float_of(self, it):
        for f in list(getattr(self, "dash_floats", None) or []):
            if f["item"] is it:
                return f
        return None

    def _dash_float_open(self, idx):
        """把第 idx 块仪表弹成独立窗口（同一个仪表只开一个，再点就把它提到前面）"""
        if not (0 <= idx < len(self.dash_items)):
            return
        it = self.dash_items[idx]
        old = self._dash_float_of(it)
        if old:
            try:
                old["win"].deiconify()
                old["win"].lift()
                old["win"].focus_force()
            except Exception:
                pass
            return

        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        # 名称只写在系统标题栏里：画布内不再重复一份，也不再自画第二颗关闭 X
        top.title("%s" % (it.get("name") or DASH_KIND_NAME.get(it.get("kind"), "仪表")))
        top.configure(bg=BG)
        kind = it.get("kind")
        w0, h0 = (460, 520) if kind == "attitude" else ((330, 240) if kind == "num" else (380, 360))
        # 新窗口从主窗右侧依次错开，别全叠在同一个点上
        try:
            bx = self.root.winfo_rootx() + self.root.winfo_width() - 60
            by = self.root.winfo_rooty() + 60
        except Exception:
            bx, by = 200, 160
        off = (len(self.dash_floats) % 6) * 34
        px, py = bx + off, by + off
        try:                                  # 别弹到屏幕外头去：四周留边，标题栏和关闭按钮一定露出来
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            w0 = max(240, min(w0, sw - 48))
            h0 = max(200, min(h0, sh - 96))
            px = max(24, min(px, sw - w0 - 24))
            py = max(24, min(py, sh - h0 - 72))
        except Exception:
            pass
        top.geometry("%dx%d+%d+%d" % (w0, h0, px, py))
        top.minsize(_dp(240), _dp(200))
        # 不设 transient：主界面缩放 / 最小化都别牵连它
        # 无卡片外框：画布直接铺满窗口，底色跟窗口一致，仪表像浮在窗口里；
        # 窗口内不放标题文字、也不放第二颗关闭按钮，只留表盘和一个淡色通道标签
        cv = tk.Canvas(top, bg=BG, highlightthickness=0, bd=0)
        cv.pack(fill="both", expand=True)
        rec = {"item": it, "win": top, "canvas": cv}
        self.dash_floats.append(rec)
        self._dash_draw()                     # 本体那块让出位置
        cv.bind("<Configure>", lambda e, r=rec: self._dash_float_soon(r))
        cv.bind("<Button-1>", lambda e, r=rec: self._dash_float_click(e, r))
        cv.bind("<Double-1>", lambda e, r=rec: self._dash_float_dbl(r))
        cv.bind("<ButtonRelease-1>", lambda e, r=rec: self._dash_float_release(r))
        cv.bind("<Button-3>", lambda e, r=rec: self._dash_float_menu(e, r))
        cv.bind("<Motion>", lambda e, r=rec: self._dash_float_hover(e, r))
        top.protocol("WM_DELETE_WINDOW", lambda r=rec: self._dash_float_close(r))
        # Esc / Ctrl+W 也能关：标题栏被别的窗口挡住、或者 X 点不到时不至于关不掉
        top.bind("<Escape>", lambda e, r=rec: self._dash_float_close(r))
        top.bind("<Control-w>", lambda e, r=rec: self._dash_float_close(r))
        top.bind("<Control-W>", lambda e, r=rec: self._dash_float_close(r))
        self._top_show(top, focus=False)
        try:                                  # geometry 真正生效后再画首帧：别先闪一张 200×200 的小表盘
            top.update_idletasks()
            top.update()
        except Exception:
            pass
        self._dash_float_draw(rec)
        try:
            self._dash_tool_state()           # 选中那块弹出来了：工具条那颗按钮变「收回」
        except Exception:
            pass

    def _dash_float_soon(self, rec):
        """悬浮窗拖边改大小也是连发 Configure，同样攒一下再重画"""
        if getattr(self, "_closing", False):
            return
        job = rec.get("resize_job")
        if job:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        try:
            rec["resize_job"] = self.root.after(90, lambda r=rec: self._dash_float_draw(r))
        except Exception:
            rec["resize_job"] = None

    def _dash_float_draw(self, rec):
        cv = rec.get("canvas")
        try:
            if cv is None or not cv.winfo_exists():
                return
        except Exception:
            return
        if getattr(self, "_closing", False):
            return
        job = rec.get("resize_job")               # 自己就是那次「攒着画」，别再留一个
        if job:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
            rec["resize_job"] = None
        it = rec["item"]
        cv.delete("all")
        edits = getattr(self, "_dash_edits", None)
        if edits is not None:
            live = getattr(self, "_dash_edit_live", None)
            if live is not None:
                live[id(cv)] = set()
        w = max(cv.winfo_width(), 60)
        h = max(cv.winfo_height(), 60)
        try:
            self._dash_tile(cv, 0, 0, it, False, w, h, room=0, frame=False)
        except Exception:
            pass
        self._dash_edits_gc(cv)

    # ---------- 关闭：只用系统标题栏那颗 X（右键「收回仪表板」/ Esc / Ctrl+W 作备用） ----------
    # 以前画布右上角还自画了一颗，跟标题栏的 X 叠成两个，看着突兀，现已去掉。
    def _dash_float_xhit(self, w, h, ex, ey):
        return False

    def _dash_float_hover(self, event, rec):
        try:
            rec.get("canvas").configure(cursor="")
        except Exception:
            pass

    def _dash_float_menu(self, event, rec):
        """悬浮窗右键：收回仪表板（跟点 X 一样）/ 改这块仪表的设置"""
        cv = rec.get("canvas")
        try:
            w = max(cv.winfo_width(), 60)
            h = max(cv.winfo_height(), 60)
        except Exception:
            w, h = 380, 360
        menu = tk.Menu(cv, tearoff=0)
        menu.add_command(label="收回仪表板",
                         command=lambda r=rec: self._dash_float_close(r))
        menu.add_command(label="设置这块仪表",
                         command=lambda r=rec: self._dash_float_dbl(r))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        except Exception:
            pass
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    def _dash_float_draw_all(self):
        for rec in list(self.dash_floats):
            self._dash_float_draw(rec)

    def _dash_float_click(self, event, rec):
        """悬浮窗里的按钮 / 读一次 / 持续读照着能点（无外框后画布坐标即仪表内坐标）"""
        cv = rec.get("canvas")
        try:
            w = max(cv.winfo_width(), 60)
            h = max(cv.winfo_height(), 60)
        except Exception:
            return
        act = self._dash_hot_hit(rec["item"], w, h, event.x, event.y)
        if act:
            self._dash_cancel_pending()
            it = rec["item"]
            if act == "btn" and self._dash_btn_mode(it) == "pulse":
                self._dash_btn_press(it)          # 复位：按下写 1，抬手写 0
                return
            self._dash_pending = self.root.after(260,
                                                 lambda a=act, t=it: self._dash_act(a, t))

    def _dash_float_dbl(self, rec):
        """悬浮窗里双击 → 改这块仪表的配置"""
        self._dash_cancel_pending()
        it = rec.get("item")
        for i, cur in enumerate(self.dash_items):
            if cur is it:
                self._dash_sel = i
                self._dash_dialog(i, owner=rec.get("win"))
                return

    def _dash_float_close(self, rec):
        if rec is None or rec.get("_closed"):
            return                            # 点 X、Esc、右键收回可能连着来，只关一次
        rec["_closed"] = True
        job = rec.get("resize_job")           # 还排着的那次重画一起撤掉，别在窗口没了之后再画
        if job:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
            rec["resize_job"] = None
        try:
            if rec in self.dash_floats:
                self.dash_floats.remove(rec)
        except Exception:
            pass
        try:
            self._dash_edits_free(rec.get("canvas"))
        except Exception:
            pass
        try:                                  # 这块画布缓存的那张飞机图一起扔，别留着占内存
            cache = getattr(self, "_att_cache", None)
            if cache is not None:
                cache.pop(id(rec.get("canvas")), None)
        except Exception:
            pass
        try:
            rec["win"].destroy()
        except Exception:
            pass
        try:
            self._dash_draw()                 # 悬浮窗关了，本体把那块还回来
        except Exception:
            pass
        try:
            self._dash_tool_state()           # 工具条那颗按钮跟着从「收回」变回「悬浮选中」
        except Exception:
            pass

    def _dash_float_prune(self):
        """仪表被删 / 被清空时，把对应的悬浮窗一起关掉"""
        for rec in list(self.dash_floats):
            if not any(rec["item"] is it for it in self.dash_items):
                self._dash_float_close(rec)

    def _dash_float_close_all(self):
        for rec in list(self.dash_floats):
            self._dash_float_close(rec)

    def _dash_dialog(self, index=None, owner=None):
        cur = dict(self.dash_items[index]) if isinstance(index, int) and 0 <= index < len(self.dash_items) else {}
        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        top.title("修改仪表" if cur else "添加仪表")
        top.configure(bg=BG)
        # 从悬浮窗双击进来时挂在悬浮窗上：主窗最小化时挂在主窗上，Windows 会把这个
        # 附属窗一起藏掉，而它又拿着 grab —— 表现就是「软件整个点不动」
        host = owner if (owner is not None and self._host_xywh(owner)) else self.root
        if host is self.root and self._host_xywh(self.root) is None:
            host = None                        # 主窗最小化 / 在屏幕外：干脆不挂，独立弹出来
        if host is not None:
            try:
                top.transient(host)
            except Exception:
                pass
        top.resizable(False, False)

        kind_var = tk.StringVar(value=DASH_KIND_NAME.get(cur.get("kind", "dial"), "指针表盘"))
        chan_var = tk.StringVar(value=CHAN_PICK.get(cur.get("chan", "udp"), "UDP"))
        name_var = tk.StringVar(value=cur.get("name", ""))
        is_att = DASH_KIND_KEY.get(cur.get("kind", "dial"), "dial") == "attitude"
        lo0 = cur.get("rlo", -90) if is_att else cur.get("min", 0)
        hi0 = cur.get("rhi", 90) if is_att else cur.get("max", 100)
        min_var = tk.StringVar(value=self._dash_num(lo0))
        max_var = tk.StringVar(value=self._dash_num(hi0))
        p2lo_var = tk.StringVar(value=self._dash_num(cur.get("plo", -90)))
        p2hi_var = tk.StringVar(value=self._dash_num(cur.get("phi", 90)))
        p3lo_var = tk.StringVar(value=self._dash_num(cur.get("hlo", 0)))
        p3hi_var = tk.StringVar(value=self._dash_num(cur.get("hhi", 360)))

        body = tk.Frame(top, bg=BG)
        body.pack(fill="both", expand=True, padx=14, pady=(12, 6))

        def lab(text, r, c):
            w = tk.Label(body, text=text, bg=BG, fg=SUBTEXT, font=SMALL)
            w.grid(row=r, column=c, sticky="e", padx=(0, 8), pady=4)
            return w

        lab("类型", 0, 0)
        kind_box = ttk.Combobox(body, textvariable=kind_var, width=12, state="readonly",
                                values=[n for _, n in DASH_KINDS])
        kind_box.grid(row=0, column=1, sticky="w", pady=4)
        lab("通道", 0, 2)
        chan_box = ttk.Combobox(body, textvariable=chan_var, width=12, state="readonly",
                                values=[CHAN_PICK[k] for k in CHAN_KEYS])
        chan_box.grid(row=0, column=3, sticky="w", pady=4)

        lab("名称", 1, 0)
        ttk.Entry(body, textvariable=name_var, width=30, font=SMALL).grid(
            row=1, column=1, columnspan=3, sticky="w", pady=4)

        l1 = lab("数据项", 2, 0)
        cb1 = ttk.Combobox(body, width=30, state="readonly")
        cb1.grid(row=2, column=1, columnspan=3, sticky="w", pady=4)

        l3 = lab("最小", 3, 0)
        min_entry = ttk.Entry(body, textvariable=min_var, width=10, font=MONO)
        min_entry.grid(row=3, column=1, sticky="w", pady=4)
        l2 = lab("最大", 3, 2)
        max_entry = ttk.Entry(body, textvariable=max_var, width=10, font=MONO)
        max_entry.grid(row=3, column=3, sticky="w", pady=4)

        l4 = lab("俯仰项", 4, 0)
        cb2 = ttk.Combobox(body, width=13, state="readonly")
        cb2.grid(row=4, column=1, sticky="w", pady=4)
        l5 = lab("航向项", 4, 2)
        cb3 = ttk.Combobox(body, width=13, state="readonly")
        cb3.grid(row=4, column=3, sticky="w", pady=4)

        l6 = lab("俯仰最小", 5, 0)
        e6 = ttk.Entry(body, textvariable=p2lo_var, width=10, font=MONO)
        e6.grid(row=5, column=1, sticky="w", pady=4)
        l7 = lab("俯仰最大", 5, 2)
        e7 = ttk.Entry(body, textvariable=p2hi_var, width=10, font=MONO)
        e7.grid(row=5, column=3, sticky="w", pady=4)
        l8 = lab("航向最小", 6, 0)
        e8 = ttk.Entry(body, textvariable=p3lo_var, width=10, font=MONO)
        e8.grid(row=6, column=1, sticky="w", pady=4)
        l9 = lab("航向最大", 6, 2)
        e9 = ttk.Entry(body, textvariable=p3hi_var, width=10, font=MONO)
        e9.grid(row=6, column=3, sticky="w", pady=4)
        att_extra = (l6, e6, l7, e7, l8, e8, l9, e9)

        # 横滚 / 俯仰取反（有些传感器的正负方向跟显示习惯相反，勾一下就行）
        inv_row = tk.Frame(body, bg=BG)
        inv_row.grid(row=7, column=0, columnspan=4, sticky="w", pady=(4, 0))
        rinv_var = tk.BooleanVar(value=bool(cur.get("rinv", False)))
        pinv_var = tk.BooleanVar(value=bool(cur.get("pinv", False)))
        cb_rinv = ckbutton(inv_row, text="横滚取反", variable=rinv_var,
                           style="CKD.TCheckbutton")
        cb_rinv.pack(side="left", padx=(0, 16))
        cb_pinv = ckbutton(inv_row, text="俯仰取反", variable=pinv_var,
                           style="CKD.TCheckbutton")
        cb_pinv.pack(side="left", padx=(0, 16))
        # 渲染质量：高清 / 标准用 Pillow 超采样（边缘更顺、占点 CPU），快速纯 Canvas
        q0 = str(cur.get("q") or "high")
        qname0 = next((n for c_, n in DASH_AIR_Q if c_ == q0), DASH_AIR_Q[0][1])
        q_var = tk.StringVar(value=qname0)
        q_lbl = tk.Label(inv_row, text="渲染", bg=BG, fg=SUBTEXT, font=SMALL)
        q_lbl.pack(side="left")
        q_box = ttk.Combobox(inv_row, textvariable=q_var, width=16, font=SMALL,
                             state="readonly", values=[n for _c, n in DASH_AIR_Q])
        q_box.pack(side="left", padx=(6, 0))
        att_extra = att_extra + (inv_row,)

        # 贴图工业表盘的开源皮肤选择（与 inv_row 共用第 7 行，互斥显示）
        skin_row = tk.Frame(body, bg=BG)
        skin_row.grid(row=7, column=0, columnspan=4, sticky="w", pady=(4, 0))
        _sk0 = str(cur.get("skin") or "hmi")
        skin_var = tk.StringVar(value=next((n for c_, n in DASH_SKINS if c_ == _sk0),
                                           DASH_SKINS[0][1]))
        tk.Label(skin_row, text="皮肤", bg=BG, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Combobox(skin_row, textvariable=skin_var, width=20, font=SMALL,
                     state="readonly", values=[n for _c, n in DASH_SKINS]).pack(side="left", padx=(6, 0))

        hint_lbl = tk.Label(body, text="", bg=BG, fg=SUBTEXT, font=TINY,
                            wraplength=_dp(345), justify="left")
        hint_lbl.grid(row=8, column=0, columnspan=4, sticky="w", pady=(6, 0))

        # ---- 写目标（按钮 / 读写卡片）：这些仪表点一下就会往从站写值 ----
        wchan_var = tk.StringVar(value=CHAN_PICK["mt"] if cur.get("wchan") == "mt" else CHAN_PICK["mb"])
        # 写类型跟仪表类型绑死：按钮 = 线圈，读写卡片 = 保持寄存器
        _k0 = DASH_KIND_KEY.get(cur.get("kind", "dial"), "dial")
        wkind_var = tk.StringVar(value="线圈" if _k0 == "btn" else "保持寄存器")
        wslave_var = tk.StringVar(value=str(cur.get("wslave", 1)))
        waddr_var = tk.StringVar(value=str(cur.get("waddr", 0)))
        wval_var = tk.StringVar(value=str(cur.get("wval", "1")))
        wnum_var = tk.StringVar(value=str(cur.get("wnum", 1)))

        wrow1 = tk.Frame(body, bg=BG)
        wrow1.grid(row=9, column=0, columnspan=4, sticky="w", pady=(6, 0))
        w_chan_lbl = tk.Label(wrow1, text="写通道", bg=BG, fg=SUBTEXT, font=SMALL)
        w_chan_lbl.pack(side="left")
        w_chan_box = ttk.Combobox(wrow1, textvariable=wchan_var, width=12, font=SMALL,
                                  state="readonly", values=(CHAN_PICK["mb"], CHAN_PICK["mt"]))
        w_chan_box.pack(side="left", padx=(6, 12))
        w_kind_lbl = tk.Label(wrow1, text="写类型", bg=BG, fg=SUBTEXT, font=SMALL)
        w_kind_lbl.pack(side="left")
        # 写类型跟仪表类型绑死：按钮 = 线圈，读写卡片 = 保持寄存器，不给选
        tk.Label(wrow1, textvariable=wkind_var, bg=PANEL2, fg=TEXT, font=SMALL,
                 padx=12, pady=3, anchor="center", width=9).pack(side="left", padx=(6, 0))

        wrow2 = tk.Frame(body, bg=BG)
        wrow2.grid(row=10, column=0, columnspan=4, sticky="w", pady=(4, 0))
        w_slave_lbl = tk.Label(wrow2, text="从站", bg=BG, fg=SUBTEXT, font=SMALL)
        w_slave_lbl.grid(row=0, column=0, sticky="w")
        w_slave_ent = ttk.Entry(wrow2, textvariable=wslave_var, width=5, font=MONO,
                                justify="center")
        w_slave_ent.grid(row=0, column=1, sticky="w", padx=(6, 10))
        w_addr_lbl = tk.Label(wrow2, text="地址", bg=BG, fg=SUBTEXT, font=SMALL)
        w_addr_lbl.grid(row=0, column=2, sticky="w")
        w_addr_ent = ttk.Entry(wrow2, textvariable=waddr_var, width=7, font=MONO,
                               justify="center")
        w_addr_ent.grid(row=0, column=3, sticky="w", padx=(6, 10))
        tk.Label(wrow2, text="预设值", bg=BG, fg=SUBTEXT,
                 font=SMALL).grid(row=0, column=4, sticky="w")
        ttk.Entry(wrow2, textvariable=wval_var, width=9, font=MONO,
                  justify="center").grid(row=0, column=5, sticky="w", padx=(6, 8))
        w_num_lbl = tk.Label(wrow2, text="个数", bg=BG, fg=SUBTEXT, font=SMALL)
        w_num_lbl.grid(row=0, column=6, sticky="w")
        w_num_ent = ttk.Entry(wrow2, textvariable=wnum_var, width=4, font=MONO,
                              justify="center")
        w_num_ent.grid(row=0, column=7, sticky="w", padx=(6, 0))
        w_dup = (w_slave_lbl, w_slave_ent, w_addr_lbl, w_addr_ent, w_num_lbl, w_num_ent)

        # ---- 指示灯：什么条件下算「亮」 ----
        thr_var = tk.StringVar(value=str(cur.get("thr", 0.5)))
        lcol_var = tk.StringVar(value=cur.get("lcolor", "绿"))
        linv_var = tk.BooleanVar(value=bool(cur.get("linv", False)))
        lrow = tk.Frame(body, bg=BG)
        lrow.grid(row=11, column=0, columnspan=4, sticky="w", pady=(6, 0))
        tk.Label(lrow, text="亮灯阈值", bg=BG, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(lrow, textvariable=thr_var, width=7, font=MONO,
                  justify="center").pack(side="left", padx=(6, 10))
        tk.Label(lrow, text="颜色", bg=BG, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Combobox(lrow, textvariable=lcol_var, width=4, font=SMALL, state="readonly",
                     values=tuple(n for n, _c in DASH_LAMP_COLORS)).pack(side="left", padx=(6, 10))
        ckbutton(lrow, text="反相（≤阈值才亮）", variable=linv_var,
                 style="CKD.TCheckbutton").pack(side="left")
        w_extra = (wrow1, wrow2)
        l_extra = (lrow,)

        # ---- 按钮方式：点一次写 / 自锁 / 复位 ----
        bmode_var = tk.StringVar(value=DASH_BTN_MODES[0][1])
        for _bc, _bn in DASH_BTN_MODES:
            if _bc == str(cur.get("bmode") or "single"):
                bmode_var.set(_bn)
        brow = tk.Frame(body, bg=BG)
        brow.grid(row=12, column=0, columnspan=4, sticky="w", pady=(8, 0))
        tk.Label(brow, text="按钮方式", bg=BG, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Combobox(brow, textvariable=bmode_var, width=26, font=SMALL, state="readonly",
                     values=[_bn for _bc, _bn in DASH_BTN_MODES]).pack(side="left",
                                                                     padx=(6, 0))
        # ---- 按钮 1 态 / 0 态各显示什么字（留空就用该方式的默认） ----
        t1_var = tk.StringVar(value=str(cur.get("t1") or ""))
        t0_var = tk.StringVar(value=str(cur.get("t0") or ""))
        trow = tk.Frame(body, bg=BG)
        trow.grid(row=13, column=0, columnspan=4, sticky="w", pady=(6, 0))
        tk.Label(trow, text="1 态文字", bg=BG, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(trow, textvariable=t1_var, width=11, font=SMALL).pack(
            side="left", padx=(6, 12))
        tk.Label(trow, text="0 态文字", bg=BG, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(trow, textvariable=t0_var, width=11, font=SMALL).pack(
            side="left", padx=(6, 0))


        def chan_key():
            for k, n in CHAN_PICK.items():
                if n == chan_var.get():
                    return k
            return "udp"

        def fill_items(*_a):
            ch = self.chans.get(chan_key()) or {}
            names = ch.get("names") or []
            units = ch.get("units") or []
            vals = []
            for k, nm in enumerate(names):
                u = units[k] if k < len(units) else ""
                vals.append("%d. %s%s" % (k + 1, nm, (" " + u) if u else ""))
            if not vals:
                vals = ["（这个通道还没有数据项）"]
            for cb, key in ((cb1, "idx"), (cb2, "p2"), (cb3, "p3")):
                cb.configure(values=vals)
                cur_i = cur.get(key)
                if isinstance(cur_i, int) and 0 <= cur_i < len(names):
                    cb.current(cur_i)
                elif names:
                    cb.current(0)
                else:
                    cb.set(vals[0])
            # 姿态模型：没配过就默认 横滚=第1项、俯仰=第2项、航向=第3项
            if not isinstance(cur.get("p2"), int) and len(names) >= 2:
                cb2.current(1)
            if not isinstance(cur.get("p3"), int) and len(names) >= 3:
                cb3.current(2)
            att = DASH_KIND_KEY.get(kind_var.get(), "dial") == "attitude"
            if not name_var.get().strip() and names:
                name_var.set("姿态" if att else names[0])

        def fill_kind(*_a):
            k = DASH_KIND_KEY.get(kind_var.get(), "dial")
            # 名称/单位还是「自动跟第一项」的状态时，切到姿态模型就换成通用的「姿态」、单位留空
            ch = self.chans.get(chan_key()) or {}
            names0 = ch.get("names") or []
            if k == "attitude":
                nm0 = name_var.get().strip()
                if not nm0 or (names0 and nm0 == names0[0]):
                    name_var.set("姿态")
            elif k == "btn":
                if not name_var.get().strip() or (names0 and name_var.get() == names0[0]):
                    name_var.set("按钮")
                wkind_var.set("线圈")
                if str(cur.get("kind") or "") != "btn":
                    wnum_var.set("1")             # 按钮新加出来就一个线圈
                # 按钮是写线圈的，只走 Modbus：通道里不给 UDP，选中的这个就是写通道
                chan_box.configure(values=(CHAN_PICK["mb"], CHAN_PICK["mt"]))
                if chan_var.get() not in (CHAN_PICK["mb"], CHAN_PICK["mt"]):
                    chan_var.set(CHAN_PICK["mb"])
                wchan_var.set(CHAN_PICK["mt"] if chan_var.get() == CHAN_PICK["mt"] else CHAN_PICK["mb"])
            elif k == "lamp":
                if not name_var.get().strip() or (names0 and name_var.get() == names0[0]):
                    name_var.set("指示灯")
            elif k == "card":
                if not name_var.get().strip() or (names0 and name_var.get() == names0[0]):
                    name_var.set("读写卡片")
                wkind_var.set("保持寄存器")     # 卡片只写保持寄存器
            elif not name_var.get().strip() and names0:
                name_var.set(names0[0])
            for wdg in w_extra:
                wdg.grid()
            for wdg in l_extra:
                wdg.grid_remove()
            if k == "attitude":
                l1.configure(text="横滚项")
                l3.configure(text="横滚最小")
                l2.configure(text="横滚最大")
                hint_lbl.configure(
                    text="三轴各填值范围，比例 =（值 − 最小）/（最大 − 最小）折成角度："
                         "横滚 / 俯仰 ±90°、航向 0~360°；「取反」= 反号。飞机跟着角度转，背景不动")
                for wdg in (l4, cb2, l5, cb3) + att_extra:
                    wdg.grid()
                skin_row.grid_remove()
                if min_var.get().strip() in ("", "0") and max_var.get().strip() in ("", "100"):
                    min_var.set("-90")
                    max_var.set("90")
            else:
                l1.configure(text="数据项")
                l3.configure(text="最小")
                l2.configure(text="最大")
                if k == "num":
                    hint_lbl.configure(text="数值卡片直接显示原始值，最小 / 最大不参与计算")
                elif k == "dial":
                    hint_lbl.configure(
                        text="指针表盘：指针在 270° 内按比例扫，过 70% 变黄、90% 变红")
                elif k == "ring":
                    hint_lbl.configure(
                        text="圆环表：整圈按比例填充，中间显示百分比和读数")
                elif k == "thermo":
                    hint_lbl.configure(
                        text="液位柱：像温度计一样从下往上灌，适合液位 / 油量 / 温度")
                elif k == "liquid":
                    hint_lbl.configure(
                        text="波浪液位表：圆形波浪持续起伏，适合水箱 / 油箱 / 料位（开源 MIT）")
                elif k == "minimal":
                    hint_lbl.configure(
                        text="极简环形表：270° 细弧 + 中心读数，移植自开源 svg-gauge（MIT）")
                elif k == "skin":
                    hint_lbl.configure(
                        text="贴图工业表盘：GitHub 开源表盘底图（HMI 圆弧 / 分区色带刻度），"
                             "下方可选皮肤")
                elif k == "lamp":
                    hint_lbl.configure(
                        text="值 ≥ 亮灯阈值就亮（勾反相则相反）；线圈 0 / 1 用阈值 0.5 即可")
                elif k == "btn":
                    hint_lbl.configure(text="1 态主色、0 态变暗，文字可留空。")
                    for wdg in w_extra:
                        wdg.grid()
                elif k == "card":
                    hint_lbl.configure(
                        text="读「数据项」的实时值；输入框回车写入（06 单写 / 10 多写，Esc 恢复）。"
                             "只写保持寄存器；读线圈请加 01 报文")
                else:
                    hint_lbl.configure(
                        text="比例 =（值 − 最小）/（最大 − 最小）")
                for wdg in (l4, cb2, l5, cb3) + att_extra:
                    wdg.grid_remove()
                if k == "skin":
                    skin_row.grid()
                else:
                    skin_row.grid_remove()
                if min_var.get().strip() == "-90" and max_var.get().strip() == "90":
                    min_var.set("0")
                    max_var.set("100")
            if k == "lamp":
                for wdg in w_extra:
                    wdg.grid_remove()
                for wdg in l_extra:
                    wdg.grid()
            elif k not in DASH_WRITE_KINDS:
                for wdg in w_extra:
                    wdg.grid_remove()
            if k != "btn":
                chan_box.configure(values=[CHAN_PICK[x] for x in CHAN_KEYS])
            if k == "btn":
                # 按钮不解析数据项：数据项 / 最小 / 最大 没意义，只留写这一套
                for wdg in (l1, cb1, l3, min_entry, l2, max_entry):
                    wdg.grid_remove()
                w_chan_lbl.pack_forget()          # 上面那个「通道」就是写通道，别出现两个
                w_chan_box.pack_forget()
                brow.grid()
                trow.grid()
                cb1.configure(width=12)            # 写类型就俩字，别拉成 30 格宽
                hint_lbl.grid_configure(row=14)     # 按钮：提示放最底下，别压着写参数
            else:
                for wdg in (l1, cb1, l3, min_entry, l2, max_entry):
                    wdg.grid()
                for wdg in w_dup:
                    wdg.grid()
                w_chan_lbl.pack(side="left", before=w_kind_lbl)
                w_chan_box.pack(side="left", padx=(6, 12), before=w_kind_lbl)
                brow.grid_remove()
                trow.grid_remove()
                cb1.configure(width=30)
                hint_lbl.grid_configure(row=8)
            # 类型切换会增删参数行（姿态 / 皮肤 / 按钮 / 写参数）：窗口已固定 geometry
            # 不会自己长高，这里按实际内容重新贴合高度，别把底部的「确定 / 取消」挤出屏幕
            if top.winfo_ismapped():
                try:
                    top.update_idletasks()
                    _g = top.geometry().split("+")
                    _px, _py = int(_g[1]), int(_g[2])
                    _px, _py, _w, _h = self._clamp_pos(
                        _px, _py, top.winfo_reqwidth(), top.winfo_reqheight())
                    top.geometry("%dx%d+%d+%d" % (_w, _h, _px, _py))
                except Exception:
                    pass

        def chan_pick(*_a):
            fill_items()
            if DASH_KIND_KEY.get(kind_var.get(), "dial") == "btn":
                wchan_var.set(CHAN_PICK["mt"] if chan_var.get() == CHAN_PICK["mt"] else CHAN_PICK["mb"])

        chan_box.bind("<<ComboboxSelected>>", chan_pick)
        kind_box.bind("<<ComboboxSelected>>", fill_kind)
        fill_kind()
        fill_items()

        # 读线圈不在这里配：按钮只管写，读线圈在左栏「Modbus 报文轮询」里加 01 报文

        def cancel(*_a):
            top.destroy()

        try:
            top.protocol("WM_DELETE_WINDOW", cancel)
        except Exception:
            pass

        def ok(*_a):
            kind = DASH_KIND_KEY.get(kind_var.get(), "dial")
            chan = chan_key()
            try:
                vmin = float(min_var.get() or 0)
                vmax = float(max_var.get() or 100)
            except Exception:
                self._warn_box("输入有误", "最小 / 最大要填数字", parent=top)
                return
            if vmax <= vmin:
                vmax = vmin + 1
            names = (self.chans.get(chan) or {}).get("names") or []

            def pick(cb):
                i = cb.current()
                return i if 0 <= i < len(names) else -1

            idx = pick(cb1)
            nm = name_var.get().strip()
            if not nm:
                nm = names[idx] if 0 <= idx < len(names) else "仪表"
            item = {"kind": kind, "name": nm, "chan": chan, "idx": idx,
                    "min": vmin, "max": vmax}
            if kind == "skin":
                item["skin"] = next((c_ for c_, n in DASH_SKINS if n == skin_var.get()), "hmi")
            if kind in DASH_WRITE_KINDS:
                try:
                    wslave = int(float(wslave_var.get() or 1))
                    waddr = int(float(waddr_var.get() or 0))
                except Exception:
                    self._warn_box("输入有误", "写目标的从站 / 地址要填数字", parent=top)
                    return
                if not (1 <= wslave <= 247) or not (0 <= waddr <= 65535):
                    self._warn_box("输入有误", "从站 1~247，地址 0~65535", parent=top)
                    return
                wkind = "coil" if kind == "btn" else "reg"   # 按钮只写线圈，读写卡片只写寄存器
                wval = wval_var.get().strip() or "1"
                try:
                    wnum = int(float(str(wnum_var.get()).strip() or 1))
                except ValueError:
                    self._warn_box("输入有误", "个数要填数字", parent=top)
                    return
                if not (1 <= wnum <= (2000 if wkind == "coil" else 125)):
                    self._warn_box("输入有误", "个数 1~2000（线圈）/ 1~125（寄存器）",
                                           parent=top)
                    return
                try:                                  # 预设值当场校验，别等到点了按钮才报错
                    raw = [s.strip() for s in wval.replace("，", ",").split(",") if s.strip()]
                    if not raw:
                        raise ValueError("预设值是空的")
                    for s in raw:
                        self._wr_bit(s) if wkind == "coil" else self._wr_int(
                            s, 0, -32768, 65535, "寄存器值")
                except ValueError as e:
                    self._warn_box("输入有误", "预设值：%s" % e, parent=top)
                    return
                item.update({"wchan": "mt" if wchan_var.get() == CHAN_PICK["mt"] else "mb",
                             "wslave": wslave, "waddr": waddr, "wkind": wkind,
                             "wval": wval, "wnum": wnum})
                if kind == "btn":
                    bm = "single"
                    for _bc, _bn in DASH_BTN_MODES:
                        if _bn == bmode_var.get():
                            bm = _bc
                    item["bmode"] = bm
                    item["t1"] = t1_var.get().strip()      # 1 态 / 0 态自定义文字（可留空）
                    item["t0"] = t0_var.get().strip()
                    if bm != "single":
                        item["wnum"] = 1          # 自锁 / 复位只写一个线圈
            if kind == "lamp":
                try:
                    thr = float(thr_var.get() or 0.5)
                except Exception:
                    self._warn_box("输入有误", "亮灯阈值要填数字", parent=top)
                    return
                item.update({"thr": thr, "lcolor": lcol_var.get(),
                             "linv": bool(linv_var.get())})
            if kind == "attitude":
                item["p2"] = pick(cb2)
                item["p3"] = pick(cb3)
                try:
                    plo = float(p2lo_var.get() or -90)
                    phi = float(p2hi_var.get() or 90)
                    hlo = float(p3lo_var.get() or 0)
                    hhi = float(p3hi_var.get() or 360)
                except Exception:
                    self._warn_box("输入有误", "俯仰 / 航向的最小、最大要填数字", parent=top)
                    return
                if phi <= plo:
                    phi = plo + 1
                if hhi <= hlo:
                    hhi = hlo + 1
                item.update({"rlo": vmin, "rhi": vmax, "plo": plo, "phi": phi,
                             "hlo": hlo, "hhi": hhi,
                             "rinv": bool(rinv_var.get()), "pinv": bool(pinv_var.get()),
                             "q": next((c_ for c_, n in DASH_AIR_Q if n == q_var.get()),
                                       "high")})
            # 按钮不再自己挂读线圈：老版本留下的那条（auto="dash"）顺手撤掉
            if kind == "btn" and isinstance(index, int) and 0 <= index < len(self.dash_items):
                _old = self.dash_items[index]
                if str(_old.get("kind") or "") == "btn":
                    try:
                        self._dash_poll_set(_old, False)
                    except (TypeError, ValueError):
                        pass
            if isinstance(index, int) and 0 <= index < len(self.dash_items):
                old_it = self.dash_items[index]
                self.dash_items[index] = item
                for f in self.dash_floats:      # 改配置时把悬浮窗接过去，别当成就没这块仪表了
                    if f["item"] is old_it:
                        f["item"] = item
                        try:
                            f["win"].title("%s" % (item.get("name") or "仪表"))
                        except Exception:
                            pass
                self._dash_sel = index
            else:
                self.dash_items.append(item)
                self._dash_sel = len(self.dash_items) - 1
            # 重画这一步别把对话框卡在「已 grab 没销毁」的状态：出什么错都要把窗口收掉
            try:
                self._save_config()
                self._dash_draw()
                self._dash_snap_to(self._dash_sel)      # 新加的仪表自动滚进可视区
            finally:
                top.destroy()

        btns = tk.Frame(top, bg=BG)
        btns.pack(fill="x", padx=14, pady=(0, 12))
        ttk.Button(btns, text="确定", width=8, style="Accent.TButton",
                   command=ok).pack(side="right")
        ttk.Button(btns, text="取消", width=8, command=cancel).pack(side="right", padx=6)
        top.bind("<Return>", ok)
        top.bind("<Escape>", lambda e: top.destroy())
        try:
            top.update_idletasks()
            # 窗口还藏着：用「要求尺寸」算居中（winfo_width 这时只有 1）
            tw = max(top.winfo_reqwidth(), 1)
            th = max(top.winfo_reqheight(), 1)
            hp = self._host_xywh(owner) or self._host_xywh(self.root)
            sx, sy, sw, sh = self._screen_box()
            if hp:
                px = hp[0] + max(0, (hp[2] - tw) // 2)
                py = hp[1] + 120
            else:                              # 主窗最小化了：摆屏幕中间，别跟着 -32000 跑
                px = sx + max(0, (sw - tw) // 2)
                py = sy + max(60, (sh - th) // 3)
            px, py, tw, th = self._clamp_pos(px, py, tw, th)
            top.geometry("%dx%d+%d+%d" % (tw, th, px, py))
        except Exception:
            pass
        self._top_show(top)
        try:                                  # 窗在屏幕外就别 grab，否则整个软件点不动
            if not self._win_offscreen(top):
                top.grab_set()
        except Exception:
            pass

    def _dash_tick(self):
        self._dash_job = None
        if getattr(self, "_closing", False):
            return
        try:
            if (self.dash_items and hasattr(self, "tab_dash")
                    and self.notebook.select() == str(self.tab_dash)
                    and self.root.winfo_exists()):
                sig = tuple(tuple(self.chans[c]["vals"]) for c in CHAN_KEYS)
                if sig != getattr(self, "_dash_sig", None):
                    self._dash_sig = sig
                    self._dash_draw()
        except Exception:
            pass
        # 悬浮窗不管当前在哪个页，只要数值变了就跟着跳
        try:
            if self.dash_floats:
                fsig = tuple(tuple(self.chans[c]["vals"]) for c in CHAN_KEYS)
                if fsig != getattr(self, "_dash_fsig", None):
                    self._dash_fsig = fsig
                    self._dash_float_draw_all()
        except Exception:
            pass
        try:
            self._dash_job = self.root.after(400, self._dash_tick)
        except Exception:
            self._dash_job = None

    # ---------- 数据定义（UDP 一帧） ----------

    def _refresh_defs_table(self):
        defs = list(self.defs)
        self.def_tree.delete(*self.def_tree.get_children())
        for i, d in enumerate(defs):
            self.def_tree.insert("", "end", iid=str(i),
                                 values=(i + 1, d.name or "D%d" % (i + 1), d.unit or "",
                                         d.offset, d.length, up.KINDS.get(d.kind, d.kind),
                                         self._fmt(d.scale), self._fmt(d.bias),
                                         d.refresh_ms or "跟随"))
        self.def_hint.configure(
            text="共 %d 项数据%s" % (
                len(defs),
                "，按定义逐项取值已生效" if (self.use_defs.get() and defs)
                else ("，已与报文规则同时生效" if (self.defs_and_rule.get() and defs)
                      else "（勾上左侧「按数据定义逐项取值」才会生效）")))

    @staticmethod
    def _fmt(v):
        return ("%.6g" % float(v))

    def _def_read_editor(self):
        try:
            d = up.DataDef(
                name=self.d_name.get().strip() or "",
                offset=int(float(self.d_off.get() or 0)),
                length=int(float(self.d_len.get() or 0)),
                kind=up.KIND_KEYS.get(self.d_kind.get(), "auto"),
                scale=float(self.d_scale.get() or 1),
                bias=float(self.d_bias.get() or 0),
                refresh_ms=max(0, int(float(self.d_refresh.get() or 0))),
                unit=(self.d_unit.get() or "").strip(),
            )
        except Exception as e:
            self._warn_box("输入有误", "起始/长度/系数/偏移/刷新 需要是数字：\n%s" % e)
            return None
        if d.offset < 0 or d.length < 0:
            self._warn_box("输入有误", "起始与长度不能为负")
            return None
        return d

    def _def_add(self):
        d = self._def_read_editor()
        if d is None:
            return
        defs = list(self.defs)
        if not d.name:
            d.name = "D%d" % (len(defs) + 1)
        defs.append(d)
        self.defs = defs
        self._apply_defs_change()
        self.d_name.set("")

    def _def_update(self):
        sel = self.def_tree.selection()
        if not sel:
            self._warn_box("提示", "先在表里选中一行再点「更新选中」")
            return
        d = self._def_read_editor()
        if d is None:
            return
        defs = list(self.defs)
        i = int(sel[0])
        if not (0 <= i < len(defs)):
            return
        if not d.name:
            d.name = defs[i].name or "D%d" % (i + 1)
        defs[i] = d
        self.defs = defs
        self._apply_defs_change()
        if self.def_tree.exists(str(i)):
            self.def_tree.selection_set(str(i))

    def _def_delete(self):
        sel = self.def_tree.selection()
        if not sel:
            return
        defs = list(self.defs)
        i = int(sel[0])
        if 0 <= i < len(defs):
            del defs[i]
            self.defs = defs
            self._apply_defs_change()

    def _def_move(self, delta):
        sel = self.def_tree.selection()
        if not sel:
            return
        defs = list(self.defs)
        i = int(sel[0])
        j = i + delta
        if 0 <= i < len(defs) and 0 <= j < len(defs):
            defs[i], defs[j] = defs[j], defs[i]
            self.defs = defs
            self._apply_defs_change()
            if self.def_tree.exists(str(j)):
                self.def_tree.selection_set(str(j))

    def _def_clear(self):
        defs = list(self.defs)
        if defs and not self._ask_box(
                "清空数据定义", "清空全部 %d 项数据定义？" % len(defs), ok_text="清空"):
            return
        self.defs = []
        self._apply_defs_change()

    def _def_example(self):
        self.defs = [
            up.DataDef("航向", 0, 5, "float", refresh_ms=200, unit="°"),
            up.DataDef("俯仰", 6, 5, "float", refresh_ms=200, unit="°"),
            up.DataDef("横滚", 12, 5, "float", refresh_ms=500, unit="°"),
            up.DataDef("温度", 18, 4, "auto", refresh_ms=1000, unit="℃"),
        ]
        self.use_defs.set(True)
        self._apply_defs_change()

    def _def_load_selected(self, event=None):
        sel = self.def_tree.selection()
        if not sel:
            return
        defs = list(self.defs)
        i = int(sel[0])
        if not (0 <= i < len(defs)):
            return
        d = defs[i]
        self.d_name.set(d.name)
        self.d_unit.set(d.unit)
        self.d_off.set(str(d.offset))
        self.d_len.set(str(d.length))
        self.d_kind.set(up.KINDS.get(d.kind, "自动"))
        self.d_scale.set(self._fmt(d.scale))
        self.d_bias.set(self._fmt(d.bias))
        self.d_refresh.set(str(d.refresh_ms))

    def _apply_defs_change(self):
        """定义改动后：刷新定义表、按新数据项重建当前这一页的行（别的页不动）"""
        self._refresh_defs_table()
        cur = self._cur_chan_key()
        if cur not in RAW_CHANS:            # 定义页在 Modbus 页面下是藏着的，正常不会走到
            cur = "udp"
        if self.use_defs.get() and self.defs:
            names = up.field_names(len(self.defs), self._udp_names())
            self._set_chan_items(cur, names, self._udp_units(len(names)))
        elif self.use_defs.get():
            self._set_chan_items(cur, [], [])
            self._hint("尚未定义数据项：右侧「数据定义」页里添加")
        self._on_rule_change()
        self._save_config()
        self._resize_to_fit()

    def _resize_to_fit(self):
        """按左栏实际内容高度设置窗口高度；屏幕放不下时左栏自动出现滚动条"""
        self.root.update_idletasks()
        bbox = self.left_canvas.bbox("all")
        left_need = bbox[3] if bbox else 0
        # 窗口比左栏画布多出来的部分：顶栏 + 状态栏 + 外边距
        overhead = max(0, self.root.winfo_height() - self.left_canvas.winfo_height())
        w = self.root.winfo_width()
        if w <= 1:                          # 还没映射出来：先按默认开窗宽度算
            w = self.win_w
        ax, ay, aw, ah = self._work_area()
        w = min(w, aw - 24)
        # 窗口被拉窄了：先把左栏收回上限内，右边留出最少 420 px
        try:
            self._apply_left_w(getattr(self, "left_w", LEFT_W))
        except Exception:
            pass
        # 高度按默认开窗尺寸走（DEF_H）：不再为了塞下左栏内容把窗口往高里拉，
        # 左栏放不下就出滚动条；用户自己拖高了就保持他拖的高度
        cur_h = self.root.winfo_height()
        h = min(max(self.win_h, cur_h if cur_h > 1 else 0), ah - 64)
        self.root.geometry("%dx%d" % (w, h))
        self.root.after_idle(self._sync_left_scroll)
        self.root.after(600, self._sync_left_scroll)

    def _sync_left_scroll(self):
        """左栏内容放不下时才显示滚动条"""
        try:
            self.root.update_idletasks()
            bbox = self.left_canvas.bbox("all")
            if not bbox:
                return
            self.left_canvas.configure(scrollregion=(0, 0, bbox[2], bbox[3]))
            need = bbox[3] > self.left_canvas.winfo_height() - 4
            if need and not self.left_vsb.winfo_ismapped():
                self.left_vsb.pack(side="right", fill="y", before=self.left_canvas)
            elif not need and self.left_vsb.winfo_ismapped():
                self.left_vsb.pack_forget()
            if not need:
                self.left_canvas.yview_moveto(0)
        except Exception:
            pass

    def _on_mode_change(self):
        """勾/取消「按数据定义逐项取值」或「两套同时生效」：当前这一页的数据项跟着重建"""
        cur = self._cur_chan_key()
        if cur not in RAW_CHANS:            # Modbus 页没有这套，别乱动它的数据项
            return
        both = bool(self.defs_and_rule.get() and self.defs)
        if both:
            # 行名要等下一帧才知道（规则字段数），先按定义项占位
            self._set_chan_items(cur, up.field_names(len(self.defs), self._udp_names()),
                                 self._udp_units(len(self.defs)))
            self._hint("已开启「数据定义」与报文规则同时生效：收到的第一帧起两套结果一起显示")
        elif self.use_defs.get():
            if self.defs:
                names = up.field_names(len(self.defs), self._udp_names())
                self._set_chan_items(cur, names, self._udp_units(len(names)))
            else:
                self._set_chan_items(cur, [], [])
                self._hint("尚未定义数据项：右侧「数据定义」页里添加")
                try:
                    self.notebook.select(2)
                except Exception:
                    pass
        else:
            self._set_chan_items(cur, [], [])
            self._hint("收到的第一帧后自动列出数据项")
        self._refresh_defs_table()
        self._on_rule_change()
        self._save_config()

    # ==================== 状态栏 ====================
    def _build_statusbar(self):
        tk.Frame(self.root, bg=BORDER, height=1).pack(side="bottom", fill="x")
        bar = tk.Frame(self.root, bg=PANEL, height=28)
        bar.pack(side="bottom", fill="x")
        bar.pack_propagate(False)
        self.stat_left = tk.Label(bar, text="就绪", bg=PANEL,
                                  fg=SUBTEXT, font=SMALL, anchor="w")
        self.stat_left.pack(side="left", padx=14)
        self.stat_right = tk.Label(bar, text="收包 0 · 解析 0 · 丢弃 0", bg=PANEL,
                                   fg=SUBTEXT, font=("Consolas", 9))
        # 网络工具：先 pack 的靠最右，挂在统计标签之后
        self.tool_btn = tk.Label(bar, text=" 网络工具 ", bg=PANEL2, fg=TEXT, font=TINY,
                                 cursor="hand2", padx=6, pady=2,
                                 highlightthickness=1, highlightbackground=BORDER)
        self.tool_btn.pack(side="right", padx=(0, 10))
        self.tool_btn.bind("<Button-1>", lambda e: self._open_toolbox())
        # 悬停底色跟主题走：浅色主题下别再刷成深色，否则深色字压在深色底上看不见
        self.tool_btn.bind("<Enter>", lambda e: self.tool_btn.configure(bg=PAL["active"]))
        self.tool_btn.bind("<Leave>", lambda e: self.tool_btn.configure(bg=PANEL2))
        # 进制转换：跟「网络工具」并排，挂在它左边
        self.conv_btn = tk.Label(bar, text=" 进制转换 ", bg=PANEL2, fg=TEXT, font=TINY,
                                 cursor="hand2", padx=6, pady=2,
                                 highlightthickness=1, highlightbackground=BORDER)
        self.conv_btn.pack(side="right", padx=(0, 6))
        self.conv_btn.bind("<Button-1>", lambda e: self._open_conv())
        self.conv_btn.bind("<Enter>", lambda e: self.conv_btn.configure(bg=PAL["active"]))
        self.conv_btn.bind("<Leave>", lambda e: self.conv_btn.configure(bg=PANEL2))
        self.stat_right.pack(side="right", padx=(0, 14))

    @staticmethod
    def _hex_symbol(text, label):
        """界面上的十六进制符号：允许空格/逗号/0x，出现别的字符或奇数位就报错"""
        raw = (text or "").replace("0x", "").replace("0X", "")
        cleaned = "".join(c for c in raw if not c.isspace() and c not in ",，")
        bad = [c for c in cleaned if c not in "0123456789abcdefABCDEF"]
        if bad:
            raise ValueError("%s里有非十六进制字符「%s」，只能填 0-9、A-F（可用空格分隔）"
                             % (label, bad[0]))
        if len(cleaned) % 2:
            raise ValueError("%s的十六进制是奇数位（%d 位），每个字节要两位，如 0D 0A"
                             % (label, len(cleaned)))
        return bytes.fromhex(cleaned)

    def _symbol(self, var, hex_var, label):
        if hex_var.get():
            return self._hex_symbol(var.get(), label)
        return up.symbol_from_text(var.get(), False)

    def _refresh_ip_mode_hint(self):
        lab = getattr(self, "ip_mode_hint", None)
        if lab is None:
            return
        n = len(getattr(self, "ip_modes", []))
        if not n:
            lab.configure(text="未设置")
            return
        nm = sum(1 for it in self.ip_modes if self._prof_flags(it)[0])
        nu = sum(1 for it in self.ip_modes if str(it.get("net", "both")) == "udp")
        nt = sum(1 for it in self.ip_modes if str(it.get("net", "both")) == "tcp")
        new_style = any(any(k in it for k in ("parsers", "nmea", "use_rule", "use_defs"))
                        for it in self.ip_modes)
        nr = (sum(1 for it in self.ip_modes if self._prof_flags(it)[1])
              if new_style else 0)
        nd = (sum(1 for it in self.ip_modes if self._prof_flags(it)[2])
              if new_style else 0)
        nrf = sum(1 for it in self.ip_modes if "rf" in self._prof_parsers(it))
        extra = [x for x in (("NMEA %d" % nm) if nm else "",
                             ("罗盘 %d" % nrf) if nrf else "",
                            ("规则 %d" % nr) if nr else "",
                            ("定义 %d" % nd) if nd else "",
                            ("UDP %d" % nu) if nu else "",
                            ("TCP %d" % nt) if nt else "") if x]
        lab.configure(text="%d 条%s" % (n, ("（%s）" % " · ".join(extra)) if extra else ""))

    def _net_of(self, src=None):
        """这一路属于哪个协议：udp / tcp / other（CAN 这种跟 UDP、TCP 都不沾边）"""
        s = src or (self.comm if self.comm in RAW_CHANS else "udp")
        if s == "udp":
            return "udp"
        if s in ("tcpc", "tcps"):
            return "tcp"
        return "other"

    @staticmethod
    def _prof_flags(row):
        """一行配置 → (NMEA 解析, 按报文规则, 按数据定义)，可任意组合

        新配置优先读 `parsers`（["nmea","rule","defs"] 的子集，以后加协议只动 PARSE_KINDS）；
        没有就看 nmea / use_rule / use_defs 三个开关；再老一点只有 mode 一个单选值。
        """
        if not row:
            return (False, False, False)
        got = row.get("parsers")
        if isinstance(got, list):
            sel = {str(x) for x in got}
            return ("nmea" in sel, "rule" in sel, "defs" in sel)
        if any(k in row for k in ("nmea", "use_rule", "use_defs")):
            return (bool(row.get("nmea")), bool(row.get("use_rule")),
                    bool(row.get("use_defs")))
        m = str(row.get("mode", "defs") or "defs")
        return (m == "nmea", m in ("rule", "both"), m in ("defs", "both"))

    @staticmethod
    def _prof_parsers(row):
        """一行配置 → 勾了哪些解析方式（按 PARSE_KINDS 的顺序，未知的丢掉）"""
        if row and isinstance(row.get("parsers"), list):
            sel = {str(x) for x in row["parsers"]}
            return [k for k in PARSE_KEYS if k in sel]
        nmea, use_rule, use_defs = App._prof_flags(row)
        on = {"nmea": nmea, "rule": use_rule, "defs": use_defs}
        return [k for k in PARSE_KEYS if on.get(k)]

    @classmethod
    def _prof_mode(cls, row):
        """一行配置 → 老的单选值（给按 mode 分支的老解析逻辑用）"""
        nmea, use_rule, use_defs = cls._prof_flags(row)
        if nmea:
            return "nmea"
        if "rf" in cls._prof_parsers(row) and not use_rule and not use_defs:
            return "rf"
        if use_rule and use_defs:
            return "both"
        if use_defs:
            return "defs"
        if use_rule:
            return "rule"
        return "off"            # 这个 IP 什么都没勾：不解析（不是「默认按报文规则」）

    def _prof_merge(self, base, row):
        """页面规则 + 这一行的规则/定义 → 这一帧真正要用的那份"""
        r = dict(base)
        rule = row.get("rule") or {}
        for k in ("head", "head_hex", "tail", "tail_hex", "sep", "sep_hex",
                  "drop", "names", "units", "scales"):
            if k in rule:
                r[k] = rule[k]
        if isinstance(row.get("defs"), list):
            r["defs"] = [dict(d) for d in row["defs"] if isinstance(d, dict)]
        nmea, use_rule, use_defs = self._prof_flags(row)
        # 老配置只有 mode：那两个「同时生效 / 逐项取值」开关仍归页面面板管，别覆盖掉
        if any(k in row for k in ("parsers", "nmea", "use_rule", "use_defs")):
            r["use_defs"] = use_defs
            r["defs_and_rule"] = bool(use_rule and use_defs)
            r["nmea"] = nmea
        r["rule_on"] = use_rule
        return r

    def _ip_row(self, ip, src=None):
        """这一帧命中的「按来源 IP」那一行；精确 IP 优先，其次通配 *；没命中返回 None"""
        ip = str(ip or "").strip()
        fam = self._net_of(src)
        star = None
        for it in (self._rules_base(src).get("ip_modes") or []):
            key = str(it.get("ip", "")).strip()
            if not key:
                continue
            net = str(it.get("net", "both") or "both").strip().lower()
            if net not in ("both", "udp", "tcp"):
                net = "both"
            if net != "both" and net != fam:      # 这条规则只管另一种协议的页面
                continue
            if key == ip:
                return it
            if key in ("*", "其他", "any") and star is None:
                star = it
        return star

    def _ip_mode(self, ip, src=None):
        """这一帧的解析方式：rule / defs / both / nmea；没命中返回 None（用那一页的开关）"""
        row = self._ip_row(ip, src)
        return self._prof_mode(row) if row else None

    def _decide_mode(self, mode=None, src=None):
        """返回 (是否按数据定义逐项取, 是否两套同时)；mode 为 None 时看那一页的两个开关"""
        r = self._rules(src)
        defs = r.get("defs") or []
        if mode is None:
            both = bool(r.get("defs_and_rule") and defs)
            return bool(r.get("use_defs") or both), both
        if mode == "both":
            return True, bool(defs)
        return (mode == "defs"), False

    def _ip_use_defs(self, ip):
        """兼容旧调用：这一帧是否按「数据定义」取（两套同时也算）"""
        return self._decide_mode(self._ip_mode(ip))[0]

    @staticmethod
    def _merge_both_names(rule_names, def_names, tag="定义"):
        """几套同时生效时的行名：前面那套在前，后面那套在后；重名的后一套加后缀"""
        out = list(rule_names)
        for nm in def_names:
            if nm in out:
                base = "%s（%s）" % (nm, tag)
                cand, k = base, 2
                while cand in out:
                    cand = "%s%d" % (base, k)
                    k += 1
                out.append(cand)
            else:
                out.append(nm)
        return out

    def _prof_summary(self, prof):
        """一行配置的解析方式摘要：NMEA+规则+定义 / 未选（按 PARSE_KINDS 的顺序写）"""
        sel = set(self._prof_parsers(prof or {}))
        parts = [short for key, _full, short, _r, _d in PARSE_KINDS if key in sel]
        return "+".join(parts) if parts else "未选"

    def _edit_ip_modes(self):
        """「按来源 IP 选择解析方式」：一行一个 IP，点「设置」写这个 IP 自己的规则/定义"""
        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        top.title("按来源 IP 选择解析方式")
        top.configure(bg=BG)
        top.transient(self.root)
        top.geometry("%dx%d" % (_dp(820), _dp(480)))
        top.minsize(_dp(700), _dp(360))

        tk.Label(top, bg=BG, fg=SUBTEXT, font=SMALL, justify="left", wraplength=_dp(776),
                 text="一行一个 IP：点「设置」写这个 IP 自己的报文规则 / 数据定义，"
                      "并勾选这个 IP 用哪几种解析方式（可多选）。「生效于」决定这条管 UDP "
                      "还是 TCP。* = 其他 IP；没列到的按页面默认规则解析。").pack(
            fill="x", padx=12, pady=(10, 6))

        bar = tk.Frame(top, bg=BG)
        bar.pack(side="bottom", fill="x", padx=12, pady=(6, 10))

        body = tk.Frame(top, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        body.pack(fill="both", expand=True, padx=12)
        canvas = tk.Canvas(body, bg=PANEL, highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(canvas, bg=PANEL)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")

        def sync(event=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
            canvas.itemconfigure(win, width=canvas.winfo_width())
        inner.bind("<Configure>", sync)
        canvas.bind("<Configure>", sync)

        rows = []

        def add_row(ip="", prof=None, net="both"):
            fr = tk.Frame(inner, bg=PANEL)
            fr.pack(fill="x", pady=3)
            iv = tk.StringVar(value=ip)
            nv = tk.StringVar(value={"udp": "UDP", "tcp": "TCP",
                                     "both": "两者"}.get(net, "两者"))
            data = {"prof": dict(prof or {})}
            ttk.Entry(fr, textvariable=iv, font=MONO, width=IP_COLS).pack(
                side="left", padx=(8, 6))
            lab = tk.Label(fr, text=self._prof_summary(data["prof"]), bg=PANEL,
                           fg=TEXT, font=SMALL, width=20, anchor="w")
            lab.pack(side="left", padx=(0, 6))
            rec = {"frame": fr, "ip": iv, "net": nv, "lab": lab, "prof": data["prof"]}

            def open_prof():
                def ok(newp):
                    rec["prof"] = newp
                    rec["lab"].configure(text=self._prof_summary(newp))
                self._ip_profile_win(rec["ip"].get().strip(), rec["prof"], ok)

            ttk.Button(fr, text="设置", width=7, command=open_prof).pack(
                side="left", padx=(0, 10))
            tk.Label(fr, text="生效于", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(
                side="left", padx=(2, 4))
            ttk.Combobox(fr, textvariable=nv,
                         values=("两者", "UDP", "TCP"),
                         state="readonly", width=6, font=SMALL).pack(
                side="left", padx=(0, 8))

            def drop():
                if rec in rows:
                    rows.remove(rec)
                fr.destroy()
                sync()

            tk.Button(fr, text="删除", font=SMALL, bg=PANEL2, fg=SUBTEXT, bd=0,
                      activebackground=BORDER, activeforeground=TEXT, padx=8,
                      cursor="hand2", command=drop).pack(side="left")
            rows.append(rec)
            return rec

        for it in getattr(self, "ip_modes", []):
            add_row(str(it.get("ip", "")), it, str(it.get("net", "both") or "both"))
        if not rows:
            add_row("", {})

        def save():
            out, seen = [], set()
            for rec in rows:
                ip = rec["ip"].get().strip()
                if not ip or ip in seen:
                    continue
                seen.add(ip)
                prof = dict(rec["prof"] or {})
                net = {"UDP": "udp", "TCP": "tcp"}.get(rec["net"].get(), "both")
                sel = self._prof_parsers(prof)
                row = {"ip": ip,
                       "parsers": list(sel),
                       "nmea": "nmea" in sel,
                       "use_rule": "rule" in sel,
                       "use_defs": "defs" in sel,
                       "rule": dict(prof.get("rule") or {}),
                       "defs": [dict(d) for d in (prof.get("defs") or [])]}
                row["mode"] = self._prof_mode(row)      # 老版本读配置还看这个
                if net != "both":                       # 默认两者，不往配置里写废话
                    row["net"] = net
                out.append(row)
            old = [str(x.get("ip", "") or "").strip()
                   for x in (getattr(self, "ip_modes", None) or [])]
            self.ip_modes = out
            self._ip_rows_prune(old)          # 被删掉的 IP：它那几行陈旧数据一起收走
            self._sync_ip_modes_pages()
            self._refresh_ip_mode_hint()
            self._save_config()
            top.destroy()

        ttk.Button(bar, text="添加一行", width=9,
                   command=lambda: add_row("", {})).pack(side="left")
        ttk.Button(bar, text="保存", width=8, style="Accent.TButton",
                   command=save).pack(side="right")
        ttk.Button(bar, text="取消", width=8, command=top.destroy).pack(
            side="right", padx=(0, 8))
        top.bind("<Escape>", lambda e: top.destroy())

        top.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - 820) // 2
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - 480) // 3)
        top.geometry("+%d+%d" % (max(0, x), max(0, y)))
        self.ip_win = top
        self._top_show(top)
        return top

    # ---------- 左栏「协议配置」卡片：每个来源 IP 一行 ----------
    def _build_ipcfg(self, parent):
        """协议配置：原来「按来源 IP 选择解析方式」那个窗，整块搬进左栏卡片。

        一行一个 IP：IP 输入 + 解析方式摘要 + 「设置」+「生效于」+「删除」；
        改动即时写进 self.ip_modes 并存盘，不用再点保存。
        """
        f = self._section(parent, "协议配置", pady=(0, GAP))
        self.frame_ipcfg = f
        b = f.body
        self.ipcfg_hint = _ui_text(b, "一行一个来源 IP，「设置」配解析方式；* = 其他 IP。",
                 font=TINY, justify="left",
                 wraplength=max(180, int(getattr(self, "left_w", LEFT_W)) - 2 * PAD - 26))
        self.ipcfg_hint.pack(anchor="w", pady=(0, 5))

        box = tk.Frame(b, bg=PANEL2, highlightthickness=1, highlightbackground=BORDER)
        box.pack(fill="x")
        cv = tk.Canvas(box, bg=PANEL2, height=56, highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(box, orient="vertical", command=cv.yview)
        cv.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        cv.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(cv, bg=PANEL2)
        win = cv.create_window((0, 0), window=inner, anchor="nw")
        self._ipcfg_cv = cv

        def sync(_e=None):
            # 行数变了就跟着改画布高度：空表 / 一行时紧凑，多了再出滚动条（最多 196 px）
            try:
                n = max(1, len(self._ipcfg_rows))
                want = min(196, max(56, n * 36 + 12))
                if int(cv.cget("height")) != want:
                    cv.configure(height=want)
            except Exception:
                pass
            cv.configure(scrollregion=cv.bbox("all"))
            try:
                cv.itemconfigure(win, width=cv.winfo_width())
            except Exception:
                pass

        inner.bind("<Configure>", sync)
        cv.bind("<Configure>", sync)
        self._ipcfg_rows = []

        def add_row(ip="", prof=None, net="both"):
            fr = tk.Frame(inner, bg=PANEL2)
            fr.pack(fill="x", padx=5, pady=(4, 2))
            iv = tk.StringVar(value=str(ip or ""))
            nv = tk.StringVar(value={"udp": "UDP", "tcp": "TCP"}.get(str(net or ""), "两者"))
            rec = {"frame": fr, "ip": iv, "net": nv, "prof": dict(prof or {}), "lab": None}

            # 一行排完：IP 框（短）→ 设置… → 生效于 下拉 → 右侧摘要 + 删除
            ent = ttk.Entry(fr, textvariable=iv, font=MONO, width=IP_COLS)
            ent.pack(side="left")
            ttk.Button(fr, text="设置", width=6,
                       command=lambda: open_prof()).pack(side="left", padx=(5, 0))
            tk.Label(fr, text="生效于", bg=PANEL2, fg=SUBTEXT, font=TINY).pack(
                side="left", padx=(6, 3))
            cb = ttk.Combobox(fr, textvariable=nv, values=("两者", "UDP", "TCP"),
                              state="readonly", width=4, font=TINY)
            cb.pack(side="left")
            cb.bind("<<ComboboxSelected>>", lambda e: self._ipcfg_commit())
            tk.Button(fr, text="删除", font=TINY, bg=PANEL2, fg=SUBTEXT, bd=0,
                      activebackground=BORDER, activeforeground=TEXT, padx=6,
                      cursor="hand2", command=lambda: drop()).pack(side="right")
            lab = tk.Label(fr, text=self._prof_summary(rec["prof"]), bg=PANEL2,
                           fg=SUBTEXT, font=TINY, anchor="e")
            lab.pack(side="right", padx=(4, 6))
            rec["lab"] = lab

            def open_prof():
                def ok(newp):
                    rec["prof"] = dict(newp or {})
                    rec["lab"].configure(text=self._prof_summary(rec["prof"]))
                    self._ipcfg_commit()
                self._ip_profile_win(rec["ip"].get().strip(), rec["prof"], ok)

            def drop():
                if rec in self._ipcfg_rows:
                    self._ipcfg_rows.remove(rec)
                fr.destroy()
                sync()
                self._ipcfg_commit()

            ent.bind("<FocusOut>", lambda e: self._ipcfg_commit())
            ent.bind("<Return>", lambda e: self._ipcfg_commit())
            self._ipcfg_rows.append(rec)
            return rec

        for it in (getattr(self, "ip_modes", None) or []):
            add_row(it.get("ip", ""), it, str(it.get("net", "both") or "both"))
        if not self._ipcfg_rows:
            add_row("", {}, "both")

        tb = tk.Frame(b, bg=PANEL)
        tb.pack(fill="x", pady=(5, 0))
        ttk.Button(tb, text="添加一行", width=9,
                   command=lambda: (add_row("", {}, "both"), sync())).pack(side="left")
        self.ip_mode_hint = tk.Label(tb, text="", bg=PANEL, fg=SUBTEXT, font=TINY)
        self.ip_mode_hint.pack(side="left", padx=(8, 0))
        self._ipcfg_add = add_row
        self._ipcfg_sync = sync
        self._refresh_ip_mode_hint()
        self.root.after(60, sync)

    def _ipcfg_reload(self):
        """把 self.ip_modes 重新铺进「协议配置」卡片（读配置 / 载入老配置后调用）"""
        add = getattr(self, "_ipcfg_add", None)
        if add is None:
            return
        for rec in list(getattr(self, "_ipcfg_rows", None) or []):
            try:
                rec["frame"].destroy()
            except Exception:
                pass
        self._ipcfg_rows = []
        for it in (getattr(self, "ip_modes", None) or []):
            add(it.get("ip", ""), it, str(it.get("net", "both") or "both"))
        if not self._ipcfg_rows:
            add("", {}, "both")
        try:
            self._ipcfg_sync()
        except Exception:
            pass

    def _ipcfg_commit(self):
        """卡片 → self.ip_modes：空 IP / 重名丢掉，别的原样写回，存盘 + 刷新提示"""
        old = [str(x.get("ip", "") or "").strip()
               for x in (getattr(self, "ip_modes", None) or [])]
        out, seen = [], set()
        for rec in (getattr(self, "_ipcfg_rows", None) or []):
            ip = rec["ip"].get().strip()
            if not ip or ip in seen:
                continue
            seen.add(ip)
            prof = dict(rec["prof"] or {})
            net = {"UDP": "udp", "TCP": "tcp"}.get(rec["net"].get(), "both")
            sel = self._prof_parsers(prof)
            row = {"ip": ip,
                   "parsers": list(sel),
                   "nmea": "nmea" in sel,
                   "use_rule": "rule" in sel,
                   "use_defs": "defs" in sel,
                   "rule": dict(prof.get("rule") or {}),
                   "defs": [dict(d) for d in (prof.get("defs") or [])]}
            row["mode"] = self._prof_mode(row)      # 老版本读配置还看这个
            if net != "both":
                row["net"] = net
            out.append(row)
        self.ip_modes = out
        self._ip_rows_prune(old)
        self._sync_ip_modes_pages()
        self._refresh_ip_mode_hint()
        self._save_config()

    def _sync_ip_modes_pages(self):
        """IP 表三页共用一份：改完就同步到每页存着的那份，
        免得切页时又从某一页的旧副本里把这几个 IP 捞回来。"""
        shared = [dict(x) for x in (getattr(self, "ip_modes", None) or [])]
        for k, v in (getattr(self, "ch_cfg", None) or {}).items():
            if isinstance(v, dict):
                v["ip_modes"] = [dict(x) for x in shared]

    def _drop_src_rows(self, src):
        """把某一路「解析结果」的行整批收掉（来源没了就不再摆这些陈旧项）"""
        try:
            (getattr(self, "_nmea_keys", None) or {}).pop(src, None)
        except Exception:
            pass
        ch = self.chans.get(src)
        if not ch:
            return False
        if not (ch["names"] or ch["vals"] or ch["units"]):
            return False
        ch["names"], ch["units"], ch["vals"], ch["rowts"] = [], [], [], []
        if src in RAW_CHANS:
            self._nmea_chans = getattr(self, "_nmea_chans", {})
            self._nmea_chans[src] = False
        self._rebuild_view()
        return True

    def _ip_rows_prune(self, old_ips, now_ips=None):
        """协议配置里少了几个 IP：这些 IP 在某一路收过数据、而那一路又没别的来源了，
        就把那一路的行清掉（UDP / TCP / CAN 都按这个来）；还有别的来源就留给下一帧重建。"""
        was = {str(x or "").strip() for x in (old_ips or []) if str(x or "").strip()}
        now = ({str(x or "").strip() for x in (now_ips or [])}
               if now_ips is not None else
               {str(x.get("ip", "") or "").strip()
                for x in (getattr(self, "ip_modes", None) or [])})
        gone = was - now
        if not gone:
            return False
        seen = getattr(self, "_ip_seen", None)
        if seen is None:
            seen = self._ip_seen = {}
        hit = False
        for src in list(RAW_CHANS):
            se = set(seen.get(src) or ())
            if not (se & gone):
                continue
            se -= gone
            seen[src] = se
            if se:                       # 还有别的来源在发：等它下一帧按新配置重建
                continue
            if self._drop_src_rows(src):
                hit = True
        return hit

    def _ip_profile_win(self, ip, prof, on_save, title=None, what="这个 IP",
                        kinds=None, rule_title=None):
        """单个 IP 的解析设置窗：勾解析方式（可多选）+ 这个 IP 的规则 + 这个 IP 的定义

        端口配置也借这个窗：传 what="这个串口" + 一份把「规则」写成「标准 RTU」的 kinds，
        解析方式 / 规则 / 定义的取用逻辑跟按 IP 那套一模一样，只是存到串口记录里。
        """
        prof = dict(prof or {})
        rule = dict(prof.get("rule") or {})
        defs = [dict(d) for d in (prof.get("defs") or []) if isinstance(d, dict)]
        kinds = tuple(kinds or PARSE_KINDS)

        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        top.title(title or ("IP 解析设置 · %s" % (ip or "新 IP")))
        top.configure(bg=BG)
        top.transient(self.root)
        top.geometry("%dx%d" % (_dp(620), _dp(830)))
        top.minsize(_dp(560), _dp(240))

        tk.Label(top, bg=BG, fg=SUBTEXT, font=SMALL, justify="left", wraplength=_dp(556),
                 text="%s用哪几种解析方式（点下面表格里的行开 / 关，可多选）：%s。"
                      "勾上哪种，下面就显示它对应的设置；这些设置只对%s生效。"
                      % (what, " / ".join(f for _k, f, _s, _r, _d in kinds), what)).pack(
            fill="x", padx=12, pady=(10, 4))

        ck = tk.Frame(top, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        ck.pack(fill="x", padx=12, pady=(0, 8))
        # 解析方式列成一张小表（不再是写死的三个勾选框）：勾哪些就跑哪些
        # 高度封顶 4 行 + 右侧竖向滚动条：以后协议越加越多，列表自己滚，不把窗口撑高
        pv = ttk.Treeview(ck, columns=("on", "name"), show="headings",
                          height=max(3, min(4, len(kinds))), selectmode="browse")
        pv.heading("on", text="勾选", anchor="center")
        pv.heading("name", text="解析方式（点一行勾上 / 再点取消，可多选）", anchor="w")
        pv.column("on", width=54, anchor="center", stretch=False)
        pv.column("name", width=330, anchor="w")
        psv = ttk.Scrollbar(ck, orient="vertical", command=pv.yview)
        pv.configure(yscrollcommand=psv.set)
        pv.pack(side="left", fill="x", expand=True, padx=(8, 2), pady=6)
        psv.pack(side="left", fill="y", pady=6)
        _ui_text(ck, "以后加协议\n只加一行", font=TINY, justify="left").pack(
            side="right", padx=(4, 8))
        chosen = set(self._prof_parsers(prof))

        def paint_parsers():
            for key, full, _s, _r, _d in kinds:
                pv.item(key, values=("☑ 开" if key in chosen else "☐ 关", full))

        for key, full, _s, _r, _d in kinds:
            pv.insert("", "end", iid=key, values=("☐ 关", full))
        paint_parsers()

        def toggle_key(k):
            if k not in PARSE_KEYS:
                return
            if k in chosen:
                chosen.discard(k)
            else:
                chosen.add(k)
            paint_parsers()
            apply_sections()

        def on_pv_click(event):
            k = pv.identify_row(event.y)
            if k:
                toggle_key(k)
            return "break"

        pv.bind("<Button-1>", on_pv_click)
        pv.bind("<space>", lambda e: (toggle_key(pv.focus()), "break")[1])
        pv.bind("<Return>", lambda e: (toggle_key(pv.focus()), "break")[1])

        def sel_parsers():
            return [k for k in PARSE_KEYS if k in chosen]

        bar = tk.Frame(top, bg=BG)
        bar.pack(side="bottom", fill="x", padx=12, pady=(4, 10))

        # ---- 规则 ----
        grp_rule = self._ui_group(top, rule_title or ("报文规则（只对%s生效）" % what))
        rf = tk.Frame(top, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        rf.pack(fill="x", padx=12, pady=(0, 8))
        g = tk.Frame(rf, bg=PANEL)
        g.pack(fill="x", padx=8, pady=(6, 2))
        e_head = tk.StringVar(value=str(rule.get("head", "")))
        v_hh = tk.BooleanVar(value=bool(rule.get("head_hex", True)))
        e_tail = tk.StringVar(value=str(rule.get("tail", "")))
        v_th = tk.BooleanVar(value=bool(rule.get("tail_hex", True)))
        e_sep = tk.StringVar(value=str(rule.get("sep", ",")))
        v_sh = tk.BooleanVar(value=bool(rule.get("sep_hex", False)))
        e_drop = tk.StringVar(value=str(rule.get("drop", "0")))
        e_names = tk.StringVar(value=str(rule.get("names", "")))
        e_units = tk.StringVar(value=str(rule.get("units", "")))
        e_scales = tk.StringVar(value=str(rule.get("scales", "")))

        def sym_row(row, rowi, label, svar, hvar):
            tk.Label(g, text=label, bg=PANEL, fg=SUBTEXT, font=SMALL).grid(
                row=rowi, column=0, sticky="w", pady=2)
            ttk.Entry(g, textvariable=svar, font=MONO, width=18).grid(
                row=rowi, column=1, sticky="w", padx=(6, 8), pady=2)
            ckbutton(g, text="十六进制", variable=hvar).grid(
                row=rowi, column=2, sticky="w", pady=2)

        sym_row(0, 0, "帧头", e_head, v_hh)
        sym_row(1, 1, "帧尾", e_tail, v_th)
        sym_row(2, 2, "字段分隔符", e_sep, v_sh)
        tk.Label(g, text="帧头后跳过（字节）", bg=PANEL, fg=SUBTEXT, font=SMALL).grid(
            row=3, column=0, sticky="w", pady=2)
        ttk.Entry(g, textvariable=e_drop, font=MONO, width=6, justify="center").grid(
            row=3, column=1, sticky="w", padx=(6, 8), pady=2)
        tk.Label(rf, text="帧头 / 帧尾留空 = 整包就是数据域", bg=PANEL, fg=SUBTEXT,
                 font=TINY).pack(anchor="w", padx=8, pady=(0, 4))
        g2 = tk.Frame(rf, bg=PANEL)
        g2.pack(fill="x", padx=8, pady=(0, 8))
        for i, (label, var, width) in enumerate((("字段名（逗号分隔）", e_names, 17),
                                                 ("单位", e_units, 9),
                                                 ("系数", e_scales, 7))):
            tk.Label(g2, text=label, bg=PANEL, fg=SUBTEXT, font=SMALL).grid(
                row=0, column=i * 2, sticky="e", padx=(0 if i == 0 else 10, 4))
            ttk.Entry(g2, textvariable=var, font=SMALL, width=width).grid(
                row=0, column=i * 2 + 1, sticky="w")

        # ---- 数据定义 ----
        grp_defs = self._ui_group(top, "数据定义（只对%s生效）" % what)
        df = tk.Frame(top, bg=BG)
        df.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        cols = ("name", "unit", "off", "len", "kind", "scale", "bias")
        tree = ttk.Treeview(df, columns=cols, show="headings", height=5,
                            selectmode="browse")
        for c, t, w, a in (("name", "名称", 96, "w"), ("unit", "单位", 56, "center"),
                           ("off", "起始", 62, "center"), ("len", "长度", 56, "center"),
                           ("kind", "类型", 124, "center"), ("scale", "系数", 62, "center"),
                           ("bias", "偏移", 62, "center")):
            tree.heading(c, text=t, anchor=a)
            tree.column(c, width=w, anchor=a, stretch=(c == "name"))
        dsb = ttk.Scrollbar(df, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=dsb.set)
        tree.pack(side="left", fill="both", expand=True)
        dsb.pack(side="right", fill="y")

        ed = tk.Frame(top, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        ed.pack(fill="x", padx=12, pady=(0, 6))
        r1 = tk.Frame(ed, bg=PANEL)
        r1.pack(fill="x", padx=8, pady=(6, 2))
        d_name = tk.StringVar(value="")
        d_unit = tk.StringVar(value="")
        d_off = tk.StringVar(value="0")
        d_len = tk.StringVar(value="0")
        d_kind = tk.StringVar(value=up.KINDS["auto"])
        d_scale = tk.StringVar(value="1")
        d_bias = tk.StringVar(value="0")
        for label, var, width, mono in (("名称", d_name, 10, False),
                                        ("单位", d_unit, 6, False),
                                        ("起始", d_off, 4, True),
                                        ("长度", d_len, 4, True)):
            tk.Label(r1, text=label, bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(r1, textvariable=var, width=width, font=MONO if mono else SMALL,
                      justify="center" if mono else "left").pack(side="left", padx=(3, 8))
        # 类型 / 系数 / 偏移 换到第二行：窗口收窄后一行排不下，挤一起会把「偏移」挤出去
        r2 = tk.Frame(ed, bg=PANEL)
        r2.pack(fill="x", padx=8, pady=(0, 2))
        tk.Label(r2, text="类型", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Combobox(r2, textvariable=d_kind, width=10, state="readonly",
                     values=list(up.KINDS.values())).pack(side="left", padx=(3, 8))
        tk.Label(r2, text="系数", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(r2, textvariable=d_scale, width=6, font=MONO,
                  justify="center").pack(side="left", padx=(3, 8))
        tk.Label(r2, text="偏移", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(r2, textvariable=d_bias, width=6, font=MONO,
                  justify="center").pack(side="left", padx=(3, 8))
        tk.Label(r2, text="起始从数据域开头算；长度 0 = 到末尾", bg=PANEL, fg=SUBTEXT,
                 font=TINY).pack(side="right")

        def refresh_defs():
            tree.delete(*tree.get_children())
            for i, d in enumerate(defs):
                name = str(d.get("name") or "") or "D%d" % (i + 1)
                tree.insert("", "end", iid=str(i), values=(
                    name, d.get("unit", ""), d.get("offset", 0), d.get("length", 0),
                    up.KINDS.get(str(d.get("kind", "auto")), "自动"),
                    d.get("scale", 1), d.get("bias", 0)))

        def load_sel(event=None):
            sel = tree.selection()
            if not sel:
                return
            d = defs[int(sel[0])]
            d_name.set(str(d.get("name", "")))
            d_unit.set(str(d.get("unit", "")))
            d_off.set(str(d.get("offset", 0)))
            d_len.set(str(d.get("length", 0)))
            d_kind.set(up.KINDS.get(str(d.get("kind", "auto")), "自动"))
            d_scale.set(str(d.get("scale", 1)))
            d_bias.set(str(d.get("bias", 0)))

        tree.bind("<<TreeviewSelect>>", load_sel)
        tree.bind("<Double-1>", load_sel)

        def form_def():
            try:
                off = max(0, int(float(d_off.get() or 0)))
                length = max(0, int(float(d_len.get() or 0)))
                scale = float(d_scale.get() or 1)
                bias = float(d_bias.get() or 0)
            except Exception:
                self._warn_box("数值有误", "起始 / 长度 / 系数 / 偏移 要填数字。")
                return None
            return {"name": d_name.get().strip(), "unit": d_unit.get().strip(),
                    "offset": off, "length": length,
                    "kind": up.KIND_KEYS.get(d_kind.get(), "auto"),
                    "scale": scale, "bias": bias, "refresh_ms": 0}

        def d_add():
            d = form_def()
            if d is None:
                return
            defs.append(d)
            refresh_defs()
            tree.selection_set(str(len(defs) - 1))

        def d_update():
            sel = tree.selection()
            if not sel:
                return
            d = form_def()
            if d is None:
                return
            defs[int(sel[0])] = d
            refresh_defs()
            tree.selection_set(sel[0])

        def d_del():
            sel = tree.selection()
            if not sel:
                return
            k = int(sel[0])
            if 0 <= k < len(defs):
                defs.pop(k)
            refresh_defs()

        rb = tk.Frame(ed, bg=PANEL)
        rb.pack(fill="x", padx=8, pady=(2, 5))
        ttk.Button(rb, text="添加", width=7, style="Accent.TButton",
                   command=d_add).pack(side="left")
        ttk.Button(rb, text="更新选中", width=9, command=d_update).pack(
            side="left", padx=6)
        ttk.Button(rb, text="删除选中", width=9, command=d_del).pack(side="left")
        refresh_defs()

        def save():
            for txt, hv, label in ((e_head.get(), bool(v_hh.get()), "帧头"),
                                   (e_tail.get(), bool(v_th.get()), "帧尾"),
                                   (e_sep.get(), bool(v_sh.get()), "分隔符")):
                try:
                    self._sym_of(txt, hv, label)
                except Exception as e:
                    self._warn_box("%s有误" % label, str(e))
                    return
            try:
                drop = max(0, int(float(e_drop.get() or 0)))
            except Exception:
                drop = 0
            on_save({"parsers": sel_parsers(),
                     "nmea": "nmea" in chosen, "use_rule": "rule" in chosen,
                     "use_defs": "defs" in chosen,
                     "rule": {"head": e_head.get(), "head_hex": bool(v_hh.get()),
                              "tail": e_tail.get(), "tail_hex": bool(v_th.get()),
                              "sep": e_sep.get(), "sep_hex": bool(v_sh.get()),
                              "drop": str(drop), "names": e_names.get(),
                              "units": e_units.get(), "scales": e_scales.get()},
                     "defs": [dict(d) for d in defs]})
            top.destroy()

        ttk.Button(bar, text="保存", width=8, style="Accent.TButton",
                   command=save).pack(side="right")
        ttk.Button(bar, text="取消", width=8, command=top.destroy).pack(
            side="right", padx=(0, 8))
        top.bind("<Escape>", lambda e: top.destroy())

        top.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - 620) // 2
        def apply_sections():
            """只显示勾上的那几种解析方式对应的设置块：勾「规则」才出规则栏，
            勾「定义」才出定义表；两个都不勾就只剩这张勾选表。"""
            rule_on = "rule" in chosen
            defs_on = "defs" in chosen
            for w in (grp_rule, rf, grp_defs, df, ed):
                w.pack_forget()
            if rule_on:
                grp_rule.pack(fill="x", padx=12, pady=(2, 3))
                rf.pack(fill="x", padx=12, pady=(0, 8))
            if defs_on:
                grp_defs.pack(fill="x", padx=12, pady=(2, 3))
                df.pack(fill="both", expand=True, padx=12, pady=(0, 6))
                ed.pack(fill="x", padx=12, pady=(0, 6))
            top.update_idletasks()
            try:
                x0, y0 = top.winfo_x(), top.winfo_y()
            except Exception:
                x0, y0 = 0, 0
            h = top.winfo_reqheight()
            top.geometry("620x%d+%d+%d" % (max(230, min(h, 900)),
                                           max(0, x0), max(0, y0)))

        apply_sections()

        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - 420) // 4)
        top.geometry("+%d+%d" % (max(0, x), max(0, y)))
        self._top_show(top)
        return top

    # ==================== 端口配置：同时开多个串口 ====================
    # 一个串口能用的解析方式（跟按 IP 那张表同一个范式：以后加协议只加一行）
    SP_KINDS = (("std", "MODBUS RTU", "RTU", False, False),
                ("ascii", "MODBUS ASCII", "ASCII", False, False),
                ("nmea", "NMEA（GPS）", "NMEA", False, False),
                ("rf", "瑞芬罗盘（DCM260）", "罗盘", False, False),
                ("fx", "三菱 FX 串口", "FX", False, False),
                      ("ql", "三菱 Q/L 串口", "Q/L", False, False),
                      ("defs", "数据定义", "定义", False, True))
    SP_KEYS = tuple(x[0] for x in SP_KINDS)
    # 三菱两种串口各认哪些软元件：触点（开关量）按位读，D/TN/CN 之类按字读
    MC_DEVS = {"fx": ("D", "X", "Y", "M", "S", "T", "C", "TN", "CN"),
               "ql": ("D", "W", "R", "M", "X", "Y", "B", "F", "S", "L", "T", "C")}
    MC_BIT_DEVS = {"fx": ("X", "Y", "M", "S", "T", "C"),
                   "ql": ("M", "X", "Y", "B", "F", "S", "L")}
    MC_KIND_SHOW = ("bit(开关量)", "u16", "i16", "u32", "i32", "f32")

    @staticmethod
    def _mc_kind_show(kd):
        """地址表里的类型 → 下拉框里显示的字样"""
        k = str(kd or "u16").lower()
        return "bit(开关量)" if k == "bit" else (k if k in MB_KINDS else "u16")

    @staticmethod
    def _mc_kind_val(txt):
        """下拉框里的字样 → 存进配置的类型"""
        t = str(txt or "u16").strip()
        if t.startswith("bit"):
            return "bit"
        return t if t in MB_KINDS else "u16"

    @classmethod
    def _sp_parsers(cls, prof):
        """这个串口勾了哪些解析方式（按 SP_KINDS 顺序，老配置的 rule 当成 MODBUS RTU）"""
        prof = prof or {}
        sel = {str(x) for x in (prof.get("parsers") or [])}
        if "rule" in sel:                 # 上一版「标准 RTU（报文规则）」= 现在的 MODBUS RTU
            sel.discard("rule")
            sel.add("std")
        return [k for k in cls.SP_KEYS if k in sel]

    @classmethod
    def _sp_summary(cls, prof):
        sel = set(cls._sp_parsers(prof))
        parts = [short for key, _full, short, _r, _d in cls.SP_KINDS if key in sel]
        return "+".join(parts) if parts else "未选"

    def _sp_row_lab(self, rec):
        """卡片一行右边的摘要：解析方式 · 波特率 数据位-停止位（波特率这几项只在这个窗里改）"""
        try:
            return "%s · %s %s%s%s" % (self._sp_summary(rec.get("prof")),
                                       rec["baud"].get() or "9600",
                                       rec["bits"].get() or "8",
                                       (rec["parity"].get() if rec.get("parity") else "") or "N",
                                       rec["stop"].get() or "1")
        except Exception:
            return self._sp_summary(rec.get("prof"))

    @staticmethod
    def _sp_items(prof):
        """这个串口的报文表（MODBUS RTU / ASCII 共用）：只留字段齐全的行"""
        out = []
        for it in ((prof or {}).get("items") or []):
            if not isinstance(it, dict):
                continue
            out.append({"frame": str(it.get("frame") or "").strip(),
                        "on": bool(it.get("on", True)),
                        "poll": str(it.get("poll") or "200"),
                        "kind": str(it.get("kind") or "u16"),
                        "scale": str(it.get("scale") or "1"),
                        "bias": str(it.get("bias") or "0"),
                        "order": (str(it.get("order") or "ABCD").upper()
                                  if str(it.get("order") or "ABCD").upper() in MB_ORDERS
                                  else "ABCD"),
                        "names": str(it.get("names") or ""),
                        "units": str(it.get("units") or "")})
        return out

    def _build_port_cfg(self, parent):
        """端口配置：一个串口一行（端口 / 波特率 / 数据位 / 停止位 + 端口设置），可以同时开好几个"""
        f = self._section(parent, "端口配置", pady=(0, GAP))
        self.frame_port = f
        b = f.body
        _ui_text(b, "一行一个串口，可同时开多个。",
                 font=TINY, justify="left").pack(anchor="w", pady=(0, 5))

        box = tk.Frame(b, bg=PANEL2, highlightthickness=1, highlightbackground=BORDER)
        box.pack(fill="x")
        cv = tk.Canvas(box, bg=PANEL2, height=96, highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(box, orient="vertical", command=cv.yview)
        cv.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        cv.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(cv, bg=PANEL2)
        win = cv.create_window((0, 0), window=inner, anchor="nw")

        def sync(_e=None):
            cv.configure(scrollregion=cv.bbox("all"))
            try:
                cv.itemconfigure(win, width=cv.winfo_width())
            except Exception:
                pass
            # 高度跟着行数走：一个口别留一大片空白，超过三个口才开始滚
            try:
                want = min(max(44, inner.winfo_reqheight() + 4), 118)
                if int(cv.cget("height")) != want:
                    cv.configure(height=want)
            except Exception:
                pass

        inner.bind("<Configure>", sync)
        cv.bind("<Configure>", sync)
        self._spcfg_rows = []

        def add_row(it=None):
            it = dict(it or {})
            fr = tk.Frame(inner, bg=PANEL2)
            fr.pack(fill="x", padx=5, pady=(6, 3))
            r1 = tk.Frame(fr, bg=PANEL2)
            r1.pack(fill="x")

            pv = tk.StringVar(value=str(it.get("port") or self._sp_free_port()))
            bv = tk.StringVar(value=str(it.get("baud") or "9600"))
            dv = tk.StringVar(value=str(it.get("bits") or "8"))
            pav = tk.StringVar(value=str(it.get("parity") or "N"))
            sv = tk.StringVar(value=str(it.get("stop") or "1"))
            rec = {"frame": fr, "port": pv, "baud": bv, "bits": dv, "parity": pav,
                   "stop": sv,
                   "prof": dict(it.get("prof") or {"parsers": ["std"]}),
                   "lab": None, "btn": None, "box": None}

            # 一行：端口 + 端口设置 + 打开/停止 + 摘要（解析方式 · 波特率 数据位-停止位）+ 删除
            tk.Label(r1, text="端口", bg=PANEL2, fg=SUBTEXT, font=TINY).pack(side="left")
            cb = ttk.Combobox(r1, textvariable=pv, values=self._list_ports(), width=7,
                              font=TINY)
            cb.pack(side="left", padx=(3, 5))
            rec["box"] = cb
            ttk.Button(r1, text="端口设置", width=7,
                       command=lambda: open_setup()).pack(side="left")
            btn = ttk.Button(r1, text="打开", width=4, command=lambda: toggle())
            btn.pack(side="left", padx=(4, 0))
            rec["btn"] = btn
            tk.Button(r1, text="删除", font=TINY, bg=PANEL2, fg=SUBTEXT, bd=0,
                      activebackground=BORDER, activeforeground=TEXT, padx=4,
                      cursor="hand2", command=lambda: drop()).pack(side="right")
            lab = tk.Label(r1, text="", bg=PANEL2, fg=SUBTEXT, font=TINY, anchor="e", width=16)
            lab.pack(side="right", padx=(4, 2))
            rec["lab"] = lab
            lab.configure(text=self._sp_row_lab(rec))

            def open_setup():
                def ok(prof):
                    rec["prof"] = dict(prof or {})
                    rec["lab"].configure(text=self._sp_row_lab(rec))
                    self._spcfg_commit()
                try:
                    self._sp_setup_win(rec, ok)
                except Exception:                 # 打不开就说话，别只闪一下就没影了
                    import traceback as _tb
                    err = _tb.format_exc()
                    print(err, file=sys.stderr)
                    try:
                        self._warn_box("端口设置",
                                       "这个端口的配置窗没能打开：\n"
                                       + err.strip().splitlines()[-1])
                    except Exception:
                        pass

            def toggle():
                port = rec["port"].get().strip()
                self._spcfg_commit()
                if self._sp_running(port):
                    self._sp_close_port(port)
                else:
                    self._sp_open_port(port)

            def drop():
                port = rec["port"].get().strip()
                if self._sp_running(port):
                    self._sp_close_port(port)
                self._sp_state.pop(port, None)
                if rec in self._spcfg_rows:
                    self._spcfg_rows.remove(rec)
                fr.destroy()
                sync()
                self._spcfg_commit()

            cb.bind("<<ComboboxSelected>>", lambda e: self._spcfg_commit())
            self._spcfg_rows.append(rec)
            return rec

        for it in (getattr(self, "serial_ports", None) or []):
            add_row(it)
        if not self._spcfg_rows:
            add_row({})

        tb = tk.Frame(b, bg=PANEL)
        tb.pack(fill="x", pady=(5, 0))
        ttk.Button(tb, text="添加端口", width=9,
                   command=lambda: (add_row({}), sync())).pack(side="left")
        ttk.Button(tb, text="全部打开", width=9,
                   command=lambda: self._sp_open_all()).pack(side="left", padx=(4, 0))
        ttk.Button(tb, text="全部停止", width=9,
                   command=lambda: self._sp_close_all()).pack(side="left", padx=(4, 0))
        self.sp_hint = tk.Label(b, text="", bg=PANEL, fg=SUBTEXT, font=TINY, anchor="w")
        self.sp_hint.pack(fill="x", pady=(4, 0))
        self._spcfg_add = add_row
        self._spcfg_sync = sync
        self._sp_refresh_buttons()
        self.root.after(60, sync)
        f.pack_forget()          # 只在 Modbus RTU 页显示

    def _spcfg_reload(self):
        """把 self.serial_ports 重新铺进「端口配置」卡片（读配置后调用）"""
        add = getattr(self, "_spcfg_add", None)
        if add is None:
            return
        for rec in list(getattr(self, "_spcfg_rows", None) or []):
            try:
                rec["frame"].destroy()
            except Exception:
                pass
        self._spcfg_rows = []
        for it in (getattr(self, "serial_ports", None) or []):
            add(it)
        if not self._spcfg_rows:
            add({})
        try:
            self._spcfg_sync()
        except Exception:
            pass

    def _spcfg_commit(self):
        """卡片 → self.serial_ports（解析方式 / 规则 / 定义一起存），顺手存盘"""
        out = []
        for rec in (getattr(self, "_spcfg_rows", None) or []):
            port = rec["port"].get().strip()
            prof = dict(rec["prof"] or {})
            out.append({"port": port,
                        "baud": rec["baud"].get() or "9600",
                        "bits": rec["bits"].get() or "8",
                        "parity": (rec.get("parity").get() if rec.get("parity") else "") or "N",
                        "stop": rec["stop"].get() or "1",
                        "prof": {"parsers": list(self._sp_parsers(prof)),
                                 "items": [dict(x) for x in self._sp_items(prof)],
                                 "rule": dict(prof.get("rule") or {}),
                                 "ascii": dict(prof.get("ascii") or {}),
                                 "fx": dict(prof.get("fx") or {}),
                                 "ql": dict(prof.get("ql") or {}),
                                 "defs": [dict(d) for d in (prof.get("defs") or [])]}})
        self.serial_ports = out
        self._sp_gen = getattr(self, "_sp_gen", 0) + 1     # 表改过：轮询线程下一圈换新快照
        keep = {c["port"] for c in out}
        for p in list(getattr(self, "_sp_state", {}) or {}):
            if p not in keep:
                self._sp_state.pop(p, None)
        self._sp_refresh_buttons()
        if hasattr(self, "mb_rtu_tree"):
            self._refresh_mb_summary()      # RTU 那张表和提示行跟着端口表一起刷新
        self._save_config()

    def _sp_free_port(self):
        """新一行的默认端口：串口列表里第一个还没被占用的"""
        used = {str(r["port"].get()).strip() for r in (getattr(self, "_spcfg_rows", None) or [])}
        for p in self._list_ports():
            if p not in used:
                return p
        return ""

    def _sp_running(self, port):
        th = (getattr(self, "_sp_th", None) or {}).get(port)
        return bool(th) and th.is_alive()

    def _sp_any_running(self):
        """有没有任何一个串口正在收"""
        return any(self._sp_running(p) for p in (getattr(self, "_sp_th", None) or {}))

    def _sp_refresh_buttons(self):
        """每行的按钮文字 / 提示跟着「这个口开没开」走；顶栏「打开的端口」也跟着变"""
        rows = getattr(self, "_spcfg_rows", None) or []
        alive = []
        for rec in rows:
            port = rec["port"].get().strip()
            on = self._sp_running(port)
            try:
                txt = "停止" if on else "打开"
                sty = "Stop.TButton" if on else "TButton"
                if getattr(rec["btn"], "_last", None) != (txt, sty):
                    rec["btn"]._last = (txt, sty)
                    rec["btn"].configure(text=txt, style=sty)
            except Exception:
                pass
            if on:
                alive.append(port)
        lbl = getattr(self, "sp_hint", None)
        if lbl is not None:
            text = ("正在收：%s" % "、".join(alive)) if alive else "没有打开的端口"
            if getattr(lbl, "_last", None) != text:
                lbl._last = text
                lbl.configure(text=text)
        var = getattr(self, "sp_ports_var", None)
        if var is not None:
            text = "、".join(dict.fromkeys(alive)) if alive else "无"
            if var.get() != text:
                var.set(text)
        try:
            self._refresh_mb_rtu_tree()      # 端口开着 / 停了，● 标记跟着变
            self._update_run_state()         # 顶栏状态胶囊 + 开始/停止按钮
        except Exception:
            pass

    def _sp_open_all(self):
        self._spcfg_commit()
        for c in (self.serial_ports or []):
            p = str(c.get("port") or "").strip()
            if p:
                self._sp_open_port(p)

    def _sp_close_all(self):
        for p in list((getattr(self, "_sp_th", None) or {}).keys()):
            self._sp_close_port(p)

    def _sp_open_port(self, port):
        """打开这个串口开始收（已经在收就忽略）"""
        port = str(port or "").strip()
        cfg = None
        for c in (self.serial_ports or []):
            if str(c.get("port") or "").strip() == port:
                cfg = c
                break
        if not port:
            self._warn_box("没选端口", "先选一个端口，再点「打开」。")
            return
        if cfg is None:
            self._warn_box("端口没配好", "%s 这一行还没存好，重新选一下端口 / 波特率再点「打开」。" % port)
            return
        if self._sp_running(port):
            return
        if serial is None:
            self._warn_box("缺少依赖", "没装 pyserial，无法打开 Serial Port。\n"
                                             "请执行：pip install pyserial")
            return
        _mbl = str(getattr(self, "_mb_live", "") or "").split()
        if self._alive(self.mb_thread) and _mbl and _mbl[0] == port:
            self._warn_box("端口被占用", "%s 正在跑 Modbus 轮询，同一个口不能同时开两套。\n"
                                       "先点「停止轮询」，再来这里打开。" % port)
            return
        stop = threading.Event()
        self._sp_stop[port] = stop
        th = threading.Thread(target=self._sp_loop, args=(dict(cfg), stop), daemon=True)
        self._sp_th[port] = th
        th.start()
        extra = ""
        _sel = self._sp_parsers((cfg or {}).get("prof") or {})
        if "std" in _sel or "ascii" in _sel:
            sig = self._sp_poll_sig(cfg)        # 先把报文表的项摆进表里（值 —），等回包填
            self._sp_set_layout(port, sig["names"], sig["units"])
            if not sig["items"]:
                extra = " · 报文表里没有启用的读报文（去端口设置里加 / 勾上）"
                self._stream_add("mb", time.strftime("%H:%M:%S"),
                                 "%s ✕ 报文表是空的：没有启用的读报文，不会发任何请求" % port,
                                 b"", draw=True, proto=("ascii" if "ascii" in _sel else "rtu"))
        elif "fx" in _sel or "ql" in _sel:
            _kind = "fx" if "fx" in _sel else "ql"
            sig = self._sp_mc_sig(cfg, _kind)
            if sig["items"]:
                self._sp_set_layout(port, sig["names"], sig["units"])
            else:
                extra = (" · 地址表里没有启用的行（去端口设置 → 三菱 %s 里加）"
                         % ("FX" if _kind == "fx" else "Q/L"))
                self._stream_add("mb", time.strftime("%H:%M:%S"),
                                 "%s ✕ 地址表是空的：没有启用的行，不会发任何请求" % port,
                                 b"", draw=True, proto=_kind)
        self.stat_left.configure(
            text="%s 开始接收 · %s %s-%s-%s（波特率 数据位-校验-停止位）%s" % (
                port, cfg.get("baud") or "9600", cfg.get("bits") or "8",
                cfg.get("parity") or "N", cfg.get("stop") or "1", extra))
        self._sp_refresh_buttons()
        self._save_config()

    def _sp_close_port(self, port):
        ev = (getattr(self, "_sp_stop", None) or {}).pop(port, None)
        if ev is not None:
            ev.set()
        th = (getattr(self, "_sp_th", None) or {}).pop(port, None)
        if th is not None:
            th.join(timeout=1.0)
        self._sp_state.pop(port, None)
        if self._sp_state or not self._alive(self.mb_thread):
            self._sp_publish()
        self.stat_left.configure(text="%s 已停止接收" % port)
        self._sp_refresh_buttons()

    def _sp_loop(self, cfg, stop):
        """后台线程：MODBUS RTU / ASCII = 按报文表主动发请求收响应；
        其它解析方式 = 被动收，空闲 ≥ 30 ms 就当一帧结束（标准 RTU 的帧间隔）"""
        port = str(cfg.get("port") or "").strip()
        ser = None
        try:
            par = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN,
                   "O": serial.PARITY_ODD, "M": serial.PARITY_MARK,
                   "S": serial.PARITY_SPACE}.get(str(cfg.get("parity") or "N"),
                                                 serial.PARITY_NONE)
            ser = serial.Serial(port, int(float(cfg.get("baud") or 9600)),
                                bytesize=int(float(cfg.get("bits") or 8)), parity=par,
                                stopbits=2 if str(cfg.get("stop")) == "2" else 1,
                                timeout=0.02)
        except Exception as e:
            self._ui_q.put((self._sp_open_failed, (port, str(e))))
            return
        try:
            while not stop.is_set():
                # 端口设置里改了勾选（比如开完口才勾上「MODBUS RTU」）不用重开串口：
                # 这里每换一轮都按最新配置重新挑活干
                gen = getattr(self, "_sp_gen", 0)
                cur = self._sp_find_cfg(port) or dict(cfg)
                sel = self._sp_parsers((cur or {}).get("prof") or {})
                if "std" in sel:
                    self._sp_poll(cur, stop, ser, gen, "rtu")     # MODBUS RTU：主动轮询
                elif "ascii" in sel:
                    self._sp_poll(cur, stop, ser, gen, "ascii")   # MODBUS ASCII：主动轮询
                elif ("fx" in sel or "ql" in sel) and self._sp_mc_sig(
                        cur, "fx" if "fx" in sel else "ql")["items"]:
                    # 三菱 FX / Q-L 串口：地址表里有行就按表发请求，没行就退回被动收
                    self._sp_mc_poll(cur, stop, ser, gen, "fx" if "fx" in sel else "ql")
                else:
                    self._sp_passive(cur, stop, ser, gen)   # 其它：被动收
        finally:
            try:
                ser.close()
            except Exception:
                pass

    def _sp_passive(self, cfg, stop, ser, gen=0):
        """（后台线程）被动收：空闲 ≥ 30 ms 就当一帧结束；配置改了就退出去重挑"""
        port = str(cfg.get("port") or "").strip()
        buf = b""
        last = time.time()
        while not stop.is_set():
            if getattr(self, "_sp_gen", 0) != gen:
                return
            try:
                chunk = ser.read(ser.in_waiting or 1)
            except Exception:
                break
            now = time.time()
            if chunk:
                buf += chunk
                last = now
                if len(buf) >= 8192:      # 一直不收尾的流：按 8 KB 切一刀，别无限涨
                    data, buf = buf, b""
                    self._ui_q.put((self._sp_frame, (port, now, data)))
            elif buf and (now - last) >= 0.03:
                data, buf = buf, b""
                self._ui_q.put((self._sp_frame, (port, now, data)))

    def _sp_open_failed(self, port, msg):
        """串口没打开（界面线程里提示一次）"""
        self._sp_th.pop(port, None)
        self._sp_stop.pop(port, None)
        try:
            self.stat_left.configure(text="%s 打不开：%s" % (port, msg))
        except Exception:
            pass
        self._sp_refresh_buttons()
        self._warn_box("Serial Port 打不开", "%s：%s\n\n换个端口号（列表里刷新一下），"
                                   "或关掉占着这个口的别的软件 / 旧程序。" % (port, msg))

    def _sp_spec(self, prof, use_defs=False):
        """串口这一套 → 解析规则：串口帧已经按空闲间隔切好了，整帧就是一个数据域"""
        rule = dict((prof or {}).get("rule") or {})
        try:
            sep = self._sym_of(rule.get("sep") or ",", rule.get("sep_hex", False), "分隔符")
        except Exception:
            sep = b","
        defs = ([up.DataDef(**d) for d in ((prof or {}).get("defs") or [])]
                if use_defs else [])
        return up.FrameSpec(head=b"", tail=b"", sep=sep, drop_head_chars=0, defs=defs)

    def _sp_parse(self, cfg, data):
        """一帧串口数据 → [(名称, 单位, 值), ...]
        MODBUS RTU / ASCII 是「按表发请求」，不走这里；这里是 NMEA / 罗盘 / 数据定义那几种被动解析"""
        prof = (cfg or {}).get("prof") or {}
        sel = self._sp_parsers(prof)
        rows = []
        if "nmea" in sel:
            rows += [(nm, un, self._fmt_val(v)) for nm, un, v in up.parse_nmea(data)]
        if "rf" in sel:
            rows += [(nm, un, self._fmt_val(v)) for nm, un, v in up.parse_dcm260(data)]
        if ("fx" in sel) or ("ql" in sel):
            # 三菱 FX / Q-L 串口：帧里没有名称，按顺序给「FX 数据 1…」
            try:
                import ind_proto as ip
            except Exception:
                ip = None
            for k, fn in (("fx", "fx_parse_auto"), ("ql", "ql_parse_auto")):
                if k not in sel or ip is None:
                    continue
                try:
                    vals = getattr(ip, fn)(data)
                except Exception:
                    continue
                tag = "FX" if k == "fx" else "Q/L"
                rows += [("%s 数据 %d" % (tag, i + 1), "", self._fmt_val(v))
                         for i, v in enumerate(vals)]
        if ("defs" in sel) and prof.get("defs"):
            try:
                frames = up.parse_datagram(self._sp_spec(prof, True), data)
            except Exception:
                frames = []
            if frames:
                raw = [str(x).strip() for x in (frames[-1].fields or [])]
                dd = [d for d in (prof.get("defs") or []) if isinstance(d, dict)]
                n = len(raw) or len(dd)
                names = up.field_names(n, [(str(d.get("name") or "").strip()
                                            or "D%d" % (i + 1)) for i, d in enumerate(dd)])
                units = [(str(dd[i].get("unit") or "").strip() if i < len(dd) else "")
                         for i in range(n)]
                vals = raw if raw else ["—"] * n
                rows += [(names[i], units[i], vals[i]) for i in range(n)]
        return rows

    # ---------- 这个口解出来的那一份（列表存：名称 / 单位 / 值一一对应）----------
    def _sp_state_of(self, port):
        return self._sp_state.setdefault(port, {"names": [], "units": [], "vals": []})

    def _sp_set(self, port, name, unit, val):
        st = self._sp_state_of(port)
        if name in st["names"]:
            i = st["names"].index(name)
            st["units"][i] = unit or st["units"][i]
            st["vals"][i] = val
        else:
            st["names"].append(name)
            st["units"].append(unit)
            st["vals"].append(val)

    def _sp_set_layout(self, port, names, units):
        """（界面线程）先把这个口的全部数据项摆进表，值显示 —，等回包再填"""
        st = self._sp_state_of(port)
        st["names"] = list(names)
        st["units"] = list(units)
        st["vals"] = ["—"] * len(names)
        self._sp_publish()

    def _sp_merged(self):
        """所有开着的口合成一份（两个以上就加「COMx·」前缀，免得同名打架）"""
        ports = []
        for c in (self.serial_ports or []):
            p = str(c.get("port") or "").strip()
            if p and p in self._sp_state and p not in ports:
                ports.append(p)
        names, units, vals = [], [], []
        pre = len(ports) > 1
        for p in ports:
            st = self._sp_state[p]
            for i, nm in enumerate(st["names"]):
                names.append(("%s·%s" % (p, nm)) if pre else nm)
                units.append(st["units"][i] if i < len(st["units"]) else "")
                vals.append(st["vals"][i] if i < len(st["vals"]) else "—")
        return names, units, vals

    def _sp_publish(self):
        names, units, vals = self._sp_merged()
        self._set_chan_items("mb", names, units)
        self._apply_values("mb", vals)
        return names, units, vals

    def _sp_frame(self, port, ts, data):
        """一帧串口数据（被动收）：进报文流 → 按这个口的解析方式解 → 合并进「解析结果」"""
        ev = (getattr(self, "_sp_stop", None) or {}).get(port)
        if ev is None or ev.is_set():          # 这个口已经停了：迟到的那几帧丢掉
            return
        cfg = self._sp_find_cfg(port)
        ch = self.chans["mb"]
        ch["pkt"] += 1
        self.pkt_count += 1
        self._chan_rx["mb"] = ts
        tstr = time.strftime("%H:%M:%S", time.localtime(ts))
        self._stream_add("mb", tstr, "%s RX" % port, data,
                         draw=self._should_show("mb"),
                         proto=self._stream_proto_text("mb", cfg=cfg))
        if cfg is None:
            return
        rows = self._sp_parse(cfg, data)
        if not rows:
            ch["drop"] += 1
            self.drop_count += 1
            return
        ch["frame"] += 1
        self.frame_count += 1
        for nm, un, v in rows:
            self._sp_set(port, nm, un, v)
        names, units, vals = self._sp_publish()
        wall = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        ch["hist"].append((wall, ts, list(vals)))
        self._rec_write("mb", ts, names, units, vals)

    def _sp_find_cfg(self, port):
        for c in (self.serial_ports or []):
            if str(c.get("port") or "").strip() == port:
                return c
        return None

    # ---------- MODBUS RTU / ASCII：按这个口的报文表主动轮询 ----------
    def _sp_poll_sig(self, cfg):
        """这个串口的报文表 → 轮询线程用的快照（只轮询 01/02/03/04 这类读报文）"""
        prof = (cfg or {}).get("prof") or {}
        items, names, units = [], [], []
        for r in self._mb_resolved(self._sp_items(prof)):
            if not r["on"] or r["fd"] is None or r["err"]:
                continue
            if r["fd"]["func"] not in MB_READ_FUNCS:
                continue                       # 05/06 这类写帧不轮询
            r = dict(r)
            r["start"] = len(names)
            items.append(r)
            names.extend(r["names"])
            units.extend(r["units"])
        return {"items": items, "names": names, "units": units}

    def _sp_mc_sig(self, cfg, kind="fx"):
        """三菱 FX / Q-L 串口的地址表 → 轮询快照（名称 / 软元件 / 起始 / 点数 / 类型）
        触点（X/Y/M/S/T/C 这类）按位读：点数＝位数，值是 0/1；字软元件按类型折算个数"""
        d = ((cfg or {}).get("prof") or {}).get(kind) or {}
        devs = self.MC_DEVS.get(kind, ())
        bit_devs = self.MC_BIT_DEVS.get(kind, ())
        items, names, units = [], [], []
        for it in (d.get("items") or []):
            if not isinstance(it, dict) or not it.get("on", True):
                continue
            dev = str(it.get("dev") or "D").upper()
            if dev not in devs:
                continue
            try:
                addr = max(0, int(float(it.get("addr") or 0)))
                cnt = max(1, min(512, int(float(it.get("count") or 1))))
                poll = max(20, int(float(it.get("poll") or 500)))
            except Exception:
                continue
            try:
                scale = float(it.get("scale") or 1)
                bias = float(it.get("bias") or 0)
            except Exception:
                scale, bias = 1.0, 0.0
            order = str(it.get("order") or "ABCD").upper()
            if order not in MB_ORDERS:
                order = "ABCD"
            is_bit = dev in bit_devs
            if is_bit:
                kd, wds, n = "bit", 0, min(512, cnt)
            else:
                kd = str(it.get("kind") or "u16").lower()
                if kd not in MB_KINDS:
                    kd = "u16"
                wds = MB_KINDS.get(kd, 1)
                n = max(1, cnt // wds)     # 寄存器个数 ÷ 这个类型占几个 = 数据项个数
            nm = str(it.get("name") or "").strip() or "%s%s%d" % (
                "FX " if kind == "fx" else "Q/L ", dev, addr)
            # 一项一个名称：只有一项时用原名，多项时后面带序号
            sub_n = ([nm] if n == 1 else ["%s%d" % (nm, j + 1) for j in range(n)])
            sub_u = [""] * n
            start = len(names)
            names.extend(sub_n)
            units.extend(sub_u)
            items.append({"dev": dev, "addr": addr, "count": cnt, "poll_ms": poll,
                          "start": start, "names": sub_n, "units": sub_u,
                          "n": n, "words": wds, "kind": kd, "bit": is_bit,
                          "scale": scale, "bias": bias, "order": order,
                          "tag": ("%s%d" % (dev, addr))})
        return {"items": items, "names": names, "units": units}

    def _sp_mc_poll(self, cfg, stop, ser, gen=0, kind="fx"):
        """（后台线程）三菱 FX / Q-L 串口：按地址表逐条发，收应答 → 交界面线程填表"""
        import ind_proto as ip
        port = str(cfg.get("port") or "").strip()
        d = ((cfg or {}).get("prof") or {}).get(kind) or {}

        def _num(v, dv=0):
            try:
                return int(float(v))
            except Exception:
                return dv

        def _hex(v, dv):
            try:
                return int(str(v).strip(), 16)
            except Exception:
                return dv

        station = _num(d.get("station"), 0) & 0xFF
        net = _num(d.get("net"), 0) & 0xFF
        pcn = _hex(d.get("pc"), 0xFF) & 0xFF
        io = _hex(d.get("io"), 0x03FF) & 0xFFFF
        sig = self._sp_mc_sig(cfg, kind)
        self._ui_q.put((self._sp_set_layout,
                        (port, list(sig["names"]), list(sig["units"]))))
        due = [time.time() for _ in sig["items"]]
        while not stop.is_set():
            if getattr(self, "_sp_gen", 0) != gen:      # 配置改过：交给上层重挑活
                return
            items = sig["items"]
            if not items:
                time.sleep(0.05)
                continue
            now = time.time()
            k = min(range(len(items)), key=lambda j: due[j])
            if due[k] > now:
                time.sleep(min(0.03, due[k] - now))
                continue
            r = items[k]
            t0 = time.time()
            vals = []
            req = resp = b""
            try:
                if kind == "fx":
                    if r.get("bit"):
                        # 触点：一帧给「首点位号 + 位数」折成的字节数，回来按位拆
                        _a0, off = ip.fx_bit_addr(r["dev"], r["addr"])
                        nbytes = min(64, (off + r["count"] + 7) // 8)
                        req = ip.fx_read_bit(r["dev"], r["addr"], r["count"])
                        ser.reset_input_buffer()
                        ser.write(req)
                        ser.flush()
                        resp = self._sp_read_resp(ser, cfg, 2 * nbytes + 4)
                        vals = [self._fmt_val(v) for v in
                                ip.fx_parse_bit(resp, r["count"], off)]
                    else:
                        # 字：一帧最多 32 个字，多的拆成几帧连着发
                        regs = []
                        reqs, resps = [], []
                        for a, cnt in ip.fx_read_plan(r["dev"], r["addr"], r["count"]):
                            q = ip.fx_read(r["dev"], a, cnt)
                            ser.reset_input_buffer()
                            ser.write(q)
                            ser.flush()
                            rp = self._sp_read_resp(ser, cfg, 4 * cnt + 4)
                            regs += ip.fx_parse(rp, cnt)
                            reqs.append(q)
                            resps.append(rp)
                        req, resp = b"".join(reqs), b"".join(resps)
                        vals = [self._fmt_val(v) for v in
                                mb_decode(r["kind"], regs, r["scale"], r["bias"],
                                          r.get("order", "ABCD"))][:r["n"]]
                else:
                    is_bit = bool(r.get("bit"))
                    req = ip.ql_read(r["dev"], r["addr"], r["count"], station, net,
                                     pcn, io, bit=is_bit)
                    ser.reset_input_buffer()
                    ser.write(req)
                    ser.flush()
                    nchars = r["count"] if is_bit else 4 * r["count"]
                    resp = self._sp_read_resp(ser, cfg, 22 + nchars + 4)
                    if is_bit:
                        vals = [self._fmt_val(v) for v in
                                ip.ql_parse_bit(resp, r["count"])]
                    else:
                        regs = ip.ql_parse(resp, r["count"])
                        vals = [self._fmt_val(v) for v in
                                mb_decode(r["kind"], regs, r["scale"], r["bias"],
                                          r.get("order", "ABCD"))][:r["n"]]
                self._ui_q.put((self._sp_poll_frame,
                                (port, t0, req, resp, dict(r), vals, kind)))
            except Exception as _e:
                # 读不到值时别静默吞掉：报文流里留一行原因（同一条原因只记一次）
                import traceback as _tb
                self._sp_last_tb = _tb.format_exc()
                self._ui_q.put((self._sp_poll_fail,
                                (port, t0, req, resp, dict(r), "%s" % _e, kind)))
            due[k] = t0 + r["poll_ms"] / 1000.0
            if due[k] < time.time():
                due[k] = time.time()

    def _sp_poll(self, cfg, stop, ser, gen=0, proto="rtu"):
        """（后台线程）按报文表逐条发，收响应 → 交给界面线程填表
        proto="rtu" 补 CRC 发二进制；proto="ascii" 发 :..LRC CRLF 的字符帧"""
        port = str(cfg.get("port") or "").strip()
        ascii_on = str(proto).lower() == "ascii"
        sig = self._sp_poll_sig(cfg)
        # 报文表改了（切回这个模式时也一样）：先把项重新摆进表里，值等回包再填
        self._ui_q.put((self._sp_set_layout,
                        (port, list(sig["names"]), list(sig["units"]))))
        due = [time.time() for _ in sig["items"]]
        while not stop.is_set():
            if getattr(self, "_sp_gen", 0) != gen:     # 配置改过：交给上层重新挑活
                return
            items = sig["items"]
            if not items:
                time.sleep(0.05)
                continue
            now = time.time()
            k = min(range(len(items)), key=lambda j: due[j])
            if due[k] > now:
                time.sleep(min(0.03, due[k] - now))
                continue
            r = items[k]
            t0 = time.time()
            req = resp = b""
            try:
                if ascii_on:
                    req = mb_frame_ascii(r["body"])
                else:
                    req = mb_frame_rtu(r["body"])
                ser.reset_input_buffer()
                ser.write(req)
                ser.flush()
                if ascii_on:
                    resp = self._sp_read_ascii(ser, cfg)
                else:
                    resp = self._sp_read_resp(ser, cfg, r.get("resp_len") or 256)
                func = r["fd"]["func"]
                if func in (1, 2):
                    if ascii_on:
                        bits = mb_ascii_bits(resp, r["fd"]["slave"], func, r["count"])
                    else:
                        bits = mb_bits(resp, r["fd"]["slave"], func, r["count"])
                    vals = ["1" if b else "0" for b in bits]
                elif func in MB_REG_FUNCS:
                    if ascii_on:
                        regs = mb_ascii_registers(resp, r["fd"]["slave"], func, r["count"])
                    else:
                        regs = mb_registers(resp, r["fd"]["slave"], func, r["count"])
                    vals = [self._fmt_val(v) for v in
                            mb_decode(r["kind"], regs, r["scale"], r["bias"],
                                      r.get("order", "ABCD"))]
                else:
                    vals = []
                self._ui_q.put((self._sp_poll_frame,
                                (port, t0, req, resp, dict(r), list(vals),
                                 "ascii" if ascii_on else "rtu")))
            except Exception as _e:
                # 读不到值时别静默吞掉：报文流里留一行原因（同一个口同一条原因只记一次）
                self._ui_q.put((self._sp_poll_fail,
                                (port, t0, req, resp, dict(r), "%s" % _e,
                                 "ascii" if ascii_on else "rtu")))
            due[k] = t0 + r["poll_ms"] / 1000.0
            if due[k] < time.time():
                due[k] = time.time()

    def _sp_read_resp(self, ser, cfg, need):
        """读完一条应答：按波特率算这一帧要多久，再留 0.25 s 给从站反应，边收边攒
        （以前只 read() 一次、超时 20 ms，设备慢一点就整帧漏掉 → 一个值都解不出来）"""
        try:
            baud = float(cfg.get("baud") or 9600)
        except (TypeError, ValueError):
            baud = 9600.0
        need = max(5, int(need or 256))
        # 每字节 11 位（1 起 + 8 数 + 校验 + 1 停），再加从站反应时间
        wait = need * 11.0 / max(300.0, baud) + 0.25
        deadline = time.time() + max(0.12, min(1.2, wait))
        buf = b""
        while len(buf) < need and time.time() < deadline:
            try:
                chunk = ser.read(need - len(buf))
            except Exception:
                break
            if chunk:
                buf += bytes(chunk)
        return buf

    def _sp_read_ascii(self, ser, cfg):
        """读完一条 ASCII 应答：一个字节一个字节读，见到换行就收；没回包 120 ms 就放弃"""
        prof = (cfg or {}).get("prof") or {}
        a = prof.get("ascii") or {}
        try:
            wait = max(80, min(3000, int(float(a.get("timeout_ms") or 400)))) / 1000.0
        except Exception:
            wait = 0.4
        start = last = time.time()
        buf = b""
        cap = start + 3.0                      # 再慢的帧也别无限等
        while True:
            now = time.time()
            if buf.endswith(b"\n"):            # 一整帧到齐
                break
            if now > cap:
                break
            if buf and (now - last) > wait:    # 收到一半卡住了：按用户填的应答超时收手
                break
            if not buf and (now - start) > wait:   # 从站压根没开口
                break
            try:
                chunk = ser.read(1)
            except Exception:
                break
            if chunk:
                buf += bytes(chunk)
                last = time.time()
        return buf

    def _sp_poll_frame(self, port, ts, req, resp, r, vals, proto="rtu"):
        """（界面线程）一条轮询结果：报文流记 TX/RX，数值填进这个口那几项"""
        ev = (getattr(self, "_sp_stop", None) or {}).get(port)
        if ev is None or ev.is_set():
            return
        seen = getattr(self, "_sp_fail_key", None)
        if isinstance(seen, dict):
            seen.pop(port, None)               # 这个口读通了：下次读不到重新报
        ch = self.chans["mb"]
        ch["pkt"] += 1
        self.pkt_count += 1
        self._chan_rx["mb"] = ts
        tstr = time.strftime("%H:%M:%S", time.localtime(ts))
        tag_short = r.get("tag") or self._func_short((r.get("fd") or {}).get("func", 3))
        # 收、发两个方向都要在报文流里露出来（串口页就看这一份），不跟表格刷新节流
        # 标签写成「端口 TX 功能码」：来源下拉按端口归堆，一眼看出是哪个口
        self._stream_add("mb", tstr, "%s TX %s" % (port, tag_short), req, draw=True,
                         proto=proto)
        if resp:
            self._stream_add("mb", tstr, "%s RX %s" % (port, tag_short), resp, draw=True,
                             proto=proto)
        if not vals:
            ch["drop"] += 1
            self.drop_count += 1
            return
        ch["frame"] += 1
        self.frame_count += 1
        for nm, un, v in zip(r["names"], r["units"], vals):
            self._sp_set(port, nm, un, v)
        names, units, merged = self._sp_publish()
        wall = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        ch["hist"].append((wall, ts, list(merged)))
        self._rec_write("mb", ts, names, units, merged)

    def _sp_poll_fail(self, port, ts, req, resp, r, msg, proto="rtu"):
        """（界面线程）一条轮询失败：报文流里记一行原因，同一个口同一条原因不刷屏
        每个口各记各的（以前只记一个全局 key，两个口同时读不到会互相压掉 / 轮着刷）"""
        ev = (getattr(self, "_sp_stop", None) or {}).get(port)
        if ev is None or ev.is_set():
            return
        key = (str(r.get("tag") or ""), msg)
        seen = getattr(self, "_sp_fail_key", None)
        if not isinstance(seen, dict):
            seen = self._sp_fail_key = {}
        if seen.get(port) == key:
            return
        seen[port] = key
        ch = self.chans["mb"]
        ch["drop"] += 1
        self.drop_count += 1
        tstr = time.strftime("%H:%M:%S", time.localtime(ts))
        tag_short = r.get("tag") or ("报文%d" % (int(r.get("i", 0) or 0) + 1))
        self._stream_add("mb", tstr, "%s ✕ %s %s" % (port, tag_short, msg), req,
                         draw=True, proto=proto)
        try:
            self.stat_left.configure(text="%s 读不到：%s（%s）" % (port, msg, tag_short))
        except Exception:
            pass

    def _sp_mc_diag(self, kind, rec, pars, parent=None):
        """串口自检：发一条固定的读请求（FX 读 D0 起 2 字 / Q/L 读 D0 起 4 点），
        把 TX / RX 原样摆出来并给结论；还可以「自动试串口参数」——
        波特率 × 位数 / 校验 挨个试，谁回包就把参数写回端口配置。

        读不到值时最需要的不是猜：先看发出去的字节，再看 PLC 回没回、回的是 NAK 还是正常帧。
        """
        import ind_proto as ip
        port = str((rec["port"].get() if rec.get("port") else "") or "").strip()
        if not port:
            self._warn_box("先选 Serial Port", "「端口」还是空的，先选一个串口再自检。")
            return
        w = tk.Toplevel(self.root)
        w.withdraw()
        self._style_toplevel(w)
        w.title("串口自检 · %s（%s）" % (port, "三菱 FX" if kind == "fx" else "三菱 Q/L"))
        w.configure(bg=BG)
        w.transient(parent or self.root)
        w.geometry("%dx%d" % (_dp(680), _dp(460)))
        w.minsize(_dp(560), _dp(340))
        tk.Label(w, bg=BG, fg=SUBTEXT, font=SMALL, justify="left", wraplength=_dp(640),
                 text=("先点「读一次」：这里会显示发出去的字节和 PLC 回来的字节。\n"
                       "  什么都收不到 → 串口参数 / 接线 / PLC 侧通信格式对不上，点「自动试参数」\n"
                       "  回 15（NAK）→ 参数是对的，但 PLC 不认这帧（地址 / 字节数）\n"
                       "  回 02…03 → 通了，下面会直接把解出来的值写出来")
                 ).pack(fill="x", padx=12, pady=(10, 4))
        box = tk.Frame(w, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        box.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        log = tk.Text(box, bg=PANEL2, fg=TEXT, insertbackground=TEXT, relief="flat",
                      font=MONO, height=12, padx=8, pady=6)
        sb = ttk.Scrollbar(box, orient="vertical", command=log.yview)
        log.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        log.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=6)

        def add(text):
            try:
                if not w.winfo_exists():
                    return
                log.insert("end", text + "\n")
                log.see("end")
            except Exception:
                pass

        def say(text):
            w.after(0, lambda: add(text))

        bar = tk.Frame(w, bg=BG)
        bar.pack(side="bottom", fill="x", padx=12, pady=(0, 10))
        b1 = ttk.Button(bar, text="读一次", width=9, style="Accent.TButton")
        b2 = ttk.Button(bar, text="自动试参数", width=11)
        b1.pack(side="left")
        b2.pack(side="left", padx=(8, 0))
        ttk.Button(bar, text="关闭", width=8, command=w.destroy).pack(side="right")

        cnt = 2 if kind == "fx" else 4

        def request():
            p = pars() or {}
            if kind == "fx":
                return ip.fx_read("D", 0, 2)
            return ip.ql_read("D", 0, 4, int(p.get("station") or 0), int(p.get("net") or 0),
                              int(p.get("pcn") or 0xFF), int(p.get("io") or 0x03FF))

        def trial(baud, bits, par, stopb="1"):
            """开一次口、发一次、尽量收：返回收到的原始字节（收不到就是 b""）"""
            ser = None
            try:
                parmap = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN,
                          "O": serial.PARITY_ODD, "M": serial.PARITY_MARK,
                          "S": serial.PARITY_SPACE}
                ser = serial.Serial(port, int(baud), bytesize=int(bits),
                                    parity=parmap.get(str(par).upper(), serial.PARITY_NONE),
                                    stopbits=2 if str(stopb) == "2" else 1, timeout=0.05)
                ser.reset_input_buffer()
                ser.write(request())
                ser.flush()
                buf = b""
                end = time.time() + 0.9
                while time.time() < end and len(buf) < 64:
                    try:
                        chunk = ser.read(64)
                    except Exception:
                        break
                    if chunk:
                        buf += bytes(chunk)
                return buf
            except Exception as e:
                say("  打开 %s 失败：%s" % (port, e))
                return None
            finally:
                if ser is not None:
                    try:
                        ser.close()
                    except Exception:
                        pass

        def judge(rx):
            if rx is None:
                return "打不开", "这个口被别人占着（先点端口上的「关闭」再自检）"
            if not rx:
                return "无应答", "PLC 没回包：参数 / 接线 / 站号 / PLC 侧通信格式（FX 的 D8120）对不上"
            if rx[:1] == b"\x15":
                return "NAK", "PLC 收到但拒绝了这帧：地址或字节数不对（帧格式本身是通的）"
            try:
                vals = (ip.fx_parse(rx, cnt) if kind == "fx" else ip.ql_parse(rx, cnt))
                return "OK", "解析成功：%s" % "  ".join(str(v) for v in vals)
            except Exception as e:
                return "未知", "有回包但解不出来：%s" % e

        def apply_pars(baud, bits, par):
            def do():
                try:
                    rec["baud"].set(str(baud))
                    rec["bits"].set(str(bits))
                    if rec.get("parity") is not None:
                        rec["parity"].set(par)
                    rec["stop"].set("1")
                    add("已把端口参数写成 %d-%d-%s-1（记得再点主窗「保存」）"
                        % (baud, bits, par))
                except Exception:
                    pass
            w.after(0, do)

        def run(auto=False):
            b1.configure(state="disabled")
            b2.configure(state="disabled")
            if auto:
                combos = [(9600, 7, "E"), (9600, 8, "E"), (19200, 7, "E"), (19200, 8, "E"),
                          (38400, 7, "E"), (57600, 7, "E"), (115200, 7, "E"),
                          (4800, 7, "E"), (9600, 7, "O"), (9600, 8, "N"),
                          (19200, 8, "N"), (38400, 8, "E")]
            else:
                p = pars() or {}
                try:
                    combos = [(int(float(p.get("baud") or 9600)),
                               int(float(p.get("bits") or 8)),
                               str(p.get("parity") or "N").upper())]
                except Exception:
                    combos = [(9600, 8, "N")]

            def work():
                try:
                    stopb = str((pars() or {}).get("stop") or "1")
                    say("端口参数（取自端口配置）：%d-%d-%s-%s" %
                        (combos[0][0], combos[0][1], combos[0][2], stopb))
                    say("要发的帧：%s" % ip.hexs(request()))
                    for baud, bits, par in combos:
                        say("试 %d-%d-%s-%s …" % (baud, bits, par, stopb))
                        rx = trial(baud, bits, par, stopb)
                        if rx is None:
                            break
                        say("  RX：%s" % (ip.hexs(rx) if rx else "（空）"))
                        verdict, why = judge(rx)
                        say("  → %s：%s" % (verdict, why))
                        if verdict in ("OK", "NAK"):
                            if auto:
                                apply_pars(baud, bits, par)
                            return
                    else:
                        say("参数都试过了，一次回包都没有。")
                        say("  下一步查：线序（FX 编程口是 RS422 差分）、PLC 那个口是不是真的在跑、"
                            "口令 / 站号、PLC 侧通信格式设置。")
                finally:
                    w.after(0, lambda: (b1.configure(state="normal"),
                                        b2.configure(state="normal")))

            threading.Thread(target=work, daemon=True).start()

        b1.configure(command=lambda: run(False))
        b2.configure(command=lambda: run(True))
        w.bind("<Escape>", lambda e: w.destroy())
        w.update_idletasks()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - 680) // 2)
        y = self.root.winfo_rooty() + 60
        w.geometry("+%d+%d" % (max(0, x), max(0, y)))
        self._top_show(w)
        return w

    def _sp_setup_win(self, rec, on_save):
        """「端口设置」窗：端口参数 + 解析方式清单（点一行勾上 / 再点取消）；
        勾上的协议各自要填的东西放进单独的「配置」弹窗（报文表 / ASCII 参数 / 数据定义），
        主窗里不再往下铺一大块，勾完存盘就走"""
        prof = dict(rec.get("prof") or {})
        rule = dict(prof.get("rule") or {})
        defs = [dict(d) for d in (prof.get("defs") or []) if isinstance(d, dict)]
        items = self._sp_items(prof)
        port_name = rec["port"].get().strip() or "新端口"

        top = tk.Toplevel(self.root)
        top.withdraw()            # 先藏：_style_toplevel 里要刷一次，露着会在默认位置闪个空白小窗
        self._style_toplevel(top)
        top.title("端口配置 · %s" % port_name)
        top.configure(bg=BG)
        top.transient(self.root)
        top.geometry("%dx%d" % (_dp(700), _dp(470)))
        top.minsize(_dp(600), _dp(320))
        # 底栏先占住底部：屏幕矮 / 内容多的时候，「保存 / 取消」也不会被挤出窗口
        bar = tk.Frame(top, bg=BG)
        bar.pack(side="bottom", fill="x", padx=12, pady=(4, 10))

        # ---- 端口参数 ----
        self._ui_group(top, "端口参数")
        pf = tk.Frame(top, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        pf.pack(fill="x", padx=12, pady=(0, 8))
        r1 = tk.Frame(pf, bg=PANEL)
        r1.pack(fill="x", padx=8, pady=(7, 3))
        tk.Label(r1, text="端口", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        pc = ttk.Combobox(r1, textvariable=rec["port"], values=self._list_ports(),
                          width=8, font=SMALL)
        pc.pack(side="left", padx=(4, 14))
        tk.Label(r1, text="波特率", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Combobox(r1, textvariable=rec["baud"], width=8, font=SMALL,
                     values=("1200", "2400", "4800", "9600", "19200", "38400",
                             "57600", "115200", "230400", "460800", "921600")).pack(
            side="left", padx=(4, 14))
        tk.Label(r1, text="数据位", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Combobox(r1, textvariable=rec["bits"], width=3, font=SMALL, state="readonly",
                     values=("5", "6", "7", "8")).pack(side="left", padx=(4, 0))
        # 校验 / 停止位另起一行：挤在一行里窄屏会把「停止位」切掉
        r1b = tk.Frame(pf, bg=PANEL)
        r1b.pack(fill="x", padx=8, pady=(0, 3))
        tk.Label(r1b, text="校验", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        if not rec.get("parity"):
            rec["parity"] = tk.StringVar(value="N")
        ttk.Combobox(r1b, textvariable=rec["parity"], width=4, font=SMALL,
                     state="readonly",
                     values=("N", "E", "O", "M", "S")).pack(side="left", padx=(4, 14))
        tk.Label(r1b, text="停止位", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Combobox(r1b, textvariable=rec["stop"], width=3, font=SMALL, state="readonly",
                     values=("1", "2")).pack(side="left", padx=(4, 0))
        _ui_text(pf, "跟左栏那一行同一份设置；校验一般用 N（E 偶 / O 奇）。",
                 font=TINY).pack(anchor="w", padx=8, pady=(0, 6))

        # ---- 解析方式：只列 4 行，多的滚 ----
        self._ui_group(top, "解析方式")
        ck = tk.Frame(top, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        ck.pack(fill="x", padx=12, pady=(0, 8))
        pvwrap = tk.Frame(ck, bg=PANEL)
        pvwrap.pack(fill="x", padx=8, pady=(6, 2))
        pv = ttk.Treeview(pvwrap, columns=("on", "name"), show="headings",
                          height=4, selectmode="browse")
        pv.heading("on", text="勾选", anchor="center")
        pv.heading("name", text="解析方式（点一行就勾上并打开它的配置窗）", anchor="w")
        pv.column("on", width=54, anchor="center", stretch=False)
        pv.column("name", width=402, anchor="w")
        # 一屏只露 4 行，第 5 行起靠这根滚动条（以后再加协议也不会撑破小窗）
        vsb = ttk.Scrollbar(pvwrap, orient="vertical", command=pv.yview)
        pv.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y", padx=(4, 0))
        pv.pack(side="left", fill="x", expand=True)
        pv.bind("<MouseWheel>", lambda e: (pv.yview_scroll(int(-e.delta / 120), "units"),
                                           "break")[1])
        for _ev in ("<Button-4>", "<Button-5>"):
            pv.bind(_ev, lambda e: (pv.yview_scroll(-1 if e.num == 4 else 1, "units"),
                                    "break")[1])
        chosen = set(self._sp_parsers(prof))

        ckb = tk.Frame(ck, bg=PANEL)
        ckb.pack(fill="x", padx=8, pady=(2, 6))
        HINT_DEF = "勾上一行（或点名字）就打开它的配置窗；NMEA / 罗盘没有额外参数。"
        cfg_hint = _ui_text(ckb, HINT_DEF, font=TINY)
        cfg_hint.pack(side="left")

        def paint_parsers():
            for key, full, _s, _r, _d in self.SP_KINDS:
                pv.item(key, values=("☑ 开" if key in chosen else "☐ 关", full))

        for key, full, _s, _r, _d in self.SP_KINDS:
            pv.insert("", "end", iid=key, values=("☐ 关", full))
        paint_parsers()

        # ================= 配置弹窗（勾上的协议各填各的） =================
        cfgw = tk.Toplevel(self.root)
        cfgw.withdraw()            # 先藏：_style_toplevel 里要刷一次，露着会在默认位置闪个空白小窗
        self._style_toplevel(cfgw)
        cfgw.configure(bg=BG)
        cfgw.transient(top)
        cfgw.title("配置 · %s" % port_name)
        # 点右上角 X ＝ 收起来（withdraw），不能 destroy：销毁后再点就永远弹不出来了
        cfgw.protocol("WM_DELETE_WINDOW", cfgw.withdraw)
        cfgbar = tk.Frame(cfgw, bg=BG)
        cfgbar.pack(side="bottom", fill="x", padx=12, pady=(0, 10))
        ttk.Button(cfgbar, text="关闭", width=8,
                   command=cfgw.withdraw).pack(side="right")
        _ui_text(cfgbar, "改完点「关闭」；主窗再点「保存」才写进端口配置。",
                 font=TINY).pack(side="left")
        cbody = tk.Frame(cfgw, bg=BG)
        cbody.pack(fill="both", expand=True)

        # ---- 报文表（RTU / ASCII 共用这一张；发的时候按勾的协议封装）----
        grp_std = self._ui_group(cbody, "报文表（请求报文，MODBUS RTU / ASCII 共用）")
        sf = tk.Frame(cbody, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        _ui_text(sf, "如 01 03 00 00 00 04（从站 功能码 起始 数量）；勾「启用」的才发。",
                 font=TINY, justify="left", wraplength=_dp(600)).pack(
            anchor="w", padx=8, pady=(6, 4))
        st_tree = ttk.Treeview(sf, columns=("on", "frame", "cnt", "poll"), show="headings",
                               height=5, selectmode="browse", style="MB.Treeview")
        for c, t, w, a in (("on", "开", 36, "center"), ("frame", "请求报文（HEX）", 300, "w"),
                           ("cnt", "项", 46, "center"), ("poll", "周期ms", 88, "center")):
            st_tree.heading(c, text=t, anchor=a)
            st_tree.column(c, width=w, anchor=a, stretch=(c == "frame"))
        st_tree.pack(fill="x", padx=8, pady=(0, 4))
        st_tree.tag_configure("odd", background=ZEBRA)

        # ---- MODBUS ASCII 参数（只在 ASCII 的配置窗里出现）----
        grp_asc = self._ui_group(cbody, "MODBUS ASCII 参数")
        af = tk.Frame(cbody, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        _asc = dict(prof.get("ascii") or {})
        a_to = tk.StringVar(value=str(_asc.get("timeout_ms") or 400))
        ar1 = tk.Frame(af, bg=PANEL)
        ar1.pack(fill="x", padx=8, pady=(7, 4))
        tk.Label(ar1, text="应答超时", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(ar1, textvariable=a_to, width=6, font=MONO,
                  justify="center").pack(side="left", padx=(4, 3))
        _ui_text(ar1, "ms（从发完请求算起，超过就当没回包）", font=TINY).pack(side="left")
        _ui_text(af, "帧格式：冒号开头 + 十六进制 + LRC + 回车换行；LRC 自动补、回包自动校验。"
                     "报文表跟 MODBUS RTU 共用一张。",
                 font=TINY, justify="left", wraplength=_dp(640)).pack(
            anchor="w", padx=8, pady=(0, 6))

        def refresh_items(select=None):
            st_tree.delete(*st_tree.get_children())
            for i, it in enumerate(items):
                fd, _body, err = self._parse_frame_text(it.get("frame", ""))
                cnt = "!" if (fd is None or err) else str(len(
                    self._mb_resolved([it])[0]["names"]))
                st_tree.insert("", "end", iid="s%d" % i,
                               values=("✓" if it.get("on", True) else "—",
                                       it.get("frame", ""), cnt, it.get("poll", "200")),
                               tags=("odd",) if i % 2 else ())
            if select is not None and st_tree.exists("s%d" % select):
                st_tree.selection_set("s%d" % select)
                st_tree.focus("s%d" % select)

        def sp_selected():
            sel = st_tree.selection()
            if not sel:
                return None
            try:
                return int(sel[0][1:])
            except ValueError:
                return None

        def item_win(i=None):
            cur = dict(items[i]) if (i is not None and 0 <= i < len(items)) else {
                "frame": "", "on": True, "poll": "200", "kind": "u16",
                "scale": "1", "bias": "0", "order": "ABCD", "names": "", "units": ""}
            w = tk.Toplevel(self.root)
            w.withdraw()            # 先藏：_style_toplevel 里要刷一次，露着会在默认位置闪个空白小窗
            self._style_toplevel(w)
            w.title("报文" + ("（修改）" if i is not None else "（添加）"))
            w.configure(bg=BG)
            w.transient(cfgw)
            fv = tk.StringVar(value=cur.get("frame", ""))
            pv2 = tk.StringVar(value=str(cur.get("poll", "200")))
            ov = tk.BooleanVar(value=bool(cur.get("on", True)))
            kv = tk.StringVar(value=cur.get("kind") if cur.get("kind") in MB_KINDS else "u16")
            ordv = tk.StringVar(
                value=cur.get("order") if cur.get("order") in MB_ORDERS else "ABCD")
            scv = tk.StringVar(value=str(cur.get("scale", "1")))
            biv = tk.StringVar(value=str(cur.get("bias", "0")))
            nv = tk.StringVar(value=str(cur.get("names") or ""))
            uv = tk.StringVar(value=str(cur.get("units") or ""))

            box = tk.Frame(w, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
            box.pack(fill="x", padx=12, pady=(12, 6))
            tk.Label(box, text="请求报文（十六进制：从站 功能码 起始地址 数量）", bg=PANEL,
                     fg=SUBTEXT, font=SMALL).pack(anchor="w", padx=8, pady=(8, 2))
            ttk.Entry(box, textvariable=fv, font=MONO, width=46).pack(fill="x", padx=8)

            # 一键填：01 / 02 / 03 / 04 四个功能码各一颗，点一下把报文填好
            qr = tk.Frame(box, bg=PANEL)
            qr.pack(fill="x", padx=8, pady=(5, 0))
            tk.Label(qr, text="一键填", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            for txt, fr in (("01 读线圈", "01 01 00 00 00 08"),
                            ("02 读离散", "01 02 00 00 00 08"),
                            ("03 读保持", "01 03 00 00 00 04"),
                            ("04 读输入", "01 04 00 00 00 04")):
                ttk.Button(qr, text=txt, width=9,
                           command=lambda f=fr: fv.set(f)).pack(side="left", padx=(3, 0))
            _ui_text(box, "CRC 自动补；填好后可以再改下面的类型 / 系数 / 偏移 / 名称 / 单位",
                     font=TINY).pack(anchor="w", padx=8, pady=(3, 6))

            r2 = tk.Frame(box, bg=PANEL)
            r2.pack(fill="x", padx=8, pady=(0, 5))
            tk.Label(r2, text="数据名称", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(r2, textvariable=nv, font=SMALL, width=16).pack(side="left", padx=(3, 8))
            tk.Label(r2, text="单位", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(r2, textvariable=uv, font=SMALL, width=8).pack(side="left", padx=(3, 0))
            _ui_text(r2, "多项用逗号隔开（R0,R1…）", font=TINY).pack(side="left", padx=(6, 0))

            r3 = tk.Frame(box, bg=PANEL)
            r3.pack(fill="x", padx=8, pady=(0, 8))
            tk.Label(r3, text="数据类型", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Combobox(r3, textvariable=kv, width=6, font=MONO, state="readonly",
                         values=tuple(MB_KINDS.keys())).pack(side="left", padx=(3, 8))
            tk.Label(r3, text="系数", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Combobox(r3, textvariable=scv, width=7, font=MONO,
                         values=("1", "0.1", "0.01", "0.001", "10", "100")).pack(
                side="left", padx=(3, 8))
            tk.Label(r3, text="偏移", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(r3, textvariable=biv, font=MONO, width=7,
                      justify="center").pack(side="left", padx=(3, 8))
            tk.Label(r3, text="周期", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(r3, textvariable=pv2, font=MONO, width=6,
                      justify="center").pack(side="left", padx=(3, 3))
            _ui_text(r3, "ms", font=TINY).pack(side="left", padx=(0, 8))
            ckbutton(r3, text="启用", variable=ov).pack(side="left")

            # 字序：只有 u32 / i32 / f32 才用得上
            r3b = tk.Frame(box, bg=PANEL)
            r3b.pack(fill="x", padx=8, pady=(0, 8))
            tk.Label(r3b, text="字序", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            order_box = ttk.Combobox(r3b, textvariable=ordv, width=7, font=MONO,
                                     state="readonly", values=MB_ORDERS)
            order_box.pack(side="left", padx=(3, 8))
            order_tip = _ui_text(r3b, "", font=TINY)
            order_tip.pack(side="left")

            def sync_order(*_a):
                two = MB_KINDS.get(kv.get(), 1) > 1
                try:
                    if str(order_box.cget("state")) != "readonly":
                        order_box.configure(state="readonly")
                except Exception:
                    pass
                order_tip.configure(text="只对 u32 / i32 / f32 有用：ABCD 高字在前，CDAB 字交换"
                                    if two else ("16 位类型字序 %s：%s"
                                                 % (ordv.get(), MB_ORDER_HINT16.get(ordv.get(), ""))))

            kv.trace_add("write", sync_order)
            sync_order()

            br = tk.Frame(w, bg=BG)
            br.pack(fill="x", padx=12, pady=(0, 10))
            tip = tk.Label(w, text="", bg=BG, fg=ERR, font=TINY)
            tip.pack(fill="x", padx=14)

            def ok():
                fd, _body, err = self._parse_frame_text(fv.get())
                if fd is None:
                    tip.configure(text="报文有问题：%s" % err)
                    return
                try:
                    poll = max(20, int(float(pv2.get() or 200)))
                except ValueError:
                    tip.configure(text="周期要填数字（毫秒）")
                    return
                try:
                    scale = float(scv.get() or 1)
                    bias = float(biv.get() or 0)
                except ValueError:
                    tip.configure(text="系数 / 偏移要填数字")
                    return
                new = dict(cur)
                new.update({"frame": fv.get().strip(), "on": bool(ov.get()),
                            "poll": str(poll), "kind": kv.get(),
                            "scale": str(scale), "bias": str(bias),
                            "order": (ordv.get() if ordv.get() in MB_ORDERS else "ABCD"),
                            "names": nv.get().strip(), "units": uv.get().strip()})
                if i is None:
                    items.append(new)
                    refresh_items(len(items) - 1)
                else:
                    items[i] = new
                    refresh_items(i)
                w.destroy()

            ttk.Button(br, text="保存", width=8, style="Accent.TButton",
                       command=ok).pack(side="right")
            ttk.Button(br, text="取消", width=8, command=w.destroy).pack(
                side="right", padx=(0, 8))
            w.bind("<Return>", lambda e: ok())
            w.update_idletasks()
            w.geometry("%dx%d" % (max(600, w.winfo_reqwidth() + 26),
                                  max(300, w.winfo_reqheight())))
            try:
                x0 = cfgw.winfo_rootx() + 40
                y0 = cfgw.winfo_rooty() + 60
                w.geometry("+%d+%d" % (max(0, x0), max(0, y0)))
            except Exception:
                pass
            w.deiconify()
            try:
                w.lift()
            except Exception:
                pass

        def item_add():
            item_win(None)

        def item_edit():
            i = sp_selected()
            if i is None:
                self._warn_box("先选一条", "点一下要修改的那行（或双击），再点「修改」")
                return
            item_win(i)

        def item_del():
            i = sp_selected()
            if i is None:
                self._warn_box("先选一条", "点一下要删除的那行，再点「删除」")
                return
            items.pop(i)
            refresh_items(min(i, len(items) - 1))

        def item_move(step):
            i = sp_selected()
            if i is None:
                return
            j = i + step
            if not (0 <= j < len(items)):
                return
            items[i], items[j] = items[j], items[i]
            refresh_items(j)

        st_tree.bind("<Double-1>", lambda e: item_edit())
        sbtn = tk.Frame(sf, bg=PANEL)
        sbtn.pack(fill="x", padx=8, pady=(0, 7))
        for txt, cmd in (("添加", item_add), ("修改", item_edit), ("删除", item_del),
                         ("↑", lambda: item_move(-1)), ("↓", lambda: item_move(1))):
            ttk.Button(sbtn, text=txt, width=4, command=cmd).pack(side="left", padx=(0, 4))
        refresh_items()

        # ---- 数据定义（被动收：整帧当数据域，按起始 / 长度取）----
        # ---- 三菱 FX / Q-L 串口：连接参数 + 地址表（勾上就按表主动轮询）----
        mc_ui = {}
        mc_refresh = {}
        mcs = {}
        for _mk in ("fx", "ql"):
            _d = dict(prof.get(_mk) or {})
            _d["items"] = [dict(x) for x in (_d.get("items") or []) if isinstance(x, dict)]
            mcs[_mk] = _d

        def mc_win(kind, i=None):
            """地址表一行：名称 / 软元件 / 起始 / 点数 / 周期"""
            lst = mcs[kind]["items"]
            cur = (dict(lst[i]) if (i is not None and 0 <= i < len(lst)) else
                   {"name": "", "dev": "D", "addr": "0", "count": "1",
                    "poll": "500", "on": True, "kind": "u16",
                    "scale": "1", "bias": "0", "order": "ABCD"})
            w = tk.Toplevel(self.root)
            w.withdraw()            # 先藏：_style_toplevel 里要刷一次，露着会在默认位置闪个空白小窗
            self._style_toplevel(w)
            w.title(("三菱 FX" if kind == "fx" else "三菱 Q/L") +
                    ("地址（修改）" if i is not None else "地址（添加）"))
            w.configure(bg=BG)
            w.transient(cfgw)
            devs = self.MC_DEVS.get(kind, ("D",))
            bit_devs = self.MC_BIT_DEVS.get(kind, ())
            nv = tk.StringVar(value=str(cur.get("name") or ""))
            _dv0 = str(cur.get("dev") or "D").upper()
            if _dv0 not in devs:
                _dv0 = "D"
            dv = tk.StringVar(value=_dv0)
            av = tk.StringVar(value=str(cur.get("addr") or "0"))
            cv = tk.StringVar(value=str(cur.get("count") or "1"))
            pvv = tk.StringVar(value=str(cur.get("poll") or "500"))
            ov = tk.BooleanVar(value=bool(cur.get("on", True)))
            _kd0 = str(cur.get("kind") or "u16").lower()
            if _dv0 in bit_devs:
                _kd0 = "bit"                 # 触点本来就是开关量
            kv = tk.StringVar(value=self._mc_kind_show(_kd0))
            scv = tk.StringVar(value=str(cur.get("scale", "1")))
            biv = tk.StringVar(value=str(cur.get("bias", "0")))
            ordv = tk.StringVar(
                value=cur.get("order") if cur.get("order") in MB_ORDERS else "ABCD")

            def radix_of(dev):
                """这个软元件的编号按什么进制填（FX 的 X/Y 是八进制，Q/L 的 X/Y/B 是十六进制）"""
                if kind == "fx":
                    return "八进制（X20＝第 16 点）" if dev in ("X", "Y") else "十进制"
                return "十六进制" if dev in ("X", "Y", "B", "W") else "十进制"

            box = tk.Frame(w, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
            box.pack(fill="x", padx=12, pady=(12, 6))
            r1 = tk.Frame(box, bg=PANEL)
            r1.pack(fill="x", padx=8, pady=(8, 5))
            tk.Label(r1, text="名称", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(r1, textvariable=nv, font=SMALL, width=14).pack(side="left", padx=(3, 10))
            tk.Label(r1, text="软元件", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Combobox(r1, textvariable=dv, width=4, font=MONO, state="readonly",
                         values=devs).pack(side="left", padx=(3, 10))
            tk.Label(r1, text="起始", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(r1, textvariable=av, width=7, font=MONO,
                      justify="center").pack(side="left", padx=(3, 2))
            radix = _ui_text(r1, radix_of(_dv0), font=TINY)
            radix.pack(side="left")

            r2 = tk.Frame(box, bg=PANEL)
            r2.pack(fill="x", padx=8, pady=(0, 8))
            tk.Label(r2, text="点数", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(r2, textvariable=cv, width=5, font=MONO,
                      justify="center").pack(side="left", padx=(3, 2))
            cnt_tip = _ui_text(r2, "个（1–120，寄存器个数）", font=TINY)
            cnt_tip.pack(side="left", padx=(0, 10))
            tk.Label(r2, text="周期", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(r2, textvariable=pvv, width=6, font=MONO,
                      justify="center").pack(side="left", padx=(3, 2))
            _ui_text(r2, "ms", font=TINY).pack(side="left", padx=(0, 10))
            ckbutton(r2, text="启用", variable=ov).pack(side="left")

            # 第三行：数据类型 / 系数 / 偏移 / 字序（跟 MODBUS 报文表一个口径）
            r3 = tk.Frame(box, bg=PANEL)
            r3.pack(fill="x", padx=8, pady=(0, 5))
            tk.Label(r3, text="数据类型", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Combobox(r3, textvariable=kv, width=12, font=MONO, state="readonly",
                         values=self.MC_KIND_SHOW).pack(side="left", padx=(3, 10))
            tk.Label(r3, text="系数", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Combobox(r3, textvariable=scv, width=7, font=MONO,
                         values=("1", "0.1", "0.01", "0.001", "10", "100")).pack(
                side="left", padx=(3, 10))
            tk.Label(r3, text="偏移", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(r3, textvariable=biv, font=MONO, width=7,
                      justify="center").pack(side="left", padx=(3, 10))
            tk.Label(r3, text="字序", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            order_box = ttk.Combobox(r3, textvariable=ordv, width=7, font=MONO,
                                     state="readonly", values=MB_ORDERS)
            order_box.pack(side="left", padx=(3, 6))

            r3b = tk.Frame(box, bg=PANEL)
            r3b.pack(fill="x", padx=8, pady=(0, 8))
            order_tip = _ui_text(r3b, "", font=TINY)
            order_tip.pack(side="left")

            def sync_hint(*_a):
                d = dv.get().upper()
                kd = self._mc_kind_val(kv.get())
                radix.configure(text=radix_of(d))
                if kd == "bit":
                    cnt_tip.configure(text="个（1–120，开关量位数）")
                    order_tip.configure(
                        text="%s 是触点：按位读，值只有 0 / 1；点数＝读几个点，"
                             "系数 / 偏移 / 字序都用不上" % d)
                    return
                two = MB_KINDS.get(kd, 1) > 1
                cnt_tip.configure(text="个（1–120，寄存器个数）")
                order_tip.configure(
                    text="%s 占 %d 个寄存器：点数按寄存器个数填%s" % (
                        kd, MB_KINDS.get(kd, 1),
                        "，字序 %s（%s）" % (ordv.get(), MB_ORDER_HINT.get(ordv.get(), ""))
                        if two else ("，16 位类型字序 %s：%s"
                                     % (ordv.get(), MB_ORDER_HINT16.get(ordv.get(), "")))))

            def sync_kind(*_a):
                """换软元件时把类型带到合理值：触点→开关量，字软元件→u16"""
                d = dv.get().upper()
                if d in bit_devs and not kv.get().startswith("bit"):
                    kv.set("bit(开关量)")
                elif d not in bit_devs and kv.get().startswith("bit"):
                    kv.set("u16")
                sync_hint()

            dv.trace_add("write", sync_kind)
            kv.trace_add("write", sync_hint)
            ordv.trace_add("write", sync_hint)
            sync_hint()

            br = tk.Frame(w, bg=BG)
            br.pack(fill="x", padx=12, pady=(0, 10))
            tip = tk.Label(w, text="", bg=BG, fg=ERR, font=TINY)
            tip.pack(fill="x", padx=14)

            def ok():
                try:
                    addr = int(float(av.get() or 0))
                    if addr < 0 or addr > 9999:
                        raise ValueError
                except ValueError:
                    tip.configure(text="起始地址要填 0–9999 的整数（元件号，按上面的进制填）")
                    return
                try:
                    cnt = int(float(cv.get() or 1))
                    if cnt < 1 or cnt > 120:
                        raise ValueError
                except ValueError:
                    tip.configure(text="点数要填 1–120 的整数")
                    return
                try:
                    poll = max(20, int(float(pvv.get() or 500)))
                except ValueError:
                    tip.configure(text="周期要填数字（毫秒）")
                    return
                try:
                    scale = float(scv.get() or 1)
                    bias = float(biv.get() or 0)
                except ValueError:
                    tip.configure(text="系数 / 偏移要填数字")
                    return
                dev = dv.get().upper()
                kd = self._mc_kind_val(kv.get())
                if kd == "bit" and dev not in bit_devs:
                    tip.configure(text="%s 是字软元件，开关量只能读触点：%s"
                                       % (dev, " / ".join(bit_devs)))
                    return
                if kd != "bit" and dev in bit_devs:
                    tip.configure(text="%s 是触点，数据类型请选「bit(开关量)」" % dev)
                    return
                if kd == "bit":
                    if cnt > 120:
                        tip.configure(text="开关量一帧最多读 120 点")
                        return
                else:
                    wds = MB_KINDS.get(kd, 1)
                    if cnt < wds:
                        tip.configure(text="%s 占 %d 个寄存器，点数至少填 %d"
                                           % (kd, wds, wds))
                        return
                new = {"name": nv.get().strip(), "dev": dev, "addr": str(addr),
                       "count": str(cnt), "poll": str(poll), "on": bool(ov.get()),
                       "kind": kd, "scale": str(scale), "bias": str(bias),
                       "order": (ordv.get() if ordv.get() in MB_ORDERS else "ABCD")}
                if i is None:
                    lst.append(new)
                    mc_refresh[kind](len(lst) - 1)
                else:
                    lst[i] = new
                    mc_refresh[kind](i)
                w.destroy()

            ttk.Button(br, text="保存", width=8, style="Accent.TButton",
                       command=ok).pack(side="right")
            ttk.Button(br, text="取消", width=8, command=w.destroy).pack(
                side="right", padx=(0, 8))
            w.bind("<Return>", lambda e: ok())
            w.update_idletasks()
            w.geometry("%dx%d" % (max(520, w.winfo_reqwidth() + 26),
                                  max(180, w.winfo_reqheight())))
            try:
                w.geometry("+%d+%d" % (max(0, cfgw.winfo_rootx() + 40),
                                       max(0, cfgw.winfo_rooty() + 60)))
            except Exception:
                pass
            w.deiconify()
            try:
                w.lift()
            except Exception:
                pass

        def mc_block(kind):
            """FX / Q-L 各一块：上面连接参数，下面地址表"""
            what = ("三菱 FX 串口（编程口 format 1，STX…ETX 累加和）" if kind == "fx"
                    else "三菱 Q/L 串口（MC 3C 帧，ASCII，带累加和）")
            grp = self._ui_group(cbody, what + " · 连接参数与地址表")
            box = tk.Frame(cbody, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
            vs = {"station": tk.StringVar(value=str(mcs[kind].get("station", "0")))}

            def mc_pars():
                """自检要用的参数：串口那四个 + Q/L 的站号 / 网络号 / PC 号 / 目标 IO"""
                def _int(k, dv=0):
                    try:
                        v = vs.get(k)
                        return int(float((v.get() if v is not None else "") or dv))
                    except Exception:
                        return dv

                def _hex(k, dv):
                    try:
                        return int(str(vs[k].get() or ""), 16)
                    except Exception:
                        return dv

                try:
                    baud = int(float(rec["baud"].get() or 9600))
                except Exception:
                    baud = 9600
                try:
                    bits = int(float(rec["bits"].get() or 8))
                except Exception:
                    bits = 8
                return {"baud": baud, "bits": bits,
                        "parity": (rec["parity"].get() if rec.get("parity") else "") or "N",
                        "stop": ((rec["stop"].get() if rec.get("stop") else "") or "1"),
                        "station": _int("station", 0), "net": _int("net", 0),
                        "pcn": _hex("pc", 0xFF), "io": _hex("io", 0x03FF)}

            r1 = tk.Frame(box, bg=PANEL)
            r1.pack(fill="x", padx=8, pady=(7, 4))
            if kind == "fx":
                # FX 编程口帧里没有站号 / 网络号，只有地址表；串口参数一律用「端口参数」里那份
                _ui_text(r1, "编程口不用站号；串口参数取上面「端口参数」", font=TINY).pack(side="left")
                ttk.Button(r1, text="自检", width=7,
                           command=lambda: self._sp_mc_diag("fx", rec, mc_pars, top)
                           ).pack(side="left", padx=(6, 6))
                _ui_text(r1, "（读不到就先自检）", font=TINY).pack(side="left")
            else:
                tk.Label(r1, text="站号", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
                ttk.Entry(r1, textvariable=vs["station"], width=5, font=MONO,
                          justify="center").pack(side="left", padx=(3, 2))
                _ui_text(r1, "0–255", font=TINY).pack(side="left", padx=(0, 10))
                vs["net"] = tk.StringVar(value=str(mcs[kind].get("net", "0")))
                tk.Label(r1, text="网络号", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
                ttk.Entry(r1, textvariable=vs["net"], width=5, font=MONO,
                          justify="center").pack(side="left", padx=(3, 2))
                _ui_text(r1, "0–255", font=TINY).pack(side="left", padx=(0, 10))
                # PC 号 / 目标 IO 另起一行：一行塞四个参数会把小窗撑得老宽
                r1b = tk.Frame(box, bg=PANEL)
                r1b.pack(fill="x", padx=8, pady=(0, 4))
                for _k, _lab, _dv, _wd, _tp in (("pc", "PC 号", "FF", 5, "HEX"),
                                                ("io", "目标 IO", "03FF", 6, "HEX")):
                    vs[_k] = tk.StringVar(value=str(mcs[kind].get(_k, _dv)))
                    tk.Label(r1b, text=_lab, bg=PANEL, fg=SUBTEXT,
                             font=SMALL).pack(side="left")
                    ttk.Entry(r1b, textvariable=vs[_k], width=_wd, font=MONO,
                              justify="center").pack(side="left", padx=(3, 2))
                    _ui_text(r1b, _tp, font=TINY).pack(side="left", padx=(0, 10))
                ttk.Button(r1b, text="自检", width=7,
                           command=lambda: self._sp_mc_diag("ql", rec, mc_pars, top)
                           ).pack(side="left", padx=(0, 6))
                _ui_text(r1b, "（读不到就先自检）", font=TINY).pack(side="left")
            _ui_text(box, ("软元件：%s（D 是字，X/Y/M/S/T/C 是触点＝开关量；T/C 读当前值用 TN/CN）。\n"
                           % " / ".join(self.MC_DEVS.get(kind, ())) if kind == "fx" else
                          ("软元件：%s（D/R/W 是字，X/Y/M/B/F/S/L 是触点＝开关量；T/C 读当前值用 T/C）。\n"
                           % " / ".join(self.MC_DEVS.get(kind, ())))) +
                          "勾「启用」的行按周期主动发请求；地址表空着就只被动解析收到的帧。",
                     font=TINY, justify="left", wraplength=_dp(620)).pack(
                anchor="w", padx=8, pady=(0, 4))
            tree = ttk.Treeview(box,
                                columns=("on", "name", "dev", "addr", "count", "kind", "poll"),
                                show="headings", height=4, selectmode="browse",
                                style="MB.Treeview")
            for c, t, wd, a in (("on", "开", 36, "center"), ("name", "名称", 122, "w"),
                                ("dev", "软元件", 82, "center"), ("addr", "起始", 68, "center"),
                                ("count", "点数", 50, "center"),
                                ("kind", "类型", 76, "center"),
                                ("poll", "周期ms", 80, "center")):
                tree.heading(c, text=t, anchor=a)
                tree.column(c, width=wd, anchor=a, stretch=(c == "name"))
            tree.pack(fill="x", padx=8, pady=(0, 4))
            tree.tag_configure("odd", background=ZEBRA)

            def refresh(select=None):
                tree.delete(*tree.get_children())
                for j, it in enumerate(mcs[kind]["items"]):
                    kd = str(it.get("kind") or "u16").lower()
                    tree.insert("", "end", iid="m%d" % j,
                                values=("✓" if it.get("on", True) else "—",
                                        it.get("name", ""), it.get("dev", "D"),
                                        it.get("addr", "0"), it.get("count", "1"),
                                        "开关量" if kd == "bit" else kd,
                                        it.get("poll", "500")),
                                tags=("odd",) if j % 2 else ())
                if select is not None and tree.exists("m%d" % select):
                    tree.selection_set("m%d" % select)
                    tree.focus("m%d" % select)

            def sel_idx():
                sel = tree.selection()
                if not sel:
                    return None
                try:
                    return int(sel[0][1:])
                except ValueError:
                    return None

            def m_edit(_e=None):
                j = sel_idx()
                if j is None:
                    self._warn_box("先选一条", "点一下要修改的那行（或双击），再点「修改」")
                    return
                mc_win(kind, j)

            def m_del():
                j = sel_idx()
                if j is None:
                    self._warn_box("先选一条", "点一下要删除的那行")
                    return
                if 0 <= j < len(mcs[kind]["items"]):
                    mcs[kind]["items"].pop(j)
                refresh()

            def m_toggle(_e=None):
                j = sel_idx()
                if j is None:
                    return "break"
                it = mcs[kind]["items"][j]
                it["on"] = not bool(it.get("on", True))
                refresh(j)
                return "break"

            mr = tk.Frame(box, bg=PANEL)
            mr.pack(fill="x", padx=8, pady=(0, 6))
            ttk.Button(mr, text="添加", width=7, style="Accent.TButton",
                       command=lambda: mc_win(kind, None)).pack(side="left")
            ttk.Button(mr, text="修改", width=7, command=m_edit).pack(side="left", padx=6)
            ttk.Button(mr, text="删除", width=7, command=m_del).pack(side="left")
            _ui_text(mr, "双击一行＝开 / 关", font=TINY).pack(side="left", padx=(10, 0))
            tree.bind("<Double-1>", m_toggle)
            mc_refresh[kind] = refresh
            refresh()
            mc_ui[kind] = {"grp": grp, "box": box, "vars": vs, "tree": tree}
            return grp

        grp_fx = mc_block("fx")
        grp_ql = mc_block("ql")

        def mc_prof(kind):
            """把这块界面上的参数读成配置字典"""
            vs = (mc_ui.get(kind) or {}).get("vars") or {}

            def _txt(key):
                v = vs.get(key)
                return v.get().strip() if v is not None else ""

            def _int(key, dv=0, lo=0, hi=255):
                try:
                    return max(lo, min(hi, int(float(_txt(key) or dv))))
                except Exception:
                    return dv

            d = {"station": _int("station", 0, 0, 255),
                 "items": [dict(x) for x in mcs[kind]["items"]]}
            if kind == "ql":
                d["net"] = _int("net", 0, 0, 255)
                d["pc"] = _txt("pc") or "FF"
                d["io"] = _txt("io") or "03FF"
            return d

        grp_defs = self._ui_group(cbody, "数据定义（被动收的帧按这里逐项取）")
        df = tk.Frame(cbody, bg=BG)
        tree = ttk.Treeview(df, columns=("name", "unit", "off", "len", "kind", "scale", "bias"),
                            show="headings", height=4, selectmode="browse")
        for c, t, w, a in (("name", "名称", 96, "w"), ("unit", "单位", 56, "center"),
                           ("off", "起始", 62, "center"), ("len", "长度", 56, "center"),
                           ("kind", "类型", 124, "center"), ("scale", "系数", 62, "center"),
                           ("bias", "偏移", 62, "center")):
            tree.heading(c, text=t, anchor=a)
            tree.column(c, width=w, anchor=a, stretch=(c == "name"))
        dsb = ttk.Scrollbar(df, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=dsb.set)
        tree.pack(side="left", fill="both", expand=True)
        dsb.pack(side="right", fill="y")

        ed = tk.Frame(cbody, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        d_name = tk.StringVar(value="")
        d_unit = tk.StringVar(value="")
        d_off = tk.StringVar(value="0")
        d_len = tk.StringVar(value="0")
        d_kind = tk.StringVar(value=up.KINDS["auto"])
        d_scale = tk.StringVar(value="1")
        d_bias = tk.StringVar(value="0")
        er = tk.Frame(ed, bg=PANEL)
        er.pack(fill="x", padx=8, pady=(6, 3))
        for label, var, width, mono in (("名称", d_name, 10, False),
                                        ("单位", d_unit, 6, False),
                                        ("起始", d_off, 4, True),
                                        ("长度", d_len, 4, True)):
            tk.Label(er, text=label, bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(er, textvariable=var, width=width, font=MONO if mono else SMALL,
                      justify="center" if mono else "left").pack(side="left", padx=(3, 8))
        er2 = tk.Frame(ed, bg=PANEL)
        er2.pack(fill="x", padx=8, pady=(0, 3))
        tk.Label(er2, text="类型", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Combobox(er2, textvariable=d_kind, width=10, state="readonly",
                     values=list(up.KINDS.values())).pack(side="left", padx=(3, 8))
        tk.Label(er2, text="系数", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(er2, textvariable=d_scale, width=6, font=MONO,
                  justify="center").pack(side="left", padx=(3, 8))
        tk.Label(er2, text="偏移", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(er2, textvariable=d_bias, width=6, font=MONO,
                  justify="center").pack(side="left", padx=(3, 8))
        tk.Label(er2, text="起始从帧头算；长度 0 = 到末尾", bg=PANEL, fg=SUBTEXT,
                 font=TINY).pack(side="right")

        def refresh_defs():
            tree.delete(*tree.get_children())
            for i, d in enumerate(defs):
                name = str(d.get("name") or "") or "D%d" % (i + 1)
                tree.insert("", "end", iid=str(i), values=(
                    name, d.get("unit", ""), d.get("offset", 0), d.get("length", 0),
                    up.KINDS.get(str(d.get("kind", "auto")), "自动"),
                    d.get("scale", 1), d.get("bias", 0)))

        def load_sel(event=None):
            sel = tree.selection()
            if not sel:
                return
            d = defs[int(sel[0])]
            d_name.set(str(d.get("name", "")))
            d_unit.set(str(d.get("unit", "")))
            d_off.set(str(d.get("offset", 0)))
            d_len.set(str(d.get("length", 0)))
            d_kind.set(up.KINDS.get(str(d.get("kind", "auto")), "自动"))
            d_scale.set(str(d.get("scale", 1)))
            d_bias.set(str(d.get("bias", 0)))

        tree.bind("<<TreeviewSelect>>", load_sel)
        tree.bind("<Double-1>", load_sel)

        def form_def():
            try:
                off = max(0, int(float(d_off.get() or 0)))
                length = max(0, int(float(d_len.get() or 0)))
                scale = float(d_scale.get() or 1)
                bias = float(d_bias.get() or 0)
            except Exception:
                self._warn_box("数值有误", "起始 / 长度 / 系数 / 偏移 要填数字。")
                return None
            return {"name": d_name.get().strip(), "unit": d_unit.get().strip(),
                    "offset": off, "length": length,
                    "kind": up.KIND_KEYS.get(d_kind.get(), "auto"),
                    "scale": scale, "bias": bias, "refresh_ms": 0}

        def d_add():
            d = form_def()
            if d is None:
                return
            defs.append(d)
            refresh_defs()
            tree.selection_set(str(len(defs) - 1))

        def d_update():
            sel = tree.selection()
            if not sel:
                return
            d = form_def()
            if d is None:
                return
            defs[int(sel[0])] = d
            refresh_defs()
            tree.selection_set(sel[0])

        def d_del():
            sel = tree.selection()
            if not sel:
                return
            k = int(sel[0])
            if 0 <= k < len(defs):
                defs.pop(k)
            refresh_defs()

        rb = tk.Frame(ed, bg=PANEL)
        rb.pack(fill="x", padx=8, pady=(2, 5))
        ttk.Button(rb, text="添加", width=7, style="Accent.TButton",
                   command=d_add).pack(side="left")
        ttk.Button(rb, text="更新选中", width=9, command=d_update).pack(side="left", padx=6)
        ttk.Button(rb, text="删除选中", width=9, command=d_del).pack(side="left")
        refresh_defs()

        # ---- 配置窗：按协议的种类摆不同的块 ----
        shown = [""]                 # 配置窗此刻摆的是哪一种（"" = 还没开过）

        def cfg_alive():
            """配置窗只能收起、不能销毁；万一没了也不要抛异常把点击打断"""
            try:
                return bool(cfgw.winfo_exists())
            except Exception:
                return False

        def show_cfg(kind):
            if not cfg_alive():
                return
            for w in (grp_std, sf, grp_asc, af,
                      grp_fx, mc_ui["fx"]["box"], grp_ql, mc_ui["ql"]["box"],
                      grp_defs, df, ed):
                w.pack_forget()
            shown[0] = kind
            if kind == "defs":
                cfgw.title("数据定义 · %s" % port_name)
                grp_defs.pack(fill="x", padx=12, pady=(6, 3))
                df.pack(fill="both", expand=True, padx=12, pady=(0, 6))
                ed.pack(fill="x", padx=12, pady=(0, 6))
            elif kind in ("fx", "ql"):
                cfgw.title("%s 配置 · %s" % ("三菱 FX 串口" if kind == "fx"
                                             else "三菱 Q/L 串口", port_name))
                u = mc_ui[kind]
                u["grp"].pack(fill="x", padx=12, pady=(6, 3))
                u["box"].pack(fill="x", padx=12, pady=(0, 6))
                try:
                    mc_refresh[kind]()
                except Exception:
                    pass
            elif kind == "ascii":
                cfgw.title("MODBUS ASCII 配置 · %s" % port_name)
                grp_asc.pack(fill="x", padx=12, pady=(6, 3))
                af.pack(fill="x", padx=12, pady=(0, 6))
                grp_std.pack(fill="x", padx=12, pady=(2, 3))
                sf.pack(fill="x", padx=12, pady=(0, 8))
            else:
                cfgw.title("MODBUS RTU 配置 · %s" % port_name)
                grp_std.pack(fill="x", padx=12, pady=(6, 3))
                sf.pack(fill="x", padx=12, pady=(0, 8))
            cfgw.update_idletasks()
            sw = max(700, int(cfgw.winfo_screenwidth()) - 80)
            w = max(680, min(cfgw.winfo_reqwidth() + 8, sw))
            h = max(200, min(cfgw.winfo_reqheight() + 6, 860))
            cfgw.geometry("%dx%d" % (w, h))
            try:
                x0 = top.winfo_rootx() + (top.winfo_width() - w) // 2
                y0 = top.winfo_rooty() + 30
                cfgw.geometry("+%d+%d" % (max(0, x0), max(0, y0)))
            except Exception:
                pass
            cfgw.deiconify()
            try:
                cfgw.lift()
                cfgw.focus_set()
            except Exception:
                pass

        CFG_KINDS = ("std", "ascii", "fx", "ql", "defs")     # 有参数要填的几种

        def open_cfg(kind=None):
            """打开某一项解析方式的配置窗；NMEA / 罗盘没有额外参数，只在下面提示一句"""
            k = kind or pv.focus()
            if not k:
                self._warn_box("先选一项", "先点一下要配置的解析方式。")
                return
            if k not in self.SP_KEYS:
                return
            if k in ("nmea", "rf"):
                if k not in chosen:                  # 点一行＝勾上，别再点第二下就没了
                    toggle_key(k, ask_cfg=False)
                name = dict((x[0], x[1]) for x in self.SP_KINDS).get(k, k)
                cfg_hint.configure(text="%s 不用填参数，勾上就按它解析收到的帧" % name)
                return
            if k not in chosen:                  # 点「配置」时它还没勾上，顺手勾上
                toggle_key(k, ask_cfg=False)
            cfg_hint.configure(text=HINT_DEF)
            show_cfg(k)

        def toggle_key(k, ask_cfg=True):
            if k not in self.SP_KEYS:
                return
            on = k not in chosen
            if on:
                chosen.add(k)
                # 同一个口同一时刻只能按一种 MODBUS 发：RTU 与 ASCII 互斥
                if k == "std":
                    chosen.discard("ascii")
                elif k == "ascii":
                    chosen.discard("std")
            else:
                chosen.discard(k)
            paint_parsers()
            if not on:
                cfg_hint.configure(text=HINT_DEF)
                # 取消的正好是配置窗里摆着的那种：把它收起来
                if shown[0] == k and cfg_alive():
                    cfgw.withdraw()
                    shown[0] = ""
                return
            # 勾上就往它的配置窗里走（报文表 / ASCII 参数 / 数据定义），主窗不再往下铺
            if k in ("nmea", "rf"):
                name = dict((x[0], x[1]) for x in self.SP_KINDS).get(k, k)
                cfg_hint.configure(text="%s 不用填参数，勾上就按它解析收到的帧" % name)
                return
            if ask_cfg and k in CFG_KINDS:
                show_cfg(k)

        def on_pv_click(event):
            k = pv.identify_row(event.y)
            if not k:
                return "break"
            pv.focus(k)
            pv.selection_set(k)
            if pv.identify_column(event.x) == "#1":
                # 点最左「勾选」格：勾上就跟着把它的配置窗打开，取消就收起
                toggle_key(k, ask_cfg=True)
            else:                                     # 点名字：勾上并开它的配置窗
                open_cfg(k)
            return "break"

        pv.bind("<Button-1>", on_pv_click)
        pv.bind("<space>", lambda e: (open_cfg(pv.focus() or None), "break")[1])
        pv.bind("<Return>", lambda e: (open_cfg(pv.focus() or None), "break")[1])

        def sel_parsers():
            return [k for k in self.SP_KEYS if k in chosen]

        def save():
            try:
                asc_to = max(80, min(5000, int(float(a_to.get() or 400))))
            except Exception:
                asc_to = 400
            on_save({"parsers": sel_parsers(),
                     "items": [dict(x) for x in items],
                     "rule": {"sep": rule.get("sep", ","),
                              "sep_hex": bool(rule.get("sep_hex", False))},
                     "ascii": {"timeout_ms": asc_to},
                     "fx": mc_prof("fx"), "ql": mc_prof("ql"),
                     "defs": [dict(d) for d in defs]})
            try:
                cfgw.destroy()
            except Exception:
                pass
            top.destroy()

        # 这里不再放「配置」按钮：勾一行 / 点名字就直接开它的配置窗
        ttk.Button(bar, text="保存", width=8, style="Accent.TButton",
                   command=save).pack(side="right")
        ttk.Button(bar, text="取消", width=8,
                   command=lambda: (cfgw.destroy(), top.destroy())).pack(
            side="right", padx=(0, 8))
        top.bind("<Escape>", lambda e: (cfgw.destroy(), top.destroy()))
        cfgw.bind("<Escape>", lambda e: cfgw.withdraw())

        def close_all():
            """主窗右上角 X / 取消：配置窗一起收掉，别留一个孤儿窗在桌面上"""
            try:
                cfgw.destroy()
            except Exception:
                pass
            try:
                top.destroy()
            except Exception:
                pass

        top.protocol("WM_DELETE_WINDOW", close_all)

        try:
            top.update_idletasks()
            tw = max(700, min(top.winfo_reqwidth() + 8,
                              int(top.winfo_screenwidth()) - 80))
            th = max(380, min(top.winfo_reqheight(), max(320, top.winfo_screenheight() - 120)))
            top.geometry("%dx%d" % (tw, min(th, 900)))
            x = self.root.winfo_rootx() + (self.root.winfo_width() - tw) // 2
            y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - 480) // 4)
            top.geometry("+%d+%d" % (max(0, x), max(0, y)))
        except Exception:
            pass
        self._top_show(top)             # 尺寸位置都算好了再一次性露出来（不必再担心一闪而过）
        return top

    def _ui_group(self, parent, text):
        """小窗里的分组标题（浅色一行字 + 一条细线）"""
        box = tk.Frame(parent, bg=BG)
        box.pack(fill="x", padx=12, pady=(2, 3))
        tk.Label(box, text=text, bg=BG, fg=SUBTEXT, font=SMALL).pack(side="left")
        tk.Frame(box, bg=BORDER, height=1).pack(side="left", fill="x", expand=True,
                                                padx=(8, 0))
        return box

    def _defs_on(self, use_defs=None, src=None):
        """这一帧是不是按「数据定义」解析：None=用那一页的开关，否则用按 IP 分流的结果"""
        r = self._rules(src)
        on = bool(r.get("use_defs", False)) if use_defs is None else bool(use_defs)
        return bool(on and (r.get("defs") or []))

    @staticmethod
    def _sym_of(text, is_hex, label):
        """(文本, 是否按十六进制) → bytes；符号非法时抛 ValueError"""
        if is_hex:
            return App._hex_symbol(text, label)
        return up.symbol_from_text(text, False)

    def _spec(self, use_defs=None, src=None):
        """按某一页自己的规则构造解析规则；符号非法时抛 ValueError"""
        r = self._rules(src)
        try:
            drop = int(float(r.get("drop") or 0))
        except Exception:
            drop = 0
        defs = ([up.DataDef(**d) for d in (r.get("defs") or [])]
                if self._defs_on(use_defs, src) else [])
        return up.FrameSpec(
            head=self._sym_of(r.get("head", ""), r.get("head_hex", True), "帧头"),
            tail=self._sym_of(r.get("tail", ""), r.get("tail_hex", True), "帧尾"),
            sep=self._sym_of(r.get("sep", ""), r.get("sep_hex", False), "分隔符"),
            drop_head_chars=max(0, drop),
            defs=defs,
        )

    def _udp_names(self, use_defs=None, src=None):
        """这一路的数据项名称（数据定义模式按定义取，否则用「字段名」）"""
        r = self._rules(src)
        if self._defs_on(use_defs, src):
            return [(str(d.get("name") or "").strip() or "D%d" % (i + 1))
                    for i, d in enumerate(r.get("defs") or [])]
        return up.parse_names(r.get("names") or "")

    @staticmethod
    def _split_list(text):
        """逗号列表（中英文逗号都认），保留空位，便于「单位」「系数」按位对应"""
        return [s.strip() for s in (text or "").replace("，", ",").split(",")]

    def _udp_units(self, n, use_defs=None, src=None):
        r = self._rules(src)
        if self._defs_on(use_defs, src):
            got = [str(d.get("unit") or "").strip() for d in (r.get("defs") or [])]
        else:
            got = self._split_list(r.get("units") or "")
        return [got[i].strip() if i < len(got) else "" for i in range(n)]

    def _udp_scales(self, n, use_defs=None, src=None):
        """字段模式下每个字段的系数（没填 / 填错都按 1）"""
        r = self._rules(src)
        if self._defs_on(use_defs, src):
            out = []
            for d in (r.get("defs") or []):
                try:
                    out.append(float(d.get("scale", 1) or 1))
                except Exception:
                    out.append(1.0)
            return out
        src_list = self._split_list(r.get("scales") or "")
        out = []
        for i in range(n):
            if i < len(src_list) and src_list[i]:
                try:
                    out.append(float(src_list[i]))
                except ValueError:
                    out.append(1.0)
            else:
                out.append(1.0)
        return out

    def _mb_units(self, n=None, src=None):
        """单位取报文表里这一路的顺序（src=None 取两路并集）"""
        tr = {"mb": "rtu", "mt": "tcp"}.get(src)
        _names, units = (self._mb_layout(tr) if hasattr(self, "mb_items") else ([], []))
        if n is None:
            return list(units)
        return [units[i] if i < len(units) else "" for i in range(n)]

    def _chan_units(self, src, n, use_defs=None):
        return (self._udp_units(n, use_defs, src) if src in RAW_CHANS
                else self._mb_units(n, src))

    def _unit_at(self, k):
        return self.view[k]["unit"] if 0 <= k < len(self.view) else ""

    def _label_with_unit(self, name, unit):
        return "%s (%s)" % (name, unit) if unit else name

    def _scaled_fields(self, raw, use_defs=None, src=None):
        """字段模式：按「系数」把数值放大/缩小；系数为 1 或字段不是数字时原样保留
        数据定义模式下解析器已经算过系数和偏移，这里原样返回，避免乘两次"""
        if self._defs_on(use_defs, src):
            return [str(t).strip() for t in raw]
        scales = self._udp_scales(len(raw), use_defs, src)
        out = []
        for i, text in enumerate(raw):
            s = scales[i] if i < len(scales) else 1.0
            if s == 1.0:
                out.append(str(text).strip())
                continue
            try:
                f = float(str(text).strip())
            except (TypeError, ValueError):
                out.append(str(text).strip())
                continue
            out.append(self._fmt_val(f * s))
        return out

    def _on_units_change(self):
        """改了单位：就地刷新表格「单位」列与标题行，不清数值"""
        self._sync_units()
        self._save_config()

    def _on_scales_change(self):
        """改了系数：立刻按新系数重算最近一帧（历史量按新系数显示，不追溯已存历史）"""
        self._save_config()
        self._refresh_row_captions()

    def _refresh_row_captions(self):
        """单位/名称这类“标题”变了，只需刷新表格里的文字，不动数值"""
        if not self.view:
            return
        for k, it in enumerate(self.view):
            tree, iid = self._row_key(k)
            if not tree.exists(iid):
                continue
            cur = list(tree.item(iid, "values"))
            if len(cur) < 5:
                continue
            tree.item(iid, values=(cur[0], cur[1], it["name"], it["unit"], cur[4]))
        self._float_rebuild()
        self._rebuild_latest()

    def _sync_units(self):
        for src in CHAN_KEYS:
            ch = self.chans[src]
            if not ch["names"]:
                continue
            self._set_chan_items(src, ch["names"], self._chan_units(src, len(ch["names"])))

    def _on_rule_change(self):
        try:
            spec = self._spec()
        except Exception as e:
            self.rule_hint.configure(text="符号输入有误：%s" % e, fg=ERR)
            self._last_error = str(e)
            return
        self._last_error = ""
        hint = ("帧头 %s ｜ 帧尾 %s ｜ 分隔符 %s"
                % (up.describe_symbol(spec.head), up.describe_symbol(spec.tail),
                   up.describe_symbol(spec.sep)))
        if self.defs_and_rule.get() and self.defs:
            hint += " ｜ 同时按数据定义取值（%d 项）" % len(self.defs)
        self.rule_hint.configure(text=hint, fg=SUBTEXT)

    # ==================== 监听 ====================
    def _ui_thread(self, fn, *args):
        """后台线程里不能直接动 Tk（连 after 也不行）：塞进队列，由主循环 _pump 执行"""
        try:
            self._ui_q.put((fn, args))
        except Exception:
            pass

    # ---- 报文解析这一页：三种传输（UDP / TCP 客户端 / TCP 服务端）的状态与文案 ----
    def _raw_running(self):
        """这一页的链路是不是在收 / 在轮询（判断按钮文字、状态胶囊用）"""
        if self.comm == "tcpc":
            return self._alive(self.tcpc_thread)
        if self.comm == "tcps":
            return self._alive(self.tcps_thread)
        if self.comm == "udp":
            return bool(self.sock)
        return self._alive(self.mt_thread if self.comm == "mt" else self.mb_thread)

    def _tcpc_up(self):
        """客户端是不是真的连着（线程可能在重连，那时算「连接中」）"""
        return bool(self.tcpc_sock) and self._tcpc_ok

    def _raw_short(self):
        return CHAN_SHORT.get(self.comm, "UDP")

    def _chan_title(self, src):
        """解析结果「协议」列的名字：每页一个固定叫法，不再随传输方式变"""
        return CHAN_TITLE.get(src, "UDP 报文")

    def _raw_ready_text(self):
        if self.comm == "tcpc":
            self.stat_left.configure(text="就绪 · 填好服务器 IP / 端口后点「连接」")
        elif self.comm == "tcps":
            self.stat_left.configure(text="就绪 · 设好监听端口后点「开始监听」，等客户端连进来")
        else:
            self.stat_left.configure(text="就绪 · 设好端口后点「开始监听」")

    def _toggle_listen(self):
        if self.comm == "mt":
            if self.mt_thread:
                self._stop_mt()
            else:
                self._start_mt()
        elif self.comm == "mb":
            # 顶栏没串口下拉了：这个按钮就是左栏「端口配置」的 全部打开 / 全部停止
            if self._sp_any_running():
                self._sp_close_all()
            else:
                self._sp_open_all()
        elif self.comm == "tcpc":
            if self._alive(self.tcpc_thread):
                self._stop_tcpc()
            else:
                self._start_tcpc()
        elif self.comm == "tcps":
            if self._alive(self.tcps_thread):
                self._stop_tcps()
            else:
                self._start_tcps()
        elif self.comm in ("ind", "ua"):
            ch = self.comm
            if any(self._alive(t) for t in (self._plc_g(ch, "th", {}) or {}).values()):
                self._ind_stop(ch)
            else:
                self._ind_start(ch)
        elif self.comm == "can":
            if getattr(self, "can_backend", None) is not None:
                self._stop_can()
            else:
                self._start_can()
        else:
            if self.sock:
                self._stop_listen()
            else:
                self._start_listen()

    def _start_listen(self):
        if self.sock:
            return                          # 已经在监听
        try:
            port = int(self.port_var.get())
            if hasattr(self, "bind_box"):
                self._refresh_bind_addrs()          # 开收前先按当前网卡刷新一遍候选
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.bind_var.get().strip() or "0.0.0.0", port))
            sock.settimeout(0.3)
        except Exception as e:
            self._warn_box("监听失败",
                                 "端口 %s 绑定失败：\n%s%s" % (self.port_var.get(), e,
                                                            self._listen_tip(e)))
            return

        self.sock = sock
        self.stop_flag.clear()
        self.thread = threading.Thread(target=self._recv_loop, args=(sock,), daemon=True)
        self.thread.start()

        self._update_run_state()
        self.stat_left.configure(text="UDP 监听 %s:%s，等待数据（其它通道照常运行）"
                                 % (self.bind_var.get() or "0.0.0.0", self.port_var.get()))
        self._save_config()

    @staticmethod
    def _listen_tip(e):
        """把绑定失败的常见原因翻成人话"""
        code = getattr(e, "winerror", None)
        if code == 10049:
            return ("\n\n原因：『监听地址』填的不是本机网卡上的地址。\n"
                    "· 监听地址请填 0.0.0.0（收所有网卡的数据）；\n"
                    "· 对端服务器 IP 填到右边『发送到』，不要填进监听地址。")
        if code == 10048:
            return ("\n\n原因：这个端口已被其他程序占用（常见于软件开了两个）。\n"
                    "关掉占用的程序，或换一个端口再试。")
        if code == 10013:
            return "\n\n原因：权限不足，换一个大于 1024 的端口试试。"
        if code == 10047:
            return "\n\n原因：地址族不匹配，监听地址请填 0.0.0.0。"
        return ""

    def _stop_listen(self):
        self.stop_flag.set()
        sock, self.sock = self.sock, None
        if sock:
            try:
                sock.close()
            except Exception:
                pass
        self._update_run_state()
        self.stat_left.configure(text="UDP 监听已停止")

    def _recv_loop(self, sock):
        while not self.stop_flag.is_set():
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            self.q.put((time.time(), addr, data, "udp"))

    # ==================== TCP 客户端 ====================
    def _start_tcpc(self):
        if self._alive(self.tcpc_thread):
            return
        ip = (self.tcpc_ip_var.get() or "").strip()
        if not ip:
            self._warn_box("参数有误", "请填服务器 IP，例如 192.168.1.10")
            return
        try:
            port = int(self.tcpc_port_var.get())
        except Exception:
            self._warn_box("参数有误", "服务器端口要填数字（1~65535）")
            return
        if not (0 < port <= 65535):
            self._warn_box("参数有误", "服务器端口范围 1~65535")
            return
        lport = 0
        s = (self.tcpc_lport_var.get() or "").strip()
        if s:
            try:
                lport = int(s)
            except Exception:
                self._warn_box("参数有误", "本地端口要么留空（自动分配），要么填数字")
                return
            if not (0 < lport <= 65535):
                self._warn_box("参数有误", "本地端口范围 1~65535（一般留空）")
                return
        self._tcpc_ok = False
        self.tcpc_stop.clear()
        p = {"ip": ip, "port": port, "lport": lport,
             "auto": bool(self.tcpc_auto.get())}
        self.tcpc_thread = threading.Thread(target=self._tcpc_loop, args=(p,), daemon=True)
        self.stat_left.configure(text="正在连接 %s:%d …" % (ip, port))   # 先写状态再起线程
        self.tcpc_thread.start()
        self._update_run_state()
        self._save_config()

    def _tcpc_loop(self, p):
        """连上→收；断了→（勾了自动重连就）每 2 秒重试，直到点「断开连接」"""
        warned = False
        while not self.tcpc_stop.is_set():
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                if p["lport"]:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.bind(("0.0.0.0", p["lport"]))
                sock.settimeout(3.0)                     # 连接超时
                sock.connect((p["ip"], p["port"]))
                sock.settimeout(0.3)                     # 收数据超时（用来响应停止）
            except Exception as e:
                try:
                    if sock is not None:
                        sock.close()
                except Exception:
                    pass
                if not warned:                           # 同一段断线只提示一次，别刷屏
                    warned = True
                    self._ui_thread(self._warn_box, "报文 TCP 客户端连不上",
                                    "连不上 %s:%d。\n\n%s\n\n检查：服务器开了没、IP / 端口对不对、"
                                    "防火墙放行了没。\n\n"
                                    "这是「报文解析」那一路的 TCP 客户端；"
                                    "要连 Modbus TCP 设备请到「TCP 轮询」页。"
                                    % (p["ip"], p["port"], e))
                if not p["auto"] or self.tcpc_stop.is_set():
                    break
                if self.tcpc_stop.wait(2.0):
                    break
                continue
            # ---- 连上了 ----
            self.tcpc_sock = sock
            self._tcpc_ok = True
            peer = (p["ip"], p["port"])
            self._ui_thread(self._after_tcpc_ok, p)
            while not self.tcpc_stop.is_set():
                try:
                    data = sock.recv(65535)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:                             # 对端关了
                    break
                self.q.put((time.time(), peer, data, "tcpc"))
            self._tcpc_ok = False
            self.tcpc_sock = None
            try:
                sock.close()
            except Exception:
                pass
            if self.tcpc_stop.is_set():
                break
            self._ui_thread(self._after_tcpc_drop, p)
            if not p["auto"]:
                break
            if self.tcpc_stop.wait(2.0):
                break

    def _after_tcpc_ok(self, p):
        self.stat_left.configure(text="已连上 %s:%d · 收到数据就进报文流 / 解析结果"
                                 % (p["ip"], p["port"]))
        self._update_run_state()

    def _after_tcpc_drop(self, p):
        if not self._alive(self.tcpc_thread):
            return
        self.stat_left.configure(text="与 %s:%d 断开，2 秒后自动重连…" % (p["ip"], p["port"]))
        self._update_run_state()

    def _stop_tcpc(self):
        self.tcpc_stop.set()
        s, self.tcpc_sock = self.tcpc_sock, None
        if s:
            try:
                s.close()                                # 掐断 recv，让线程立刻退
            except Exception:
                pass
        t, self.tcpc_thread = self.tcpc_thread, None
        if t:
            t.join(timeout=1.2)
        self._tcpc_ok = False
        self.stat_left.configure(text="TCP 客户端（报文解析）已断开")
        self._update_run_state()

    # ==================== TCP 服务端 ====================
    def _start_tcps(self):
        if self._alive(self.tcps_thread):
            return
        bind = (self.tcps_bind_var.get() or "").strip() or "0.0.0.0"
        try:
            port = int(self.tcps_port_var.get())
        except Exception:
            self._warn_box("参数有误", "监听端口要填数字（1~65535）")
            return
        if not (0 < port <= 65535):
            self._warn_box("参数有误", "监听端口范围 1~65535")
            return
        if getattr(self, "sock", None) is not None:          # UDP 正占着同一个端口
            try:
                if int(self.port_var.get()) == port:
                    self._warn_box("端口撞了",
                                   "UDP 监听正在用 %d 端口，TCP 服务端不能再用同一个。\n\n"
                                   "给 TCP 服务端换一个端口（比如 %d），两边就能同时跑。"
                                   % (port, port + 1))
                    return
            except Exception:
                pass
        sock = None
        try:
            if hasattr(self, "tcps_bind_box"):
                self._refresh_bind_addrs()
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((bind, port))
            sock.listen(8)
            sock.settimeout(0.3)
        except Exception as e:
            try:
                if sock is not None:
                    sock.close()
            except Exception:
                pass
            self._warn_box("监听失败", "端口 %d 绑定失败：\n%s%s" % (port, e, self._listen_tip(e)))
            return
        self.tcps_sock = sock
        self.tcps_stop.clear()
        with self._tcps_lock:
            self.tcps_clients.clear()
        self.tcps_thread = threading.Thread(target=self._tcps_loop, args=(sock,), daemon=True)
        self.tcps_thread.start()
        self.stat_left.configure(text="TCP 服务端（报文解析）%s:%d 正在监听，等客户端连进来" % (bind, port))
        self._update_run_state()
        self._save_config()

    def _tcps_loop(self, sock):
        """接连接：每个客户端一条收数线程，数据都塞进同一个队列（和 UDP 那条完全一样）"""
        try:
            while not self.tcps_stop.is_set():
                try:
                    conn, addr = sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    conn.settimeout(0.3)
                except Exception:
                    pass
                with self._tcps_lock:
                    self.tcps_clients[addr] = conn
                threading.Thread(target=self._tcps_client, args=(conn, addr),
                                 daemon=True).start()
                self._ui_thread(self._after_tcps_change)
        finally:
            try:
                sock.close()
            except Exception:
                pass
            self._tcps_close_all()
            self.tcps_sock = None

    def _tcps_client(self, conn, addr):
        try:
            while not self.tcps_stop.is_set():
                try:
                    data = conn.recv(65535)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
                self.q.put((time.time(), addr, data, "tcps"))
        finally:
            with self._tcps_lock:
                self.tcps_clients.pop(addr, None)
            try:
                conn.close()
            except Exception:
                pass
            self._ui_thread(self._after_tcps_change)

    def _tcps_close_all(self):
        with self._tcps_lock:
            items = list(self.tcps_clients.items())
            self.tcps_clients.clear()
        for _, c in items:
            try:
                c.close()
            except Exception:
                pass

    def _after_tcps_change(self):
        if not self._alive(self.tcps_thread):
            return
        with self._tcps_lock:
            n = len(self.tcps_clients)
        self.stat_left.configure(
            text="TCP 服务端（报文解析）%s:%s · %d 个客户端%s"
                 % (self.tcps_bind_var.get() or "0.0.0.0", self.tcps_port_var.get(), n,
                    "" if n else "（等客户端连进来）"))
        self._update_run_state()

    def _stop_tcps(self):
        self.tcps_stop.set()
        s, self.tcps_sock = self.tcps_sock, None
        if s:
            try:
                s.close()
            except Exception:
                pass
        self._tcps_close_all()
        t, self.tcps_thread = self.tcps_thread, None
        if t:
            t.join(timeout=1.2)
        self.stat_left.configure(text="TCP 服务端（报文解析）已停止监听")
        self._update_run_state()

    # ==================== CAN 总线 ====================
    def _start_can(self):
        """按顶栏选的转换器 / 通道 / 波特率打开总线（收线程在后端里，主循环来抽帧）"""
        if getattr(self, "can_backend", None) is not None:
            return
        if cb is None:
            self._warn_box("CAN 模块缺失", "can_bus.py 没找到，CAN 功能用不了。\n"
                                            "把它放在程序同一目录再启动。")
            return
        name = self._can_back_key()
        kw = {}
        if name == "slcan":
            kw["port"] = (self.can_port_var.get() or "").strip()
        try:
            be = cb.create(name, **kw)
        except Exception as e:
            self._warn_box("CAN 后端不可用", str(e))
            return
        mode = "listen_only" if (self.can_mode_var.get() == "只听") else "normal"
        try:
            be.open(self._can_baud(), int(self.can_ch_var.get() or 0), mode)
        except Exception as e:
            try:
                be.close()
            except Exception:
                pass
            tip = ""
            if name in ("zlg", "pcan", "kvaser"):
                tip = ("\n\n检查：① 驱动装好了吗 ② DLL 位数与软件一致（64 位软件要 64 位 DLL）"
                       "\n③ 盒子有没有被别的软件占着（CANTest / CANoe 之类）")
            elif name == "slcan":
                tip = "\n\n检查：Serial Port 选对了没、有没有被别的软件占着。"
            self._warn_box("打开 CAN 失败", "%s%s" % (e, tip))
            self.stat_left.configure(text="CAN 打开失败：%s" % e)
            return
        self.can_backend = be
        self._can_live = "%s %dk" % (cb.BACKENDS[name][1].split("（")[0],
                                     self._can_baud() // 1000)
        self._update_run_state()
        self.stat_left.configure(text="CAN 接收中 · %s" % be.state_text())
        self._refresh_can_hint()
        self._save_config()

    def _stop_can(self):
        self._can_cycle_stop()
        be, self.can_backend = getattr(self, "can_backend", None), None
        if be is not None:
            try:
                be.close()
            except Exception:
                pass
        self._can_live = ""
        self._update_run_state()
        self.stat_left.configure(text="CAN 已停止接收")
        self._refresh_can_hint()

    def _handle_can_frame(self, f):
        """后端收到的一帧：进报文流，再按数据定义 / 报文规则解析成数值"""
        ch = self.chans["can"]
        ch["pkt"] += 1
        self.pkt_count += 1
        ts = f.get("ts") or time.time()
        tstr = time.strftime("%H:%M:%S", time.localtime(ts))
        label = cb.frame_label(f) if cb is not None else "CAN"
        if ch["pkt"] == 1 and self.comm == "can":
            self.stat_left.configure(text="CAN 接收中 · %s" % (
                self.can_backend.state_text() if self.can_backend else "已打开"))
        data = bytes(f.get("data") or b"")
        if f.get("rtr") or not data:
            # 远程帧没有数据段：只记报文流，不进数值
            self._stream_add("can", tstr, label, data, draw=self._should_show("can"))
            return
        self._accept_raw("can", ts, data, label)   # 报文流 + 解析都在里面

    # ==================== 串口轮询（MODBUS RTU / ASCII） ====================
    def _start_mb(self):
        if self.mb_thread and self.mb_thread.is_alive():
            return                          # 已经在轮询，别开第二条线程
        p = self._mb_params("rtu")
        if p is None:
            return
        if serial is None:
            self._warn_box("缺少依赖", "没装 pyserial，无法打开 Serial Port。\n"
                                             "请执行：pip install pyserial")
            return
        self._refresh_poll_sig()
        p.update(self._poll_sig["rtu"])      # 线程拿的是「快照」，改表时整份换掉
        self._warned_serial = False
        self.mb_stop.clear()
        self.mb_thread = threading.Thread(target=self._mb_loop, args=(p,), daemon=True)
        self.mb_thread.start()

        self._mb_live = "%s %d" % (p["port"], p["baud"])
        self._update_run_state()
        self.stat_left.configure(
            text="Serial Port 轮询 %s ● %d 条报文 · %d 项数据 · 一轮约 %d ms"
                 % (p["port"], len(p["items"]), len(p["names"]), p["poll_ms"]))
        self._save_config()

    def _stop_mb(self):
        self.mb_stop.set()
        t, self.mb_thread = self.mb_thread, None
        if t:
            t.join(timeout=1.2)
        self._mb_live = ""
        self._update_run_state()
        self.stat_left.configure(text="Serial Port 轮询已停止")

    @staticmethod
    def _carry_set(carry, names, r, vals):
        """把这一条解出来的值按数据项名称记下来：报文表改了、快照换了，老值还能对上号接着用"""
        for k, v in enumerate(vals):
            j = r["start"] + k
            if 0 <= j < len(names):
                carry[names[j]] = v

    @staticmethod
    def _mb_payload(ts, vals, tx, rx, ok, msg, p, r, last):
        """轮询结果打包：数值永远是「整张表」的最新值，缺的用上一次的（首次是—）"""
        return {"ts": ts, "vals": vals, "tx": tx, "rx": rx, "ok": ok, "msg": msg,
                "names": p["names"], "units": p["units"], "frame": r["frame"],
                "idx": r["i"], "start": r["start"]}

    def _mb_loop(self, p):
        """后台轮询：按报文表逐条发（各条按自己的周期）→ 收响应 → 校验 → 拆线圈/寄存器 → 进队列
        表在跑的过程中被改（加 / 删 / 改周期 / 勾启用）就整份换新快照，不重启线程"""
        ser = None
        sig = p
        items, names = sig["items"], list(sig["names"])
        carry = {}                     # 换快照后按数据项名字把老值接上
        last = ["—"] * len(names)
        par = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN,
               "O": serial.PARITY_ODD, "M": serial.PARITY_MARK,
               "S": serial.PARITY_SPACE}.get(p["parity"], serial.PARITY_NONE)
        try:
            ser = serial.Serial(p["port"], p["baud"], bytesize=p["bytesize"],
                                parity=par, stopbits=p["stopbits"], timeout=0.35)
        except Exception as e:
            blank = {"frame": "", "i": 0, "start": 0}
            self.q.put(("mb", self._mb_payload(time.time(), None, b"", b"", False,
                                               "打开 Serial Port %s 失败：%s" % (p["port"], e),
                                               p, (items[0] if items else blank), last)))
            return
        due = [time.time() for _ in items]
        try:
            while not self.mb_stop.is_set():
                op = self._wr_take("mb")              # 有写命令/读一次的命令就先发它（同一个串口只能一个线程用）
                if op is not None:
                    try:
                        self._wr_exec_rtu(ser, "mb", op)
                    except Exception as e:
                        self._wr_report("mb", op, False, str(e))
                    continue
                now = time.time()
                new = self._poll_sig.get("rtu")        # 报文表改过：换新快照（老值按名字接着用）
                if new is not None and new is not sig:
                    sig = new
                    items, names = sig["items"], list(sig["names"])
                    last = [carry.get(n, "—") for n in names]
                    due = [time.time() for _ in items]
                    continue
                if not items:                          # 一条启用的都没有：歇一会儿再看
                    time.sleep(0.05)
                    continue
                k = min(range(len(items)), key=lambda j: due[j])
                if due[k] > now:                     # 还没到点：小睡等它（顺手响应停止）
                    time.sleep(min(0.03, due[k] - now))
                    continue
                r = items[k]
                t0 = time.time()
                req = mb_frame_rtu(r["body"])         # 报文 + 自动补的 CRC
                resp = b""
                try:
                    ser.reset_input_buffer()
                    ser.write(req)
                    ser.flush()
                    resp = ser.read(r.get("resp_len") or 256)
                    func = r["fd"]["func"]
                    if func in (1, 2):               # 读线圈 / 离散输入：每点 0/1
                        bits = mb_bits(resp, r["fd"]["slave"], func, r["count"])
                        vals = ["1" if b else "0" for b in bits]
                        last[r["start"]:r["start"] + len(vals)] = vals
                        self._carry_set(carry, names, r, vals)
                        self.q.put(("mb", self._mb_payload(t0, list(last), req, resp, True, "", sig, r, last)))
                    elif func in MB_REG_FUNCS:
                        regs = mb_registers(resp, r["fd"]["slave"], func, r["count"])
                        vals = [self._fmt_val(v) for v in
                                mb_decode(r["kind"], regs, r["scale"], r["bias"],
                                          r.get("order", "ABCD"))]
                        last[r["start"]:r["start"] + len(vals)] = vals
                        self._carry_set(carry, names, r, vals)
                        self.q.put(("mb", self._mb_payload(t0, list(last), req, resp, True, "", sig, r, last)))
                    else:
                        # 03/04 以外的功能码（比如轮询表里放了 05/06 写帧）：原样收发，不解成数据项
                        self.q.put(("mb", self._mb_payload(t0, None, req, resp, True, "", sig, r, last)))
                except Exception as e:
                    self.q.put(("mb", self._mb_payload(t0, None, req, resp, False,
                                                       "第 %d 条 %s：%s" % (r["i"] + 1, r["frame"], e),
                                                       sig, r, last)))
                due[k] = t0 + r["poll_ms"] / 1000.0
                if due[k] < time.time():
                    due[k] = time.time()
        finally:
            if ser is not None:
                try:
                    ser.close()
                except Exception:
                    pass

    # ---------- 写线圈 / 写保持寄存器 / 读一次（命令交给轮询线程执行，别抢串口） ----------
    def _wr_take(self, src):
        q = getattr(self, "_mb_txq", None) if src == "mb" else getattr(self, "_mt_txq", None)
        if q is None:
            return None
        try:
            return q.get_nowait()
        except queue.Empty:
            return None

    def _wr_report(self, src, op, ok, msg, tx=b"", rx=b"", values=None):
        d = {"src": src, "op": op, "ok": bool(ok), "msg": msg or "",
             "tx": tx or b"", "rx": rx or b"", "ts": time.time(),
             "key": (op or {}).get("key"), "values": values}
        self.q.put(("wr", d))

    def _wr_exec_rtu(self, ser, src, op):
        """在 RTU 轮询线程里执行一条写 / 读一次命令"""
        read = op.get("op") == "read"
        if read:
            body, rlen, func = mb_read_body(op["kind"], op["slave"], op["addr"], op.get("num", 1))
        else:
            body, rlen, func = mb_write_body(op["kind"], op["slave"], op["addr"], op["values"])
        req = mb_rtu_raw(body)
        ser.reset_input_buffer()
        ser.write(req)
        ser.flush()
        resp = ser.read(rlen)
        if read:
            if op["kind"] == "coil":
                vals = mb_bits(resp, op["slave"], func, op.get("num", 1))
            else:
                vals = mb_registers(resp, op["slave"], func, op.get("num", 1))
            self._wr_report(src, op, True, "", req, resp, vals)
        else:
            mb_check_ack(resp, op["slave"], func)
            self._wr_report(src, op, True, "", req, resp)

    @staticmethod
    def _func_text(func):
        """功能码 → 便于阅读的说明"""
        names = {1: "01 读线圈", 2: "02 读离散输入", 3: "03 保持寄存器", 4: "04 输入寄存器",
                 5: "05 写单线圈", 6: "06 写单寄存器", 15: "0F 写多线圈", 16: "10 写多寄存器"}
        return names.get(func, "%02X 功能码" % func)

    # ==================== Modbus TCP 轮询 ====================
    def _start_mt(self):
        if self.mt_thread and self.mt_thread.is_alive():
            return
        p = self._mb_params("tcp")
        if p is None:
            return
        self._refresh_poll_sig()
        p.update(self._poll_sig["tcp"])      # 同上：线程拿快照，改表时整份换掉
        self.mt_stop.clear()
        self.mt_thread = threading.Thread(target=self._mt_loop, args=(p,), daemon=True)
        self.mt_thread.start()

        self._mt_live = "%s:%d" % (p["tcp_ip"], p["tcp_port"])
        self._update_run_state()
        self.stat_left.configure(
            text="TCP 轮询 %s:%d ● %d 条报文 · %d 项数据 · 一轮约 %d ms"
                 % (p["tcp_ip"], p["tcp_port"], len(p["items"]),
                    len(p["names"]), p["poll_ms"]))
        self._save_config()

    def _stop_mt(self):
        self.mt_stop.set()
        t, self.mt_thread = self.mt_thread, None
        if t:
            t.join(timeout=1.2)
        self._mt_live = ""
        self._update_run_state()
        self.stat_left.configure(text="Modbus TCP 轮询已停止")

    @staticmethod
    def _recv_exact(sock, n):
        """从 TCP 流里读满 n 个字节（不够就抛异常，让上层重连）"""
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ValueError("连接被对端关闭")
            buf += chunk
        return buf

    def _wr_exec_tcp(self, sock, p, tid, op):
        """在 TCP 轮询线程里执行一条写 / 读一次命令"""
        read = op.get("op") == "read"
        if read:
            body, _rlen, func = mb_read_body(op["kind"], op["slave"], op["addr"], op.get("num", 1))
        else:
            body, _rlen, func = mb_write_body(op["kind"], op["slave"], op["addr"], op["values"])
        req = mb_tcp_frame(tid, None, body)
        sock.sendall(req)
        hdr = self._recv_exact(sock, 6)
        length = struct.unpack(">H", hdr[4:6])[0]
        resp = hdr + self._recv_exact(sock, max(1, length))
        if read:
            if op["kind"] == "coil":
                vals = mb_tcp_bits(resp, tid, op["slave"], func, op.get("num", 1))
            else:
                vals = mb_tcp_registers(resp, tid, op["slave"], func, op.get("num", 1))
            self._wr_report("mt", op, True, "", req, resp, vals)
        else:
            mb_tcp_check_ack(resp, tid, op["slave"], func)
            self._wr_report("mt", op, True, "", req, resp)

    def _mt_loop(self, p):
        """Modbus TCP：连上 → 按报文表逐条发 → 收 MBAP 响应 → 校验 → 拆线圈/寄存器 → 进队列
        表在跑的过程中被改就整份换新快照，不重启线程、不断连接"""
        sock = None
        tid = 0
        sig = p
        items, names = sig["items"], list(sig["names"])
        carry = {}
        last = ["—"] * len(names)
        due = [time.time() for _ in items]
        try:
            while not self.mt_stop.is_set():
                op = self._wr_take("mt")
                if op is not None:
                    try:
                        if sock is None:
                            sock = socket.create_connection((p["tcp_ip"], p["tcp_port"]),
                                                            timeout=2.0)
                            sock.settimeout(1.0)
                        tid = (tid + 1) & 0xFFFF
                        self._wr_exec_tcp(sock, p, tid, op)
                    except Exception as e:
                        self._wr_report("mt", op, False, str(e))
                    continue
                now = time.time()
                new = self._poll_sig.get("tcp")        # 报文表改过：换新快照
                if new is not None and new is not sig:
                    sig = new
                    items, names = sig["items"], list(sig["names"])
                    last = [carry.get(n, "—") for n in names]
                    due = [time.time() for _ in items]
                    continue
                if not items:
                    time.sleep(0.05)
                    continue
                k = min(range(len(items)), key=lambda j: due[j])
                if due[k] > now:
                    time.sleep(min(0.03, due[k] - now))
                    continue
                r = items[k]
                t0 = time.time()
                req = b""
                try:
                    if sock is None:
                        sock = socket.create_connection((p["tcp_ip"], p["tcp_port"]),
                                                        timeout=2.0)
                        sock.settimeout(1.0)
                    tid = (tid + 1) & 0xFFFF
                    req = mb_tcp_frame(tid, None, r["body"])   # 报文 + MBAP 头（单元号取首字节）
                    sock.sendall(req)
                    hdr = self._recv_exact(sock, 6)
                    # MBAP 的 Length 字段算的是「单元号 + PDU」后的字节数，正好是头 6 字节之后要读的量
                    length = struct.unpack(">H", hdr[4:6])[0]
                    resp = hdr + self._recv_exact(sock, max(1, length))
                    func = r["fd"]["func"]
                    if func in (1, 2):
                        bits = mb_tcp_bits(resp, tid, r["fd"]["slave"], func, r["count"])
                        vals = ["1" if b else "0" for b in bits]
                        last[r["start"]:r["start"] + len(vals)] = vals
                        self._carry_set(carry, names, r, vals)
                        self.q.put(("mt", self._mb_payload(t0, list(last), req, resp, True, "", sig, r, last)))
                    elif func in MB_REG_FUNCS:
                        regs = mb_tcp_registers(resp, tid, r["fd"]["slave"], func, r["count"])
                        vals = [self._fmt_val(v) for v in
                                mb_decode(r["kind"], regs, r["scale"], r["bias"],
                                          r.get("order", "ABCD"))]
                        last[r["start"]:r["start"] + len(vals)] = vals
                        self._carry_set(carry, names, r, vals)
                        self.q.put(("mt", self._mb_payload(t0, list(last), req, resp, True, "", sig, r, last)))
                    else:
                        self.q.put(("mt", self._mb_payload(t0, None, req, resp, True, "", sig, r, last)))
                except Exception as e:
                    self.q.put(("mt", self._mb_payload(t0, None, req, b"", False,
                                                       "TCP %s:%d 第 %d 条：%s"
                                                       % (p["tcp_ip"], p["tcp_port"], r["i"] + 1, e),
                                                       sig, r, last)))
                    if sock is not None:
                        try:
                            sock.close()
                        except Exception:
                            pass
                        sock = None
                due[k] = t0 + r["poll_ms"] / 1000.0
                if due[k] < time.time():
                    due[k] = time.time()
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass

    # ==================== 写线圈 / 写保持寄存器 / 读一次 ====================
    def _wr_serial_cfg(self):
        """当前串口参数（写命令走轮询线程或临时开串口都用它）"""
        par = {"无 (N)": "N", "偶 (E)": "E", "奇 (O)": "O",
               "标记 (M)": "M", "空格 (S)": "S"}.get(self.parity_var.get(), "N")
        return {"port": self.com_var.get().strip(),
                "baud": int(float(self.baud_var.get() or 9600)),
                "bytesize": int(self.bits_var.get() or 8), "parity": par,
                "stopbits": 2 if self.stopbits_var.get() == "2" else 1}

    def _wr_tcp_cfg(self):
        return {"ip": self.tcp_ip_var.get().strip(),
                "port": int(float(self.tcp_port_var.get() or 502))}

    def mb_send_op(self, src, op):
        """发一条写/读命令：轮询在跑就交给轮询线程，没跑就临时开一次串口/连接
        op = {"op":"write"/"read", "kind":"coil"/"reg", "slave":, "addr":,
              "values":[...] 或 "num":n, "key":标识}"""
        if src not in ("mb", "mt"):
            src = "mb"
        op = dict(op)
        op["key"] = op.get("key") or ""
        self._wr_seq += 1
        th = self.mb_thread if src == "mb" else self.mt_thread
        if self._alive(th):
            (self._mb_txq if src == "mb" else self._mt_txq).put(op)
            return
        # 没在轮询：起一个临时线程开串口 / 连 TCP 干完就关
        threading.Thread(target=self._wr_oneshot, args=(src, op), daemon=True).start()

    def _wr_oneshot(self, src, op):
        ser = None
        sock = None
        try:
            if src == "mb":
                import serial
                c = self._wr_serial_cfg()
                par = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN,
                       "O": serial.PARITY_ODD, "M": serial.PARITY_MARK,
                       "S": serial.PARITY_SPACE}.get(c["parity"], serial.PARITY_NONE)
                ser = serial.Serial(c["port"], c["baud"], bytesize=c["bytesize"],
                                    parity=par, stopbits=c["stopbits"], timeout=0.5)
                self._wr_exec_rtu(ser, src, op)
            else:
                c = self._wr_tcp_cfg()
                sock = socket.create_connection((c["ip"], c["port"]), timeout=2.0)
                sock.settimeout(1.0)
                self._wr_exec_tcp(sock, {}, 1, op)
        except Exception as e:
            self._wr_report(src, op, False, str(e))
        finally:
            for obj in (ser, sock):
                try:
                    if obj is not None:
                        obj.close()
                except Exception:
                    pass

    def _handle_write_result(self, d):
        """写命令的结果：报文流记一行、界面上给出成功/失败，仪表的按钮回填状态"""
        src = d["src"]
        tag = "Serial Port" if src == "mb" else "TCP"
        op = d.get("op") or {}
        tstr = time.strftime("%H:%M:%S", time.localtime(d["ts"]))
        what = self._wr_op_text(op)
        show = self._should_show(src) or getattr(self, "comm", "").startswith("Modbus")
        self._stream_add(src, tstr, "%s TX %s" % (tag, what), d["tx"], draw=show)
        if d["rx"]:
            self._stream_add(src, tstr, "%s RX %s" % (tag, what), d["rx"], draw=show)
        if d["ok"]:
            msg = "✔ %s 成功" % what
            color = ACCENT
        else:
            msg = "✘ %s 失败：%s" % (what, d["msg"])
            color = ERR
        key = d.get("key")
        if key:
            self._dash_wres[key] = {"ok": d["ok"], "msg": d["msg"], "ts": d["ts"],
                                    "text": what, "values": d.get("values"),
                                    "kind": op.get("kind", "reg"),
                                    "read": op.get("op") == "read"}
        if op.get("op") == "read" and d.get("values") is not None:
            msg += "｜读回：" + self._wr_vals_text(op, d["values"])
        self.stat_left.configure(text=msg)
        self._dash_draw()
        self._dash_float_draw_all()

    @staticmethod
    def _wr_op_text(op):
        kind = "线圈" if op.get("kind") == "coil" else "保持寄存器"
        if op.get("op") == "read":
            return "读%s %d 起 %d 个" % (kind, op.get("addr", 0), op.get("num", 1))
        vals = op.get("values") or []
        v = ",".join(str(x) for x in vals)
        return "写%s %d ← %s" % (kind, op.get("addr", 0), v)

    @staticmethod
    def _wr_vals_text(op, values):
        if op.get("kind") == "coil":
            return " ".join("1" if v else "0" for v in values)
        return ", ".join(str(v) for v in values)

    def _handle_mb_result(self, d, src="mb"):
        """把一次轮询结果当作该通道的一帧：曲线/导出/定值表与 UDP 共用同一套（RTU 用 mb、TCP 用 mt）"""
        tag = "Serial Port" if src == "mb" else "TCP"
        ch = self.chans[src]
        ch["pkt"] += 1
        self.pkt_count += 1
        ts = d["ts"]
        tstr = time.strftime("%H:%M:%S", time.localtime(ts))
        show = self._should_show(src)
        self._stream_add(src, tstr, "%s TX 请求" % tag, d["tx"], draw=show)
        if d["rx"]:
            self._stream_add(src, tstr, "%s RX 响应" % tag, d["rx"], draw=show)

        if not d["ok"]:
            ch["drop"] += 1
            self.drop_count += 1
            if d["msg"] != self._last_error:
                self._last_error = d["msg"]
                self.stat_left.configure(text="%s 轮询失败：%s" % (tag, d["msg"]))
            if ("打开 Serial Port" in str(d["msg"]) or "打开串口" in str(d["msg"])) \
                    and not getattr(self, "_warned_serial", False):
                # 串口打不开时线程会直接退出、状态又回到「未启用」，看着像没反应，这里明说一次
                self._warned_serial = True
                head = str(d["msg"]).split("：")[0]      # 后面那串 Python 异常对用户没意义
                self._warn_box("Serial Port 打不开", "%s。\n\n换个端口号（端口列表里刷新一下看看），"
                                           "或先关掉占着这个口的别的软件 / 旧程序。" % head)
            return

        self._last_error = ""
        if d["vals"] is None:            # 03/04 以外的功能码：只收发，不进数据表
            return
        ch["frame"] += 1
        self.frame_count += 1
        # 名称/单位一律按「现在的」报文表来；这一帧要是改表之前发的（项数对不上），
        # 就只记报文流、不往数据表里塞，等下一帧 —— 否则会把名称写回老的一套
        cur_n, cur_u = self._mb_layout("rtu" if src == "mb" else "tcp")
        if len(cur_n) != len(list(d["names"])):
            return
        names, units = list(cur_n), list(cur_u)
        self._set_chan_items(src, names, units)
        vals = list(d["vals"])
        wall = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        ch["hist"].append((wall, ts, list(vals)))
        self._rec_write(src, ts, names, units, vals)
        self._apply_values(src, vals)


    # ==================== PLC协议（S7 / 三菱 MC / OPC UA） ====================
    IND_PROTOS = (("s7", "西门子 S7", 102, "机架/槽位 + DB/区 + 字节地址，ISO-on-TCP"),
                  ("mc3e", "三菱 MC 3E", 5000, "二进制 3E 帧，批量读 D/M/X/Y/R…"),
                  ("mc4e", "三菱 MC 4E", 5000, "二进制 4E 帧（带序列号），多站多用"),
                  ("mc1e", "三菱 MC 1E", 5001, "A 兼容 1E 帧，老 Q/L 系列常用"))
    # OPC UA 已经搬到主界面第 ⑧ 页自己配，不再混在 PLC 页的协议表里；
    # 协议名 / 默认端口还留着给引擎和摘要用
    IND_PROTO_NAME = {k: n for k, n, _p, _d in IND_PROTOS}
    IND_PROTO_NAME["ua"] = "OPC UA"
    IND_PROTO_PORT = {k: p for k, _n, p, _d in IND_PROTOS}
    IND_PROTO_PORT["ua"] = 4840

    def _ind_all(self, ch="ind"):
        """这一路的设备表：ind = PLC 协议页，ua = OPC UA 页"""
        name = "ind_devs" if ch == "ind" else "ua_devs"
        if not hasattr(self, name):
            setattr(self, name, [])
        return getattr(self, name)

    @staticmethod
    def _plc_attr(ch, what):
        """ind/ua + 类别 → 属性名（th=线程表 / cur=当前配置 / flags=停止信号 / rows=最近一次的值）

        ind 一路沿用老名字（ind_th / _ind_cur / _ind_stop_flags / _ind_rows），
        ua 一路是 ua_th / _ua_cur / _ua_stop_flags / _ua_rows，两页互不干扰。
        """
        return ("%s_th" % ch) if what == "th" else ("_%s_%s" % (ch, what))

    def _plc_g(self, ch, what, dflt=None):
        v = getattr(self, self._plc_attr(ch, what), None)
        return dflt if v is None else v

    def _plc_s(self, ch, what, val):
        setattr(self, self._plc_attr(ch, what), val)

    def _plc_card(self, ch):
        """左栏那张设备卡的控件（frame / rows / add / sync / hint）"""
        return ((getattr(self, "_plc_cards", None) or {}).get(ch) or {})

    def _plc_row_label(self, rec, ch="ind"):
        """设备行下面那行摘要：PLC 页写协议名，OPC UA 页写节点数"""
        if ch == "ua":
            n = len(rec.get("items") or [])
            return ("OPC UA · %d 个节点" % n) if n else "OPC UA · 还没加 NodeId"
        return self.IND_PROTO_NAME.get(rec.get("proto"), "未选协议") or "未选协议"

    @staticmethod
    def _ind_items_text(dev):
        out = []
        for it in dev.get("items") or []:
            addr = it.get("addr", "")
            tp = str(it.get("dtype") or "").strip().upper()
            if str(addr).strip() == "":
                # S7 新写法：软元件里带着完整地址，后面直接跟数量 / 周期（/ 类型，可选）
                ln = "%s,%s,%s,%s" % (it.get("name", ""), it.get("dev", ""),
                                      it.get("count", 1), it.get("poll", 500))
                if tp:
                    ln += ",%s" % tp
                out.append(ln)
            else:
                ln = "%s,%s,%s,%s,%s" % (it.get("name", ""), it.get("dev", ""),
                                         addr, it.get("count", 1), it.get("poll", 500))
                if tp:
                    ln += ",%s" % tp
                out.append(ln)
        return "\n".join(out)

    @staticmethod
    def s7_operand(it, par=None):
        """S7 地址表的一格 → (区域, DB 号, 起始字节/位地址, 类型)

        行尾显式写的类型（it['dtype']：WORD / INT / DWORD / DINT / REAL / BYTE / BIT）优先，
        没写就按地址后缀推（DBW=WORD、DBD=DWORD、DBB=BYTE、DBX=位、M0.0=位）。
        """
        r = App._s7_operand_base(it, par)
        ov = S7_DTYPE_ALIAS.get(str(it.get("dtype") or "").strip().upper())
        if ov:
            r = (r[0], r[1], r[2], ov)
        return r

    @staticmethod
    def _s7_operand_base(it, par=None):
        """S7 地址表的一格 → (区域, DB 号, 起始字节, 类型)

        认识这些写法（一台设备可以一行一个软元件，互不相干）：
          DB1.DBW0 / DB1.DBD4 / DB1.DBX0.0 / DB1.DBB2
          MW0 / MB2 / MD4 / M0.0
          IW0 / IB1 / I0.0 / QW0 / Q0.0
        只写数字＝老写法：数字当字节偏移，DB 号取连接参数里的「DB 号」，类型按 WORD
        """
        par = par or {}
        s = str(it.get("dev") or "").strip().upper().replace(" ", "")
        try:
            area_def = str(par.get("area") or "DB").upper()
        except Exception:
            area_def = "DB"
        if area_def not in ("DB", "M", "I", "Q"):
            area_def = "DB"
        try:
            db_def = int(float(par.get("db") or 1))
        except Exception:
            db_def = 1
        tmap = {"X": "BIT", "B": "BYTE", "W": "WORD", "D": "DWORD"}
        m = re.match(r"^DB(\d+)\.DB([XBWD])(\d+)(?:\.(\d+))?$", s)
        if m:
            db, tp, no, bit = int(m.group(1)), m.group(2), int(m.group(3)), m.group(4)
            if tp == "X":
                return "DB", db, no * 8 + int(bit or 0), "BIT"
            return "DB", db, no, tmap.get(tp, "WORD")
        m = re.match(r"^DB(\d+)\.(\d+)(?:\.(\d+))?$", s)     # DB1.4 / DB1.0.3
        if m:
            db, no, bit = int(m.group(1)), int(m.group(2)), m.group(3)
            if bit is not None:
                return "DB", db, no * 8 + int(bit), "BIT"
            return "DB", db, no, "WORD"
        m = re.match(r"^([MIQ])([XBWD])(\d+)$", s)            # MW0 / IB1 / QD4
        if m:
            return m.group(1), 0, int(m.group(3)), tmap.get(m.group(2), "WORD")
        m = re.match(r"^([MIQ])(\d+)\.(\d+)$", s)             # M0.3 / I0.0
        if m:
            return m.group(1), 0, int(m.group(2)) * 8 + int(m.group(3)), "BIT"
        m = re.match(r"^([MIQ])(\d+)$", s)                    # M10 / Q4
        if m:
            return m.group(1), 0, int(m.group(2)), "WORD"
        if s in S7_DTYPE_ALIAS:                               # 旧版写法：这一格写的是数据类型，偏移在下一格
            try:
                start = int(float(it.get("addr") or 0))
            except Exception:
                start = 0
            return area_def, (db_def if area_def == "DB" else 0), start, S7_DTYPE_ALIAS[s]
        if s.isdigit():                                       # 老写法：这一格是 DB 号
            try:
                start = int(float(it.get("addr") or 0))
            except Exception:
                start = 0
            return area_def, int(s), start, "WORD"
        try:                                                  # 认不出来：当成字节偏移
            start = int(float(s))
        except Exception:
            try:
                start = int(float(it.get("addr") or 0))
            except Exception:
                start = 0
        return area_def, (db_def if area_def == "DB" else 0), start, "WORD"

    @staticmethod
    def _ind_parse_items(txt, proto):
        """每行：名称,软元件/地址,数量,周期ms[,类型]（周期、类型可省）

        S7 一行一个软元件（M 点和 DB 能同一台同时读，类型也能混着来）：
            温度,DB1.DBW0,2,500          → 默认按后缀 DBW=字
            温度,DB1.DBW0,1,500,INT      → 行尾指定有符号 16 位
            压力,DB1.DBD4,1,500,REAL     → 行尾指定浮点
            运行,M0.0,1,500,BOOL         → M 点开关量
        旧写法（第 2 格 DB 号、第 3 格字节偏移）也认，不用改老配置。
        """
        out = []
        for ln in str(txt or "").replace("；", ",").replace("，", ",").splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#"):
                continue
            p = [x.strip() for x in ln.split(",")]
            name = p[0] or ("项 %d" % (len(out) + 1))
            a = p[1] if len(p) > 1 else "D"
            tp = ""
            if proto in ("s7", "ua") and re.search(r"[A-Za-z]", a) and not (
                    proto == "s7" and a.upper() in S7_DTYPE_ALIAS):
                # 新写法：名称,软元件地址/NodeId,数量,周期[,类型] —— 第二格就是完整地址
                dev, addr = a, ""
                c = p[2] if len(p) > 2 else "1"
                pol = p[3] if len(p) > 3 else "500"
                tp = S7_DTYPE_ALIAS.get((p[4] if len(p) > 4 else "").upper(), "")
            else:
                b = p[2] if len(p) > 2 else "0"
                dev, addr = a, b
                c = p[3] if len(p) > 3 else "1"
                pol = p[4] if len(p) > 4 else "500"
                tp = S7_DTYPE_ALIAS.get((p[5] if len(p) > 5 else "").upper(), "")
            try:
                cnt = max(1, int(float(c)))
            except Exception:
                cnt = 1
            try:
                pol = max(50, int(float(pol)))
            except Exception:
                pol = 500
            it = {"name": name, "dev": dev, "addr": addr, "count": cnt, "poll": pol}
            if tp:
                it["dtype"] = tp
            out.append(it)
        return out

    S7_AREAS = (("DB", "DB 数据块（要填 DB 号）"), ("M", "M 标志位 / 中间继电器"),
                ("I", "I 输入（只读）"), ("Q", "Q 输出"))
    S7_TYPES = (
        ("WORD", "16 位无符号 0~65535"),
        ("INT", "16 位有符号 -32768~32767"),
        ("DWORD", "32 位无符号"),
        ("DINT", "32 位有符号"),
        ("REAL", "32 位浮点（实数）"),
        ("BYTE", "8 位 0~255"),
        ("BIT", "开关量 / 位（1 个点 1 位）"),
    )
    S7_TYPE_DESC = dict(S7_TYPES)

    @staticmethod
    def _s7_operand_str(area, db, byte, bit, dtype):
        """（区域 / DB 号 / 起始字节 / 位号 / 类型）→ 软元件写法：DB1.DBW0 / DB1.DBX0.3 / MW2 / M0.0"""
        area = str(area or "DB").upper()
        dtype = str(dtype or "WORD").upper()
        if dtype == "BIT":
            if area == "DB":
                return "DB%d.DBX%d.%d" % (int(db), int(byte), int(bit or 0))
            return "%s%d.%d" % (area, int(byte), int(bit or 0))
        sfx = {"BYTE": "B", "WORD": "W", "INT": "W", "DWORD": "D", "DINT": "D",
               "REAL": "D"}.get(dtype, "W")
        if area == "DB":
            return "DB%d.DB%s%d" % (int(db), sfx, int(byte))
        return "%s%s%d" % (area, sfx, int(byte))

    @classmethod
    def _s7_item_norm(cls, it, par=None):
        """任意写法的 S7 项（老写法 / 软元件写法）→ 规整的一条 {name, dev, addr:'', count, poll, dtype}"""
        area, db, start, dtype = cls.s7_operand(it, par)
        if dtype == "BIT":
            dev = cls._s7_operand_str(area, db, start // 8, start % 8, "BIT")
        else:
            dev = cls._s7_operand_str(area, db, start, 0, dtype)
        try:
            cnt = max(1, int(float(it.get("count") or 1)))
        except Exception:
            cnt = 1
        try:
            pol = max(50, int(float(it.get("poll") or 500)))
        except Exception:
            pol = 500
        return {"name": str(it.get("name") or "项"), "dev": dev, "addr": "",
                "count": cnt, "poll": pol, "dtype": dtype}

    def _s7_item_win(self, parent, cur, on_ok, auto_name=None, default=None):
        """S7 读取项弹窗：选读取区域（DB / M / I / Q）、数据类型、起始地址、数量、周期

        cur 为 None 是「添加」（初始值取 default），否则是「修改」"""
        is_edit = bool(cur)
        src = dict(cur or default or {})
        area0, db0, start0, dtype0 = self.s7_operand(src, {})
        if dtype0 not in self.S7_TYPE_DESC:
            dtype0 = "WORD"
        if area0 not in ("DB", "M", "I", "Q"):
            area0 = "DB"
        byte0 = (start0 // 8) if dtype0 == "BIT" else start0
        bit0 = (start0 % 8) if dtype0 == "BIT" else 0
        w = tk.Toplevel(self.root)
        w.withdraw()            # 先藏：_style_toplevel 里要刷一次，露着会在默认位置闪个空白小窗
        self._style_toplevel(w)
        w.title("S7 读取项（修改）" if is_edit else "S7 读取项（添加）")
        w.configure(bg=BG)
        w.transient(parent)

        nv = tk.StringVar(value=str(src.get("name") or ""))
        av = tk.StringVar(value=area0)
        dbv = tk.StringVar(value=str(db0 if db0 > 0 else 1))
        byv = tk.StringVar(value=str(byte0))
        biv = tk.StringVar(value=str(bit0))
        tv = tk.StringVar(value=dtype0)
        cv = tk.StringVar(value=str(src.get("count") or 1))
        pvv = tk.StringVar(value=str(src.get("poll") or 500))

        box = tk.Frame(w, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        box.pack(fill="x", padx=12, pady=(12, 6))

        r1 = tk.Frame(box, bg=PANEL)
        r1.pack(fill="x", padx=8, pady=(8, 5))
        tk.Label(r1, text="名称", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(r1, textvariable=nv, font=SMALL, width=14).pack(side="left", padx=(3, 12))
        tk.Label(r1, text="读取区域", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Combobox(r1, textvariable=av, width=6, font=MONO, state="readonly",
                     values=[k for k, _d in self.S7_AREAS]).pack(side="left", padx=(3, 10))
        db_lbl = tk.Label(r1, text="DB 号", bg=PANEL, fg=SUBTEXT, font=SMALL)
        db_box = ttk.Entry(r1, textvariable=dbv, width=6, font=MONO, justify="center")

        r2 = tk.Frame(box, bg=PANEL)
        r2.pack(fill="x", padx=8, pady=(0, 5))
        tk.Label(r2, text="数据类型", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Combobox(r2, textvariable=tv, width=8, font=MONO, state="readonly",
                     values=[k for k, _d in self.S7_TYPES]).pack(side="left", padx=(3, 10))
        type_tip = _ui_text(r2, "", font=TINY)

        r3 = tk.Frame(box, bg=PANEL)
        r3.pack(fill="x", padx=8, pady=(0, 5))
        addr_lbl = tk.Label(r3, text="起始字节", bg=PANEL, fg=SUBTEXT, font=SMALL)
        addr_lbl.pack(side="left")
        byte_ent = ttk.Entry(r3, textvariable=byv, width=6, font=MONO, justify="center")
        byte_ent.pack(side="left", padx=(3, 10))
        bit_lbl = tk.Label(r3, text="位号(0起)", bg=PANEL, fg=SUBTEXT, font=SMALL)
        bit_box = ttk.Entry(r3, textvariable=biv, width=4, font=MONO, justify="center")
        tk.Label(r3, text="数量", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(r3, textvariable=cv, width=5, font=MONO,
                  justify="center").pack(side="left", padx=(3, 2))
        cnt_tip = _ui_text(r3, "个", font=TINY)
        cnt_tip.pack(side="left", padx=(0, 10))
        tk.Label(r3, text="周期", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(r3, textvariable=pvv, width=6, font=MONO,
                  justify="center").pack(side="left", padx=(3, 2))
        _ui_text(r3, "ms", font=TINY).pack(side="left")

        r4 = tk.Frame(box, bg=PANEL)
        r4.pack(fill="x", padx=8, pady=(0, 8))
        pv_lbl = _ui_text(r4, "", font=TINY)
        pv_lbl.pack(anchor="w")

        def cur_vals():
            """当前表单值 → (area, db, byte, bit, dtype)；解析失败返回 None"""
            area = av.get().strip().upper() or "DB"
            dtype = tv.get().strip().upper() or "WORD"
            try:
                db = int(float(dbv.get() or 1))
                byte = int(float(byv.get() or 0))
                bit = int(float(biv.get() or 0))
            except Exception:
                return None
            return area, db, byte, bit, dtype

        def sync_ui(*_a):
            area = av.get().strip().upper() or "DB"
            dtype = tv.get().strip().upper() or "WORD"
            is_db = (area == "DB")
            if is_db:
                if not db_lbl.winfo_manager():
                    db_lbl.pack(side="left")
                if not db_box.winfo_manager():
                    db_box.pack(side="left", padx=(3, 10))
            else:
                db_lbl.pack_forget()
                db_box.pack_forget()
            if dtype == "BIT":
                bit_lbl.pack(side="left", after=byte_ent)
                bit_box.pack(side="left", after=bit_lbl, padx=(3, 10))
                cnt_tip.configure(text="个（位数，1–512）")
            else:
                bit_lbl.pack_forget()
                bit_box.pack_forget()
                cnt_tip.configure(text="个（连续几个，1–64）")
            type_tip.configure(text=self.S7_TYPE_DESC.get(dtype, ""))
            type_tip.pack(side="left")
            v = cur_vals()
            if v is None:
                pv_lbl.configure(text="起始字节 / 位号 / DB 号要填整数")
                return
            a_, d_, b_, bi_, t_ = v
            dev = self._s7_operand_str(a_, d_ if d_ > 0 else 1, b_, bi_, t_)
            if t_ == "BIT":
                extra = "  位号从 0 起：%s 是这一字节的第 %d 个点（位号填 %d）" % (dev, bi_ + 1, bi_)
            else:
                extra = ""
            pv_lbl.configure(text="软元件：%s（读 %s 个%s）%s" % (
                dev, cv.get().strip() or "1",
                "点" if t_ == "BIT" else "（%s）" % t_, extra))
            try:
                fit(); w.after_idle(fit)
            except Exception:
                pass

        def fit():
            """切到 BIT 会多出「位号(0起)」+ 那行提示，窗不够宽就自己长宽，别把「周期」框挤出窗外"""
            try:
                if not w.winfo_exists():
                    return
                w.update_idletasks()          # 先把这轮 pack 算完，再量宽度，不然量到的是旧尺寸
                need = min(max(540, w.winfo_reqwidth() + 26),
                           max(420, w.winfo_screenwidth() - 80))
                if need > w.winfo_width():
                    w.geometry("%dx%d" % (need, max(220, w.winfo_height())))
            except Exception:
                pass

        for _var in (av, tv, dbv, byv, biv, cv, pvv):
            _var.trace_add("write", sync_ui)
        sync_ui()
        try:
            fit(); w.after_idle(fit)
        except Exception:
            pass

        br = tk.Frame(w, bg=BG)
        br.pack(fill="x", padx=12, pady=(0, 10))
        tip = tk.Label(w, text="", bg=BG, fg=ERR, font=TINY)
        tip.pack(fill="x", padx=14)

        def ok():
            area = av.get().strip().upper()
            dtype = tv.get().strip().upper()
            if area not in ("DB", "M", "I", "Q"):
                tip.configure(text="读取区域只能选 DB / M / I / Q")
                return
            if dtype not in self.S7_TYPE_DESC:
                tip.configure(text="数据类型只能选 WORD / INT / DWORD / DINT / REAL / BYTE / BIT")
                return
            try:
                db = int(float(dbv.get() or 1))
            except Exception:
                db = 0
            if area == "DB" and not (1 <= db <= 65535):
                tip.configure(text="DB 号要填 1–65535 的整数（如 DB1 就填 1）")
                return
            try:
                byte = int(float(byv.get() or 0))
                if byte < 0 or byte > 65535:
                    raise ValueError
            except Exception:
                tip.configure(text="起始字节要填 0–65535 的整数（DBW0 就填 0，DBW2 就填 2）")
                return
            bit = 0
            if dtype == "BIT":
                try:
                    bit = int(float(biv.get() or 0))
                    if bit < 0 or bit > 7:
                        raise ValueError
                except Exception:
                    tip.configure(text="位号要填 0–7 的整数，从 0 起：第 1 个点 I0.0 / M0.0 填 0，I0.1 / M0.1 填 1")
                    return
            try:
                cnt = int(float(cv.get() or 1))
                if cnt < 1 or cnt > 512:
                    raise ValueError
            except Exception:
                tip.configure(text="数量要填 1–512 的整数")
                return
            if dtype != "BIT" and cnt > 64:
                tip.configure(text="%s 一个点占 %d 字节，一次最多读 64 个" % (
                    dtype, {"BYTE": 1}.get(dtype, 4 if dtype in ("DWORD", "DINT", "REAL") else 2)))
                return
            try:
                poll = max(50, int(float(pvv.get() or 500)))
            except Exception:
                tip.configure(text="周期要填数字（毫秒，50 起）")
                return
            name = nv.get().strip() or (auto_name() if callable(auto_name) else "项")
            dev = self._s7_operand_str(area, db if area == "DB" else 0, byte, bit, dtype)
            new = {"name": name, "dev": dev, "addr": "", "count": cnt,
                   "poll": poll, "dtype": dtype}
            on_ok(new)
            w.destroy()

        ttk.Button(br, text="保存", width=8, style="Accent.TButton",
                   command=ok).pack(side="right")
        ttk.Button(br, text="取消", width=8, command=w.destroy).pack(side="right", padx=(0, 8))
        w.bind("<Return>", lambda e: ok())
        w.update_idletasks()
        w.geometry("%dx%d" % (max(540, w.winfo_reqwidth() + 26),
                              max(220, w.winfo_reqheight())))
        try:
            w.geometry("+%d+%d" % (max(0, parent.winfo_rootx() + 60),
                                   max(0, parent.winfo_rooty() + 80)))
        except Exception:
            pass
        w.deiconify()
        try:
            w.lift()
        except Exception:
            pass
        return w

    IND_ITEM_KIND = {"s7": "s7", "mc3e": "mc", "mc4e": "mc", "mc1e": "mc",
                     "ua": "ua"}
    # PLC协议（MC 3E/4E/1E）读取项可选的软元件：跟串口 FX / Q-L 那两张表分开，别互相压
    IND_MC_DEVS = ("D", "W", "R", "ZR", "SD", "TN", "CN", "M", "X", "Y", "B", "F", "SM")
    IND_MC_BIT = ("M", "X", "Y", "B", "F", "SM")
    FUNC_LABELS = {"3": "03 保持寄存器 4xxxx",
                   "4": "04 输入寄存器 3xxxx",
                   "1": "01 线圈 0xxxx",
                   "2": "02 离散输入 1xxxx"}

    @staticmethod
    def _ind_item_func(it, par=None):
        """这一条 Modbus 设备用哪个功能码：项里写的优先，没有就用连接参数里的（3/4/1/2）"""
        fn = str((it or {}).get("func") or "").strip()
        if not fn:
            fn = str((par or {}).get("func") or "3").strip() or "3"
        try:
            n = int(float(fn))
        except Exception:
            n = 3
        return n if n in (1, 2, 3, 4) else 3

    @staticmethod
    def _ind_mb_addr(a):
        """Modbus 起始地址：0 基数；填 40001 / 30001 / 10001 这种 4xxxx 写法自动换算"""
        try:
            n = int(float(str(a if a is not None else 0).strip() or 0))
        except Exception:
            return 0
        if 30001 <= n <= 39999:
            return n - 30001
        if 10001 <= n <= 19999:
            return n - 10001
        if n >= 40001:
            return n - 40001
        return max(0, n)

    @classmethod
    def _ind_item_norm(cls, proto, it, par=None):
        """任意写法的读取项 → 存盘用的规整一条（各协议字段各自补齐，老配置照样能读）"""
        it = dict(it or {})
        kd = cls.IND_ITEM_KIND.get(proto, "mb")
        if kd == "s7":
            return cls._s7_item_norm(it, par)
        nm = str(it.get("name") or "项")
        try:
            cnt = max(1, int(float(it.get("count") or 1)))
        except Exception:
            cnt = 1
        try:
            pol = max(50, int(float(it.get("poll") or 500)))
        except Exception:
            pol = 500
        if kd == "mc":
            dev = str(it.get("dev") or "D").strip().upper() or "D"
            try:
                addr = str(max(0, int(float(it.get("addr") or 0))))
            except Exception:
                addr = "0"
            return {"name": nm, "dev": dev, "addr": addr, "count": cnt, "poll": pol}
        if kd == "ua":
            return {"name": nm, "dev": str(it.get("dev") or "").strip(), "addr": "",
                    "count": 1, "poll": pol}
        try:
            addr = str(max(0, int(float(it.get("addr") or 0))))
        except Exception:
            addr = "0"
        return {"name": nm, "dev": "", "addr": addr, "count": cnt, "poll": pol,
                "func": str(cls._ind_item_func(it, par))}

    def _ind_item_win(self, proto, parent, cur, on_ok, par=None, auto_name=None, default=None,
                      dev=None):
        """读取项弹窗（三菱 MC / Modbus 类 / OPC UA 各一套字段，跟 S7 那个一个套路：
        填好点「保存」才进表，不再按行敲文本）"""
        kd = self.IND_ITEM_KIND.get(proto, "mb")
        if kd == "s7":
            dflt = default or {"name": "", "dev": self._s7_operand_str("DB", 1, 0, 0, "WORD"),
                               "count": 1, "poll": 500, "dtype": "WORD"}
            return self._s7_item_win(parent, cur, on_ok, auto_name=auto_name, default=dflt)
        is_edit = bool(cur)
        src = dict(cur or default or {})
        par = par or {}
        w = tk.Toplevel(self.root)
        w.withdraw()            # 先藏：_style_toplevel 里要刷一次，露着会在默认位置闪个空白小窗
        self._style_toplevel(w)
        titles = {"mc": "三菱 MC 读取项", "mb": "Modbus 读取项", "ua": "OPC UA 读取项"}
        w.title(("%s（修改）" if is_edit else "%s（添加）") % titles[kd])
        w.configure(bg=BG)
        w.transient(parent)

        nv = tk.StringVar(value=str(src.get("name") or ""))
        cv = tk.StringVar(value=str(src.get("count") or 1))
        pvv = tk.StringVar(value=str(src.get("poll") or 500))
        av = tk.StringVar(value=str(src.get("addr") or 0))
        dv = tk.StringVar(value=str(src.get("dev") or "D").strip().upper() or "D")
        if dv.get() not in self.IND_MC_DEVS:
            dv.set("D")
        nidv = tk.StringVar(value=str(src.get("dev") or ""))
        fv = tk.StringVar(value=self.FUNC_LABELS[str(self._ind_item_func(src, par))])

        box = tk.Frame(w, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        box.pack(fill="x", padx=12, pady=(12, 6))

        r1 = tk.Frame(box, bg=PANEL)
        r1.pack(fill="x", padx=8, pady=(8, 5))
        tk.Label(r1, text="名称", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(r1, textvariable=nv, font=SMALL, width=16).pack(side="left", padx=(3, 10))
        if kd == "mc":
            tk.Label(r1, text="软元件", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Combobox(r1, textvariable=dv, width=6, font=MONO, state="readonly",
                         values=list(self.IND_MC_DEVS)).pack(side="left", padx=(3, 10))
        elif kd == "mb":
            tk.Label(r1, text="功能码", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Combobox(r1, textvariable=fv, width=22, font=MONO, state="readonly",
                         values=[self.FUNC_LABELS[k] for k in ("3", "4", "1", "2")]
                         ).pack(side="left", padx=(3, 10))
        else:
            tk.Label(r1, text="NodeId", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(r1, textvariable=nidv, font=MONO, width=42).pack(side="left", padx=(3, 10))
            ttk.Button(r1, text="浏览", width=7,
                       command=lambda: self._ua_browse_win(w, dev, par, nidv)).pack(side="left")

        r2 = tk.Frame(box, bg=PANEL)
        r2.pack(fill="x", padx=8, pady=(0, 5))
        cnt_tip = _ui_text(r2, "个", font=TINY)
        if kd != "ua":
            tk.Label(r2, text="起始地址", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(r2, textvariable=av, width=8, font=MONO,
                      justify="center").pack(side="left", padx=(3, 10))
            tk.Label(r2, text="数量", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
            ttk.Entry(r2, textvariable=cv, width=6, font=MONO,
                      justify="center").pack(side="left", padx=(3, 2))
            cnt_tip.pack(side="left", padx=(0, 12))
        tk.Label(r2, text="周期", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="left")
        ttk.Entry(r2, textvariable=pvv, width=6, font=MONO,
                  justify="center").pack(side="left", padx=(3, 2))
        _ui_text(r2, "ms", font=TINY).pack(side="left")

        pv_lbl = _ui_text(box, "", font=TINY, justify="left", wraplength=_dp(580))
        pv_lbl.pack(anchor="w", padx=8, pady=(0, 8))

        def fit():
            try:
                if not w.winfo_exists():
                    return
                w.update_idletasks()          # 同上：先算完布局再量，按真实需要的宽度长窗
                need = min(max(560, w.winfo_reqwidth() + 26),
                           max(420, w.winfo_screenwidth() - 80))
                if need > w.winfo_width():
                    w.geometry("%dx%d" % (need, max(200, w.winfo_height())))
            except Exception:
                pass

        def sync_ui(*_a):
            if kd == "mc":
                d_ = dv.get().strip().upper() or "D"
                is_bit = d_ in self.IND_MC_BIT
                cnt_tip.configure(text="个（点，1–7168）" if is_bit else "个（寄存器，1–960）")
                try:
                    a_ = int(float(av.get() or 0))
                    n_ = max(1, int(float(cv.get() or 1)))
                except Exception:
                    pv_lbl.configure(text="起始地址 / 数量要填整数：D100 的地址填 100，M0 填 0")
                    return
                if is_bit:
                    txt = "%s%d 起 %d 个点（位）" % (d_, a_, n_)
                else:
                    txt = "%s%d 起 %d 个寄存器（%d 字节）" % (d_, a_, n_, n_ * 2)
                pv_lbl.configure(text="软元件：%s" % txt)
            elif kd == "mb":
                fn = self._ind_item_func({"func": fv.get().split(" ")[0]}, par)
                cnt_tip.configure(text="个（%s，1–%d）" % (
                    "点" if fn in (1, 2) else "寄存器", 2000 if fn in (1, 2) else 125))
                try:
                    a_ = int(float(av.get() or 0))
                    n_ = max(1, int(float(cv.get() or 1)))
                except Exception:
                    pv_lbl.configure(text="起始地址 / 数量要填整数（地址 0 基数，填 40001 这种也行）")
                    return
                real = self._ind_mb_addr(a_)
                extra = ("　地址 %d → 实际发 %d（4xxxx 写法自动换算）" % (a_, real)
                         if real != a_ else "")
                pv_lbl.configure(text="功能码 %d：从 %d 起读 %d 个%s%s" % (
                    fn, real, n_, "点" if fn in (1, 2) else "寄存器", extra))
            else:
                nid = nidv.get().strip()
                pv_lbl.configure(text=("读节点：%s" % nid) if nid
                                 else "NodeId 要填，例：ns=2;s=Machine.Speed")
            try:
                fit(); w.after_idle(fit)
            except Exception:
                pass

        for _v in (nv, cv, pvv, av, dv, nidv, fv):
            _v.trace_add("write", sync_ui)
        sync_ui()
        try:
            fit(); w.after_idle(fit)
        except Exception:
            pass

        br = tk.Frame(w, bg=BG)
        br.pack(fill="x", padx=12, pady=(0, 8))
        tip = tk.Label(w, text="", bg=BG, fg=ERR, font=TINY, justify="left", wraplength=_dp(560))
        tip.pack(fill="x", padx=14)

        def ok():
            try:
                poll = max(50, int(float(pvv.get() or 500)))
            except Exception:
                tip.configure(text="周期要填数字（毫秒，50 起）")
                return
            name = nv.get().strip() or (auto_name() if callable(auto_name) else "项")
            if kd == "ua":
                nid = nidv.get().strip()
                if not nid:
                    tip.configure(text="NodeId 要填，例：ns=2;s=Machine.Speed")
                    return
                on_ok({"name": name, "dev": nid, "addr": "", "count": 1, "poll": poll})
                w.destroy()
                return
            try:
                addr = int(float(av.get() or 0))
                if addr < 0 or addr > 16777215:
                    raise ValueError
            except Exception:
                tip.configure(text="起始地址要填 0 以上的整数（D100 填 100，M0 填 0）")
                return
            try:
                cnt = int(float(cv.get() or 1))
            except Exception:
                cnt = 0
            if kd == "mc":
                d_ = dv.get().strip().upper() or "D"
                is_bit = d_ in self.IND_MC_BIT
                lim = 7168 if is_bit else 960
                if not (1 <= cnt <= lim):
                    tip.configure(text="数量要填 1–%d 的整数（%s 一帧最多读这么多%s）" % (
                        lim, d_, "点" if is_bit else "个寄存器"))
                    return
                on_ok({"name": name, "dev": d_, "addr": str(addr),
                       "count": cnt, "poll": poll})
                w.destroy()
                return
            fn = self._ind_item_func({"func": fv.get().split(" ")[0]}, par)
            lim = 2000 if fn in (1, 2) else 125
            if not (1 <= cnt <= lim):
                tip.configure(text="数量要填 1–%d 的整数（功能码 %d 一帧最多读这么多）" % (lim, fn))
                return
            on_ok({"name": name, "dev": "", "addr": str(addr),
                   "count": cnt, "poll": poll, "func": str(fn)})
            w.destroy()

        ttk.Button(br, text="保存", width=8, style="Accent.TButton",
                   command=ok).pack(side="right")
        ttk.Button(br, text="取消", width=8, command=w.destroy).pack(side="right", padx=(0, 8))
        w.bind("<Return>", lambda e: ok())
        w.update_idletasks()
        w.geometry("%dx%d" % (max(560, w.winfo_reqwidth() + 26),
                              max(200, w.winfo_reqheight())))
        try:
            w.geometry("+%d+%d" % (max(0, parent.winfo_rootx() + 80),
                                   max(0, parent.winfo_rooty() + 110)))
        except Exception:
            pass
        w.deiconify()
        try:
            w.lift()
        except Exception:
            pass
        return w

    IND_FIELDS = {
        # S7 只填机架 / 槽位；DB 号、读取区域（DB/M/I/Q）在每条读取项里选，不在这儿重复
        "s7": (("rack", "机架（0）", "0"), ("slot", "槽位（1）", "1")),
        "mc3e": (("net", "网络号（0）", "0"), ("pc", "PC 号（FF）", "FF"),
                 ("io", "目标 IO（03FF）", "03FF"), ("station", "站号（0）", "0"),
                 ("trans", "传输", "自动", ["自动", "TCP", "UDP"])),
        "mc4e": (("net", "网络号（0）", "0"), ("pc", "PC 号（FF）", "FF"),
                 ("io", "目标 IO（03FF）", "03FF"), ("station", "站号（0）", "0"),
                 ("serial", "序列号（1）", "1"),
                 ("trans", "传输", "自动", ["自动", "TCP", "UDP"])),
        "mc1e": (("net", "网络号（0）", "0"), ("pc", "PC 号（FF）", "FF"),
                 ("io", "目标 IO（03FF）", "03FF"), ("station", "站号（0）", "0"),
                 ("trans", "传输", "自动", ["自动", "TCP", "UDP"])),
        "ua": (("user", "用户名", ""), ("pwd", "密码", ""),
               ("url", "端点 URL", "")),
    }
    IND_ITEM_HINT = {
        "s7": "点「添加」选读取区域（DB 数据块 / M 标志位 / I 输入 / Q 输出；选 DB 就填 DB 号）、"
              "数据类型（WORD / INT / DWORD / DINT / REAL / BYTE / BIT）、起始字节和数量"
              "选 BIT 再填位号：位号从 0 起，位号 0 是这个字节的第 1 个点（I0.0 / M0.0 / DB1.DBX0.0 填 0，"
              "I0.1 / M0.1 / DB1.DBX0.1 填 1）。一行一个软元件，M 点和多个 DB 能同一台同时读，类型也能混着来",
        "mc3e": "点「添加」：选软元件（D / W / R / ZR / M / X / Y / B / F / SM / SD / TN / CN）、"
                "填起始地址（软元件号，D100 就填 100）、数量、周期。位软元件（M/X/Y/B/F/SM）按"
                "「点」读，字软元件按「寄存器」读；一条一个软元件，要多段地址就多加几条",
        "mc4e": "点「添加」：选软元件（D / W / R / ZR / M / X / Y / B / F / SM / SD / TN / CN）、"
                "填起始地址（软元件号，D100 就填 100）、数量、周期。位软元件（M/X/Y/B/F/SM）按"
                "「点」读，字软元件按「寄存器」读；一条一个软元件，要多段地址就多加几条",
        "mc1e": "点「添加」：选软元件（D / W / R / ZR / M / X / Y / B / F / SM / SD / TN / CN）、"
                "填起始地址（软元件号，D100 就填 100）、数量、周期。位软元件（M/X/Y/B/F/SM）按"
                "「点」读，字软元件按「寄存器」读；一条一个软元件，要多段地址就多加几条",
        "ua": "点「添加」填 NodeId（例：ns=2;s=Machine.Speed），一条读一个节点；"
              "节点写错只算这一条失败，不影响别的条",
    }

    def _build_ind_card(self, ch="ind"):
        """左栏「PLC协议 / OPC UA · 按 IP 配置」：跟 UDP 的「协议配置」一个样式

        一行一台设备：IP 框 + 端口框 + 「设置」+ 摘要 + 「删除」；
        改动即时写进这一路的设备表（ind_devs / ua_devs）并存盘，不用再点保存。
        """
        cards = getattr(self, "_plc_cards", None)
        if cards is None:
            cards = self._plc_cards = {}
        if (cards.get(ch) or {}).get("frame") is not None:
            return
        ua = ch == "ua"
        card = cards[ch] = {"rows": []}
        dport = 4840 if ua else 102
        dproto = "ua" if ua else ""
        parent = self.frame_ipcfg.master
        f = self._section(parent, "OPC UA · 按 IP 配置" if ua else "PLC协议 · 按 IP 配置",
                          pady=(0, GAP))
        card["frame"] = f
        if ua:
            self.frame_ua = f
        else:
            self.frame_ind = f
        b = f.body
        _say = _ui_text(b, ("一行一个服务端：IP、端口，「设置」配端点 / 账号。"
                            if ua else
                            "一行一台设备：IP、端口，「设置」配协议。"),
                        font=TINY, justify="left",
                        wraplength=max(180, int(getattr(self, "left_w", LEFT_W)) - 2 * PAD - 26))
        _say.pack(anchor="w", pady=(0, 5))

        def _fit_say(_e=None):
            # 左栏宽度是可拖的：按卡片实际宽度重新折行，别按建窗那一刻猜的数
            try:
                _say.configure(wraplength=max(160, b.winfo_width() - 8))
            except Exception:
                pass
        b.bind("<Configure>", _fit_say, add="+")

        box = tk.Frame(b, bg=PANEL2, highlightthickness=1, highlightbackground=BORDER)
        box.pack(fill="x")
        cv = tk.Canvas(box, bg=PANEL2, height=98, highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(box, orient="vertical", command=cv.yview)
        cv.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        cv.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(cv, bg=PANEL2)
        win = cv.create_window((0, 0), window=inner, anchor="nw")

        def sync(_e=None):
            cv.configure(scrollregion=cv.bbox("all"))
            try:
                cv.itemconfigure(win, width=cv.winfo_width())
            except Exception:
                pass
            try:
                want = min(max(46, inner.winfo_reqheight() + 4), 132)
                if int(cv.cget("height")) != want:
                    cv.configure(height=want)
                # 装得下就别画那条滚动条：1 台设备时右边一条黑条很难看
                need_sb = inner.winfo_reqheight() + 4 > 132
                if need_sb and not sb.winfo_ismapped():
                    sb.pack(side="right", fill="y")
                elif not need_sb and sb.winfo_ismapped():
                    sb.pack_forget()
            except Exception:
                pass

        inner.bind("<Configure>", sync)
        cv.bind("<Configure>", sync)
        card["sync"] = sync

        def add_row(dev=None, commit=False):
            d = dict(dev or {})
            fr = tk.Frame(inner, bg=PANEL2)
            fr.pack(fill="x", padx=5, pady=(4, 2))
            iv = tk.StringVar(value=str(d.get("ip") or ""))
            pv = tk.StringVar(value=str(d.get("port") or ""))
            rec = {"frame": fr, "ip": iv, "port": pv,
                   "proto": str(d.get("proto") or dproto),
                   "params": dict(d.get("params") or {}),
                   "items": [dict(x) for x in (d.get("items") or [])], "lab": None}
            ttk.Entry(fr, textvariable=iv, font=MONO, width=IP_COLS).grid(
                row=0, column=0, sticky="w")
            tk.Label(fr, text=":", bg=PANEL2, fg=SUBTEXT, font=TINY).grid(
                row=0, column=1, padx=(3, 3))
            ttk.Entry(fr, textvariable=pv, font=MONO, width=5).grid(row=0, column=2)
            ttk.Button(fr, text="设置", width=5,
                       command=lambda: self._ind_setup_win(rec, ch)).grid(
                row=0, column=3, padx=(5, 0))
            ttk.Button(fr, text="设置", width=5,
                       command=lambda: self._ind_setup_win(rec, ch)).grid(
                row=0, column=3, padx=(5, 0))
            # 删除跟在「设置」后面（行宽 407、内容只占 284，放得下）
            tk.Button(fr, text="删除", font=TINY, bg=PANEL2, fg=SUBTEXT, bd=0,
                      activebackground=BORDER, activeforeground=TEXT, padx=4,
                      cursor="hand2",
                      command=lambda: (card["rows"].remove(rec), fr.destroy(), sync(),
                                       self._ind_commit(ch))).grid(row=0, column=4, padx=(6, 0))
            lab = tk.Label(fr, text=self._plc_row_label(rec, ch),
                           bg=PANEL2, fg=SUBTEXT, font=TINY, anchor="w")
            lab.grid(row=1, column=0, columnspan=5, sticky="w", pady=(1, 0))
            rec["lab"] = lab
            fr.columnconfigure(0, weight=0)   # IP 框固定 15 字（装得下 255.255.255.255），不再吃满整行
            fr.columnconfigure(5, weight=1)   # 富余宽度留给最右边那列空地，控件都跟在 IP 框后面
            for _e in fr.winfo_children():
                if _e.winfo_class() in ("TEntry", "Entry"):
                    _e.bind("<FocusOut>", lambda _x: self._ind_commit(ch))
                    _e.bind("<Return>", lambda _x: self._ind_commit(ch))
            card["rows"].append(rec)
            if commit:
                self._ind_commit(ch)
            return rec

        for d in self._ind_all(ch):
            add_row(d)
        if not card["rows"]:
            add_row({"ip": "", "port": dport, "proto": dproto})
        card["add"] = add_row

        tb = tk.Frame(b, bg=PANEL)
        tb.pack(fill="x", pady=(5, 0))
        ttk.Button(tb, text="添加一行", width=9,
                   command=lambda: (add_row({"ip": "", "port": dport, "proto": dproto}),
                                    sync())).pack(side="left")
        hint = tk.Label(tb, text="", bg=PANEL, fg=SUBTEXT, font=TINY)
        hint.pack(side="left", padx=(8, 0))
        card["hint"] = hint
        if not ua:
            self.ind_hint = hint
        self._ind_refresh(ch)
        self.root.after(60, sync)

    def _ind_refresh(self, ch="ind"):
        """把这一路的设备表重新铺进左栏卡片"""
        card = self._plc_card(ch)
        add = card.get("add")
        if add is None:
            return
        for rec in list(card.get("rows") or []):
            try:
                rec["frame"].destroy()
            except Exception:
                pass
        card["rows"] = []
        for d in self._ind_all(ch):
            add(d)
        if not card["rows"]:
            add({"ip": "", "port": (4840 if ch == "ua" else 102),
                 "proto": ("ua" if ch == "ua" else "")})
        try:
            (card.get("sync") or (lambda: None))()
        except Exception:
            pass
        self._ind_refresh_hint(ch)

    def _ind_refresh_hint(self, ch="ind"):
        card = self._plc_card(ch)
        lab = card.get("hint")
        if lab is None:
            return
        rows = card.get("rows") or []
        n = len([1 for r in rows if r["ip"].get().strip()])
        ready = len([1 for r in rows if r["ip"].get().strip() and r["items"]])
        if not n:
            lab.configure(text=("还没有服务端：点「添加一行」填 IP" if ch == "ua"
                                else "还没有设备：点「添加一行」填 IP"), fg=WARN)
        elif not ready:
            lab.configure(text=("%d 台，都还没 NodeId：点「设置」加一条" if ch == "ua"
                                else "%d 台设备，都还没地址表：点「设置」填一条") % n, fg=WARN)
        else:
            lab.configure(text="%d 台设备，%d 台有读取表" % (n, ready), fg=SUBTEXT)

    def _ind_commit(self, ch="ind"):
        """卡片 → 设备表：空 IP 丢掉，别的原样写回，存盘 + 刷新提示"""
        card = self._plc_card(ch)
        out, seen = [], set()
        for rec in (card.get("rows") or []):
            ip = rec["ip"].get().strip()
            if not ip or ip in seen:
                continue
            seen.add(ip)
            try:
                port = int(float(rec["port"].get().strip() or 0))
            except Exception:
                port = 0
            if not port:
                port = self.IND_PROTO_PORT.get(rec["proto"], 4840 if ch == "ua" else 102)
            out.append({"ip": ip, "port": port,
                        "proto": rec["proto"] or ("ua" if ch == "ua" else ""),
                        "params": dict(rec["params"] or {}),
                        "items": [dict(x) for x in (rec["items"] or [])], "on": True})
        setattr(self, "ind_devs" if ch == "ind" else "ua_devs", out)
        self._ind_refresh_hint(ch)
        self._save_config()
        # 设备删了 / IP 改了：它的旧行别留在解析结果里
        rows = self._plc_g(ch, "rows")
        if rows:
            keys = set("%s:%s" % (dv["ip"], dv["port"]) for dv in out)
            keep = {k: v for k, v in rows.items() if k in keys}
            if len(keep) != len(rows):
                self._plc_s(ch, "rows", keep)
                try:
                    m_names, m_units, m_titles, m_vals = self._ind_rows_merged(ch)
                    self._set_chan_items(ch, m_names, m_units, m_titles)
                    if m_names:
                        self._apply_values(ch, m_vals)
                except Exception:
                    pass
        # 轮询中转的时候改了配置（换协议 / 改参数 / 改地址表）：不用手动停，立刻按新配置重连
        try:
            self._ind_resync(ch)
        except Exception:
            pass

    def _ind_del(self, i, ch="ind"):
        """（兼容老调用）删第 i 台设备"""
        card = self._plc_card(ch)
        rows = card.get("rows") or []
        if 0 <= i < len(rows):
            rows[i]["frame"].destroy()
            rows.pop(i)
            try:
                (card.get("sync") or (lambda: None))()
            except Exception:
                pass
            self._ind_commit(ch)

    def _ua_browse_win(self, parent, dev, par, var):
        """OPC UA 浏览节点：连上去把服务端地址空间列成树，选中一个就把 NodeId 填回读取项"""
        import ind_proto as ip
        dev = dev or {}
        par = par or {}
        host = str(dev.get("ip") or "").strip() or "127.0.0.1"
        try:
            port = int(float(dev.get("port") or 4840))
        except Exception:
            port = 4840
        url = par.get("url") or "opc.tcp://%s:%d" % (host, port)
        user = par.get("user") or ""
        pwd = par.get("pwd") or ""

        w = tk.Toplevel(self.root)
        w.withdraw()            # 先藏：_style_toplevel 里要刷一次，露着会在默认位置闪个空白小窗
        self._style_toplevel(w)
        w.title("OPC UA 浏览节点")
        w.configure(bg=BG)
        w.transient(parent)

        st = tk.Label(w, text="正在连接 %s …" % url, bg=BG, fg=SUBTEXT, font=TINY,
                      anchor="w", justify="left", wraplength=_dp(640))
        st.pack(fill="x", padx=14, pady=(12, 6))

        # 底栏先钉住底部，窗口再矮也不会把「取消 / 确定」挤掉
        bar = tk.Frame(w, bg=BG)
        bar.pack(side="bottom", fill="x", padx=12, pady=(6, 12))

        box = tk.Frame(w, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        box.pack(fill="both", expand=True, padx=12, pady=(0, 4))
        tv = ttk.Treeview(box, columns=("nid",), show="tree headings", height=14)
        tv.heading("#0", text="名称")
        tv.heading("nid", text="NodeId")
        tv.column("#0", width=290, anchor="w")
        tv.column("nid", width=330, anchor="w")
        sb = ttk.Scrollbar(box, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tv.pack(side="left", fill="both", expand=True)

        alive = {"v": True}
        iid_of = {}

        def add_row(path, name, nid):
            # path 是父节点路径（顶层为空元组），自己的路径 = 父路径 + 名字
            pid = iid_of.get(tuple(path), "")
            iid = "n%d" % len(iid_of)
            try:
                tv.insert(pid, "end", iid=iid, text=name, values=(nid,))
            except Exception:
                return
            iid_of[tuple(path) + (name,)] = iid

        def close():
            alive["v"] = False
            try:
                w.destroy()
            except Exception:
                pass

        def take(_e=None):
            sel = tv.selection()
            if not sel:
                return
            vals = tv.item(sel[0], "values")
            if vals:
                var.set(str(vals[0]))
                close()

        ttk.Button(bar, text="取消", width=8, command=close).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="确定（用选中的）", width=16,
                   command=take).pack(side="right")
        _ui_text(bar, "双击一行也能直接填。节点多时最多列 2500 个。", font=TINY).pack(side="left")

        tv.bind("<Double-1>", take)
        tv.bind("<Return>", take)

        q = queue.Queue()

        def work():
            cli = None
            try:
                Client = ip._ua_client()
                cli = Client(url, timeout=5.0)
                if user:
                    try:
                        cli.set_user(user)
                        cli.set_password(pwd)
                    except Exception:
                        pass
                cli.connect()
                q.put(("status", "已连上，正在列节点…"))
                n = [0]

                def walk(node, path, depth):
                    if n[0] >= 2500 or depth > 5:
                        return
                    try:
                        kids = node.get_children()
                    except Exception:
                        return
                    for ch in kids:
                        if n[0] >= 2500:
                            return
                        try:
                            bn = ch.read_browse_name()
                            nid = ch.nodeid.to_string()
                        except Exception:
                            continue
                        nm = str(getattr(bn, "Name", "") or "")
                        if depth == 0 and nm in ("Server", "Aliases"):
                            continue            # 标准服务器那两棵大树没必要列（几百个诊断节点）
                        q.put(("row", (tuple(path), nm, nid)))
                        n[0] += 1
                        walk(ch, path + [nm], depth + 1)

                walk(cli.nodes.objects, [], 0)
                q.put(("done", n[0]))
            except Exception as e:
                q.put(("error", self._ind_err_text(e)))
            finally:
                try:
                    if cli is not None:
                        cli.disconnect()
                except Exception:
                    pass

        def pump():
            if not alive["v"] or not w.winfo_exists():
                return
            try:
                while True:
                    kind, payload = q.get_nowait()
                    if kind == "row":
                        add_row(payload[0], payload[1], payload[2])
                    elif kind == "status":
                        st.configure(text=str(payload), fg=SUBTEXT)
                    elif kind == "done":
                        st.configure(text="%s · 共 %d 个节点：点一行再按「确定」，或双击直接填"
                                      % (url, payload), fg=SUBTEXT)
                    elif kind == "error":
                        st.configure(text="连不上 %s：%s" % (url, payload), fg=WARN)
            except queue.Empty:
                pass
            w.after(80, pump)

        threading.Thread(target=work, daemon=True).start()
        w.after(80, pump)

        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        w.geometry("%dx%d" % (min(700, sw - 80), min(560, sh - 120)))
        w.deiconify()
        w.after(60, lambda: w.focus_force())

    def _ind_setup_win(self, rec, ch="ind"):
        """一台设备的「PLC协议 / OPC UA 设置」窗：协议 + 连接参数 + 读取表，样式同 UDP 的 IP 设置窗

        ch="ind"：上面的协议表任选一种；ch="ua"：这一页固定 OPC UA，不摆协议表。
        """
        ua = ch == "ua"
        dev = {"ip": rec["ip"].get().strip(), "proto": rec["proto"] or ("ua" if ua else "s7"),
               "params": dict(rec["params"] or {}),
               "items": [dict(x) for x in (rec["items"] or [])]}
        try:
            dev["port"] = int(float(rec["port"].get().strip() or 0)) or \
                self.IND_PROTO_PORT.get(dev["proto"], 102)
        except Exception:
            dev["port"] = self.IND_PROTO_PORT.get(dev["proto"], 102)
        # 每种协议各自记一份参数 / 读取项，来回切不丢；读取项一律按「添加」弹窗填
        par_bank = {dev["proto"]: dict(dev["params"])}
        items_bank = {dev["proto"]: [self._ind_item_norm(dev["proto"], x, dev["params"])
                                     for x in dev["items"]]}

        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        top.title(("OPC UA 设置 · %s" if ua else "PLC协议设置 · %s") % (dev["ip"] or "新设备"))
        top.configure(bg=BG)
        top.transient(self.root)
        top.geometry("%dx%d" % (_dp(720), _dp(800)))
        top.minsize(_dp(640), _dp(400))
        # 底栏先占住底部：屏幕矮 / 内容多的时候，「保存 / 取消」也不会被挤出窗口
        bar = tk.Frame(top, bg=BG)
        bar.pack(side="bottom", fill="x", padx=12, pady=(4, 10))

        tk.Label(top, bg=BG, fg=SUBTEXT, font=SMALL, justify="left", wraplength=_dp(660),
                 text=("填服务端的端点 / 账号，再点「添加」逐个加 NodeId；"
                       "这些设置只对这台服务端生效。" if ua else
                       "这台设备用哪一种解析协议（点下面表格里的行选一种），"
                       "再填它的连接参数与读取表；这些设置只对这台设备生效。")
                 ).pack(fill="x", padx=12, pady=(10, 4))

        # ---- 解析协议（一行一种；OPC UA 页固定一种，不摆这个表）----
        pv = None
        ck = tk.Frame(top, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        ck.pack(fill="x", padx=12, pady=(0, 8))
        if not ua:
            pv = ttk.Treeview(ck, columns=("on", "name", "tip"), show="headings",
                              height=4, selectmode="browse")
            pv.heading("on", text="勾选", anchor="center")
            pv.heading("name", text="解析协议（点一行选中）", anchor="w")
            pv.heading("tip", text="默认端口 / 说明", anchor="w")
            pv.column("on", width=54, anchor="center", stretch=False)
            pv.column("name", width=210, anchor="w", stretch=False)
            pv.column("tip", width=330, anchor="w")
            psv = ttk.Scrollbar(ck, orient="vertical", command=pv.yview)
            pv.configure(yscrollcommand=psv.set)
            pv.pack(side="left", fill="x", expand=True, padx=(8, 2), pady=6)
            psv.pack(side="left", fill="y", pady=6)
            _ui_text(ck, "以后加协议\n只加一行", font=TINY, justify="left").pack(
                side="right", padx=(4, 8))
            for key, name, port, tip in self.IND_PROTOS:
                pv.insert("", "end", iid=key, values=("☐", name, "%d · %s" % (port, tip)))
        else:
            _ui_text(ck, "解析协议：OPC UA（这一页固定跑 OPC UA，不用再选）",
                     fg=ACCENT, font=SMALL).pack(anchor="w", padx=10, pady=8)

        def paint_protos():
            if pv is None:
                return
            for key, _n, _p, _t in self.IND_PROTOS:
                pv.item(key, values=("☑" if key == dev["proto"] else "☐",
                                     self.IND_PROTO_NAME.get(key, key),
                                     "%d · %s" % (self.IND_PROTO_PORT.get(key, 0),
                                                  dict((k, t) for k, _x, _pp, t in self.IND_PROTOS)[key])))
        paint_protos()

        # ---- 连接参数 ----
        grp_conn = self._ui_group(top, "连接参数（只对这台设备生效）")
        cf = tk.Frame(top, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        cf.pack(fill="x", padx=12, pady=(0, 8))
        v_ip = tk.StringVar(value=dev["ip"])
        v_port = tk.StringVar(value=str(dev["port"]))
        par_vars = {}
        conn_name = tk.Label(cf, text="当前协议：%s" % self.IND_PROTO_NAME.get(dev["proto"], "未选"),
                             bg=PANEL, fg=ACCENT, font=SMALL, anchor="w")
        conn_name.pack(fill="x", padx=8, pady=(8, 2))
        conn = tk.Frame(cf, bg=PANEL)
        conn.pack(fill="x", padx=8, pady=(0, 6))
        _ui_text(cf, ("端点 / 账号 / IP 端口只对这台服务端生效。" if ua else
                      "换协议只换下面这块参数，IP / 端口一直保留。"),
                 font=TINY, justify="left",
                 wraplength=_dp(660)).pack(anchor="w", padx=8, pady=(0, 6))

        def read_conn():
            """把当前显示的参数收回 dev['params']（切协议 / 保存前都先收一次）"""
            dev["ip"] = v_ip.get().strip()
            try:
                dev["port"] = int(float(v_port.get().strip() or 0)) or \
                    self.IND_PROTO_PORT.get(dev["proto"], 102)
            except Exception:
                dev["port"] = self.IND_PROTO_PORT.get(dev["proto"], 102)
            if par_vars:
                dev["params"] = {k: v.get().strip() for k, v in par_vars.items()}
                par_bank[dev["proto"]] = dict(dev["params"])

        def build_conn():
            for w in conn.winfo_children():
                w.destroy()
            par_vars.clear()
            cur = par_bank.get(dev["proto"], {})
            rows = [("IP / 主机", v_ip, None), ("端口", v_port, None)]
            for spec in self.IND_FIELDS.get(dev["proto"], ()):
                key, label, dv = spec[0], spec[1], spec[2]
                opts = list(spec[3]) if len(spec) > 3 else None
                var = tk.StringVar(value=str(cur.get(key, dv)))
                par_vars[key] = var
                rows.append((label, var, opts))
            # 两列并排：几行参数只占一半高度，屏幕矮也放得下
            for i, (label, var, opts) in enumerate(rows):
                r, c = divmod(i, 2)
                tk.Label(conn, text=label, bg=PANEL, fg=SUBTEXT, font=SMALL).grid(
                    row=r, column=c * 3, sticky="w", pady=2)
                if opts:                 # 固定几选一的用下拉，省得手打错（传输 TCP/UDP）
                    ttk.Combobox(conn, textvariable=var, values=opts, state="readonly",
                                 width=18, font=SMALL).grid(
                        row=r, column=c * 3 + 1, sticky="w", padx=(6, 16), pady=2)
                    continue
                ttk.Entry(conn, textvariable=var, font=MONO,
                           width=(IP_COLS if label == "IP / 主机" else 20)).grid(
                    row=r, column=c * 3 + 1, sticky="w", padx=(6, 16), pady=2)
            if dev["proto"] == "ua":
                _ui_text(conn, "端点 URL 留空 = opc.tcp://<主机>:4840", font=TINY).grid(
                    row=(len(rows) + 1) // 2, column=0, columnspan=4, sticky="w", pady=(2, 0))
            conn_name.configure(text="当前协议：%s" % self.IND_PROTO_NAME.get(dev["proto"], "未选"))

        # ---- 读取表（所有协议都用「添加」弹窗，不再按行敲文本）----
        grp_addr = self._ui_group(top, "读取表（点「添加」逐个加读取项）")
        af = tk.Frame(top, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        af.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        addr_hint = _ui_text(af, self.IND_ITEM_HINT.get(dev["proto"], ""), font=TINY,
                             justify="left", wraplength=_dp(650))
        addr_hint.pack(anchor="w", padx=8, pady=(6, 4))

        def _hint_wrap(e, w=addr_hint):
            # 按外框实际宽度折行，免得末尾孤零零掉一个标点
            n = max(220, e.width - 20)
            try:
                if abs(int(w.cget("wraplength") or 0) - n) > 3:
                    w.configure(wraplength=n)
            except Exception:
                pass
        af.bind("<Configure>", _hint_wrap)

        _COLS = {
            "s7": (("name", "名称", 118, "w"), ("area", "读取区域", 70, "center"),
                   ("addr", "地址", 118, "w"), ("dtype", "类型", 68, "center"),
                   ("count", "数量", 46, "center"), ("poll", "周期ms", 64, "center")),
            "mc": (("name", "名称", 132, "w"), ("dev", "软元件", 72, "center"),
                   ("addr", "起始地址", 88, "center"), ("count", "数量", 54, "center"),
                   ("poll", "周期ms", 64, "center")),
            "mb": (("name", "名称", 132, "w"), ("func", "功能码", 72, "center"),
                   ("addr", "起始地址", 96, "center"), ("count", "数量", 54, "center"),
                   ("poll", "周期ms", 64, "center")),
            "ua": (("name", "名称", 130, "w"), ("dev", "NodeId", 330, "w"),
                   ("poll", "周期ms", 64, "center")),
        }
        # 按钮条先占住读取表底部：窗口再矮、高 DPI 再挤，「添加/修改/删除」也不会被表格挤没
        ibar = tk.Frame(af, bg=PANEL)
        ibar.pack(side="bottom", fill="x", padx=8, pady=(0, 8))
        _ui_text(ibar, "双击一行也能改", font=TINY).pack(side="right")
        wrap = tk.Frame(af, bg=PANEL)
        wrap.pack(fill="both", expand=True, padx=8, pady=(0, 4))
        tree = ttk.Treeview(wrap, columns=("name",), show="headings", height=6,
                            selectmode="browse", style="MB.Treeview")
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        tree.tag_configure("odd", background=ZEBRA)

        def ibank(proto):
            return items_bank.setdefault(proto, [])

        def row_of(it):
            """一条读取项 → 表格里这一行的几格（按当前协议的列摆）"""
            kd = self.IND_ITEM_KIND.get(dev["proto"], "mb")
            nm = str(it.get("name") or "")
            poll = str(it.get("poll") or 500)
            if kd == "s7":
                area, db, start, dtype = self.s7_operand(it, dev["params"])
                area_lbl = ("DB%d" % db) if area == "DB" else area
                dstr = str(it.get("dev") or "")
                addr_lbl = dstr.split(".", 1)[1] if (area == "DB" and "." in dstr) else dstr
                return (nm, area_lbl, addr_lbl, dtype, str(it.get("count") or 1), poll)
            if kd == "mc":
                return (nm, str(it.get("dev") or "D"), str(it.get("addr") or 0),
                        str(it.get("count") or 1), poll)
            if kd == "ua":
                return (nm, str(it.get("dev") or ""), poll)
            return (nm, "0%d" % self._ind_item_func(it, dev["params"]),
                    str(it.get("addr") or 0), str(it.get("count") or 1), poll)

        def refresh(select=None):
            kd = self.IND_ITEM_KIND.get(dev["proto"], "mb")
            cols = _COLS[kd]
            ids = [c[0] for c in cols]
            if list(tree["columns"]) != ids:
                tree["columns"] = ids
                for cid, title, w_, anc in cols:
                    tree.heading(cid, text=title, anchor=anc)
                    tree.column(cid, width=w_, anchor=anc,
                                stretch=(cid == "dev" and kd == "ua"))
            tree.delete(*tree.get_children())
            for i, it in enumerate(ibank(dev["proto"])):
                try:
                    vals = row_of(it)
                except Exception:
                    vals = (str(it.get("name") or ""),) + ("",) * (len(ids) - 1)
                tree.insert("", "end", iid="it_%d" % i, values=vals,
                            tags=("odd",) if i % 2 else ())
            if select is not None and tree.exists("it_%d" % select):
                tree.selection_set("it_%d" % select)
                tree.focus("it_%d" % select)
                tree.see("it_%d" % select)

        def isel():
            sel = tree.selection()
            if not sel:
                return None
            try:
                return int(str(sel[0]).split("_")[1])
            except Exception:
                return None

        def iadd():
            read_conn()
            lst = ibank(dev["proto"])

            def got(item):
                lst.append(item)
                refresh(len(lst) - 1)
            self._ind_item_win(dev["proto"], top, None, got, par=dev["params"],
                               auto_name=lambda: "项 %d" % (len(lst) + 1), dev=dev)

        def iedit(i=None):
            if i is None:
                i = isel()
                if i is None:
                    self._warn_box("先选一行", "先在表里点一行要修改的读取项，再点「修改」。", top)
                    return
            lst = ibank(dev["proto"])
            if not (0 <= i < len(lst)):
                return
            read_conn()

            def got(item):
                lst[i] = item
                refresh(i)
            self._ind_item_win(dev["proto"], top, dict(lst[i]), got, par=dev["params"],
                               auto_name=lambda: "项 %d" % (i + 1), dev=dev)

        def idel(i=None):
            if i is None:
                i = isel()
                if i is None:
                    self._warn_box("先选一行", "先在表里点一行要删除的读取项，再点「删除」。", top)
                    return
            lst = ibank(dev["proto"])
            if 0 <= i < len(lst):
                lst.pop(i)
                refresh(min(i, len(lst) - 1))

        tree.bind("<Double-1>", lambda e: iedit())
        for _t, _cmd in (("添加", iadd), ("修改", iedit), ("删除", idel)):
            ttk.Button(ibar, text=_t, width=6, command=_cmd).pack(side="left", padx=(0, 6))

        def grp_tip(k):
            """分组标题写上当前协议名，一眼知道在配谁"""
            try:
                grp_addr.winfo_children()[0].configure(
                    text="读取表 · %s（点「添加」逐个加）" % self.IND_PROTO_NAME.get(k, k))
            except Exception:
                pass

        def pick_proto(k):
            if k == dev["proto"]:
                return
            read_conn()
            old = dev["proto"]
            dev["proto"] = k
            if not v_port.get().strip() or int(float(v_port.get().strip() or 0)) in (
                    0, self.IND_PROTO_PORT.get(old, 0)):
                v_port.set(str(self.IND_PROTO_PORT.get(k, 0)))
            paint_protos()
            build_conn()
            addr_hint.configure(text=self.IND_ITEM_HINT.get(k, ""))
            ibank(k)
            refresh()
            grp_tip(k)

        def on_pv_click(event):
            if pv is None:
                return "break"
            k = pv.identify_row(event.y)
            if k:
                pv.selection_set(k)
                pick_proto(k)
            return "break"

        if pv is not None:
            pv.bind("<Button-1>", on_pv_click)
            pv.bind("<space>", lambda e: (pick_proto(pv.focus()), "break")[1])
            pv.bind("<Return>", lambda e: (pick_proto(pv.focus()), "break")[1])
        build_conn()
        grp_tip(dev["proto"])
        refresh()

        def save():
            read_conn()
            dev["items"] = [self._ind_item_norm(dev["proto"], x, dev["params"])
                            for x in items_bank.get(dev["proto"], [])]
            rec["ip"].set(dev["ip"])
            rec["port"].set(str(dev["port"]))
            rec["proto"] = dev["proto"]
            rec["params"] = dict(dev["params"])
            rec["items"] = [dict(x) for x in dev["items"]]
            if rec.get("lab") is not None:
                rec["lab"].configure(text=self._plc_row_label(rec, ch))
            self._ind_commit(ch)
            top.destroy()

        ttk.Button(bar, text="保存", width=8, style="Accent.TButton",
                   command=save).pack(side="right")
        ttk.Button(bar, text="取消", width=8, command=top.destroy).pack(
            side="right", padx=(0, 8))
        _ui_text(bar, "点「保存」写回左栏这一行；主窗再改动即时存盘。",
                 font=TINY).pack(side="left")
        top.bind("<Escape>", lambda e: top.destroy())
        top.update_idletasks()
        scr_w, scr_h = top.winfo_screenwidth(), top.winfo_screenheight()
        w = max(640, min(760, scr_w - 80))
        h = min(max(460, top.winfo_reqheight() + 20), max(460, scr_h - 120))
        # 窗不够高就把读取表少露几行，保证连接参数和底栏都看得见
        try:
            tree.configure(height=6 if h >= 780 else (4 if h >= 650 else 3))
            top.update_idletasks()
        except Exception:
            pass
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - w) // 2)
        y = min(max(0, self.root.winfo_rooty() + 28), max(0, scr_h - h - 60))
        top.geometry("%dx%d+%d+%d" % (w, h, max(0, x), max(0, y)))
        self._top_show(top)
        return top

    # ---------- 轮询 ----------
    def _ind_start(self, ch="ind"):
        """把有读取表的设备都连上：每台一条线程（同一台上按读取表逐条读）"""
        ths = self._plc_g(ch, "th", {})
        devs = self._ind_all(ch)
        if not any(self._alive(t) for t in ths.values()):
            self._plc_s(ch, "rows", {})    # 新开一轮：上一轮各设备的行先清掉，免得串台
        flags = self._plc_g(ch, "flags", {})
        cur = self._plc_g(ch, "cur", {})
        n = 0
        for idx, d in enumerate(devs):
            if not d.get("items"):
                continue
            if self._alive(ths.get(idx)):
                continue
            stop = threading.Event()
            flags[idx] = stop
            try:
                cur[idx] = json.loads(json.dumps(dict(d), ensure_ascii=False))
            except Exception:
                cur[idx] = dict(d)
            t = threading.Thread(target=self._ind_loop, args=(dict(d), stop, ch), daemon=True)
            ths[idx] = t
            t.start()
            n += 1
        self._plc_s(ch, "th", ths)
        self._plc_s(ch, "flags", flags)
        self._plc_s(ch, "cur", cur)
        self._update_run_state()
        name = self._chan_title(ch)
        self.stat_left.configure(text=("%s：%d 台设备在轮询" % (name, n)) if n
                                 else ("%s：还没有配置读取表" % name))

    def _ind_stop(self, ch="ind"):
        ths = self._plc_g(ch, "th", {})
        flags = self._plc_g(ch, "flags", {})
        for idx, th in list(ths.items()):
            ev = flags.get(idx)
            if ev is not None:
                ev.set()
            if th is not None and hasattr(th, "join"):
                th.join(timeout=1.0)
        self._plc_s(ch, "th", {})
        self._plc_s(ch, "cur", {})
        self._plc_s(ch, "flags", {})
        self._update_run_state()
        self.stat_left.configure(text="%s 轮询已停止" % self._chan_title(ch))

    def _ind_resync(self, ch="ind"):
        """设备配置改了（点「保存」换协议 / 改参数 / 改读取表、删行、改 IP）：
        已经在轮询的那几台按新配置立刻重连，不用手动「停止监听」再「开始监听」"""
        ths = self._plc_g(ch, "th", {})
        if not any(self._alive(t) for t in ths.values()):
            return
        devs = self._ind_all(ch)
        cur = self._plc_g(ch, "cur", {})
        flags = self._plc_g(ch, "flags", {})

        def _sig(x):
            try:
                return json.dumps(x, sort_keys=True, ensure_ascii=False)
            except Exception:
                return str(x)

        changed = 0
        for idx, th in list(ths.items()):
            newd = dict(devs[idx]) if 0 <= idx < len(devs) else None
            if newd is not None and not newd.get("items"):
                newd = None
            same = (newd is not None and idx in cur and _sig(newd) == _sig(cur.get(idx)))
            if same and self._alive(th):
                continue                         # 这台没动，接着跑
            ev = flags.get(idx)
            if ev is not None:
                ev.set()
            if th is not None and self._alive(th):
                th.join(timeout=1.0)
            ths.pop(idx, None)
            flags.pop(idx, None)
            cur.pop(idx, None)
            changed += 1
        for idx, d in enumerate(devs):
            if not d.get("items"):
                continue
            if self._alive(ths.get(idx)):
                continue
            stop = threading.Event()
            flags[idx] = stop
            try:
                cur[idx] = json.loads(json.dumps(dict(d), ensure_ascii=False))
            except Exception:
                cur[idx] = dict(d)
            t = threading.Thread(target=self._ind_loop, args=(dict(d), stop, ch), daemon=True)
            ths[idx] = t
            t.start()
            changed += 1
        self._plc_s(ch, "th", ths)
        self._plc_s(ch, "flags", flags)
        self._plc_s(ch, "cur", cur)
        if changed:
            self._update_run_state()
            n = len([1 for t in ths.values() if self._alive(t)])
            self.stat_left.configure(
                text="%s：配置已生效，%d 台设备按新配置重新连接" % (self._chan_title(ch), n))

    @staticmethod
    def _ind_err_text(e):
        """PLC协议读失败的原因写成人话（等应答超时统一成一句提示）"""
        emsg = str(e) or e.__class__.__name__
        low = emsg.lower()
        # 打包缺文件（PyInstaller 没带上 cryptography 的 _rust / python3t.dll 之类）：直接说清是缺组件
        if "dll load failed" in low or "_rust" in low or "no module named" in low:
            return "OPC UA 组件没加载起来：exe 打包缺文件（%s）" % emsg[:60]
        # OPC UA / socket 的常见错翻成中文，原话截一小段留在括号里方便对日志
        hints = (
            ("connectionrefused", "端口没开或服务没起（核对 IP / 端口）"),
            ("baduseraccessdenied", "服务端拒绝了这个用户：用户名密码不对，或服务端不允许匿名"),
            ("badidentitytokeninvalid", "用户名密码不对"),
            ("badidentitytokenrejected", "服务端不认这个身份，试试填用户名密码"),
            ("badsecuritychecksfailed", "安全策略不匹配：本软件只支持「无加密 None」端点"),
            ("badsecuritypolicynotsupported", "服务端不支持无加密策略，请给它开一个 None 端点"),
            ("badsecuritypolicerejected", "服务端拒了无加密策略，请给它开一个 None 端点"),
            ("badcertificateinvalid", "证书不对（服务端要求受信任证书）"),
            ("badnodeidunknown", "NodeId 不存在（名字或命名空间写错了）"),
            ("badattributeidinvalid", "这个节点没有值可读"),
            ("badnotreadable", "节点不可读（权限或数据类型不支持）"),
            ("badconnectionclosed", "对端把连接关了（服务重启 / 会话数超了）"),
            ("endofstream", "对端把连接关了（服务重启 / 安全策略不符）"),
            ("badmaxsessions", "会话数已满"),
            ("badoutofservice", "服务没在运行"),
        )
        for k, v in hints:
            if k in low:
                return "%s（%s）" % (v, emsg[:60])
        if isinstance(e, socket.timeout) or "timed out" in low:
            return "等应答超时：对端没回包（核对 IP/端口、协议参数、PLC 是否在 RUN）"
        return emsg

    def _ind_loop(self, d, stop, ch="ind"):
        """一台设备的轮询线程：连上 → 按地址表逐条读 → TX/RX 进报文流、值进解析结果；
        断线 / 等应答超时 / PLC 重启都会自己重连（每 2 秒试一次，stop 一置位立马退出）"""
        proto = d.get("proto")
        pname = self.IND_PROTO_NAME.get(proto, "") or self._chan_title(ch)
        host, port = d.get("ip"), int(d.get("port") or 0)
        st = {"last": "", "connected": False, "had_err": False, "noted": False}
        while not stop.is_set():
            st["connected"] = False
            st["had_err"] = bool(st["last"])
            st["noted"] = False
            try:
                self._ind_session(d, stop, st)
                break                                  # stop 置位，正常退出
            except Exception as e:
                if stop.is_set():
                    break
                emsg = self._ind_err_text(e)
                head = ("%s 断线" % pname) if st.get("connected") else \
                       ("%s 连接 %s:%s 失败" % (pname, host, port))
                key = head + "｜" + emsg
                if key != st["last"]:                  # 同一个原因只说一次，别每 2 秒刷屏
                    st["last"] = key
                    try:
                        self._ui_q.put((self._stream_add,
                                        (ch, self._ms_stamp(),
                                         "✕ %s：%s（2 秒后自动重连）" % (head, emsg), b"",
                                         True, pname)))
                    except Exception:
                        pass
                self.q.put((ch, {"ch": ch, "ts": time.time(), "names": [], "units": [], "vals": None,
                                    "ok": False,
                                    "msg": "%s：%s（每 2 秒自动重连一次）" % (head, emsg)}))
                stop.wait(2.0)

    def _ind_session(self, d, stop, st=None, ch="ind"):
        """一次连接会话：连上 → 按地址表逐条读；stop 置位正常返回，连接级错误抛给 _ind_loop 去重连"""
        import ind_proto as ip
        st = st if st is not None else {}
        proto = d.get("proto")
        host, port = d.get("ip"), int(d.get("port") or 0)
        par = d.get("params") or {}
        items = d.get("items") or []
        pname = self.IND_PROTO_NAME.get(proto, "") or self._chan_title(ch)
        key = "%s:%s" % (host, port)
        names, units = [], []
        offs = []                       # 每一条在 names / last 里的起始下标（各条点数不一样，不能拿条号当下标）
        for it in items:
            cnt = int(it.get("count") or 1)
            offs.append(len(names))
            for k in range(cnt):
                names.append(it["name"] if cnt == 1 else "%s[%d]" % (it["name"], k))
                units.append("")
        last = ["—"] * len(names)
        ua = None
        sock = None
        udp = None                      # 三菱 MC 走 UDP 时用这个（Q / L / iQ-R 出厂默认就是 UDP）
        try:
            if proto == "ua":
                url = par.get("url") or "opc.tcp://%s:%d" % (host, port or 4840)
                ua = ip.UaSession(url, par.get("user", ""), par.get("pwd", "")).connect()
            else:
                mc = proto in ("mc3e", "mc4e", "mc1e")
                trans = str(par.get("trans") or "自动").strip().upper() if mc else "TCP"
                if mc and trans.startswith("UDP"):
                    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    udp.settimeout(2.5)
                    udp.connect((host, int(port or 5000)))
                else:
                    try:
                        sock = socket.create_connection((host, port or 102), timeout=2.5)
                    except OSError:
                        # 「自动」：TCP 连不上就按 UDP 再试一次（很多仿真器 / Q 系列只听 UDP）
                        if not (mc and trans.startswith("自动")):
                            raise
                        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                        udp.settimeout(2.5)
                        udp.connect((host, int(port or 5000)))
                if proto == "s7":
                    try:
                        rack = int(float(par.get("rack") or 0))
                    except Exception:
                        rack = 0
                    try:
                        slot = int(float(par.get("slot") or 1))
                    except Exception:
                        slot = 1
                    # ① COTP 连接请求 → 连接确认 ② S7 通信建立（0xF0）协商 PDU
                    # 真机少了第 ② 步根本不理后面的读请求（以前只做了 ①，所以一直读不到）
                    try:
                        sock.sendall(ip.s7_connect(rack, slot))
                        ip.recv_tpkt(sock)
                        sock.sendall(ip.s7_setup(960))
                        ip.s7_setup_parse(ip.recv_tpkt(sock))
                    except ValueError:
                        raise
                    except socket.timeout:
                        raise ValueError("PLC 没应 ISO-on-TCP 握手（机架 %s / 槽位 %s 对不对、"
                                         "端口是不是 102、PLC 是不是在 RUN）" % (rack, slot))
            st["connected"] = True
            if udp is not None and not st.get("udp_noted"):
                st["udp_noted"] = True
                self._ui_q.put((self._stream_add,
                                (ch, self._ms_stamp(),
                                 "· %s 走 UDP %s:%d" % (pname, host, int(port or 5000)),
                                 b"", True, pname)))
            due = [time.time() for _ in items]
            s7_ref = 0
            while not stop.is_set():
                k = min(range(len(items)), key=lambda j: due[j])
                if due[k] > time.time():
                    time.sleep(min(0.05, due[k] - time.time()))
                    continue
                it = items[k]
                t0 = time.time()
                try:
                    req, resp, s7_txrx = b"", b"", []
                    if proto == "ua":
                        nodes = [it["dev"]]
                        try:
                            vals = ua.read(nodes)
                        except Exception as eu:
                            raw = str(eu)
                            es = self._ind_err_text(eu)
                            low = raw.lower()
                            if ("badnodeidunknown" in low or "badattributeidinvalid" in low
                                    or "badnodenotfound" in low or "badnomatch" in low
                                    or "does not exist in the server" in low):
                                raise ValueError("这条读不了：%s" % es)   # 节点写错：只算这一条失败
                            raise ConnectionError(es)     # 会话断了：抛出去整条重连
                        cnt = int(it.get("count") or 1)
                        v = vals[0] if vals else None
                        if isinstance(v, (list, tuple)):     # 数组节点：点数 >1 就按元素铺开
                            seq = [self._fmt_val(x) for x in v]
                            if cnt > 1:
                                for j in range(min(cnt, len(seq))):
                                    if offs[k] + j < len(last):
                                        last[offs[k] + j] = seq[j]
                            else:
                                last[offs[k]] = ", ".join(seq) if seq else "—"
                        else:
                            last[offs[k]] = self._fmt_val(v)
                    elif proto == "s7":
                        # 每行自带「软元件地址 + 类型」：DB1.DBW0 / DB2.DBD4 / MW0 / M0.0 / I0.0…
                        # 一台设备能同时读 M 区和好几个 DB，类型也各算各的
                        area, db, start, dtype = self.s7_operand(it, par)
                        cnt = int(it.get("count") or 1)
                        esz = {"BYTE": 1, "WORD": 2, "INT": 2, "DWORD": 4, "DINT": 4,
                               "REAL": 4}.get(dtype, 1)
                        # 一帧最多读 100 字节 / 64 个点：240 字节的小 PDU 也装得下，超了自动分帧
                        per = 64 if dtype == "BIT" else max(1, 100 // esz)
                        got, off = [], 0
                        while off < cnt:
                            n = min(per, cnt - off)
                            stt = start + (off if dtype == "BIT" else off * esz)
                            s7_ref = s7_ref % 0xFFFF + 1
                            req = ip.s7_read(area, db, stt, n, dtype, s7_ref)
                            sock.sendall(req)
                            resp = ip.recv_tpkt(sock)
                            if not resp:
                                raise ConnectionError("PLC 断开了连接（没收到应答）")
                            s7_txrx.append((req, resp))
                            got.extend(ip.s7_values(resp, n, dtype))
                            off += n
                        for j, v in enumerate(got):
                            if offs[k] + j < len(last):
                                last[offs[k] + j] = self._fmt_val(v)
                    else:
                        if proto == "mc3e":
                            req = ip.mc3e_read(it.get("dev") or "D", int(float(it.get("addr") or 0)),
                                               int(it.get("count") or 1),
                                               int(float(par.get("station") or 0)),
                                               int(float(par.get("net") or 0)),
                                               int(str(par.get("pc") or "FF"), 16),
                                               int(str(par.get("io") or "03FF"), 16), "3E")
                        elif proto == "mc4e":
                            req = ip.mc3e_read(it.get("dev") or "D", int(float(it.get("addr") or 0)),
                                               int(it.get("count") or 1),
                                               int(float(par.get("station") or 0)),
                                               int(float(par.get("net") or 0)),
                                               int(str(par.get("pc") or "FF"), 16),
                                               int(str(par.get("io") or "03FF"), 16), "4E",
                                               int(float(par.get("serial") or 1)))
                        elif proto == "mc1e":
                            req = b""      # 1E 的帧形态要自适应，帧在下面 _ind_mc1e_round 里出
                        else:
                            # 功能码按这一条自己的来（老配置没有就用连接参数里的），
                            # 起始地址支持 4xxxx / 3xxxx / 1xxxx 写法（自动换成 0 基）
                            req = ip.mb_tcp_read(int(float(par.get("unit") or 1)),
                                                 self._ind_mb_addr(it.get("addr")),
                                                 int(it.get("count") or 1),
                                                 self._ind_item_func(it, par))
                        n_it = int(it.get("count") or 1)
                        is_bit = str(it.get("dev") or "D").upper() in ip.MC_BIT_DEV

                        def _rx(rq):
                            if udp is not None:
                                udp.send(rq)
                                try:
                                    rr = udp.recv(4096)
                                except socket.timeout:
                                    raise ConnectionError(
                                        "UDP 没回应（%s:%s 的 UDP 端口 / 站号对不对）"
                                        % (host, int(port or 5000)))
                                if not rr:
                                    raise ConnectionError("设备断开了连接（没收到应答）")
                                return rr
                            sock.sendall(rq)
                            return self._ind_recv_frame(sock, proto, n_it, is_bit)

                        if proto == "mc1e":
                            req, resp, got = self._ind_mc1e_round(_rx, st, it, n_it, is_bit,
                                                                  pname)
                        else:
                            resp = _rx(req)
                            if proto in ("mc3e", "mc4e"):
                                got = ip.mc_parse(resp, n_it, is_bit)
                            else:
                                got = ip.mb_tcp_parse(resp, int(it.get("count") or 1),
                                                      self._ind_item_func(it, par))
                        for j, v in enumerate(got):
                            if offs[k] + j < len(last):
                                last[offs[k] + j] = self._fmt_val(v)
                    # 报文流是 Tk 控件，只能交给界面线程写（_pump 里会取 _ui_q）
                    # 协议列写这台设备实际用的协议名
                    if s7_txrx:            # S7 一帧一答（点数大分了帧就每帧各记一条）
                        for _tx, _rx in s7_txrx:
                            self._ui_q.put((self._stream_add,
                                            (ch, self._ms_stamp(), "TX %s" % it["name"], _tx,
                                             True, pname)))
                            self._ui_q.put((self._stream_add,
                                            (ch, self._ms_stamp(), "RX %s" % it["name"], _rx,
                                             True, pname)))
                    else:
                        self._ui_q.put((self._stream_add,
                                        (ch, self._ms_stamp(), "TX %s" % it["name"], req,
                                         True, pname)))
                        if resp:
                            self._ui_q.put((self._stream_add,
                                            (ch, self._ms_stamp(), "RX %s" % it["name"], resp,
                                             True, pname)))
                    self.q.put((ch, {"ch": ch, "ts": t0, "names": list(names), "units": list(units),
                                        "vals": list(last), "ok": True, "msg": "",
                                        "proto": proto, "key": key}))
                    if st.get("had_err") and not st.get("noted"):
                        # 断过之后又读通了：报文流记一行，让用户知道已经自己接回来了
                        st["noted"] = True
                        st["had_err"] = False
                        st["last"] = ""
                        self._ui_q.put((self._stream_add,
                                        (ch, self._ms_stamp(),
                                         "↻ 已重新连接 %s:%s" % (host, port), b"", True, pname)))
                except Exception as e:
                    if isinstance(e, OSError):
                        # 连接级错误（对方断开 / socket 坏了 / 等应答超时后回包会错位）：记一行就抛出去重连
                        try:
                            self._ui_q.put((self._stream_add,
                                            (ch, self._ms_stamp(),
                                             "✕ %s %s" % (it["name"], self._ind_err_text(e)), req,
                                             True, pname)))
                        except Exception:
                            pass
                        raise
                    emsg = str(e)
                    # 失败的这一条也进报文流：能看到发出去的字节 + 人话原因，不再是空的
                    try:
                        self._ui_q.put((self._stream_add,
                                        (ch, self._ms_stamp(),
                                         "✕ %s %s" % (it["name"], emsg), req, True, pname)))
                    except Exception:
                        pass
                    self.q.put((ch, {"ch": ch, "ts": t0, "names": list(names), "units": list(units),
                                        "vals": None, "ok": False,
                                        "msg": "%s %s：%s" % (self.IND_PROTO_NAME.get(proto, proto),
                                                              it.get("name"), emsg)}))
                due[k] = t0 + max(50, int(it.get("poll") or 500)) / 1000.0
                if due[k] < time.time():
                    due[k] = time.time()
        finally:
            if ua is not None:
                try:
                    ua.close()
                except Exception:
                    pass
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            if udp is not None:
                try:
                    udp.close()
                except Exception:
                    pass

    @staticmethod
    def _ind_frame_len(buf, proto, n_it, is_bit):
        """这一帧一共应有多少字节

        返回 >0 表示总长度；0 表示头部还没收全、得继续收；None 表示这协议
        算不出来（只收一次就算）。
        """
        b = buf
        if proto == "mc3e":
            if len(b) < 9:
                return 0
            if b[0] == 0xD0:
                return 9 + (b[7] | (b[8] << 8))
        elif proto == "mc4e":
            if len(b) < 13:
                return 0
            if b[0] == 0xD4:
                return 13 + (b[11] | (b[12] << 8))
        elif proto == "mc1e":
            if len(b) < 11:
                return 0
            if b[0] == 0xD0:
                n = ((n_it + 15) // 16) if is_bit else n_it
                t3 = 9 + (b[7] | (b[8] << 8))
                if 11 <= t3 <= 13 + 2 * n:         # 3E 风格（带响应长度）
                    return t3
                return 11 + 2 * n                  # 1E 原生（没有长度字段）
        elif proto in ("invt", "xinje"):
            if len(b) < 6:
                return 0
            return 6 + ((b[4] << 8) | b[5])       # MBAP 长度字段是大端
        return None

    def _ind_recv_frame(self, sock, proto, n_it, is_bit):
        """收一整帧：TCP 会把一帧拆成几个包，只 recv 一次经常收不全"""
        buf = sock.recv(4096)
        if not buf:
            raise ConnectionError("设备断开了连接（没收到应答）")
        old = sock.gettimeout()
        try:
            for _ in range(8):
                need = self._ind_frame_len(buf, proto, n_it, is_bit)
                if need is None:
                    break
                if need and len(buf) >= need:
                    break
                try:
                    sock.settimeout(0.2)
                    more = sock.recv(4096)
                except socket.timeout:
                    break
                except OSError:
                    break
                if not more:
                    break
                buf += more
        finally:
            try:
                sock.settimeout(old)
            except Exception:
                pass
        return buf

    def _ind_mc1e_round(self, rx, st, it, n_it, is_bit, pname):
        """三菱 MC 1E 一帧读：帧形态自适应（探到哪种就用哪种，之后缓存）

        1E 各家实现不统一：老 A 系列认「1 字节指令 01 + 首软元件」，有的设备
        （和仿真器）其实拿 3E 的 0401 在应答。位软元件按「字单位」读回来拆位，
        比按位读稳（按位读各家回法不一样）。
        三种都对不上时，直接把最后一条错误抛出去，报文流里能看到原因。
        """
        dev = it.get("dev") or "D"
        import ind_proto as ip
        addr = int(float(it.get("addr") or 0))
        n_load = ((n_it + 15) // 16) if is_bit else n_it
        var = st.get("mc1e_var")
        cands = [var] if var is not None else []
        for v in (0, 1, 2):
            if v not in cands:
                cands.append(v)
        req = resp = b""
        last = None
        for v in cands:
            req = ip.mc1e_read(dev, addr, n_load, 0, 0, 0xFF, 0x03FF, v)
            resp = rx(req)
            try:
                got = ip.mc1e_parse(resp, n_load, is_bit)
            except Exception as e:
                last = e
                if v == var:               # 缓存的那套不好使了（对方换设备？）：清掉重新探
                    st.pop("mc1e_var", None)
                continue
            if var != v:
                st["mc1e_var"] = v
                self._ui_q.put((self._stream_add,
                                ("ind", self._ms_stamp(),
                                 "· 三菱 MC 1E 用「%s」这种帧" % ip.MC1E_LABEL.get(v, v),
                                 b"", True, pname)))
            return req, resp, (got[:n_it] if is_bit else got)
        raise ValueError("%s —— 1E 的三种帧形态都试过了（A 系列 1 字节指令两种 + 3E 风格 0401）；"
                         "对端不是老 A 系列 PLC 的话，改用 MC 3E / 4E" % last)

    @staticmethod
    def _ms_stamp(t=None):
        """报文流用时间戳：时:分:秒.毫秒（time.strftime 不认 %f，得自己拼）"""
        t = time.time() if t is None else t
        return "%s.%03d" % (time.strftime("%H:%M:%S", time.localtime(t)),
                            int(round((t % 1) * 1000)) % 1000)

    def _ind_rows_merged(self, ch="ind"):
        """这一路各台设备最近一次的结果拼成解析结果的一排（每行的协议列写实际用的协议名）
        按左栏设备顺序排；还没报过数的设备先不出行"""
        rows = self._plc_g(ch, "rows", {})
        order = []
        for dv in self._ind_all(ch):
            kk = "%s:%s" % (dv.get("ip"), dv.get("port"))
            if kk in rows:
                order.append(kk)
        for kk in rows:
            if kk not in order:
                order.append(kk)
        names, units, titles, vals = [], [], [], []
        for kk in order:
            r = rows[kk]
            for i, nm in enumerate(r.get("names") or []):
                names.append(nm)
                units.append(r["units"][i] if i < len(r.get("units") or []) else "")
                titles.append(r.get("ttl") or "")
                vals.append(r["vals"][i] if i < len(r.get("vals") or []) else "—")
        return names, units, titles, vals

    def _handle_ind_result(self, d):
        """PLC协议 / OPC UA 的值进解析结果 / 记录：跟 Modbus 那套一个走法；
        多台设备的行合在一张表里，「协议」列各写自己实际跑的协议（西门子 S7 / 三菱 MC 3E / OPC UA）"""
        src = d.get("ch") if d.get("ch") in ("ind", "ua") else "ind"
        if not d.get("ok"):
            ch = self.chans[src]
            ch["drop"] += 1
            self._last_error = d.get("msg", "")
            self.stat_left.configure(text="%s：%s" % (self._chan_title(src), d.get("msg", "")))
            return
        names, units, vals = list(d["names"]), list(d["units"]), list(d["vals"] or [])
        if not names:
            return
        key = str(d.get("key") or "")
        ttl = self.IND_PROTO_NAME.get(d.get("proto"), "") or self._chan_title(src)
        if key:
            rows = self._plc_g(src, "rows", {})
            rows[key] = {"names": names, "units": units, "vals": vals, "ttl": ttl}
            self._plc_s(src, "rows", rows)
        m_names, m_units, m_titles, m_vals = self._ind_rows_merged(src)
        if not m_names:                       # 没带设备 key 的老调用：照旧只显示这一台
            m_names, m_units, m_titles, m_vals = names, units, [ttl] * len(names), vals
        ch = self.chans[src]
        ch["frame"] += 1
        self.frame_count += 1
        self._set_chan_items(src, m_names, m_units, m_titles)
        wall = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(d["ts"]))
        ch["hist"].append((wall, d["ts"], list(m_vals)))
        self._rec_write(src, d["ts"], m_names, m_units, m_vals)
        self._apply_values(src, m_vals)
        self._chan_rx[src] = time.monotonic()

    # ==================== 主循环 ====================
    def _pump(self):
        # 整轮兜底：任何一次刷新异常都不能把 40 ms 的主循环打断（否则整个界面不再更新）
        try:
            self._pump_tick()
        except Exception:
            pass
        finally:
            if not getattr(self, "_closing", False):
                try:
                    self._pump_job = self.root.after(40, self._pump)
                except Exception:
                    pass

    def _pump_tick(self):
        try:                            # 先处理后台线程托付的界面刷新（TCP 连上 / 断开等）
            for _ in range(20):
                fn, args = self._ui_q.get_nowait()
                try:
                    fn(*args)
                except Exception:
                    pass
        except queue.Empty:
            pass
        try:
            for _ in range(80):
                item = self.q.get_nowait()
                if item and item[0] in ("mb", "mt"):
                    self._handle_mb_result(item[1], src=item[0])
                elif item and item[0] in ("ind", "ua"):
                    self._handle_ind_result(item[1])
                elif item and item[0] == "wr":
                    self._handle_write_result(item[1])
                else:
                    near, addr, data, src = item
                    self._handle_packet(near, addr, data, src)
        except queue.Empty:
            pass
        # CAN：后端自己一条收线程，这里每 40 ms 把攒下的帧抽走（Tk 只在主线程动）
        be = getattr(self, "can_backend", None)
        if be is not None:
            try:
                frames = be.poll(400)
            except Exception:
                frames = []
            for f in frames:
                try:
                    self._handle_can_frame(f)
                except Exception:
                    pass
        # 一次 tick 里可能攒了几十帧（只看第一帧的节流开关会漏画），这里统一补齐
        self._stream_draw_pending()
        self._stream_float_sync()
        # 波浪液位表：只在仪表板页可见时按 ~160 ms 推进相位，后台页不空转
        if any(it.get("kind") == "liquid" for it in self.dash_items):
            _t = time.monotonic()
            if _t >= getattr(self, "_liquid_next", 0.0):
                self._liquid_next = _t + 0.16
                if getattr(self, "tab_dash", None) is not None and \
                        self.notebook.select() == str(self.tab_dash):
                    self._dash_draw_soon(0)
        now = time.monotonic()
        self._stale_tick(now)
        if now >= self._next_stat_ts:
            self._next_stat_ts = now + max(0.3, self._ui_ms_value() / 1000.0)
            parts = []
            for _src in CHAN_KEYS:
                _ch = self.chans[_src]
                if not _ch["pkt"]:
                    continue
                _t = "%s 收 %d 解 %d" % (CHAN_SHORT[_src], _ch["pkt"], _ch["frame"])
                if _ch["drop"]:
                    _t += " 丢 %d" % _ch["drop"]
                parts.append(_t)
            self.stat_right.configure(text=" ｜ ".join(parts) if parts else "还没收到报文")
            if hasattr(self, "cache_hint"):
                self._cache_hint_update()
            if hasattr(self, "can_hint"):
                self._refresh_can_hint()
            self._check_threads()
            self._refresh_pane_state()
            if self._rec_base():
                self._refresh_rec_hint()

    def _stale_after(self, src):
        """这一路多久没报文算「断了」：报文那几页给宽一点，Modbus 按轮询周期算"""
        if src in RAW_CHANS:
            return max(STALE_UDP_S, 3.0 * self._ui_ms_value() / 1000.0)
        try:
            cyc = sum(max(20.0, float(it.get("poll_ms", 200)))
                      for it in getattr(self, "mb_items", [])) / 1000.0
        except Exception:
            cyc = 0.5
        return max(STALE_MB_S, 3.0 * cyc + 0.5)

    def _stale_tick(self, now):
        """某一路好长时间没收到报文：把它的数值退回「—」，别让旧值一直挂在屏幕上"""
        rx = getattr(self, "_chan_rx", None)
        if not rx:
            return
        changed = False
        for src in CHAN_KEYS:
            last = rx.get(src, 0.0)
            if not last:
                continue
            ch = self.chans[src]
            if not ch["names"]:
                continue
            if now - last < self._stale_after(src):
                continue
            if all(v == "—" for v in ch["vals"]):
                continue
            ch["vals"] = ["—"] * len(ch["names"])
            ch["rowts"] = [0.0] * len(ch["names"])
            changed = True
        if changed:
            self._rebuild_view()

    def _check_threads(self):
        """轮询线程自己退出了（串口打不开、网络断开等）：清掉状态，别一直显示在跑"""
        dead = False
        if self.mb_thread and not self.mb_thread.is_alive():
            self.mb_thread = None
            self._mb_live = ""
            dead = True
        if self.mt_thread and not self.mt_thread.is_alive():
            self.mt_thread = None
            self._mt_live = ""
            dead = True
        if self.tcpc_thread and not self.tcpc_thread.is_alive():
            self.tcpc_thread = None
            self._tcpc_ok = False
            dead = True
        if self.tcps_thread and not self.tcps_thread.is_alive():
            self.tcps_thread = None
            dead = True
        if dead:
            self._update_run_state()

    def _handle_packet(self, ts, addr, data, src="udp"):
        """收到一帧报文：数据只进它自己那一路（UDP / TCP 客户端 / TCP 服务端各一份）"""
        ch = self.chans[src]
        ch["pkt"] += 1
        self.pkt_count += 1
        if ch["pkt"] == 1 and src == self.comm:
            if src == "tcpc":
                self.stat_left.configure(text="已连上 %s:%s · 数据接收中"
                                         % (self.tcpc_ip_var.get(), self.tcpc_port_var.get()))
            elif src == "tcps":
                self.stat_left.configure(text="TCP 服务端（报文解析）%s:%s · 数据接收中"
                                         % (self.tcps_bind_var.get() or "0.0.0.0",
                                            self.tcps_port_var.get()))
            else:
                self.stat_left.configure(text="监听 %s:%s · 数据接收中"
                                         % (self.bind_var.get() or "0.0.0.0", self.port_var.get()))
        label = "%s:%d" % (addr[0], addr[1])
        # 记下「这一路都见过哪些来源 IP」：协议配置里把这个 IP 删掉时，靠它把陈旧的行收走
        seen = getattr(self, "_ip_seen", None)
        if seen is None:
            seen = self._ip_seen = {}
        seen.setdefault(src, set()).add(str(addr[0]))
        # 解析方式先按来源 IP 定（UDP/TCP 才有这套；CAN 直接走面板开关）
        row = self._ip_row(addr[0], src)
        prev = getattr(self, "_prof_row", None)
        self._prof_row = row            # 让 _rules() 这一帧改用这个 IP 自己的规则/定义
        try:
            self._accept_raw(src, ts, data, label,
                             mode=self._prof_mode(row) if row else None)
        finally:
            self._prof_row = prev

    def _accept_raw(self, src, ts, data, label, mode=None):
        """一帧原始字节进报文流 + 按这一路的规则/定义解析成数值（CAN 与 UDP 共用）"""
        ch = self.chans[src]
        tstr = time.strftime("%H:%M:%S", time.localtime(ts))

        # 数据刷新节流：同一路在同一个刷新间隔内只写一次表，计数照常累加
        show = self._should_show(src)

        # 报文流（每条都进缓存，表格按数据刷新间隔补齐）
        self._stream_add(src, tstr, label, data, draw=show)

        # 这个 IP 的解析方式一个都没勾：只进报文流 / 缓存，解析结果不出行（把以前留的行清掉）
        if mode == "off":
            self._nmea_keys = getattr(self, "_nmea_keys", {})
            self._nmea_keys.pop(src, None)
            self._nmea_chans = getattr(self, "_nmea_chans", {})
            self._nmea_chans[src] = False
            if ch["names"] or ch["vals"]:
                self._set_chan_items(src, [], [])
            # 这一帧仍然进历史缓存（导出 / 「每路缓存」计数照常），只是没有数据项
            wall = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
            ch["hist"].append((wall, ts, []))
            return

        # 解析：用「数据定义」/「报文规则」/「NMEA」（每页各自的规则）
        if mode in ("nmea", "rf"):
            # NMEA / 瑞芬罗盘：不按帧头帧尾切，直接认协议自己的帧；名称 / 单位 / 值都由解析器给
            rows = []
            _sel = set(self._prof_parsers(getattr(self, "_prof_row", None) or {}))
            if not (_sel & {"nmea", "rf"}):
                _sel = {mode}          # 页面级（没命中 IP 表）就按传进来的这一种
            if "nmea" in _sel:
                rows += up.parse_nmea(data)
                self._gps_clock_from(data)      # 带 UTC 日期+时间就顺手校时
            if "rf" in _sel:
                rows += up.parse_dcm260(data)
            if not rows:
                ch["drop"] += 1
                self.drop_count += 1
                if self._last_error == "":
                    self._last_error = "nmea" if mode == "nmea" else "rf"
                return
            ch["frame"] += 1
            self.frame_count += 1
            # 设备常把 GGA / RMC / GSV 分几帧发：行要跨帧累加，不能一帧一套把上面的抹掉
            keys = getattr(self, "_nmea_keys", None)
            if keys is None:
                keys = self._nmea_keys = {}
            seq = keys.setdefault(src, [])
            have = {nm for nm, _u in seq}
            for nm, unit, _v in rows:
                if nm not in have:
                    seq.append((nm, unit))
                    have.add(nm)
            fields = [nm for nm, _u in seq]
            units = [u for _n, u in seq]
            old = list(ch["vals"])
            merged = [old[i] if i < len(old) else "—" for i in range(len(fields))]
            pos = {nm: i for i, (nm, _u) in enumerate(seq)}
            for nm, _u, v in rows:
                merged[pos[nm]] = v
            vals = merged
            off = 0
            self._def_off[src] = 0
            self._nmea_chans = getattr(self, "_nmea_chans", {})
            self._nmea_chans[src] = True
            if src == self.comm:
                self._udp_def_off = 0
            # 这个 IP 还勾了「报文规则」：NMEA 的行在前，规则切出来的字段接在后面
            _row = getattr(self, "_prof_row", None)
            if _row is not None and self._prof_flags(_row)[1]:
                try:
                    rspec = self._spec(False, src)
                    rframes = up.parse_datagram(rspec, data)
                    if not rframes:      # 帧头对不上 NMEA 语句：整包当数据域再试
                        rspec = rspec.clone()
                        rspec.head, rspec.tail = b"", b""
                        rframes = up.parse_datagram(rspec, data)
                except Exception:
                    rframes = []
                if rframes:
                    rl = rframes[-1]
                    rfields = up.field_names(len(rl.fields or []),
                                             self._udp_names(False, src))
                    runits = self._udp_units(len(rfields), False, src)
                    rvals = self._scaled_fields(
                        [str(x).strip() for x in (rl.fields or [])], False, src)
                    fields = self._merge_both_names(fields, rfields, "规则")
                    units = units + runits
                    vals = vals + rvals
            # 这一台的解析方式选了 NMEA，但勾了「规则与数据定义同时生效」：
            # NMEA 的行照旧在前，数据定义取到的项跟在后面（以前这里直接跳过定义，勾了也没反应）
            _ud, _both = self._decide_mode(None, src)
            if _both:
                try:
                    dspec = self._spec(True, src)
                    dframes = up.parse_datagram(dspec, data)
                    if not dframes:      # 帧头帧尾还是老协议（比如 68）、跟 NMEA 语句对不上：
                        dspec = dspec.clone()   # 那就整包当数据域再试一次
                        dspec.head, dspec.tail = b"", b""
                        dframes = up.parse_datagram(dspec, data)
                except Exception:
                    dframes = []
                if dframes:
                    dl = dframes[-1]
                    dfields = up.field_names(len(dl.fields or []),
                                             self._udp_names(True, src))
                    dunits = self._udp_units(len(dfields), True, src)
                    dvals = self._scaled_fields([str(x).strip() for x in (dl.fields or [])],
                                                True, src)
                    off = len(fields)
                    fields = self._merge_both_names(fields, dfields)
                    units = units + dunits
                    vals = vals + dvals
                    self._def_off[src] = off
                    if src == self.comm:
                        self._udp_def_off = off
            self._set_chan_items(src, fields, units)
        else:
            if getattr(self, "_nmea_keys", None):
                self._nmea_keys.pop(src, None)   # 换回别的解析方式：NMEA 的行清单作废
            use_defs, both = self._decide_mode(mode, src)
            try:
                spec = self._spec(use_defs, src)
            except Exception:
                ch["drop"] += 1
                self.drop_count += 1
                return
            try:
                frames = up.parse_datagram(spec, data)
            except Exception:
                ch["drop"] += 1
                self.drop_count += 1
                return
            if not frames:
                ch["drop"] += 1
                self.drop_count += 1
                if self._last_error == "":
                    self._last_error = "no-frame"
                return

            names = self._udp_names(use_defs, src)
            for fr in frames:
                ch["frame"] += 1
                self.frame_count += 1
            last = frames[-1]
            n = len(last.fields) if last.fields else 0
            fields = up.field_names(n, names)
            units = self._udp_units(len(fields), use_defs, src)

            # 系数：字段模式下把数值按「系数」换算（数据定义模式由定义里的系数负责）
            vals = self._scaled_fields([str(x).strip() for x in last.fields],
                                       use_defs, src)

            # 两套同时生效：同一帧再按报文规则切一遍，规则字段排在定义项前面
            off = 0
            if both:
                try:
                    rule_frames = up.parse_datagram(self._spec(False, src), data)
                except Exception:
                    rule_frames = []
                if rule_frames:
                    rl = rule_frames[-1]
                    rfields = up.field_names(len(rl.fields or []),
                                             self._udp_names(False, src))
                    runits = self._udp_units(len(rfields), False, src)
                    rvals = self._scaled_fields([str(x).strip() for x in (rl.fields or [])],
                                                False, src)
                    fields = self._merge_both_names(rfields, fields)
                    units = runits + units
                    vals = rvals + vals
                    off = len(rfields)
            self._def_off[src] = off
            self._nmea_chans = getattr(self, "_nmea_chans", {})
            self._nmea_chans[src] = False
            if src == self.comm:
                self._udp_def_off = off          # 兼容老写法（按当前页那一份）
            self._set_chan_items(src, fields, units)

        # 记入历史缓存（导出 CSV 与曲线都取这里；第二列是电脑时间 epoch 秒）
        wall = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        ch["hist"].append((wall, ts, list(vals)))
        self._rec_write(src, ts, [self._alias_name(src, n) for n in fields], units, vals)

        # 解析结果：原地更新各行数值，每行按自己的刷新间隔跳动
        self._apply_values(src, vals)

    @staticmethod
    def _fmt_val(v):
        """数值显示：整数不带小数点，小数最多 3 位（文本原样返回）"""
        if isinstance(v, bool):
            return str(int(v))
        if isinstance(v, (int, float)):
            f = float(v)
            if abs(f - round(f)) < 1e-9:
                return "%d" % int(round(f))
            return ("%.3f" % f).rstrip("0").rstrip(".")
        return str(v)

    def _update_latest(self):
        """（已停用）「最新一帧」卡片删掉后不再需要，保留空实现兼容旧调用"""
        if not self.latest_keys:
            return
        now = time.monotonic()
        gms = self._ui_ms_value()
        for k, (src, i) in enumerate(self.latest_keys):
            ch = self.chans[src]
            if i >= len(ch["vals"]) or k >= len(self.latest_labels):
                continue
            iv = (self._udp_iv(i, src) if src in RAW_CHANS else gms) / 1000.0
            if now - self.latest_ts[k] < iv:
                continue
            self.latest_labels[k].configure(text=ch["vals"][i])
            self.latest_ts[k] = now

    def _reset_parsed(self):
        """把表格数值清空回“—”，行结构保持不变（历史缓存不动）"""
        for src in CHAN_KEYS:
            ch = self.chans[src]
            ch["vals"] = ["—"] * len(ch["names"])
            ch["rowts"] = [0.0] * len(ch["names"])
        self._rebuild_view()

    def _copy_values(self):
        rows = []
        both = self._both_sources()
        for src in CHAN_KEYS:
            ch = self.chans[src]
            for i, nm in enumerate(ch["names"]):
                val = ch["vals"][i] if i < len(ch["vals"]) else "—"
                unit = ch["units"][i] if i < len(ch["units"]) else ""
                suffix = (" " + unit) if unit and val not in ("—", "") else ""
                label = ("%s·%s" % (CHAN_LABEL[src], nm)) if both else nm
                rows.append("%s=%s%s" % (label, val, suffix))
        text = "   ".join(rows)
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.stat_left.configure(text="数值已复制到剪贴板")
        except Exception:
            pass

    # ---------- 历史数据导出 / 实时曲线 ----------
    def _on_parse_click(self, event, src=None, tree=None):
        """左键单击：先选中这一行；点在「协议」列上再问一句要不要删掉这条数据"""
        tree = tree or self.parse_tree
        try:
            region = tree.identify_region(event.x, event.y)
            col = tree.identify_column(event.x)
        except Exception:
            region, col = "", ""
        if region in ("heading", "separator"):       # 列头上单击不管（列宽还是拖）
            return
        try:
            row = tree.identify_row(event.y)
        except Exception:
            row = ""
        if not row:
            return
        try:
            tree.selection_set(row)
            tree.focus(row)
        except Exception:
            pass
        if col != "#1":                              # 只有「协议」列才弹删除确认
            return
        idx = self._iid_index(row)
        if idx is not None:
            self._confirm_drop_item(idx, owner=tree.winfo_toplevel())

    def _iid_index(self, iid):
        """表格行号（u0/m1/t2…）→ view 里的下标"""
        if not iid:
            return None
        src = {"u": "udp", "c": "tcpc", "s": "tcps", "m": "mb", "t": "mt",
               "a": "can"}.get(iid[0])
        if src is None:
            return None
        try:
            return self.view_map.get((src, int(iid[1:])))
        except ValueError:
            return None

    def _open_curve(self, idx):
        if idx < 0 or idx >= len(self.view):
            return
        win = self.curve_wins.get(idx)
        if win and win[0].winfo_exists():
            win[0].lift()
            win[0].focus_force()
            return
        title = self._view_label(idx, with_unit=True)
        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        top.title("%s · 实时曲线" % title)
        top.configure(bg=BG)
        top.geometry("%dx%d" % (_dp(720), _dp(420)))
        top.minsize(_dp(460), _dp(260))

        hdr = tk.Frame(top, bg=PANEL)
        hdr.pack(side="top", fill="x")
        tk.Label(hdr, text=title, bg=PANEL, fg=TEXT, font=UI_FONT).pack(side="left",
                                                                   padx=12, pady=8)
        val_lbl = tk.Label(hdr, text="—", bg=PANEL, fg=ACCENT, font=("Consolas", 14, "bold"))
        val_lbl.pack(side="right", padx=(0, 12))
        info_var = tk.StringVar(value="等待数据…")
        tk.Label(hdr, textvariable=info_var, bg=PANEL, fg=SUBTEXT, font=SMALL).pack(side="right",
                                                                               padx=8)
        follow_var = tk.BooleanVar(value=True)
        ckbutton(hdr, text="跟随最新", variable=follow_var,
                        command=lambda: self._curve_follow(idx)).pack(side="left", padx=(6, 0))

        cv = tk.Canvas(top, bg=PANEL2, highlightthickness=0, cursor="fleur")
        cv.pack(fill="both", expand=True, padx=10, pady=(0, 2))
        leg_txt = "横轴 = 电脑时间 ·  按住拖动平移 ·  滚轮缩放 ·  双击回到最新"
        if self._rec_base():
            leg_txt += " ·  已并入记录文件里的历史"
        leg = tk.Label(top, text=leg_txt, bg=BG, fg=SUBTEXT, font=SMALL)
        leg.pack(side="bottom", pady=(0, 6))

        self.curve_wins[idx] = (top, cv, val_lbl, info_var, follow_var)
        self.curve_view[idx] = {"span": None, "end": None, "follow": True,
                                "hover": None, "drag_x": None, "drag_end": None}

        top.protocol("WM_DELETE_WINDOW", lambda: self._close_curve(idx))
        cv.bind("<Configure>", lambda e: self._draw_curve(idx))
        cv.bind("<ButtonPress-1>", lambda e: self._curve_drag_start(idx, e))
        cv.bind("<B1-Motion>", lambda e: self._curve_drag_move(idx, e))
        cv.bind("<ButtonRelease-1>", lambda e: self._curve_drag_end(idx, e))
        cv.bind("<Double-Button-1>", lambda e: self._curve_follow(idx, True))
        cv.bind("<MouseWheel>", lambda e: self._curve_wheel(idx, e))
        cv.bind("<Motion>", lambda e: self._curve_hover(idx, e))
        cv.bind("<Leave>", lambda e: self._curve_hover(idx, None))
        self._top_show(top, focus=False)
        self._draw_curve(idx)
        self._curve_loop(idx)

    def _close_curve(self, idx):
        win = self.curve_wins.pop(idx, None)
        self.curve_view.pop(idx, None)
        if win:
            try:
                win[0].destroy()
            except Exception:
                pass

    def _curve_loop(self, idx):
        win = self.curve_wins.get(idx)
        if not win:
            return
        try:
            if not win[0].winfo_exists():
                return
            self._draw_curve(idx)
            win[0].after(150, lambda: self._curve_loop(idx))
        except Exception:
            pass

    # ---------- 记录文件里的历史（曲线用来补齐更早的数据） ----------
    def _rec_file_data(self, path):
        """把记录 csv 读进内存，按文件增长做增量读取；返回 (表头列名, [(ts, [各列原文])])"""
        cap = 300000
        try:
            size_now = os.path.getsize(path)
        except OSError:
            self._rec_cache.pop(path, None)
            return [], []
        ent = self._rec_cache.get(path)
        if ent is None:
            cols, rows, pos = [], [], 0
        else:
            if size_now < ent["size"]:          # 文件被截断/换掉了，整个重读
                cols, rows, pos = [], [], 0
            else:
                cols, rows, pos = ent["cols"], ent["rows"], ent["size"]
            if size_now == pos:
                return cols, rows
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as f:
                f.seek(pos)
                chunk = f.read()
                pos2 = f.tell()
        except Exception:
            return cols, rows
        for row in csv.reader(io.StringIO(chunk)):
            if not row or not row[0].strip():
                continue
            if row[0].strip() in ("时间", "time", "Time"):
                cols = [c.strip() for c in row[1:]]
                continue
            try:
                ts = self._parse_time_text(row[0].replace("\ufeff", ""), time.time())
            except Exception:
                continue
            cells = row[1:]
            if cols:
                if len(cells) < len(cols):
                    continue                 # 缺列（写坏了/被截断）：跳过这行
                cells = cells[:len(cols)]     # 多出来的列（后来才加的项）也算到已有列上
            rows.append((ts, cells))
        if len(rows) > cap:
            del rows[:len(rows) - cap]
        self._rec_cache[path] = {"size": pos2, "cols": cols, "rows": rows}
        return cols, rows

    def _record_series(self, it):
        """某一项在记录文件里的历史 [(ts, float)]（按时间升序，增量解析并缓存）"""
        base = self._rec_base()
        if not base:
            return []
        path = self._rec_file_of(it["src"])
        if not path or not os.path.exists(path):
            return []
        cols, rows = self._rec_file_data(path)
        label = self._label_with_unit(it["name"], it.get("unit") or "")
        j = None
        for k, c in enumerate(cols):
            if c == label or c.endswith("· " + label):
                j = k
                break
        if j is None:                              # 退一步：只按名字匹配（不管单位）
            for k, c in enumerate(cols):
                nm = re.split(r"\s*[（(]", c)[0].strip()
                if nm == it["name"]:
                    j = k
                    break
        if j is None:
            return []
        key = (path, label)
        ent = self._series_cache.get(key)
        if ent is None or len(rows) < ent["n"] or (ent["n"] and rows[0][0] != ent["first"]):
            ent = {"n": 0, "pts": [], "first": rows[0][0] if rows else None}
            self._series_cache[key] = ent
        start = ent["n"]
        pts = ent["pts"]
        for ts, vals in rows[start:]:
            if j < len(vals):
                v = str(vals[j]).strip()
                if v:
                    try:
                        pts.append((ts, float(v)))
                    except ValueError:
                        pass
        ent["n"] = len(rows)
        if len(pts) > 100000:                      # 只留最近 10 万个点，防止无限增长
            del pts[:len(pts) - 100000]
        return pts

    def _curve_points(self, idx, limit=None):
        """曲线的点 [(epoch 秒, float)]，两条数据源分工、互不打架：
        · 本次内存缓存（hist）保留每一帧，快数据也能看出细节；
        · 记录文件历史只取「内存还没开始的那一段」，并且按秒去重（文件是 1 行/次，本来就很密）
        以前是把两边混在一起再按秒压扁，30 帧挤在同一秒就只剩 2 个点，看着像断线"""
        if not (0 <= idx < len(self.view)):
            return []
        it = self.view[idx]
        live = []
        for _wstr, ts, vals in self.chans[it["src"]]["hist"]:
            if it["i"] >= len(vals):
                continue
            try:
                live.append((float(ts), float(vals[it["i"]])))
            except (TypeError, ValueError):
                continue
        live.sort(key=lambda p: p[0])
        rec = self._record_series(it)
        old = []
        if rec:
            live_t0 = live[0][0] if live else None
            per = {}
            for ts, v in rec:
                if live_t0 is not None and ts >= live_t0:   # 和内存重叠的区间让给内存
                    continue
                sec = int(ts)
                if sec not in per or ts >= per[sec][0]:
                    per[sec] = (ts, v)
            old = sorted(per.values(), key=lambda p: p[0])
        pts = old + live
        if limit is None:
            limit = 100000 if rec else self._hist_max_value()
        return pts[-limit:]

    # ---------- 曲线交互 ----------
    LEFT = 66
    RIGHT = 16
    TOPM = 14
    BOT = 44

    def _curve_geom(self, cv):
        w = max(1, cv.winfo_width())
        h = max(1, cv.winfo_height())
        pw = max(1, w - self.LEFT - self.RIGHT)
        ph = max(1, h - self.TOPM - self.BOT)
        return w, h, pw, ph

    def _curve_follow(self, idx, follow=None):
        """follow=None 时读取复选框自身的状态（勾上=跟随最新，取消=冻结当前时间窗）"""
        view = self.curve_view.get(idx)
        win = self.curve_wins.get(idx)
        if not view or not win:
            return
        if follow is None:
            try:
                follow = bool(win[4].get())
            except Exception:
                follow = True
        view["follow"] = bool(follow)
        view["hover"] = None
        win[4].set(view["follow"])
        if view["follow"]:
            view["end"] = None
        self._draw_curve(idx)

    def _curve_drag_start(self, idx, e):
        view = self.curve_view.get(idx)
        if not view:
            return
        view["drag_x"] = e.x
        view["drag_end"] = view["end"] if view["end"] is not None else view["span"] + 0
        pts = self._curve_points(idx)
        if view["end"] is None and pts:
            view["drag_end"] = pts[-1][0]
        view["follow"] = False
        win = self.curve_wins.get(idx)
        if win:
            win[4].set(False)

    def _curve_drag_move(self, idx, e):
        view = self.curve_view.get(idx)
        if not view or view["drag_x"] is None:
            return
        win = self.curve_wins.get(idx)
        if not win:
            return
        _w, _h, pw, _ph = self._curve_geom(win[1])
        dx = e.x - view["drag_x"]
        view["end"] = view["drag_end"] - dx / float(pw) * view["span"]
        view["hover"] = None
        self._draw_curve(idx)

    def _curve_drag_end(self, idx, e):
        view = self.curve_view.get(idx)
        if view:
            view["drag_x"] = None

    def _curve_wheel(self, idx, e):
        view = self.curve_view.get(idx)
        win = self.curve_wins.get(idx)
        if not view or not win:
            return
        _w, _h, pw, _ph = self._curve_geom(win[1])
        pts = self._curve_points(idx)
        if view["span"] is None:
            span_all = (pts[-1][0] - pts[0][0]) if len(pts) > 1 else 10.0
            view["span"] = max(5.0, min(30.0, span_all))
        end = view["end"] if view["end"] is not None else (pts[-1][0] if pts else time.time())
        ratio = min(1.0, max(0.0, (e.x - self.LEFT) / float(pw)))
        t_mouse = end - view["span"] * (1.0 - ratio)
        factor = 0.8 if getattr(e, "delta", 0) > 0 else 1.25
        span = min(86400.0, max(1.0, view["span"] * factor))     # 有记录文件历史时可缩到一整天
        view["span"] = span
        view["end"] = t_mouse + span * (1.0 - ratio)
        view["follow"] = False
        win[4].set(False)
        self._draw_curve(idx)

    def _curve_hover(self, idx, e):
        view = self.curve_view.get(idx)
        if not view:
            return
        view["hover"] = None if e is None else e.x
        self._draw_curve(idx)

    def _curve_cached(self, idx):
        """取曲线点，并按「数据有没变」缓存：10 万点时每 150ms 重建一次很吃 CPU"""
        view = self.curve_view.get(idx)
        if not view or not (0 <= idx < len(self.view)):
            return []
        it = self.view[idx]
        ch = self.chans[it["src"]]
        rec = self._rec_file_of(it["src"]) if self._rec_base() else ""
        try:
            size = os.path.getsize(rec) if rec and os.path.exists(rec) else 0
        except OSError:
            size = 0
        key = (it["src"], it["i"], len(ch["hist"]),
               ch["hist"][-1][1] if ch["hist"] else 0, self._hist_max_value(), rec, size)
        if view.get("pts_key") == key:
            return view.get("pts") or []
        pts = self._curve_points(idx)
        view["pts_key"] = key
        view["pts"] = pts
        return pts

    def _draw_curve(self, idx):
        win = self.curve_wins.get(idx)
        view = self.curve_view.get(idx)
        if not win or not view:
            return
        top, cv, val_lbl, info_var, _follow = win
        try:
            w = cv.winfo_width()
            h = cv.winfo_height()
        except Exception:
            return
        if w < 60 or h < 60:
            return
        cv.delete("all")
        pts = self._curve_cached(idx)
        if not pts:
            cv.create_text(w // 2, h // 2, text="等待数据…", fill=SUBTEXT, font=SMALL)
            val_lbl.configure(text="—")
            info_var.set("等待数据…")
            return

        span = view["span"]
        if span is None:
            span_all = pts[-1][0] - pts[0][0]
            span = max(5.0, min(30.0, span_all))
            view["span"] = span
        if view["follow"] or view["end"] is None:
            view["end"] = pts[-1][0]        # 跟随最新：窗口右端始终贴着最新点
        end = view["end"]
        t0 = end - span
        # 只用二分切出窗口内的点（历史可能有十万点，逐点过太慢）
        i0 = bisect.bisect_left(pts, (t0, float("-inf")))
        i1 = bisect.bisect_right(pts, (end, float("inf")))
        shown = pts[i0:i1]

        w, h, pw, ph = self._curve_geom(cv)
        left, topm = self.LEFT, self.TOPM

        # Y 轴范围（用窗口内可见点）
        base = shown if shown else pts
        vals = [v for _t, v in base]
        vmin, vmax = min(vals), max(vals)
        if vmax - vmin < 1e-9:
            vmin -= 1.0
            vmax += 1.0
        pad = (vmax - vmin) * 0.08
        vmin -= pad
        vmax += pad

        def x_of(t):
            return left + (t - t0) / span * pw

        def y_of(v):
            return topm + ph - (v - vmin) / (vmax - vmin) * ph

        # 横向网格 + Y 刻度
        for k in range(5):
            y = topm + ph * k / 4.0
            cv.create_line(left, y, left + pw, y, fill=BORDER)
            cv.create_text(left - 8, y, text=self._fmt_axis(vmax - (vmax - vmin) * k / 4.0),
                           fill=SUBTEXT, font=("Consolas", 8), anchor="e")

        # 纵向网格 + 电脑时间刻度（步长自适应，避免太密）
        step = self._pick_time_step(span, pw)
        t_first = math.ceil(t0 / step) * step
        lbl_fmt = "%H:%M:%S" if span <= 3600 else ("%H:%M" if span <= 43200 else "%m-%d %H:%M")
        tt = t_first
        while tt <= end + 1e-6:
            x = x_of(tt)
            cv.create_line(x, topm, x, topm + ph, fill=BORDER)
            lbl = time.strftime(lbl_fmt, time.localtime(tt))
            anchor = "nw" if x < left + 10 else ("ne" if x > left + pw - 10 else "n")
            cv.create_text(x, topm + ph + 8, text=lbl, fill=SUBTEXT,
                           font=("Consolas", 8), anchor=anchor)
            tt += step

        # 折线
        if shown:
            coords = []
            for t, v in shown:
                coords.extend((x_of(t), y_of(v)))
            if len(coords) >= 4:
                cv.create_line(*coords, fill=ACCENT, width=2)
            lx, ly = coords[-2], coords[-1]
            cv.create_oval(lx - 3, ly - 3, lx + 3, ly + 3, fill=ACCENT2, outline="")
            unit = self._unit_at(idx)
            val_lbl.configure(text=self._fmt_axis(shown[-1][1]) + ((" " + unit) if unit else ""))
            info_var.set("最小 %s · 最大 %s · %d 点%s"
                         % (self._fmt_axis(min(vals)), self._fmt_axis(max(vals)), len(shown),
                            "  · 含记录文件历史" if self._rec_base() else ""))
        else:
            cv.create_text(left + pw / 2, topm + ph / 2,
                           text="该时间段没有数据（左右拖动查看）", fill=SUBTEXT, font=SMALL)
            info_var.set("该时间段无数据")

        # 悬停十字线 + 读数
        hx = view.get("hover")
        if hx is not None and left <= hx <= left + pw and shown:
            tt = t0 + (hx - left) / pw * span
            near = min(shown, key=lambda p: abs(p[0] - tt))
            cv.create_line(hx, topm, hx, topm + ph, fill="#4a5a6b", dash=(2, 3))
            ny = y_of(near[1])
            cv.create_oval(hx - 3, ny - 3, hx + 3, ny + 3, fill=WARN, outline="")
            label = "%s  %s%s" % (time.strftime("%H:%M:%S", time.localtime(near[0])),
                                  self._fmt_axis(near[1]),
                                  (" " + self._unit_at(idx)) if self._unit_at(idx) else "")
            tx = hx + 8 if hx < left + pw * 0.65 else hx - 8
            cv.create_text(tx, topm + 8, text=label, fill=TEXT, font=("Consolas", 9),
                           anchor="nw" if hx < left + pw * 0.65 else "ne")

        # 时间窗提示
        cv.create_text(left + pw, h - 8, text="← 更早　　更晚 →", fill=SUBTEXT,
                       font=("Consolas", 8), anchor="e")

    @staticmethod
    def _pick_time_step(span, pw=None):
        """按时间窗长度挑网格步长（秒）：4~8 格，且字与字之间至少留 74 像素"""
        for step in (21600, 10800, 7200, 3600, 1800, 600, 300, 120, 60, 30, 15, 10, 5, 2, 1):
            if pw and pw * step / span < 74:
                continue
            if span / step >= 3:
                return step
        return 1

    @staticmethod
    def _fmt_axis(v):
        if abs(v - round(v)) < 1e-9:
            return "%d" % int(round(v))
        return "%.2f" % v

    def _hist_span(self):
        """两路历史里最早 / 最晚的电脑时间（epoch 秒）"""
        first = last = None
        for src in CHAN_KEYS:
            hist = self.chans[src]["hist"]
            if not hist:
                continue
            first = hist[0][1] if first is None else min(first, hist[0][1])
            last = hist[-1][1] if last is None else max(last, hist[-1][1])
        if first is None:
            return None, None
        return first, last

    def _export_csv(self):
        """（目前没挂按钮，留着备用）从内存历史缓存导出：选时间区段 + 选数据项"""
        first_ts, last_ts = self._hist_span()
        if first_ts is None:
            self.stat_left.configure(text="还没有历史数据：先接收几帧再导出")
            return
        items = self._export_items()
        if not items:
            self.stat_left.configure(text="还没有数据项可导出：先填字段名或设好 Modbus 点位")
            return
        both = len({it["src"] for it in items}) > 1
        fmt = "%Y-%m-%d %H:%M:%S"

        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        top.title("导出历史数据")
        top.configure(bg=BG)
        top.resizable(False, False)
        top.transient(self.root)

        wrap = tk.Frame(top, bg=BG)
        wrap.pack(fill="both", expand=True, padx=14, pady=12)

        tk.Label(wrap, text="时间区段（可改，如 2026-11-18 10:30:00 或 10:30:00）",
                 bg=BG, fg=SUBTEXT, font=SMALL, wraplength=_dp(380), justify="left").pack(anchor="w")
        row = tk.Frame(wrap, bg=BG)
        row.pack(fill="x", pady=(4, 2))
        tk.Label(row, text="从", bg=BG, fg=TEXT, font=SMALL).pack(side="left")
        v_from = tk.StringVar(value=time.strftime(fmt, time.localtime(first_ts)))
        tk.Entry(row, textvariable=v_from, width=20, font=("Consolas", 9)).pack(side="left", padx=(4, 10))
        tk.Label(row, text="到", bg=BG, fg=TEXT, font=SMALL).pack(side="left")
        v_to = tk.StringVar(value=time.strftime(fmt, time.localtime(last_ts)))
        tk.Entry(row, textvariable=v_to, width=20, font=("Consolas", 9)).pack(side="left", padx=(4, 0))

        quick = tk.Frame(wrap, bg=BG)
        quick.pack(fill="x", pady=(2, 5))

        def set_span(sec):
            end = last_ts
            start = max(first_ts, end - sec) if sec else first_ts
            v_from.set(time.strftime(fmt, time.localtime(start)))
            v_to.set(time.strftime(fmt, time.localtime(end if sec else last_ts)))

        for txt, sec in (("全部", 0), ("最近 5 分钟", 300), ("最近 1 小时", 3600),
                         ("最近 1 天", 86400)):
            ttk.Button(quick, text=txt, width=10,
                       command=lambda s=sec: set_span(s)).pack(side="left", padx=(0, 6))

        # 导出间隔（手填毫秒数）
        ivrow = tk.Frame(wrap, bg=BG)
        ivrow.pack(fill="x", pady=(0, 8))
        tk.Label(ivrow, text="导出间隔", bg=BG, fg=TEXT, font=SMALL).pack(side="left")
        v_iv = tk.StringVar(value="0")
        tk.Entry(ivrow, textvariable=v_iv, width=8, font=("Consolas", 9)).pack(side="left",
                                                                        padx=(6, 6))
        tk.Label(ivrow, text="ms（0 = 每条都导）", bg=BG, fg=SUBTEXT,
                 font=SMALL).pack(side="left")

        tk.Label(wrap, text="要导出的数据项", bg=BG, fg=SUBTEXT, font=SMALL).pack(anchor="w",
                                                                          pady=(2, 2))
        box = tk.Frame(wrap, bg=PANEL)
        box.pack(fill="both", expand=True, pady=(0, 10))
        sel_vars = []
        for i, it in enumerate(items):
            v = tk.BooleanVar(value=True)
            sel_vars.append(v)
            ckbutton(box, text="%d. %s" % (i + 1, self._item_label(it, True, both)),
                            variable=v).pack(anchor="w", padx=10, pady=1)

        btn = tk.Frame(wrap, bg=BG)
        btn.pack(fill="x")
        total = sum(len(self.chans[s]["hist"]) for s in CHAN_KEYS)
        _cnt = " / ".join("%s %d" % (CHAN_SHORT[s], len(self.chans[s]["hist"]))
                          for s in CHAN_KEYS)
        info_lbl = tk.Label(btn, text="共 %d 条历史（%s）" % (total, _cnt),
                            bg=BG, fg=SUBTEXT, font=SMALL)
        info_lbl.pack(side="left")

        def do_export():
            try:
                t0 = self._parse_time_text(v_from.get(), last_ts)
                t1 = self._parse_time_text(v_to.get(), last_ts)
            except Exception:
                self._warn_box("时间格式不对",
                                     "请按 2026-11-18 10:30:00 或 10:30:00 的格式填写",
                                     parent=top)
                return
            if t0 > t1:
                self._warn_box("时间区段有误", "起始时间要早于结束时间", parent=top)
                return
            try:
                iv = int(float(v_iv.get().strip() or "0"))
            except Exception:
                self._warn_box("导出间隔不对", "间隔请填毫秒数，如 0 / 500 / 1000", parent=top)
                return
            if iv < 0:
                self._warn_box("导出间隔不对", "间隔不能是负数", parent=top)
                return
            picked = [items[i] for i, v in enumerate(sel_vars) if v.get()]
            if not picked:
                self._warn_box("请至少选一项", "至少勾选一个数据项", parent=top)
                return
            top.destroy()
            self._write_csv(t0, t1, picked, iv)

        ttk.Button(btn, text="取消", width=8, command=top.destroy).pack(side="right")
        ttk.Button(btn, text="导出", width=8, style="Accent.TButton",
                   command=do_export).pack(side="right", padx=(0, 6))

        top.update_idletasks()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width()
                                             - max(top.winfo_reqwidth(), 1)) // 2)
        y = self.root.winfo_rooty() + 80
        top.geometry("+%d+%d" % (x, y))
        self._top_show(top)
        try:
            top.grab_set()
        except Exception:
            pass

    @staticmethod
    def _parse_time_text(text, ref_ts):
        """支持 2026-11-18 10:30:00 / 10:30:00（今天）两种写法，返回 epoch 秒"""
        s = text.strip().replace("/", "-")
        if not s:
            raise ValueError("empty")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%H:%M:%S", "%H:%M"):
            try:
                dtv = datetime.datetime.strptime(s, fmt)
            except ValueError:
                continue
            if fmt.startswith("%H"):
                ref = datetime.datetime.fromtimestamp(ref_ts)
                dtv = dtv.replace(year=ref.year, month=ref.month, day=ref.day)
            return dtv.timestamp()
        raise ValueError(s)

    def _export_items(self):
        """导出可选的数据项：按当前配置生成（报文三页各取自己的字段名/数据定义，RTU/TCP 取点位），
        即使这一路还没收到数据，也能在导出设置里勾到它的列"""
        items = []
        # ---- 报文三页：UDP 报文 / TCP 客户端 / TCP 服务端 ----
        for _src in RAW_CHANS:
            live = self.chans[_src]["names"]
            r = self._rules(_src)
            defs = r.get("defs") or []
            if r.get("use_defs") and defs:
                for i, d in enumerate(defs):
                    nm = (str(d.get("name") or "").strip() or ("D%d" % (i + 1)))
                    items.append({"src": _src, "i": i, "name": nm,
                                  "unit": str(d.get("unit") or "")})
            else:
                names = self._udp_names(None, _src)
                n = max(len(names), len(live))
                if n:
                    units = self._udp_units(n, None, _src)
                    for i in range(n):
                        nm = names[i] if i < len(names) else live[i]
                        items.append({"src": _src, "i": i, "name": nm,
                                      "unit": units[i] if i < len(units) else ""})
        # ---- Modbus RTU / TCP（读取设置共用一套点位，两路进程各自独立） ----
        names, units = self._mb_layout()
        if (self.mb_thread or self.mt_thread or self.chans["mb"]["names"]
                or self.chans["mt"]["names"] or names):
            for src in ("mb", "mt"):
                tr = "rtu" if src == "mb" else "tcp"
                names, units = self._mb_layout(tr)
                names = names or self.chans[src]["names"]
                units = units or self._mb_units(len(names), src)
                if src == "mt" and not (self.mt_thread or self.chans["mt"]["names"]):
                    continue
                if src == "mb" and not (self.mb_thread or self.chans["mb"]["names"]):
                    continue
                for i, nm in enumerate(names):
                    items.append({"src": src, "i": i, "name": nm,
                                  "unit": units[i] if i < len(units) else ""})
        return items

    @staticmethod
    def _item_label(it, with_unit=True, prefix=False):
        txt = it["name"]
        if with_unit and it["unit"]:
            txt = "%s (%s)" % (txt, it["unit"])
        if prefix:
            txt = "%s · %s" % (CHAN_LABEL[it["src"]], txt)
        return txt

    def _series(self, it, t0, t1):
        """某一项在该时间区段内的原始序列 [(epoch 秒, 值文本)]"""
        out = []
        for _wstr, ts, vals in self.chans[it["src"]]["hist"]:
            if t0 <= ts <= t1 and it["i"] < len(vals):
                out.append((ts, vals[it["i"]]))
        return out

    def _write_csv(self, t0, t1, items, interval_ms=0):
        """导出选中的数据项：两路各按自己的历史取点，时间轴取并集，缺值时保持上一个值"""
        path = filedialog.asksaveasfilename(
            parent=self.root, title="保存 CSV",
            defaultextension=".csv",
            initialfile="解析历史_%s.csv" % time.strftime("%Y%m%d_%H%M%S"),
            filetypes=[("CSV 文件", "*.csv"), ("所有文件", "*.*")])
        if not path:
            return
        series = {k: self._series(it, t0, t1) for k, it in enumerate(items)}
        times = sorted({ts for k in series for ts, _v in series[k]})
        if not times:
            self._warn_box("没有数据", "该时间区段内没有历史数据，换个区段试试",
                                parent=self.root)
            return
        if interval_ms and interval_ms > 0:
            step = interval_ms / 1000.0
            buckets = {}
            order = []
            for ts in times:
                b = int((ts - t0) // step)
                if b not in buckets:
                    order.append(b)
                buckets[b] = ts           # 同一格取最后一条的时间
            times = [buckets[b] for b in order]
        # 每列准备 (时间列表, 值列表)，导出时用“最近一个值”填充
        lookup = {}
        for k, it in enumerate(items):
            ts_list = [ts for ts, _v in series[k]]
            v_list = [v for _ts, v in series[k]]
            lookup[k] = (ts_list, v_list)
        both = len({it["src"] for it in items}) > 1
        empty_cols = [k for k in range(len(items)) if not series[k]]
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                wr = csv.writer(f)
                wr.writerow(["时间"] + [self._item_label(it, True, both) for it in items])
                for ts in times:
                    row = [time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))]
                    for k in range(len(items)):
                        ts_list, v_list = lookup[k]
                        pos = bisect.bisect_right(ts_list, ts) - 1
                        row.append(v_list[pos] if pos >= 0 else "")
                    wr.writerow(row)
        except Exception as e:
            self._warn_box("导出失败", str(e), parent=self.root)
            return
        self.stat_left.configure(
            text="已导出 %d 行 / %d 项到 %s（%s ~ %s%s%s）"
                 % (len(times), len(items), os.path.basename(path),
                    time.strftime("%H:%M:%S", time.localtime(t0)),
                    time.strftime("%H:%M:%S", time.localtime(t1)),
                    "，间隔 %d ms" % interval_ms if interval_ms > 0 else "",
                    ("；%d 列在该区段没有数据，留空" % len(empty_cols)) if empty_cols else ""))

    # ==================== 从记录文件二次导出 ====================
    def _read_record_file(self, path):
        """读自动记录出来的 csv：返回 (表头列名, [(epoch 秒, [各列原文])])"""
        cols, rows = [], []
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            rd = csv.reader(f)
            for k, row in enumerate(rd):
                if not row:
                    continue
                if k == 0:
                    cols = [c.strip() for c in row]
                    continue
                ts = self._parse_time_text(row[0], time.time()) if row[0].strip() else None
                if ts is None:
                    continue
                rows.append((ts, row[1:]))
        if cols and cols[0].strip() in ("时间", "time", "Time"):
            cols = cols[1:]
        return cols, rows

    def _export_from_record(self):
        """挑一个记录文件 → 选时间区段 / 导出间隔 / 数据列 → 另存一份干净的 csv"""
        folder = os.path.dirname(self._rec_base()) or os.getcwd()
        path = filedialog.askopenfilename(
            parent=self.root, title="选择要二次导出的记录文件", initialdir=folder,
            filetypes=[("记录 CSV", "*.csv"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            cols, rows = self._read_record_file(path)
        except Exception as e:
            self._warn_box("文件读不了", "读取失败：\n%s" % e, parent=self.root)
            return
        if not rows or not cols:
            self._warn_box("文件是空的",
                                "这个文件里没有可解析的数据行", parent=self.root)
            return

        first_ts, last_ts = rows[0][0], rows[-1][0]
        fmt = "%Y-%m-%d %H:%M:%S"
        top = tk.Toplevel(self.root)
        top.withdraw()
        self._style_toplevel(top)
        top.title("从记录文件二次导出")
        top.configure(bg=BG)
        top.resizable(False, False)
        top.transient(self.root)

        wrap = tk.Frame(top, bg=BG)
        wrap.pack(fill="both", expand=True, padx=14, pady=12)

        tk.Label(wrap, text="记录文件：%s（共 %d 行，%s ~ %s）"
                            % (os.path.basename(path), len(rows),
                               time.strftime(fmt, time.localtime(first_ts)),
                               time.strftime(fmt, time.localtime(last_ts))),
                 bg=BG, fg=ACCENT, font=SMALL, wraplength=_dp(420),
                 justify="left").pack(anchor="w")
        tk.Label(wrap, text="时间区段（可改，如 2026-11-18 10:30:00 或 10:30:00）",
                 bg=BG, fg=SUBTEXT, font=SMALL, wraplength=_dp(380), justify="left").pack(anchor="w",
                                                                                    pady=(6, 0))
        row = tk.Frame(wrap, bg=BG)
        row.pack(fill="x", pady=(4, 2))
        tk.Label(row, text="从", bg=BG, fg=TEXT, font=SMALL).pack(side="left")
        v_from = tk.StringVar(value=time.strftime(fmt, time.localtime(first_ts)))
        tk.Entry(row, textvariable=v_from, width=20,
                 font=("Consolas", 9)).pack(side="left", padx=(4, 10))
        tk.Label(row, text="到", bg=BG, fg=TEXT, font=SMALL).pack(side="left")
        v_to = tk.StringVar(value=time.strftime(fmt, time.localtime(last_ts)))
        tk.Entry(row, textvariable=v_to, width=20,
                 font=("Consolas", 9)).pack(side="left", padx=(4, 0))

        quick = tk.Frame(wrap, bg=BG)
        quick.pack(fill="x", pady=(2, 5))

        def set_span(sec):
            end = last_ts
            start = max(first_ts, end - sec) if sec else first_ts
            v_from.set(time.strftime(fmt, time.localtime(start)))
            v_to.set(time.strftime(fmt, time.localtime(end)))

        for txt, sec in (("全部", 0), ("最近 5 分钟", 300), ("最近 1 小时", 3600),
                         ("最近 1 天", 86400)):
            ttk.Button(quick, text=txt, width=10,
                       command=lambda s=sec: set_span(s)).pack(side="left", padx=(0, 6))

        ivrow = tk.Frame(wrap, bg=BG)
        ivrow.pack(fill="x", pady=(0, 8))
        tk.Label(ivrow, text="导出间隔", bg=BG, fg=TEXT, font=SMALL).pack(side="left")
        v_iv = tk.StringVar(value="0")
        tk.Entry(ivrow, textvariable=v_iv, width=6,
                 font=("Consolas", 9)).pack(side="left", padx=(6, 5))
        tk.Label(ivrow, text="ms（0 = 每条都导）", bg=BG, fg=SUBTEXT,
                 font=SMALL).pack(side="left")

        tk.Label(wrap, text="要导出的数据列", bg=BG, fg=SUBTEXT, font=SMALL).pack(anchor="w",
                                                                          pady=(2, 2))
        box = tk.Frame(wrap, bg=PANEL)
        box.pack(fill="both", expand=True, pady=(0, 10))
        sel_vars = []
        for j, name in enumerate(cols):
            v = tk.BooleanVar(value=True)
            sel_vars.append(v)
            ckbutton(box, text="%d. %s" % (j + 1, name), variable=v).pack(
                anchor="w", padx=10, pady=1)

        btn = tk.Frame(wrap, bg=BG)
        btn.pack(fill="x")
        tk.Label(btn, text="导出后另存为新文件，原记录文件不动", bg=BG, fg=SUBTEXT,
                 font=SMALL).pack(side="left")

        def do_export():
            try:
                t0 = self._parse_time_text(v_from.get(), last_ts)
                t1 = self._parse_time_text(v_to.get(), last_ts)
            except Exception:
                self._warn_box("时间格式不对",
                                     "请按 2026-11-18 10:30:00 或 10:30:00 的格式填写",
                                     parent=top)
                return
            if t0 > t1:
                self._warn_box("时间区段有误", "起始时间要早于结束时间", parent=top)
                return
            try:
                iv = int(float(v_iv.get().strip() or "0"))
            except Exception:
                self._warn_box("导出间隔不对", "间隔请填毫秒数，如 0 / 500 / 1000",
                                     parent=top)
                return
            if iv < 0:
                self._warn_box("导出间隔不对", "间隔不能是负数", parent=top)
                return
            picked = [j for j, v in enumerate(sel_vars) if v.get()]
            if not picked:
                self._warn_box("请至少选一项", "至少勾选一个数据列", parent=top)
                return
            top.destroy()
            self._write_record_csv(path, cols, picked, t0, t1, iv)

        ttk.Button(btn, text="取消", width=8, command=top.destroy).pack(side="right")
        ttk.Button(btn, text="导出", width=8, style="Accent.TButton",
                   command=do_export).pack(side="right", padx=(0, 6))

        top.update_idletasks()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width()
                                             - max(top.winfo_reqwidth(), 1)) // 2)
        y = self.root.winfo_rooty() + 80
        top.geometry("+%d+%d" % (x, y))
        self._top_show(top)
        try:
            top.grab_set()
        except Exception:
            pass

    def _write_record_csv(self, src_path, cols, picked, t0, t1, interval_ms=0):
        """按区段/间隔从记录文件里挑行，另存成新 csv（边读边写，多大的文件都只占一行内存）"""
        base = os.path.splitext(os.path.basename(src_path))[0]
        path = filedialog.asksaveasfilename(
            parent=self.root, title="保存二次导出结果",
            defaultextension=".csv",
            initialfile="%s_筛选_%s.csv" % (base, time.strftime("%Y%m%d_%H%M%S")),
            filetypes=[("CSV 文件", "*.csv"), ("所有文件", "*.*")])
        if not path:
            return
        step = interval_ms / 1000.0 if interval_ms and interval_ms > 0 else 0.0
        written = 0
        filled = [False] * len(picked)
        head = None

        def emit(wr, ts, row):
            nonlocal written
            out = [time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))]
            for n, j in enumerate(picked):
                txt = row[j + 1] if j + 1 < len(row) else ""   # row[0] 是时间
                if str(txt).strip():
                    filled[n] = True
                out.append(txt)
            wr.writerow(out)
            written += 1

        try:
            with open(src_path, "r", encoding="utf-8-sig", newline="") as rf, \
                    open(path, "w", newline="", encoding="utf-8-sig") as wf:
                rd, wr = csv.reader(rf), csv.writer(wf)
                last_b = None
                pend = None
                for row in rd:
                    if not row or not row[0].strip():
                        continue
                    if head is None:            # 表头
                        head = [c.strip() for c in row]
                        wr.writerow(["时间"] + [
                            head[j + 1] if j + 1 < len(head) else "列%d" % (j + 1)
                            for j in picked])
                        continue
                    try:
                        ts = self._parse_time_text(row[0], time.time())
                    except Exception:
                        continue
                    if ts is None or ts < t0 or ts > t1:
                        continue
                    if not step:
                        emit(wr, ts, row)
                        continue
                    b = int((ts - t0) // step)
                    if last_b is None:
                        last_b = b
                    if b != last_b:             # 每个间隔只留最后一条
                        if pend:
                            emit(wr, pend[0], pend[1])
                        last_b = b
                    pend = (ts, row)
                if step and pend:
                    emit(wr, pend[0], pend[1])
        except Exception as e:
            self._warn_box("导出失败", str(e), parent=self.root)
            return
        if not written:
            try:
                os.remove(path)
            except OSError:
                pass
            self._warn_box("没有数据", "该时间区段内这个文件没有数据，换个区段试试",
                                parent=self.root)
            return
        empty_cols = [picked[n] for n in range(len(picked)) if not filled[n]]
        self.stat_left.configure(
            text="已从 %s 导出 %d 行 / %d 列到 %s（%s ~ %s%s%s）"
                 % (os.path.basename(src_path), written, len(picked),
                    os.path.basename(path),
                    time.strftime("%H:%M:%S", time.localtime(t0)),
                    time.strftime("%H:%M:%S", time.localtime(t1)),
                    "，间隔 %d ms" % interval_ms if interval_ms > 0 else "",
                    ("；%d 列在该区段没有数据，留空" % len(empty_cols)) if empty_cols else ""))

    def _clear(self):
        self.stream_tree.delete(*self.stream_tree.get_children())
        _ui_empty_sync(self.stream_tree, getattr(self, "stream_hint", None))
        if hasattr(self, "stream_buf"):
            for k in self.stream_buf:
                self.stream_buf[k].clear()
            for k in getattr(self, "_stream_drawn", {}):
                self._stream_drawn[k] = None
        self.pkt_count = self.frame_count = self.drop_count = 0
        for src in CHAN_KEYS:
            ch = self.chans[src]
            ch["pkt"] = ch["frame"] = ch["drop"] = 0
            ch["hist"].clear()
        self._next_table_ts = {src: 0.0 for src in CHAN_KEYS}
        self._stream_float_fill()            # 悬浮窗开着的话跟着清空
        self._reset_parsed()

    # ==================== 发送 ====================
    def _send(self):
        text = self.send_text.get("1.0", "end").strip()
        if not text:
            return
        try:
            payload = up.symbol_from_text(text, self.send_hex.get())
        except Exception as e:
            self._warn_box("发送失败", "十六进制内容有误：\n%s" % e)
            return
        if self.comm == "tcpc":
            self._send_tcpc(payload)
            return
        if self.comm == "tcps":
            self._send_tcps(payload)
            return
        if self.comm in MODBUS_CHANS:       # 这两页没有「发送」这一栏
            return
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.sendto(payload, (self.tip_var.get().strip(), int(self.tport_var.get())))
            sock.close()
            self.stat_left.configure(text="已发送 %d 字节到 %s:%s"
                                     % (len(payload), self.tip_var.get().strip(),
                                        self.tport_var.get()))
        except Exception as e:
            self._warn_box("发送失败", "目标 %s:%s 发送失败：\n%s"
                                 % (self.tip_var.get(), self.tport_var.get(), e))

    def _send_tcpc(self, payload):
        """TCP 客户端：已连上就直接发；没连上就临时连一次发完关掉"""
        sock = self.tcpc_sock if self._tcpc_up() else None
        tmp = None
        try:
            ip = (self.tcpc_ip_var.get() or "").strip()
            port = int(self.tcpc_port_var.get())
            if sock is None:
                tmp = socket.create_connection((ip, port), timeout=3.0)
                sock = tmp
            sock.sendall(payload)
            self.stat_left.configure(text="已发送 %d 字节到 %s:%d（TCP）"
                                     % (len(payload), ip, port))
        except Exception as e:
            self._warn_box("发送失败", "发到 %s:%s 失败：\n%s"
                                     % (self.tcpc_ip_var.get(), self.tcpc_port_var.get(), e))
        finally:
            if tmp is not None:
                try:
                    tmp.close()
                except Exception:
                    pass

    def _send_tcps(self, payload):
        """TCP 服务端：发给所有已连上的客户端"""
        with self._tcps_lock:
            items = list(self.tcps_clients.items())
        if not items:
            self._warn_box("发送失败", "现在还没有客户端连进来。\n\n"
                                     "先在客户端那边连到本机 %s:%s，再点发送。"
                                 % (self.tcps_bind_var.get() or "0.0.0.0",
                                    self.tcps_port_var.get()))
            return
        ok, bad = 0, []
        for addr, conn in items:
            try:
                conn.sendall(payload)
                ok += 1
            except Exception:
                bad.append("%s:%d" % (addr[0], addr[1]))
        text = "已发送 %d 字节给 %d 个客户端" % (len(payload), ok)
        if bad:
            text += "（%s 发送失败）" % "、".join(bad)
        self.stat_left.configure(text=text)

    # ==================== 配置 ====================
    def _config_path(self):
        """配置文件就在 软件目录\\config 里（和记录文件夹放一起，根目录保持干净）"""
        return os.path.join(self._cfg_dir(), CONFIG_NAME)

    @staticmethod
    def _cfg_ip_modes(cfg):
        """读「按来源 IP 分流」的配置，脏数据直接跳过

        新配置：一行带 nmea / use_rule / use_defs 三个开关和它自己的 rule / defs；
        老配置：只有 mode 一个单选值，读的时候换算成三个开关。
        """
        out = []
        for it in (cfg.get("ip_modes") or []):
            if not isinstance(it, dict):
                continue
            ip = str(it.get("ip", "")).strip()
            if not ip:
                continue
            mode = str(it.get("mode", "defs") or "defs").strip().lower()
            if mode not in ("defs", "rule", "both", "nmea", "rf", "off"):
                mode = "defs"
            net = str(it.get("net", "both") or "both").strip().lower()
            if net not in ("both", "udp", "tcp"):
                net = "both"
            row = {"ip": ip, "mode": mode}
            if isinstance(it.get("parsers"), list):
                sel = [k for k in PARSE_KEYS
                       if k in {str(x) for x in it["parsers"]}]
                row["parsers"] = sel
                row["nmea"] = "nmea" in sel
                row["use_rule"] = "rule" in sel
                row["use_defs"] = "defs" in sel
            elif any(k in it for k in ("nmea", "use_rule", "use_defs")):
                row["nmea"] = bool(it.get("nmea"))
                row["use_rule"] = bool(it.get("use_rule"))
                row["use_defs"] = bool(it.get("use_defs"))
                row["parsers"] = App._prof_parsers(row)
            if any(k in row for k in ("nmea", "use_rule", "use_defs")):
                rule = it.get("rule")
                if isinstance(rule, dict):
                    row["rule"] = {k: rule[k] for k in
                                   ("head", "head_hex", "tail", "tail_hex", "sep",
                                    "sep_hex", "drop", "names", "units", "scales")
                                   if k in rule}
                defs = it.get("defs")
                if isinstance(defs, list):
                    row["defs"] = [dict(d) for d in defs if isinstance(d, dict)]
                row["mode"] = App._prof_mode(row)     # 老代码还看 mode
            if net != "both":
                row["net"] = net
            out.append(row)
        return out

    def _cfg_items(self, cfg):
        """读配置里的报文轮询表

        - 配置里有 `mb_items`（哪怕是空列表）：照单全收 —— 用户全删了就该是空的，
          不能每次开软件又冒出一条默认报文。
        - 只有真·老配置（还没有 `mb_items`，只存着 mb_frame / mb_start 这些）才升级成一行。
        """
        items = cfg.get("mb_items")
        if isinstance(items, list):
            out = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                d = dict(DEFAULT_MB_ITEM)
                d.update({k: it[k] for k in DEFAULT_MB_ITEM if k in it})
                out.append(d)
            return out
        legacy = any(cfg.get(k) not in (None, "") for k in
                     ("mb_frame", "mb_func", "mb_start", "mb_cnt", "mb_kind", "mb_names"))
        if not legacy:
            return []
        d = dict(DEFAULT_MB_ITEM)
        d["frame"] = self._cfg_frame(cfg)
        for key in ("mb_kind", "mb_scale", "mb_bias", "mb_poll", "mb_names", "mb_units"):
            short = key[3:]
            if cfg.get(key) not in (None, ""):
                d[short] = str(cfg.get(key))
        return [d]

    @staticmethod
    def _cfg_frame(cfg):
        """取配置文件里的请求报文；老配置没有 mb_frame 就用 mb_func/mb_start/mb_count 拼一条"""
        frame = (cfg.get("mb_frame") or "").strip()
        if frame:
            return frame
        try:
            slave = int(float(cfg.get("slave", 1) or 1))
        except Exception:
            slave = 1
        func = 3 if str(cfg.get("mb_func", "03")).startswith("03") else 4
        try:
            start = int(float(cfg.get("mb_start", 0) or 0))
            count = max(1, int(float(cfg.get("mb_count", 8) or 8)))
        except Exception:
            start, count = 0, 8
        body = bytes([slave & 0xFF, func,
                      (start >> 8) & 0xFF, start & 0xFF,
                      (count >> 8) & 0xFF, count & 0xFF])
        return body.hex(" ").upper()

    def _load_config(self):
        """读配置：期间所有变量回调都不写盘，读完再放开"""
        self._migrate_into_config()          # 老配置还在软件目录根下的话，先搬进 config
        self._loading = True
        try:
            self._apply_config()
        finally:
            self._loading = False

    def _apply_config(self):
        try:
            with open(self._config_path(), "r", encoding="utf-8") as fp:
                raw = json.load(fp)
            if not isinstance(raw, dict):
                raw = {}
            cfg = dict(DEFAULT_CFG, **raw)
        except Exception:
            raw = {}                      # 没有配置文件 / 读坏了：全用默认，轮询表就是空的
            cfg = dict(DEFAULT_CFG)
        self.port_var.set(str(cfg.get("listen_port", "8000")))
        self.bind_var.set(cfg.get("bind_addr", "0.0.0.0"))
        self.tip_var.set(cfg.get("target_ip", "127.0.0.1"))
        self.tport_var.set(str(cfg.get("target_port", "9000")))
        self.head_var.set(cfg.get("head", "68"))
        self.head_hex.set(bool(cfg.get("head_hex", True)))
        self.tail_var.set(cfg.get("tail", "0D 0A"))
        self.tail_hex.set(bool(cfg.get("tail_hex", True)))
        self.sep_var.set(cfg.get("sep", ","))
        self.sep_hex.set(bool(cfg.get("sep_hex", False)))
        self.drop_var.set(str(cfg.get("drop_head_chars", "0")))
        self.names_var.set(cfg.get("names", ""))
        self.units_var.set(cfg.get("units", ""))
        self.scales_var.set(cfg.get("scales", ""))
        self.send_hex.set(bool(cfg.get("send_hex", False)))
        self.use_defs.set(bool(cfg.get("use_defs", False)))
        self.defs_and_rule.set(bool(cfg.get("defs_and_rule", False)))
        self.ui_ms.set(str(cfg.get("ui_ms", 500)))
        self.hist_max_var.set(str(cfg.get("hist_max", MAX_HISTORY)))
        self.gps_clock_on = bool(int(cfg.get("gps_clock", 1) or 0))
        self._gps_state = "idle" if self.gps_clock_on else "off"
        self._paint_gps_btn()
        if hasattr(self, "stream_fmt"):
            self.stream_fmt.set("ASCII" if str(cfg.get("stream_fmt", "HEX")).upper() == "ASCII"
                                else "HEX")
            self._paint_stream_fmt()
            self._fill_stream_from_buf()
        _rp = cfg.get("rec_path", "") or ""
        _low = _rp.replace("/", "\\").lower()
        if "\\temp\\" in _low or "\\tmp\\" in _low:   # 临时目录里的记录一律无效，回到软件目录
            _rp = ""
        self.rec_path_var.set(_rp)
        self._refresh_rec_dir()
        legacy_iv = str(cfg.get("rec_iv", 0))
        for _src in CHAN_KEYS:
            self.rec_iv_vars[_src].set(str(cfg.get("rec_iv_" + _src, legacy_iv)))
        legacy = bool(cfg.get("rec_enable", True))
        for _src in CHAN_KEYS:
            _v = cfg.get("rec_enable_" + _src)
            self.rec_vars[_src].set(legacy if _v is None else bool(_v))
        self.com_var.set(cfg.get("com", "COM9"))
        self.baud_var.set(str(cfg.get("baud", "9600")))
        self.bits_var.set(str(cfg.get("bytesize", "8")))
        self.parity_var.set(cfg.get("parity", "无 (N)"))
        self.stopbits_var.set(str(cfg.get("stopbits", "1")))
        self.ip_modes = self._cfg_ip_modes(cfg)
        if not self.ip_modes:      # 老配置：IP 表当年是每页各存一份，取第一份非空的搬过来（只搬这一次）
            _stored = cfg.get("chan_cfg") if isinstance(cfg.get("chan_cfg"), dict) else {}
            for _src in RAW_CHANS:
                _one = _stored.get(_src)
                if isinstance(_one, dict) and _one.get("ip_modes"):
                    self.ip_modes = self._cfg_ip_modes({"ip_modes": _one.get("ip_modes")})
                    break
        self._ipcfg_reload()
        self._refresh_ip_mode_hint()
        self.mb_items = self._cfg_items(raw)     # 用文件里真实存在的键判断老配置，别被 DEFAULT_CFG 的默认值骗了
        # 端口配置：可以同时开多个串口，每个口一套解析方式
        self.serial_ports = []
        for it in (cfg.get("serial_ports") or []):
            if not isinstance(it, dict) or not str(it.get("port") or "").strip():
                continue
            prof = dict(it.get("prof") or {})
            self.serial_ports.append({"port": str(it.get("port")).strip(),
                                      "baud": str(it.get("baud") or "9600"),
                                      "bits": str(it.get("bits") or "8"),
                                      "stop": str(it.get("stop") or "1"),
                                      "prof": {"parsers": list(self._sp_parsers(prof)),
                                               "items": [dict(x) for x in
                                                         self._sp_items(prof)],
                                               "rule": dict(prof.get("rule") or {}),
                                               "ascii": dict(prof.get("ascii") or {}),
                                               "fx": dict(prof.get("fx") or {}),
                                               "ql": dict(prof.get("ql") or {}),
                                               "defs": [dict(d) for d in (prof.get("defs") or [])
                                                        if isinstance(d, dict)]}})
        self._spcfg_reload()
        self._refresh_mb_summary()
        self.tcp_ip_var.set(cfg.get("tcp_ip", "192.168.1.10"))
        self.tcp_port_var.set(str(cfg.get("tcp_port", "502")))
        # 报文解析的传输方式：上次选的哪个就还哪个
        self.tcpc_ip_var.set(cfg.get("tcpc_ip", "127.0.0.1"))
        self.tcpc_port_var.set(str(cfg.get("tcpc_port", "9000")))
        self.tcpc_lport_var.set(str(cfg.get("tcpc_lport", "") or ""))
        self.tcpc_auto.set(bool(cfg.get("tcpc_auto", True)))
        self.tcps_bind_var.set(cfg.get("tcps_bind", "0.0.0.0") or "0.0.0.0")
        self.tcps_port_var.set(str(cfg.get("tcps_port", "8000")))
        # 数据转发：目标 / 方式 / IP / 端口 / 周期 / 勾了哪几项
        _fwd = cfg.get("forward")
        _fwd = _fwd if isinstance(_fwd, dict) else {}
        self.fwd_cfg = dict(FWD_DEF, items=[])
        self.fwd_cfg.update({k: v for k, v in _fwd.items() if k in FWD_DEF})
        self.fwd_cfg["items"] = list(_fwd.get("items") or [])
        self._fwd_state()
        # CAN：转换器 / 波特率 / 发送设置
        self.can_back_var.set(self.CAN_BACK_LABEL.get(
            str(cfg.get("can_back", "virtual")), self.CAN_BACK_LABEL["virtual"]))
        self.can_ch_var.set(str(cfg.get("can_ch", "0") or "0"))
        self.can_baud_var.set(str(cfg.get("can_baud", "500k") or "500k"))
        self.can_mode_var.set("只听" if str(cfg.get("can_mode", "正常")) == "只听" else "正常")
        self.can_port_var.set(str(cfg.get("can_port", "") or ""))
        self.can_id_var.set(str(cfg.get("can_id", "123") or "123"))
        self.can_ext_var.set(bool(cfg.get("can_ext", False)))
        self.can_rtr_var.set(bool(cfg.get("can_rtr", False)))
        self.can_data_var.set(str(cfg.get("can_data", "11 22 33 44") or ""))
        self.can_period_var.set(str(cfg.get("can_period", "0") or "0"))
        # 报文三页各自的规则：老配置（顶层 head / tail / defs…）整体算「UDP 报文」那一页的
        legacy_rules = {
            "head": cfg.get("head", "68"), "head_hex": bool(cfg.get("head_hex", True)),
            "tail": cfg.get("tail", "0D 0A"), "tail_hex": bool(cfg.get("tail_hex", True)),
            "sep": cfg.get("sep", ","), "sep_hex": bool(cfg.get("sep_hex", False)),
            "drop": str(cfg.get("drop_head_chars", "0")),
            "names": cfg.get("names", ""), "units": cfg.get("units", ""),
            "scales": cfg.get("scales", ""),
            "use_defs": bool(cfg.get("use_defs", False)),
            "defs_and_rule": bool(cfg.get("defs_and_rule", False)),
            "ip_modes": self._cfg_ip_modes(cfg),
            "defs": [d for d in (cfg.get("defs") or []) if isinstance(d, dict)],
        }
        stored = cfg.get("chan_cfg") if isinstance(cfg.get("chan_cfg"), dict) else {}
        self.ch_cfg = {}
        for _src in RAW_CHANS:
            one = dict(DEFAULT_CHAN_CFG)
            one["defs"] = []
            if _src == "udp":
                one.update(legacy_rules)
            got = stored.get(_src)
            if isinstance(got, dict):
                one.update({k: v for k, v in got.items() if k in DEFAULT_CHAN_CFG})
            self.ch_cfg[_src] = one
        # 上次停在哪一页就还回哪一页（老配置里的 comm 也认）
        _page = cfg.get("page") or "udp"
        if _page not in CHAN_KEYS:
            _page = {"UDP": "udp", "Modbus RTU": "mb", "串口": "mb", "Modbus TCP": "mt"}.get(
                str(cfg.get("comm", "")), "udp")
        self._pending_comm = _page
        self.defs = [up.DataDef.from_dict(d) for d in (cfg.get("defs") or [])
                     if isinstance(d, dict)]
        self.dash_items = [dict(x) for x in (cfg.get("dash") or [])
                           if isinstance(x, dict)
                           and x.get("kind", "dial") not in DASH_RETIRED]
        self._dash_sel = 0 if self.dash_items else -1
        self.parse_cols = {str(k): int(v) for k, v in (cfg.get("parse_cols") or {}).items()
                           if str(k) in ("proto", "idx", "name", "unit", "value")}
        # PLC协议 / OPC UA 设备表（按 IP 配置）：老配置没有就是空表
        self.ind_devs, self.ua_devs = [], []

        def _dev_of(d, dproto="s7"):
            return {"ip": str(d.get("ip")).strip(),
                    "port": int(float(d.get("port") or 0)),
                    "proto": str(d.get("proto") or dproto),
                    "params": dict(d.get("params") or {}),
                    "items": [dict(it) for it in (d.get("items") or []) if isinstance(it, dict)],
                    "on": True}

        for d in (cfg.get("ind_devs") or []):
            if not isinstance(d, dict) or not str(d.get("ip") or "").strip():
                continue
            if str(d.get("proto") or "") in ("invt", "xinje"):
                continue        # 汇川 / 信捷两个协议已下掉，老配置里的这两类设备不再加载
            # OPC UA 以前混在 PLC 页里，现在归到第 ⑧ 页：老设备自动搬过去，地址表不用重填
            if str(d.get("proto") or "") == "ua":
                dev = _dev_of(d, "ua")
                dev["proto"] = "ua"
                if not dev["port"]:
                    dev["port"] = 4840
                self.ua_devs.append(dev)
            else:
                self.ind_devs.append(_dev_of(d))
        for d in (cfg.get("ua_devs") or []):
            if not isinstance(d, dict) or not str(d.get("ip") or "").strip():
                continue
            dev = _dev_of(d, "ua")
            dev["proto"] = "ua"
            if not dev["port"]:
                dev["port"] = 4840
            self.ua_devs.append(dev)
        # 数据项显示名（左双击改过的名字）：{通道: {原名: 显示名}}
        self.name_alias = {}
        for s, m in (cfg.get("name_alias") or {}).items():
            if s in CHAN_KEYS and isinstance(m, dict):
                clean = {str(k): str(v) for k, v in m.items() if str(k).strip() and str(v).strip()}
                if clean:
                    self.name_alias[s] = clean
        # 数据项单位（左双击「单位」列改过的）：{通道: {原名: 单位}}
        self.unit_alias = {}
        for s, m in (cfg.get("unit_alias") or {}).items():
            if s in CHAN_KEYS and isinstance(m, dict):
                clean = {str(k): str(v) for k, v in m.items() if str(k).strip() and str(v).strip()}
                if clean:
                    self.unit_alias[s] = clean
        # 删掉的解析项（点「协议」列删的）：{通道: [原名, ...]}
        self.del_items = {}
        for s, lst in (cfg.get("del_items") or {}).items():
            if s in CHAN_KEYS and isinstance(lst, list):
                clean = [str(x) for x in lst if str(x).strip()]
                if clean:
                    self.del_items[s] = clean
        # 报警规则：只留字段齐全的（老配置 / 手改坏的行直接丢掉，别把界面弄崩）
        self.alarms = []
        for a in (cfg.get("alarms") or []):
            if not isinstance(a, dict) or not a.get("name"):
                continue
            src = a.get("src") if a.get("src") in CHAN_KEYS else "udp"
            try:
                lo = None if a.get("lo") in (None, "") else float(a.get("lo"))
                hi = None if a.get("hi") in (None, "") else float(a.get("hi"))
            except Exception:
                continue
            self.alarms.append({"src": src, "name": str(a.get("name")),
                                "lo": lo, "hi": hi})
        self._alarm_sound_on = bool(cfg.get("alarm_sound", True))
        if getattr(self, "alarm_sound", None) is not None:
            try:
                self.alarm_sound.set(self._alarm_sound_on)
            except Exception:
                pass
        # 标签顺序：只认 0..n-1 的一份完整排列，坏配置就退回默认顺序
        _to = cfg.get("tab_order")
        _n = len(getattr(self, "_tab_cells", []) or [])
        if isinstance(_to, list) and _n and sorted(int(x) for x in _to if str(x).isdigit()) == list(range(_n)):
            self.tab_order = [int(x) for x in _to]
        self._tab_relayout()
        self._refresh_tabbar()
        # 左栏卡片的折叠状态（上次折起来的这次还是折着的）
        _sf = cfg.get("sec_fold")
        if isinstance(_sf, dict):
            self.sec_fold = {str(k): bool(v) for k, v in _sf.items()}
        _so = cfg.get("sec_order")
        if isinstance(_so, dict):
            self.sec_order = {str(k): [str(x) for x in v] for k, v in _so.items()
                              if isinstance(v, list)}
        _co = cfg.get("chip_order")
        if isinstance(_co, list) and _co:
            self._chip_apply_order([str(x) for x in _co])
        self._sec_fold_apply_all()
        self._sec_order_apply()
        _lw = cfg.get("left_w")
        if isinstance(_lw, (int, float)) and 300 <= int(_lw) <= 1200:
            self._apply_left_w(int(_lw))
        self._alarm_repaint()
        self._apply_parse_cols()
        if hasattr(self, "dash_canvas"):
            self._dash_draw()

    def _save_config(self):
        if getattr(self, "_loading", False):        # 正在读配置，别把半加载的状态回写
            return
        try:
            cfg = self._collect_config()
        except Exception:
            return
        try:
            with open(self._config_path(), "w", encoding="utf-8") as fp:
                json.dump(cfg, fp, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _collect_config(self):
        if self.comm in RAW_CHANS:          # 当前页的规则先存好，再一起写盘
            self._stash_rules(self.comm)
        self._sync_ip_modes_pages()         # 每页那份 IP 表跟着全局走，别再存下过期副本
        cfg = {
            "listen_port": self.port_var.get(),
            "bind_addr": self.bind_var.get(),
            "target_ip": self.tip_var.get(),
            "target_port": self.tport_var.get(),
            "head": self.head_var.get(),
            "head_hex": self.head_hex.get(),
            "tail": self.tail_var.get(),
            "tail_hex": self.tail_hex.get(),
            "sep": self.sep_var.get(),
            "sep_hex": self.sep_hex.get(),
            "drop_head_chars": self.drop_var.get(),
            "names": self.names_var.get(),
            "units": self.units_var.get(),
            "scales": self.scales_var.get(),
            "send_hex": self.send_hex.get(),
            "use_defs": bool(self.use_defs.get()),
            "defs_and_rule": bool(self.defs_and_rule.get()),
            "ui_ms": self._ui_ms_value(),
            "defs": [d.to_dict() for d in self.defs],
            "page": self.comm,
            "chan_cfg": {k: dict(v) for k, v in getattr(self, "ch_cfg", {}).items()},
            "tcpc_ip": self.tcpc_ip_var.get(),
            "tcpc_port": self.tcpc_port_var.get(),
            "tcpc_lport": self.tcpc_lport_var.get(),
            "tcpc_auto": bool(self.tcpc_auto.get()),
            "tcps_bind": self.tcps_bind_var.get(),
            "tcps_port": self.tcps_port_var.get(),
            "can_back": self._can_back_key(),
            "can_ch": self.can_ch_var.get(),
            "can_baud": self.can_baud_var.get(),
            "can_mode": self.can_mode_var.get(),
            "can_port": self.can_port_var.get(),
            "can_id": self.can_id_var.get(),
            "can_ext": bool(self.can_ext_var.get()),
            "can_rtr": bool(self.can_rtr_var.get()),
            "can_data": self.can_data_var.get(),
            "can_period": self.can_period_var.get(),
            "com": self.com_var.get(),
            "baud": self.baud_var.get(),
            "bytesize": self.bits_var.get(),
            "parity": self.parity_var.get(),
            "stopbits": self.stopbits_var.get(),
            "slave": "",          # 只显示用（「1…（2 个）」这类文字不进配置）
            "mb_items": [dict(it) for it in self.mb_items],
            "serial_ports": [dict(it) for it in getattr(self, "serial_ports", [])],
            "ip_modes": [dict(it) for it in getattr(self, "ip_modes", [])],
            "ind_devs": [dict(it) for it in getattr(self, "ind_devs", []) or []],
            "ua_devs": [dict(it) for it in getattr(self, "ua_devs", []) or []],
            # 只写 FWD_DEF 里那几个键：线程对象 / 统计不落盘
            "forward": {k: ([dict(x) for x in v] if isinstance(v, list) else v)
                        for k, v in self._fwd_state().items() if k in FWD_DEF},
        "dash": [dict(x) for x in getattr(self, "dash_items", []) if isinstance(x, dict)],
            "sec_fold": {str(k): bool(v) for k, v in getattr(self, "sec_fold", {}).items()},
            "sec_order": {str(k): list(v) for k, v in getattr(self, "sec_order", {}).items()},
            "left_w": int(getattr(self, "left_w", LEFT_W)),

            "tcp_ip": self.tcp_ip_var.get(),
            "tcp_port": self.tcp_port_var.get(),
            "hist_max": self._hist_max_value(),
            "gps_clock": 1 if bool(getattr(self, "gps_clock_on", True)) else 0,
            "stream_fmt": self.stream_fmt.get(),
            "rec_enable": self._any_rec_on(),
            "rec_path": self.rec_path_var.get(),
            "tab_order": list(getattr(self, "tab_order", []) or []),
            "chip_order": list(getattr(self, "chip_order", []) or CHIP_ORDER),
            "rec_iv": self._rec_iv_value("udp"),
        "parse_cols": dict(getattr(self, "parse_cols", None) or {}),
        "name_alias": {s: dict(m) for s, m in (getattr(self, "name_alias", {}) or {}).items()
                       if m},
        "unit_alias": {s: dict(m) for s, m in (getattr(self, "unit_alias", {}) or {}).items()
                       if m},
        "del_items": {s: list(v) for s, v in (getattr(self, "del_items", {}) or {}).items()
                      if v},
        "alarms": [{"src": a.get("src"), "name": a.get("name"),
                    "lo": a.get("lo"), "hi": a.get("hi")}
                   for a in getattr(self, "alarms", [])],
        "alarm_sound": bool(getattr(self, "_alarm_sound_on", True)),
        }
        for _src in CHAN_KEYS:              # 五路各自的记录开关与间隔
            cfg["rec_enable_" + _src] = bool(self.rec_vars[_src].get())
            cfg["rec_iv_" + _src] = self._rec_iv_value(_src)
        return cfg

    # ==================== 自检 ====================
    def _selftest_done(self):
        print("窗口尺寸：%dx%d" % (self.root.winfo_width(), self.root.winfo_height()))
        self.root.quit()

    def _acquire_instance_lock(self):
        """同一个软件目录只允许一个实例写记录，两个窗口一起写会把 csv 写乱"""
        if App._inst_lock is not None:
            return True
        path = os.path.join(self._cfg_dir(), LOCK_NAME)
        try:
            f = open(path, "a+b")
        except Exception:
            return True                      # 锁文件都建不了就别拦着用户了
        try:
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except Exception:
            try:
                f.close()
            except Exception:
                pass
            return False
        App._inst_lock = f
        return True

    def _guard_single_instance(self):
        """检测到同一目录已开着一个：本窗口关闭自动记录，只解析不写文件"""
        if self.selftest or self._acquire_instance_lock():
            return True
        try:
            for src in CHAN_KEYS:
                if hasattr(self, "rec_vars"):
                    self.rec_vars[src].set(False)
            self._rec_close_all()
            self.stat_left.configure(
                text="同一目录已有另一个实例在运行：本窗口已关闭自动记录，避免把记录文件写乱")
        except Exception:
            pass
        return False

    def run(self):
        try:
            self.root.protocol("WM_DELETE_WINDOW", self._on_close)
            self._guard_single_instance()
            self.root.mainloop()
        finally:
            # --selftest 只是开窗量一下尺寸，别把用户正经的配置写回成默认值
            if not self.selftest:
                self._save_config()

    def _on_close(self):
        self._closing = True                # 先立个旗：刷新回调（tick / Configure）立刻停手
        try:
            self._alarm_stop.set()          # 先停响铃线程，别在退出时还「滴」一声
        except Exception:
            pass
        try:
            if getattr(self, "_clock_job", None):
                self.root.after_cancel(self._clock_job)
            if getattr(self, "_pump_job", None):
                self.root.after_cancel(self._pump_job)
            if getattr(self, "_dash_job", None):
                self.root.after_cancel(self._dash_job)
        except Exception:
            pass
        for i in list(getattr(self, "curve_wins", {}).keys()):
            self._close_curve(i)
        try:
            self._dash_float_close_all()     # 仪表悬浮窗一起收掉
        except Exception:
            pass
        self._stop_listen()
        try:
            self._sp_close_all()             # 端口配置里开着的串口一起关掉
        except Exception:
            pass
        if self.mb_thread:
            self._stop_mb()
        if self.mt_thread:
            self._stop_mt()
        if self.tcpc_thread:
            self._stop_tcpc()
        if self.tcps_thread:
            self._stop_tcps()
        if getattr(self, "can_backend", None) is not None:
            self._stop_can()
        for _ch in ("ind", "ua"):        # PLC / OPC UA 的轮询线程也要停，别在关窗后还发请求
            try:
                if any(self._alive(t) for t in (self._plc_g(_ch, "th", {}) or {}).values()):
                    self._ind_stop(_ch)
            except Exception:
                pass
        self._rec_close_all()
        try:
            self._fwd_stop(save=False)       # 数据转发线程一起收掉，别在退出后还往外发
        except Exception:
            pass
        self._save_config()
        self.root.destroy()


def main():
    args = sys.argv[1:]
    app = App(selftest="--selftest" in args, autolisten="--listen" in args)
    app.run()


if __name__ == "__main__":
    main()


