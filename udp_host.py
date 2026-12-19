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
import socket
import struct
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

import udp_parser as up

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


# ---------- 配色 / 字体（与罗盘上位机保持一致） ----------
BG = "#0f1318"
PANEL = "#161b22"
PANEL2 = "#1c232c"
BORDER = "#2a3542"
TEXT = "#dbe4ee"
SUBTEXT = "#8494a6"
ACCENT = "#31c48d"
ACCENT2 = "#2f81f7"
WARN = "#f0a04b"
ERR = "#f4696b"

UI_FONT = ("Microsoft YaHei UI", 10)
SMALL = ("Microsoft YaHei UI", 9)
NUM_FONT = ("Consolas", 12, "bold")
MONO = ("Consolas", 9)

# ---------- 界面尺度（一处改，全界面统一） ----------
PAD = 12            # 卡片内左右留白
GAP = 10            # 卡片之间的间距
LEFT_W = 456        # 左栏宽度（够放下最长的那行标签）
TITLE_FONT = ("Microsoft YaHei UI", 10, "bold")
TINY = ("Microsoft YaHei UI", 8)

CONFIG_NAME = "udp_config.json"
ICON_NAME = "报文解析上位机.ico"      # 窗口/任务栏图标（打包时随 exe 一起带上）
MAX_ROWS = 500
MAX_HISTORY = 20000          # 历史缓存的最大帧数（供导出 CSV / 曲线使用）

# 五路数据通道：UDP 报文 / TCP 客户端 / TCP 服务端 / Modbus RTU / Modbus TCP
# 每路各自一套数据项、数值、历史、报文流、记录文件，互不覆盖，可以同时运行
CHAN_KEYS = ("udp", "tcpc", "tcps", "mb", "mt")
# 「通道」下拉框里显示的名字：Modbus 两路写全，别跟报文的 TCP 混
CHAN_PICK = {"udp": "UDP", "tcpc": "TCP客户端", "tcps": "TCP服务端",
             "mb": "Modbus RTU", "mt": "Modbus TCP"}
CHAN_PICK_OF = {v: k for k, v in CHAN_PICK.items()}      # 显示名 → 通道键
CHAN_LABEL = {"udp": "UDP", "tcpc": "TCP客户端", "tcps": "TCP服务端",
              "mb": "RTU", "mt": "TCP"}
# 窄地方（顶栏、勾选项）用的短名，免得把一行挤爆
CHAN_SHORT = {"udp": "UDP", "tcpc": "TCP客", "tcps": "TCP服", "mb": "RTU", "mt": "TCP"}
# 「解析结果」表的协议列用长名，跟顶栏页面 / 状态胶囊上的叫法对齐
CHAN_TITLE = {"udp": "UDP 报文", "tcpc": "TCP 客户端", "tcps": "TCP 服务端",
              "mb": "Modbus RTU", "mt": "Modbus TCP"}
CHAN_COLOR = {"udp": ACCENT2, "tcpc": ACCENT2, "tcps": ACCENT2, "mb": ACCENT, "mt": WARN}
# 状态胶囊上的叫法：把「报文用的 TCP」和「Modbus TCP」分开，别混
CHIP_TITLE = {"udp": "UDP 报文", "tcpc": "TCP 客户端·报文", "tcps": "TCP 服务端·报文",
              "mb": "Modbus RTU", "mt": "Modbus TCP"}
CHIP_TIP = {"udp": "收 UDP 报文（自定义协议）",
            "tcpc": "作为客户端连对方的 TCP 服务器，收自定义报文",
            "tcps": "作为服务端等别人连，收自定义报文",
            "mb": "走串口的 Modbus RTU 轮询",
            "mt": "走网口的 Modbus TCP 轮询（502 那套）"}

# 顶栏的页面下拉：页面键就是通道键（每页各有一套参数、规则、报文流、解析结果）
PAGES = (("udp", "① UDP 报文"),
         ("tcpc", "② TCP 客户端（报文）"),
         ("tcps", "③ TCP 服务端（报文）"),
         ("mb", "④ Modbus RTU 轮询"),
         ("mt", "⑤ Modbus TCP 轮询"))
PAGE_NAME = dict(PAGES)
MODBUS_CHANS = ("mb", "mt")          # 走报文轮询表的两页
RAW_CHANS = ("udp", "tcpc", "tcps")  # 走「报文规则 + 数据定义」的三页
# 兼容原来的写法：页面 → 传输方式
RAW_MODE_OF = {"udp": "UDP", "tcpc": "TCPC", "tcps": "TCPS"}

# 仪表板：一块仪表能画成什么样
DASH_KINDS = (("dial", "指针表盘"), ("ring", "圆环表"), ("thermo", "液位柱"),
              ("attitude", "姿态模型"), ("num", "数值卡片"), ("lamp", "指示灯"),
              ("btn", "按钮"), ("card", "读写卡片"))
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
DASH_W, DASH_H, DASH_GAP = 240, 264, 10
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
IID_PREFIX = {"udp": "u", "tcpc": "c", "tcps": "s", "mb": "m", "mt": "t"}   # 表格行号前缀，避免各页撞号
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


def local_ipv4_list(include_loopback=True):
    """枚举本机当前所有 IPv4 地址（有线/无线/虚拟网卡都算），按网卡顺序返回"""
    ips = []

    def add(ip):
        ip = (ip or "").strip()
        if not ip or ip.startswith("169.254."):     # 自动私有地址没意义，跳过
            return
        if ip not in ips:
            ips.append(ip)

    try:                                            # 首选：解析 ipconfig，最全
        flags = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW
        out = subprocess.run(["ipconfig"], capture_output=True, timeout=8,
                             creationflags=flags).stdout
        for enc in ("mbcs", "utf-8", "gbk"):
            try:
                text = out.decode(enc)
                break
            except Exception:
                text = ""
        for m in re.finditer(r"(?:IPv4|IP Address)[^\d]*"
                             r"([0-9]{1,3}(?:\.[0-9]{1,3}){3})", text,
                             re.IGNORECASE):
            add(m.group(1))
    except Exception:
        pass
    if not ips:                                     # 兜底：走主机名解析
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
    if include_loopback:
        add("127.0.0.1")
    return ips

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
    "stream_fmt": "HEX",
    "ip_modes": [],
    "rec_enable": True,
    "rec_path": "",
    "rec_iv": 0,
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
    "mb_sim": True,
    "mb_names": "",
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
}

# 报文三页的规则默认值（每页各存一份）
DEFAULT_CHAN_CFG = {"head": "68", "head_hex": True, "tail": "0D 0A", "tail_hex": True,
                    "sep": ",", "sep_hex": False, "drop": "0",
                    "names": "", "units": "", "scales": "",
                    "use_defs": False, "defs_and_rule": False,
                    "ip_modes": [], "defs": []}

# ---------- Modbus RTU 协议小工具 ----------
MB_KINDS = {"u16": 1, "i16": 1, "u32": 2, "i32": 2, "f32": 2}

# 一条 Modbus 轮询项（左栏表格的一行）
REC_DIR_NAME = "记录"          # 软件目录下的记录根文件夹（按日期再分一层）
REC_FILE_STEM = "数据记录"      # 每路一个文件一直写：数据记录_UDP.csv / _TCP客户端.csv / _RTU.csv…

DEFAULT_MB_ITEM = {"frame": "01 03 00 00 00 08", "kind": "u16", "scale": "1",
                   "bias": "0", "names": "", "units": "", "poll": "200", "on": True,
                   "ch": "both"}
# 一条报文发往哪一路：both=两路都发，rtu=只 RTU，tcp=只 TCP
MB_CHOICES = (("both", "两路都发"), ("rtu", "只 Modbus RTU"), ("tcp", "只 Modbus TCP"))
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


def mb_decode(kind, regs, scale=1.0, bias=0.0):
    """按数据类型把寄存器列表转成物理量列表"""
    words = MB_KINDS.get(kind, 1)
    out = []
    pos = 0
    while pos + words <= len(regs):
        chunk = regs[pos:pos + words]
        if kind == "i16":
            v = chunk[0] - 0x10000 if chunk[0] >= 0x8000 else chunk[0]
        elif kind in ("u32", "i32"):
            v = (chunk[0] << 16) | chunk[1]
            if kind == "i32" and v >= 0x80000000:
                v -= 0x100000000
        elif kind == "f32":
            try:
                v = struct.unpack(">f", struct.pack(">HH", chunk[0], chunk[1]))[0]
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
        self._panels = {}           # 各页表格区的位置记录（悬浮窗开着时本体可以收起来）
        self._mirrors = {}          # 报文流 / 报警 等整表镜像悬浮窗：{key: {...}}
        self.parse_cols = {}        # 解析结果表的列宽（拖表头分隔线改过才非空）
        self.parse_hbars = {}       # 解析结果表的横向滚动条（列宽超出窗口时才显示）
        self.pane_state_extra = {}   # 悬浮窗里那套协议状态胶囊
        self.defs = []              # 数据定义（一帧多项数据）
        self.mb_items = []          # Modbus 报文轮询表（每行一条请求报文）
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

    def _warn_box(self, title, text, parent=None):
        """自己画一个提醒框：深色风格，跟程序一致
        （Tk 9 的原生 messagebox 在本程序这种自绘标题栏的窗口上偶尔不弹，干脆自己来）"""
        host = parent if parent is not None else self.root
        win = tk.Toplevel(host)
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
                 anchor="w", wraplength=360).pack(anchor="w")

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
            x = host.winfo_rootx() + max(0, (host.winfo_width() - w) // 2)
            y = host.winfo_rooty() + max(60, (host.winfo_height() - h) // 2)
            win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            pass
        win.deiconify()
        win.lift()
        try:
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
                 anchor="w", wraplength=360).pack(anchor="w")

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
            x = host.winfo_rootx() + max(0, (host.winfo_width() - w) // 2)
            y = host.winfo_rooty() + max(60, (host.winfo_height() - h) // 2)
            win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            pass
        win.deiconify()
        win.lift()
        try:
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
        self.root.title("简易上位机")
        self.root.configure(bg=BG)
        _sc = os.environ.get("UH_UI_SCALE")      # 高 DPI 屏上想放大/缩小界面可用它固定缩放
        if _sc:
            try:
                self.root.tk.call("tk", "scaling", float(_sc))
            except Exception:
                pass
        self.root.geometry("1320x862")
        self.root.minsize(1280, 768)
        self._apply_window_icon()


        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", background=BG, foreground=TEXT, font=UI_FONT)
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=TEXT, font=UI_FONT)
        style.configure("Sub.TLabel", background=BG, foreground=SUBTEXT, font=SMALL)
        style.configure("TButton", background=PANEL2, foreground=TEXT, borderwidth=0,
                        focusthickness=0, padding=(12, 5), font=SMALL)
        style.map("TButton", background=[("active", "#2b3947"), ("disabled", "#1a2028")],
                  foreground=[("disabled", "#5a6674")])
        style.configure("Accent.TButton", background=ACCENT, foreground="#0b1a12",
                        font=("Microsoft YaHei UI", 9, "bold"))
        style.map("Accent.TButton", background=[("active", "#28a878")],
                  foreground=[("active", "#0b1a12")])
        style.configure("TEntry", fieldbackground=PANEL2, foreground=TEXT,
                        insertcolor=TEXT, borderwidth=1, padding=(6, 3),
                        bordercolor="#2f3d4b", lightcolor="#2f3d4b", darkcolor="#2f3d4b")
        style.configure("TCombobox", fieldbackground=PANEL2, background=PANEL2,
                        foreground=TEXT, arrowcolor=SUBTEXT, borderwidth=1,
                        padding=(6, 3), arrowsize=12,
                        bordercolor="#2f3d4b", lightcolor="#2f3d4b", darkcolor="#2f3d4b")
        style.map("TCombobox",
                  bordercolor=[("active", "#3d4d5e"), ("focus", ACCENT2)],
                  fieldbackground=[("readonly", PANEL2), ("disabled", PANEL)],
                  foreground=[("readonly", TEXT), ("disabled", SUBTEXT)],
                  background=[("readonly", PANEL2), ("active", "#2b3947")],
                  arrowcolor=[("active", TEXT)],
                  selectbackground=[("readonly", PANEL2)],
                  selectforeground=[("readonly", TEXT)])
        try:
            self.root.option_add("*TCombobox*Listbox.background", PANEL2)
            self.root.option_add("*TCombobox*Listbox.foreground", TEXT)
            self.root.option_add("*TCombobox*Listbox.selectBackground", "#243447")
            self.root.option_add("*TCombobox*Listbox.selectForeground", TEXT)
        except Exception:
            pass
        self._install_check_style(style)
        style.configure("TCheckbutton", background=PANEL, foreground=SUBTEXT, font=SMALL)
        style.map("TCheckbutton", background=[("active", PANEL)],
                  foreground=[("active", TEXT)])

        # 标签页：未选中是深灰底，选中是稍亮的底 + 绿字加粗（一眼能看出在哪一页）
        style.configure("TNotebook", background=BG, borderwidth=0, tabmargins=(0, 0, 0, 0),
                        bordercolor=BG, lightcolor=BG, darkcolor=BG)

        style.configure("TNotebook.Tab", background=BG, foreground=SUBTEXT,
                        borderwidth=0, padding=(18, 7), font=SMALL,
                        bordercolor=BG, lightcolor=BG, darkcolor=BG)
        style.map("TNotebook.Tab",
                  background=[("selected", PANEL2), ("active", "#1f2833")],
                  foreground=[("selected", ACCENT), ("active", TEXT)],
                  font=[("selected", ("Microsoft YaHei UI", 9, "bold"))])

        style.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                        foreground=TEXT, rowheight=27, borderwidth=0, font=MONO,
                        bordercolor=BG, lightcolor=BG, darkcolor=BG)
        style.configure("Treeview.Heading", background=PANEL2, foreground=SUBTEXT,
                        font=TINY, borderwidth=0, padding=(6, 5))
        style.map("Treeview", background=[("selected", "#243447")],
                  foreground=[("selected", TEXT)])
        # 选中行也保持红字（报警超限的行，鼠标点中不该变白）
        style.configure("Alarm.Treeview", background=PANEL, fieldbackground=PANEL,
                        foreground=TEXT, rowheight=27, borderwidth=0, font=MONO,
                        bordercolor=BG, lightcolor=BG, darkcolor=BG)
        style.map("Alarm.Treeview", background=[("selected", "#243447")],
                  foreground=[("selected", ERR)])
        style.configure("Vertical.TScrollbar", background=BORDER, troughcolor=BG,
                        bordercolor=BG, lightcolor=BG, darkcolor=BG,
                        arrowcolor=SUBTEXT, arrowsize=10, width=11)
        style.configure("Horizontal.TScrollbar", background=BORDER, troughcolor=BG,
                        bordercolor=BG, lightcolor=BG, darkcolor=BG,
                        arrowcolor=SUBTEXT, arrowsize=10)
        # 内容不足一屏时滚动条是 disabled 状态，clam 会退回默认亮灰底，
        # 在深色界面上就是一道刺眼的白条，所以把 disabled/active/pressed 全部压成深色
        for _sb in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
            style.map(_sb,
                      background=[("disabled", BORDER), ("pressed", "#3c4d5f"),
                                  ("active", "#34424f")],
                      arrowcolor=[("disabled", "#3a4653"), ("active", TEXT)],
                      bordercolor=[("disabled", BG)], lightcolor=[("disabled", BG)],
                      darkcolor=[("disabled", BG)],
                      troughcolor=[("disabled", BG), ("!disabled", BG)])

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
        w = min(max(1240, self.root.winfo_reqwidth() + 4), cap_w)
        h = min(max(700, self.root.winfo_reqheight() + 2), cap_h)
        x = max(ax, ax + (aw - w) // 2)
        self.root.geometry("%dx%d+%d+%d" % (w, h, x, ay + 8))

    # ==================== 顶栏 ====================
    def _ck_image(self, on):
        """用 tk.PhotoImage 画方框（选中=绿底 + 深色勾，未选中=空框）；右侧留 5px 透明当间距"""
        S = 18
        W = S + 5
        img = tk.PhotoImage(width=W, height=S)
        img.put(PANEL2, to=(0, 0, S, S))                    # 底色
        edge = ACCENT if on else "#4a5a6b"
        for x0, y0, x1, y1 in ((1, 1, S - 1, 2), (1, S - 2, S - 1, S - 1),
                               (1, 1, 2, S - 1), (S - 2, 1, S - 1, S - 1)):
            img.put(edge, to=(x0, y0, x1, y1))              # 一圈边框
        if on:
            img.put(ACCENT, to=(2, 2, S - 2, S - 2))        # 内部填绿
            # 勾：两段折线，每点盖 3x3，看着够粗
            for (ax, ay, bx, by) in ((4, 10, 7, 13), (7, 13, 13, 6)):
                steps = max(abs(bx - ax), abs(by - ay)) * 3
                for i in range(steps + 1):
                    x = ax + (bx - ax) * i / float(steps)
                    y = ay + (by - ay) * i / float(steps)
                    xi, yi = int(round(x)) - 1, int(round(y)) - 1
                    img.put("#0b1116", to=(max(2, xi), max(2, yi),
                                           min(S - 2, xi + 3), min(S - 2, yi + 3)))
        # 圆角 + 右侧间距都做成透明
        for x in range(W):
            for y in range(S):
                if x >= S or ((x in (0, S - 1)) or (y in (0, S - 1))):
                    if x >= S or (x < 2 or x > S - 3) and (y in (0, S - 1)):
                        img.transparency_set(x, y, True)
        return img

    def _install_check_style(self, style):
        """自绘勾选框：选中是绿色方框 + 深色勾，未选中是空方框（Tk 自带主题画的是叉号）"""
        try:
            self._ck_off = self._ck_image(False)
            self._ck_on = self._ck_image(True)
            try:
                style.element_create("CK.indicator", "image", self._ck_off,
                                     ("selected", self._ck_on), border=1,
                                     padding=(0, 0, 5, 0), sticky="")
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

        tk.Label(head, text="报文解析", bg=PANEL, fg=TEXT,
                 font=("Microsoft YaHei UI", 12, "bold")).pack(side="left")
        tk.Label(head, text="五路", bg=PANEL2, fg=SUBTEXT, font=TINY,
                 padx=6, pady=2).pack(side="left", padx=(8, 10))

        tk.Label(head, text="页面", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(
            side="left", padx=(0, 5))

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
        self.comm = "udp"

        # 右侧：时钟 · 状态 · 开始/停止
        self.clock_var = tk.StringVar(value=time.strftime("%H:%M:%S"))
        self.clock_label = tk.Label(head, textvariable=self.clock_var, bg=PANEL, fg=TEXT,
                                    font=("Consolas", 15, "bold"))
        self.clock_label.pack(side="right", padx=(14, 2))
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

        tk.Frame(self.root, bg=BORDER, height=1).pack(side="top", fill="x")
        self._style_comm_buttons("udp")
        self._tick_clock()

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
            p, textvariable=self.bind_var, width=16, font=("Consolas", 10),
            state="normal", values=self._bind_choices(),
            postcommand=self._refresh_bind_addrs))
        self.tip_var = tk.StringVar(value="127.0.0.1")
        _ui_field(gu, "发送到 IP", lambda p: ttk.Entry(
            p, textvariable=self.tip_var, width=16, font=("Consolas", 10)))
        self.tport_var = tk.StringVar(value="9000")
        _ui_field(gu, "端口", lambda p: ttk.Entry(
            p, textvariable=self.tport_var, width=6, font=("Consolas", 10),
            justify="center"))

        # ② TCP 客户端：连到别人的服务器
        gc = tk.Frame(f, bg=PANEL)
        self.raw_pane["tcpc"] = gc
        self.tcpc_ip_var = tk.StringVar(value="127.0.0.1")
        _ui_field(gc, "服务器 IP", lambda p: ttk.Entry(
            p, textvariable=self.tcpc_ip_var, width=16, font=("Consolas", 10)))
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
            side="left", padx=(0, 8), pady=6)
        _ui_text(gc, "自定义报文，非 Modbus TCP", font=TINY,
                 fg=SUBTEXT).pack(side="left", pady=6)

        # ③ TCP 服务端：等别人连进来（可同时连多个客户端）
        gs = tk.Frame(f, bg=PANEL)
        self.raw_pane["tcps"] = gs
        self.tcps_bind_var = tk.StringVar(value="0.0.0.0")
        self.tcps_bind_box = _ui_field(gs, "监听地址", lambda p: ttk.Combobox(
            p, textvariable=self.tcps_bind_var, width=16, font=("Consolas", 10),
            state="normal", values=self._bind_choices(),
            postcommand=self._refresh_bind_addrs))
        self.tcps_port_var = tk.StringVar(value="8000")
        _ui_field(gs, "监听端口", lambda p: ttk.Entry(
            p, textvariable=self.tcps_port_var, width=7, font=("Consolas", 10),
            justify="center"))
        _ui_text(gs, "自定义报文，可多客户端；非 Modbus TCP",
                 font=TINY, fg=SUBTEXT).pack(side="left", padx=(0, 8), pady=6)

        tk.Frame(f, bg=BORDER, width=1, height=34).pack(side="left", padx=(2, 0))
        self._show_raw_pane("udp")

    def _show_raw_pane(self, src):
        """只显示某一页的连接参数（其余两页收起来）"""
        for k, pane in self.raw_pane.items():
            if k == src:
                pane.pack(side="left", fill="y")
            else:
                pane.pack_forget()

    # ---------- 每页各自的报文规则 / 字段名 / 数据定义 ----------
    def _rules(self, src=None):
        """某一路「报文解析」的规则快照：当前页直接读界面，别的页读它存着的那份"""
        src = src or (self.comm if self.comm in RAW_CHANS else "udp")
        if src != self.comm and src in RAW_CHANS and self.ch_cfg.get(src):
            return self.ch_cfg[src]
        return {
            "head": self.head_var.get(), "head_hex": bool(self.head_hex.get()),
            "tail": self.tail_var.get(), "tail_hex": bool(self.tail_hex.get()),
            "sep": self.sep_var.get(), "sep_hex": bool(self.sep_hex.get()),
            "drop": self.drop_var.get(),
            "names": self.names_var.get(), "units": self.units_var.get(),
            "scales": self.scales_var.get(),
            "use_defs": bool(self.use_defs.get()),
            "defs_and_rule": bool(self.defs_and_rule.get()),
            "ip_modes": [dict(x) for x in getattr(self, "ip_modes", [])],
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
            self.ip_modes = self._cfg_ip_modes({"ip_modes": cfg.get("ip_modes") or []})
        finally:
            self._loading = prev
        self._refresh_ip_mode_hint()
        self._refresh_defs_table()
        self._on_rule_change()

    def _build_params_mb(self, row):
        f = tk.Frame(row, bg=PANEL)
        self.mb_params = f
        self.com_var = tk.StringVar(value="COM9")
        self.com_box = _ui_field(f, "串口", lambda p: ttk.Combobox(
            p, textvariable=self.com_var, width=8, font=SMALL,
            values=self._list_ports()))
        _ui_field(f, "串口列表", lambda p: ttk.Button(
            p, text="刷新", width=6, command=self._refresh_ports))
        self.baud_var = tk.StringVar(value="9600")
        _ui_field(f, "波特率", lambda p: ttk.Combobox(
            p, textvariable=self.baud_var, width=7, font=SMALL,
            values=("4800", "9600", "19200", "38400", "57600", "115200", "230400")))
        self.bits_var = tk.StringVar(value="8")
        _ui_field(f, "数据位", lambda p: ttk.Combobox(
            p, textvariable=self.bits_var, width=3, font=SMALL, state="readonly",
            values=("8", "7")))
        self.parity_var = tk.StringVar(value="无 (N)")
        _ui_field(f, "校验", lambda p: ttk.Combobox(
            p, textvariable=self.parity_var, width=8, font=SMALL, state="readonly",
            values=MB_PARITIES))
        self.stopbits_var = tk.StringVar(value="1")
        _ui_field(f, "停止位", lambda p: ttk.Combobox(
            p, textvariable=self.stopbits_var, width=3, font=SMALL, state="readonly",
            values=("1", "2")))
        self.slave_var = tk.StringVar(value="1")      # 只显示，实际以报文首字节为准
        _ui_field(f, "从站", lambda p: tk.Label(
            p, textvariable=self.slave_var, bg=PANEL2, fg=TEXT, font=("Consolas", 10),
            width=6, anchor="e", padx=6, pady=4))
        tk.Frame(f, bg=BORDER, width=1, height=34).pack(side="left", padx=(2, 0))

    def _build_params_mt(self, row):
        f = tk.Frame(row, bg=PANEL)
        self.mt_params = f
        self.tcp_ip_var = tk.StringVar(value="192.168.1.10")
        _ui_field(f, "目标 IP", lambda p: ttk.Entry(
            p, textvariable=self.tcp_ip_var, width=16, font=("Consolas", 10)))
        self.tcp_port_var = tk.StringVar(value="502")
        _ui_field(f, "端口", lambda p: ttk.Entry(
            p, textvariable=self.tcp_port_var, width=6, font=("Consolas", 10),
            justify="center"))
        _ui_field(f, "单元号", lambda p: tk.Label(
            p, textvariable=self.slave_var, bg=PANEL2, fg=TEXT, font=("Consolas", 10),
            width=6, anchor="e", padx=6, pady=4))
        _ui_text(f, "Modbus TCP 轮询（功能码 01~04，端口一般 502）", font=TINY,
                 fg=SUBTEXT).pack(side="left", padx=(10, 0), pady=6)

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
        mode = {"UDP": "udp", "Modbus RTU": "mb", "Modbus TCP": "mt"}.get(mode, mode)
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
        if modbus:
            if mode == "mt":
                self.mt_params.pack(side="left", fill="y")
            else:
                self.mb_params.pack(side="left", fill="y")
            self.frame_rules.pack_forget()
            self.frame_sender.pack_forget()
            self.frame_mb.pack(side="top", fill="x", pady=(0, 0), before=self.frame_cache)
            if mode == "mt":
                self.stat_left.configure(text="Modbus TCP：填好目标 IP / 端口后点「开始轮询」")
            else:
                self.stat_left.configure(text="Modbus RTU：选好串口后点「开始轮询」（从站号取报文表第一条）")
        else:
            self.udp_params.pack(side="left", fill="y")
            self._show_raw_pane(mode)
            self.frame_mb.pack_forget()
            self.frame_rules.pack(side="top", fill="x", pady=(0, 0), before=self.frame_cache)
            self.frame_sender.pack(side="top", fill="x", pady=(5, 0), before=self.frame_cache)
            self._load_rules(mode)          # 这一页自己的规则 / 字段名 / 数据定义
            self._raw_ready_text()
            self._on_rule_change()

        self._update_run_state()
        self._fill_stream_from_buf()
        if hasattr(self, "parse_tree"):
            self._rebuild_view()            # 解析结果只列当前这一页的数据项
        # Modbus 界面下没有“自定义数据定义”那套，把该页藏起来（其它页照常在跑）
        self._modbus_page = modbus
        self._tab_apply()
        self._save_config()
        self.root.after_idle(self._resize_to_fit)

    def _refresh_pane_state(self):
        """解析结果上面那排胶囊：「● 监听中 / ● 已连接 / ● 轮询中 / ○ 未启用」"""
        labels = getattr(self, "pane_state", None)
        if not labels:
            return
        try:
            up_c = self._tcpc_up()
            info = {
                "udp": ("● 监听中", bool(self.sock), ACCENT2),
                "tcpc": ("● 已连接" if up_c else "● 连接中",
                         self._alive(self.tcpc_thread), ACCENT2),
                "tcps": ("● 监听中", self._alive(self.tcps_thread), ACCENT2),
                "mb": ("● 轮询中", self._alive(self.mb_thread), ACCENT),
                "mt": ("● 轮询中", self._alive(self.mt_thread), WARN),
            }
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
        cur = getattr(self, "comm", "udp")
        for src, lbl in labels.items():
            chip = getattr(lbl, "_chip", None)
            if chip is None:
                continue
            want = CHAN_COLOR[src] if src == cur else BORDER
            if getattr(chip, "_hl", None) != want:
                chip._hl = want
                chip.configure(highlightbackground=want,
                               highlightcolor=want,
                               highlightthickness=2 if src == cur else 1)

    @staticmethod
    def _alive(th):
        """线程是否还在跑（线程对象留着不代表还在跑，比如串口没打开就退出了）"""
        return bool(th) and th.is_alive()

    def _update_run_state(self):
        """按钮文字与右上角状态：五路各自独立，可以同时监听 + 轮询"""
        running_here = self._page_running()
        if self.comm in MODBUS_CHANS:
            self.btn_listen.configure(text="停止轮询" if running_here else "开始轮询")
        elif self.comm == "tcpc":
            self.btn_listen.configure(text="断开连接" if running_here else "连接")
        else:
            self.btn_listen.configure(text="停止监听" if running_here else "开始监听")
        parts = []
        if self.sock:
            parts.append("UDP %s" % (self.port_var.get() or "?"))
        if self._alive(self.tcpc_thread):
            parts.append("TCP客户端→%s" % (self.tcpc_port_var.get() or "?"))
        if self._alive(self.tcps_thread):
            n = len(self.tcps_clients)
            parts.append("TCP服务端 %s%s" % (self.tcps_port_var.get() or "?",
                                            ("·%d 客户端" % n) if n else ""))
        if self._alive(self.mb_thread):
            parts.append("Modbus RTU " + (self._mb_live.split()[0] if self._mb_live else "?"))
        if self._alive(self.mt_thread):
            parts.append("Modbus TCP %s" % (self.tcp_port_var.get() or "502"))
        if parts:
            text = " · ".join(parts)
            if len(text) > 52:                  # 状态胶囊不换行，太长就掐尾
                text = text[:51] + "…"
            self.badge.configure(text=text, fg=ACCENT)
        else:
            self.badge.configure(text="未运行", fg=SUBTEXT)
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
        return self._alive(self.mb_thread)

    def _build_main(self):
        main = tk.Frame(self.root, bg=BG)
        main.pack(side="top", fill="both", expand=True, padx=PAD + 2, pady=(GAP, 8))
        main.columnconfigure(0, weight=0, minsize=LEFT_W + 12)
        main.columnconfigure(1, weight=1)
        main.rowconfigure(0, weight=1)

        holder = tk.Frame(main, bg=BG, width=LEFT_W + 12)
        holder.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        holder.grid_propagate(False)
        self.left_canvas = tk.Canvas(holder, bg=BG, highlightthickness=0, bd=0,
                                     width=LEFT_W)
        vsb = ttk.Scrollbar(holder, orient="vertical", command=self.left_canvas.yview)
        self.left_vsb = vsb
        self.left_canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y", padx=(5, 0))
        self.left_canvas.pack(side="left", fill="both", expand=True)

        left = tk.Frame(self.left_canvas, bg=BG)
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
        self._build_sender(left)
        self._build_modbus_left(left)
        self._build_cache(left)

        right = tk.Frame(main, bg=BG)
        right.grid(row=0, column=1, sticky="nsew")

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
        self._sec_rows[title] = {"head": head, "arrow": arrow, "sep": sep, "body": body}

        def hover(on):
            col = "#1f2833" if on else PANEL
            for w in (head, arrow, ttl):
                try:
                    w.configure(bg=col)
                except Exception:
                    pass

        for w in (head, arrow, ttl):
            w.bind("<Button-1>", lambda e, t=title: self._sec_fold_toggle(t))
            w.bind("<Enter>", lambda e: hover(True))
            w.bind("<Leave>", lambda e: hover(False))
        self._sec_fold_apply(title)
        return f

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
        _ui_text(b, "勾「逐项取值」就按「数据定义」的范围取，不再按分隔符切；\n"
                    "再勾「同时生效」两套结果都显示",
                 font=TINY, wraplength=412, justify="left").pack(anchor="w", pady=(3, 7))

        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x")
        _ui_text(row, "按来源 IP 分流").pack(side="left")
        ttk.Button(row, text="设置…", width=7,
                   command=self._edit_ip_modes).pack(side="left", padx=(8, 8))
        self.ip_mode_hint = tk.Label(row, text="", bg=PANEL, fg=SUBTEXT, font=TINY)
        self.ip_mode_hint.pack(side="left")
        self.ip_modes = []
        self._refresh_ip_mode_hint()

        self.rule_hint = tk.Label(b, text="", bg=PANEL, fg=SUBTEXT, font=TINY,
                                  wraplength=400, justify="left", anchor="w",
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
        self.send_hex_hint = _ui_text(b, "勾上「十六进制发送」时按 HEX 输入，用空格分隔，如 68 04",
                                      font=TINY, wraplength=LEFT_W - 2 * PAD - 20,
                                      justify="left")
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
        f = self._section(parent, "Modbus 报文轮询", pady=(0, GAP))
        self.frame_mb = f
        b = f.body
        _ui_text(b, "一行一条：从站 功能码 起始地址 数量（十六进制）\n"
                    "勾「启用」的按各自周期轮询，R = 串口 Modbus RTU，T = 网口 Modbus TCP",
                 font=TINY, wraplength=420, justify="left").pack(anchor="w", pady=(0, 7))

        holder = tk.Frame(b, bg=BG)
        holder.pack(fill="x", pady=(0, 6))
        st = ttk.Style(self.root)       # 表里字比正文小一号，报文才不会被切
        st.configure("MB.Treeview", font=("Consolas", 8), rowheight=23,
                     bordercolor=BG, lightcolor=BG, darkcolor=BG)
        st.configure("MB.Treeview.Heading", font=TINY, padding=(4, 4))
        self.mb_tree = ttk.Treeview(holder, columns=("on", "ch", "frame", "desc", "poll"),
                                    show="headings", height=6, style="MB.Treeview")
        for c, t, w, a, sst, mn in (("on", "开", 30, "center", False, 30),
                                    ("ch", "路", 46, "center", False, 46),
                                    ("frame", "请求报文（HEX）", 170, "w", True, 150),
                                    ("desc", "项", 40, "center", False, 40),
                                    ("poll", "周期ms", 62, "center", False, 62)):
            self.mb_tree.heading(c, text=t, anchor=a)
            self.mb_tree.column(c, width=w, minwidth=mn, anchor=a, stretch=sst)
        sb = ttk.Scrollbar(holder, orient="vertical", command=self.mb_tree.yview)
        self.mb_tree.configure(yscrollcommand=sb.set)
        self.mb_tree.pack(side="left", fill="x", expand=True)
        sb.pack(side="right", fill="y")
        self.mb_tree.tag_configure("odd", background="#1a2129")
        self.mb_tree.bind("<Double-1>", lambda e: self._edit_mb_item())

        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x", pady=(0, 7))
        for txt, cmd in (("添加", self._add_mb_item), ("修改", self._edit_mb_item),
                         ("删除", self._del_mb_item), ("↑", lambda: self._move_mb_item(-1)),
                         ("↓", lambda: self._move_mb_item(1))):
            ttk.Button(row, text=txt, width=4, command=cmd).pack(side="left", padx=(0, 4))

        self.mb_sim_var = tk.BooleanVar(value=True)
        ckbutton(b, text="模拟从站（无硬件时用内部数据）", variable=self.mb_sim_var,
                 command=lambda: self._save_config()).pack(anchor="w")

        self.mb_hint = tk.Label(b, text="", bg=PANEL, fg=SUBTEXT, font=TINY,
                                wraplength=400, justify="left", anchor="w")
        self.mb_hint.pack(fill="x", pady=(5, 0))
        self._refresh_mb_summary()
        f.pack_forget()          # 默认 UDP 模式，Modbus 设置先藏起来

    @staticmethod
    def _parse_frame_text(text):
        """报文文本 → (字段字典 或 None, 报文字节, 错误说明)"""
        try:
            body = mb_frame_text_to_bytes(text)
            fd = mb_frame_fields(body)
        except ValueError as e:
            return None, b"", str(e)
        return fd, body, ""

    def _mb_resolved(self):
        """把轮询表每行整理成可直接轮询的字典（报文非法时 err 有值）"""
        out = []
        for i, it in enumerate(self.mb_items):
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
            out.append({"i": i, "fd": fd, "body": body, "err": err, "kind": kind,
                        "scale": scale, "bias": bias, "poll_ms": poll,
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
        """刷新轮询表、提示行、以及解析结果表的数据项（名称/单位跟着报文表走）"""
        res = self._mb_resolved()
        if hasattr(self, "mb_tree"):
            self.mb_tree.delete(*self.mb_tree.get_children())
            for r in res:
                if r["fd"] is None:
                    n_items = "!"
                else:
                    n_items = str(len(r["names"])) if r["names"] else "0"
                self.mb_tree.insert("", "end", iid="m%d" % r["i"],
                                    values=("✓" if r["on"] else "—",
                                            MB_CH_LABEL[r["ch"]],
                                            r["frame"], n_items,
                                            str(r["poll_ms"])),
                                    tags=("odd",) if r["i"] % 2 else ())
            if select is not None:
                iid = "m%d" % select
                if self.mb_tree.exists(iid):
                    self.mb_tree.selection_set(iid)
                    self.mb_tree.focus(iid)

        names, units = self._mb_layout()
        live = [r for r in res if r["on"]]
        reads = [r for r in live if r["fd"] is not None and r["fd"]["func"] in MB_READ_FUNCS]
        bad = [r for r in live if r["fd"] is None]
        n_rtu = len([r for r in live if r["ch"] in ("both", "rtu")])
        n_tcp = len([r for r in live if r["ch"] in ("both", "tcp")])
        if hasattr(self, "mb_hint"):
            if not res:
                txt, color = "还没有报文：点「添加」填一条，例 01 03 00 00 00 08", WARN
            elif not live:
                txt, color = "所有报文都没启用：勾上「启用」才会轮询", WARN
            elif bad:
                txt = "第 %s 条报文有误：%s" % ("、".join(str(r["i"] + 1) for r in bad), bad[0]["err"])
                color = ERR
            elif not reads:
                txt, color = ("启用的报文都不是 03/04：只会原样收发、记报文流，不做数值解析", WARN)
            else:
                rtu_n, _u = self._mb_layout("rtu")
                tcp_n, _u2 = self._mb_layout("tcp")
                txt = ("%d 条启用（RTU %d · TCP %d）· RTU %d 项 / TCP %d 项 · 每条按自己的周期发"
                       % (len(live), n_rtu, n_tcp, len(rtu_n), len(tcp_n)))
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
        for src, tr in (("mb", "rtu"), ("mt", "tcp")):
            n2, u2 = self._mb_layout(tr)
            self._set_chan_items(src, n2, u2)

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
            it["ch"] = "rtu" if self.comm == "mb" else "tcp"   # 新报文默认就在当前页这一路发
        win = tk.Toplevel(self.root)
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
        scale_var = tk.StringVar(value=str(it["scale"]))
        bias_var = tk.StringVar(value=str(it["bias"]))
        names_var = tk.StringVar(value=it["names"])
        units_var = tk.StringVar(value=it["units"])
        poll_var = tk.StringVar(value=str(it["poll"]))
        on_var = tk.BooleanVar(value=bool(it["on"]))
        ch_labels = dict(MB_CHOICES)
        ch_var = tk.StringVar(value=ch_labels.get(it.get("ch") or "both",
                                                  ch_labels["both"]))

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

        lab("请求报文（十六进制：从站 功能码 参数…）", 0, 0, 6)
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
        tk.Label(brow, text="用于", bg=PANEL, fg=SUBTEXT, font=SMALL).pack(
            side="left", padx=(10, 4))
        ttk.Combobox(brow, textvariable=ch_var, width=15, font=SMALL, state="readonly",
                     values=tuple(t for _k, t in MB_CHOICES)).pack(side="left")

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
                        wraplength=430, justify="left")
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

        tk.Label(pad, text="「用于」：这条报文发给谁；表里 R = Modbus RTU，T = Modbus TCP",
                 bg=PANEL, fg=SUBTEXT, font=SMALL, wraplength=430,
                 justify="left").grid(
            row=7, column=0, columnspan=6, sticky="w", pady=(6, 0))
        lnames = lab("数据名称（可空，逗号分隔；空则按地址命名 R0、R1）", 8, 0, 6)
        names_ent = ttk.Entry(pad, textvariable=names_var, font=SMALL, width=44)
        names_ent.grid(row=9, column=0, columnspan=6, sticky="we", pady=(2, 0))

        lunits = lab("单位（可空，逗号分隔，与上面顺序对应）", 10, 0, 6)
        units_ent = ttk.Entry(pad, textvariable=units_var, font=SMALL, width=44)
        units_ent.grid(row=11, column=0, columnspan=6, sticky="we", pady=(2, 0))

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

        def visible(fd):
            """读线圈：数据类型 / 系数 / 偏移 / 单位 都没意义，藏起来，位置让给读线圈配置"""
            coil = fd is not None and fd["func"] in (1, 2)
            for w in (lkind, kind_box, lscale, scale_ent, lbias, bias_ent):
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
                lnames.configure(text="数据名称（可空，逗号分隔；空则按线圈地址命名 C0、C1）")
            else:
                crow.grid_remove()
                lnames.configure(text="数据名称（可空，逗号分隔；空则按地址命名 R0、R1）")

        def preview(*_a):
            fd, body, err = self._parse_frame_text(frame_var.get())
            visible(fd)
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
            ch = [k for k, t in MB_CHOICES if t == ch_var.get()]
            coil = fd["func"] in (1, 2)
            item = {"frame": frame_var.get().strip(),
                    "kind": "u16" if coil else kind_var.get(),
                    "scale": "1" if coil else (scale_var.get().strip() or "1"),
                    "bias": "0" if coil else (bias_var.get().strip() or "0"),
                    "names": names_var.get().strip(),
                    "units": "" if coil else units_var.get().strip(),
                    "poll": str(poll), "on": bool(on_var.get()),
                    "ch": ch[0] if ch else "both"}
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
        brow2.grid(row=12, column=0, columnspan=6, sticky="e", pady=(10, 0))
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

    def _mb_params(self, transport="rtu"):
        """把轮询表整理成轮询参数；有任何一条报文/数值不合法就弹框并返回 None"""
        res = [r for r in self._mb_resolved()
               if r["on"] and r["ch"] in ("both", transport)]
        if not res:
            self._warn_box(
                "没有报文",
                "左栏「Modbus 报文轮询」里没有发给 %s 的报文。\n"
                "点「添加」填一条，并把「用于」选成 %s（或「两路都发」）。"
                % ("RTU" if transport == "rtu" else "TCP",
                   "只 Modbus RTU" if transport == "rtu" else "只 Modbus TCP"))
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
                "sim": bool(self.mb_sim_var.get()),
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
        ports = self._list_ports()
        self.com_box.configure(values=ports)
        if ports and self.com_var.get() not in ports:
            self.com_var.set(ports[0])
        self.stat_left.configure(text="已刷新串口列表：%s" % ("、".join(ports) if ports else "无"))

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
        self.ui_hint = _ui_text(b, "解析结果和报文流的刷新间隔；「数据定义」里填了 ms 的项按自己的间隔刷。",
                                font=TINY, wraplength=LEFT_W - 2 * PAD - 20,
                                justify="left")
        self.ui_hint.pack(anchor="w", pady=(5, 0))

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
                                   wraplength=400, justify="left", anchor="w")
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
        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x", pady=(0, 6))
        for src in CHAN_KEYS[3:]:           # Modbus 两路一行（跟上面那行对齐）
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
        ttk.Button(row, text="选…", width=4,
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
        row = tk.Frame(b, bg=PANEL)
        row.pack(fill="x", pady=(0, 4))
        for src in CHAN_KEYS[3:]:           # Modbus 两路一行
            _ui_text(row, CHAN_SHORT[src], font=TINY).pack(side="left", padx=(0, 3))
            var = tk.StringVar(value="0")
            self.rec_iv_vars[src] = var
            ttk.Entry(row, textvariable=var, width=4, font=MONO,
                      justify="center").pack(side="left", padx=(0, 12))
            var.trace_add("write", lambda *a, s=src: self._on_rec_iv_change(s))
        _ui_text(row, "ms", font=TINY).pack(side="left")

        _ui_text(b, "0 = 每帧都写；五路各管各的", font=TINY).pack(anchor="w")
        self.rec_iv_hint = tk.Label(b, text="", bg=PANEL, fg=ACCENT2, font=TINY,
                                    anchor="w")
        self.rec_iv_hint.pack(fill="x", pady=(1, 3))
        self._refresh_rec_iv_hint()
        self.rec_hint = tk.Label(b, text="", bg=PANEL, fg=SUBTEXT, font=SMALL,
                                 wraplength=400, justify="left", height=2, anchor="w")
        self.rec_hint.pack(fill="x")

    @staticmethod
    def _app_dir():
        """软件所在目录（源码运行 = .py 所在目录，exe = exe 所在目录）
        用 __file__/sys.executable 而不是 argv[0]：换个工作目录、用相对路径启动也不会跑偏"""
        if getattr(sys, "frozen", False):
            return os.path.dirname(os.path.abspath(sys.executable))
        src = globals().get("__file__") or (sys.argv[0] if sys.argv else "")
        return os.path.dirname(os.path.abspath(src or "."))

    def _rec_root(self):
        """记录根目录：用户填了就用填的，留空用「软件目录\\记录」"""
        raw = self.rec_path_var.get().strip() if hasattr(self, "rec_path_var") else ""
        if raw:
            base, ext = os.path.splitext(raw)
            if ext.lower() == ".csv":       # 老配置里填的是文件名，取它所在目录
                return os.path.dirname(base) or self._app_dir()
            return raw
        return os.path.join(self._app_dir(), REC_DIR_NAME)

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
            self._set_rec_hint("五路都没在记录\n")
            return
        names = [os.path.basename(v[2]) for v in self._rec_files.values()]
        name = names[0] if names else "等第一帧"
        if len(name) > 21:                       # 太长就掐中间，保证不换行
            name = name[:9] + "…" + name[-11:]
        self._set_rec_hint("记录 %s · 已写 %d 行\n文件：%s" % (on, self.rec_rows, name))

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
        return "%s_%s%s" % (root, CHAN_LABEL[src], ext or ".csv")

    def _rec_dir_text(self):
        """左栏那行目录文字：太长从中间省略，但始终能看到「记录」那个文件夹名"""
        if not self.rec_path_var.get().strip():
            return "软件目录\\%s" % REC_DIR_NAME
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
            p = os.path.join(folder, fn)
            try:
                with open(p, "r", encoding="utf-8-sig", newline="") as f:
                    rows = [r for r in csv.reader(f) if r]
            except Exception:
                continue
            if len(rows) < 2:                # 空壳，直接删
                try:
                    os.remove(p)
                    done.append(fn)
                except Exception:
                    pass
                continue
            cols = [c.strip() for c in rows[0]]
            if not cols or cols[0].lstrip("\ufeff") not in ("时间", "time", "Time"):
                continue
            cols[0] = "时间"
            if base and os.path.exists(base) and os.path.getsize(base) > 0:
                self._rec_merge_header(base, cols)      # 主文件先补上这些列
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
                continue
            try:
                os.remove(p)                 # 并进去了就删分身
                done.append(fn)
            except Exception:
                pass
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
                parts.append("%s 约 %s" % (CHAN_LABEL[src], self._fmt_dur(n * rate)))
            elif src in RAW_CHANS:
                parts.append("%s 看实际来多少帧" % CHAN_SHORT[src])
            else:
                parts.append("%s 还没报文" % CHAN_LABEL[src])
        self.cache_hint.configure(
            text="每路最多存 %d 帧（五路共 %d 帧），满了丢最早的\n"
                 "现在能存：%s"
                 % (n, n * len(CHAN_KEYS), " · ".join(parts)))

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
    def _build_tab_stream(self):
        tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(tab, text="报文流")

        bar = tk.Frame(tab, bg=PANEL)
        bar.pack(side="top", fill="x")
        inner = tk.Frame(bar, bg=PANEL)
        inner.pack(fill="x", padx=PAD, pady=7)

        self.stream_title = tk.Label(inner, text="报文", bg=PANEL,
                                     fg=SUBTEXT, font=SMALL, anchor="w")
        ttk.Button(inner, text="清空", width=6, command=self._clear).pack(side="right")
        ttk.Button(inner, text="弹出悬浮窗", width=10,
                   command=self._stream_float).pack(side="right", padx=(0, 6))
        self.stream_paused = False      # 手动停止接收报文（只停报文流）
        self.pause_btn = ttk.Button(inner, text="暂停接收", width=9,
                                    command=self._toggle_stream_pause)
        self.pause_btn.pack(side="right", padx=(0, 6))

        # 报文流的显示格式：HEX（十六进制字节）/ ASCII（当文本读）
        self.stream_fmt = tk.StringVar(value="HEX")
        seg = tk.Frame(inner, bg=PANEL2, highlightthickness=1, highlightbackground=BORDER)
        seg.pack(side="right", padx=(0, 10))
        self.stream_fmt_btns = {}
        for _t in ("HEX", "ASCII"):
            _b = tk.Label(seg, text=_t, font=TINY, padx=10, pady=2, cursor="hand2")
            _b.pack(side="left")
            _b.bind("<Button-1>", lambda e, t=_t: self._set_stream_fmt(t))
            self.stream_fmt_btns[_t] = _b
        self.stream_title.pack(side="left", fill="x", expand=True)   # 右侧按钮先占好位
        tk.Frame(tab, bg=BORDER, height=1).pack(side="top", fill="x")

        holder = self._panel_slot(tab, "stream", fill="both", expand=True)
        cols = ("time", "src", "len", "hex")
        self.stream_tree = ttk.Treeview(holder, columns=cols, show="headings", height=10)
        for c, t, w, a in (("time", "时间", 96, "center"), ("src", "来源", 200, "center"),
                           ("len", "字节", 62, "center"), ("hex", "原始报文（HEX）", 420, "w")):
            self.stream_tree.heading(c, text=t, anchor=a)
            if c == "hex":      # 报文列吃掉多余宽度，但不小于 420，再窄就出横向滚动条
                self.stream_tree.column(c, width=w, anchor=a, stretch=True, minwidth=420)
            else:
                self.stream_tree.column(c, width=w, anchor=a, stretch=False)
        sb = ttk.Scrollbar(holder, orient="vertical", command=self.stream_tree.yview)
        sbx = ttk.Scrollbar(holder, orient="horizontal", command=self.stream_tree.xview)
        self.stream_tree.configure(yscrollcommand=sb.set, xscrollcommand=sbx.set)
        sb.pack(side="right", fill="y")        # 滚动条先占位，否则会被表格挤掉
        sbx.pack(side="bottom", fill="x")      # 长报文可以左右拖看全
        self.stream_tree.pack(side="left", fill="both", expand=True)
        self.stream_tree.tag_configure("odd", background="#1a2129")
        self.stream_tree.bind("<Double-1>", self._on_stream_dbl)   # 双击看完整报文
        self.stream_hint = _ui_empty(holder, "等待报文…")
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
            hide = (title in floats) or (modbus and title == "数据定义")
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
            else:
                text = "Modbus %s · %s" % ("RTU" if src == "mb" else "TCP", view)
            if getattr(self, "stream_paused", False):
                text += " · 已暂停接收"
            self.stream_title.configure(text=text)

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

    def _fmt_stream(self, raw):
        """报文里「原始报文」这一列：HEX 视图或 ASCII 视图，太长就截断"""
        raw = bytes(raw or b"")
        if self.stream_fmt.get() == "ASCII":
            out = []
            for ch in raw.decode("utf-8", errors="replace"):
                if ch == "\r":
                    continue
                out.append("⏎" if ch == "\n" else "␉" if ch == "\t"
                           else "·" if (ord(ch) < 32 or ord(ch) == 127) else ch)
            text = "".join(out)
        else:
            text = raw.hex(" ").upper()
        return text[:200] + " …" if len(text) > 200 else text

    def _stream_row(self, item):
        """缓冲里存的是原始字节，显示时才按当前格式生成"""
        tstr, label, raw = item
        return (tstr, label, len(raw), self._fmt_stream(raw))

    def _stream_add(self, src, tstr, label, raw, draw=True):
        """报文流：每条都进缓存（最多 MAX_ROWS 条），表格按数据刷新间隔补齐
        draw=False 只缓存不画，避免高频报文把界面拖死，但列表不会再漏帧"""
        buf = getattr(self, "stream_buf", None)
        if buf is None:
            return
        if getattr(self, "stream_paused", False):     # 手动停止接收：新报文一律不进列表
            return
        item = (tstr, label, bytes(raw or b""))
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
            at_top = tree.yview()[0] <= 0.001
            for it in reversed(new):            # 恢复时间顺序：先生成的先插
                tree.insert("", 0, values=self._stream_row(it))
            kids = tree.get_children()
            for k in kids[MAX_ROWS:]:
                tree.delete(k)
            self._stream_restripe(tree)
            if at_top:
                tree.yview_moveto(0)
        self._stream_drawn[src] = lst[0] if lst else None
        _ui_empty_sync(tree, getattr(self, "stream_hint", None))

    def _fill_stream_from_buf(self):
        """按当前标签把报文流重建一遍"""
        tree = getattr(self, "stream_tree", None)
        if tree is None or not hasattr(self, "stream_buf"):
            return
        tree.delete(*tree.get_children())
        src = self._cur_chan_key()
        for i, item in enumerate(self.stream_buf[src]):
            tree.insert("", "end", values=self._stream_row(item), tags=("odd",) if i % 2 else ())
        self._stream_drawn[src] = self.stream_buf[src][0] if self.stream_buf[src] else None
        _ui_empty_sync(tree, getattr(self, "stream_hint", None))
        self._refresh_stream_head(src)

    def _toggle_stream_pause(self):
        """手动停止 / 恢复接收报文：只停报文流列表，解析、记录、曲线照常跑"""
        self.stream_paused = not getattr(self, "stream_paused", False)
        if getattr(self, "pause_btn", None) is not None:
            self.pause_btn.configure(text="继续接收" if self.stream_paused else "暂停接收")
        self._refresh_stream_head()

    def _on_stream_dbl(self, event):
        tree = getattr(self, "stream_tree", None)
        if tree is None:
            return
        iid = tree.identify_row(event.y)
        if not iid:
            return
        self._show_packet(tree.index(iid))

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

    def _show_packet(self, idx, src=None):
        """双击报文弹出的小窗口：完整报文（HEX + ASCII），可整段复制"""
        src = src or self._cur_chan_key()
        buf = self.stream_buf.get(src) or []
        if not (0 <= idx < len(buf)):
            return None
        tstr, label, raw = buf[idx]
        texts = self._packet_texts(idx, src)
        if not texts:
            return None
        hex_text, ascii_text = texts

        top = tk.Toplevel(self.root)
        self._style_toplevel(top)
        top.title("报文详情 · %s" % tstr)
        top.configure(bg=BG)
        top.transient(self.root)
        top.geometry("660x540")
        top.minsize(480, 360)

        tk.Label(top, text="%s      %s      %d 字节" % (tstr, label, len(raw)),
                 bg=BG, fg=SUBTEXT, font=SMALL, anchor="w").pack(
            fill="x", padx=12, pady=(10, 6))



        bar = tk.Frame(top, bg=BG)
        bar.pack(side="bottom", fill="x", padx=12, pady=(0, 10))

        def box(title, content, height):
            wrap = tk.Frame(top, bg=BG)
            wrap.pack(fill="both", expand=True, padx=12, pady=(0, 8))
            tk.Label(wrap, text=title, bg=BG, fg=SUBTEXT, font=SMALL,
                     anchor="w").pack(fill="x")
            holder = tk.Frame(wrap, bg=PANEL, highlightbackground=BORDER,
                              highlightthickness=1)
            holder.pack(fill="both", expand=True, pady=(2, 0))
            txt = tk.Text(holder, bg=PANEL, fg=TEXT, font=MONO, bd=0, padx=8, pady=6,
                          height=height, wrap="word", insertbackground=TEXT,
                          selectbackground="#243447", selectforeground=TEXT)
            sb = ttk.Scrollbar(holder, orient="vertical", command=txt.yview)
            txt.configure(yscrollcommand=sb.set)
            sb.pack(side="right", fill="y")
            txt.pack(side="left", fill="both", expand=True)
            txt.insert("1.0", content)
            txt.configure(state="disabled")
            return txt

        box("完整报文（HEX，每行 12 字节）", hex_text, 6)
        box("完整报文（ASCII，\\r \\n \\t 与不可见字节用转义显示）", ascii_text, 4)

        def copy_text(text):
            self.root.clipboard_clear()
            self.root.clipboard_append(text)

        ttk.Button(bar, text="复制 HEX", width=10,
                   command=lambda: copy_text(hex_text)).pack(side="left")
        ttk.Button(bar, text="复制 ASCII", width=11,
                   command=lambda: copy_text(ascii_text)).pack(side="left", padx=(8, 0))
        ttk.Button(bar, text="关闭", width=8, command=top.destroy).pack(side="right")
        top.bind("<Escape>", lambda e: cancel())

        top.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - top.winfo_width()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - top.winfo_height()) // 3
        top.geometry("+%d+%d" % (max(0, x), max(0, y)))
        self.pkt_win = top
        return top

    # ---------- 解析结果 ----------
    def _parse_chips(self, parent):
        """五路协议的小胶囊（色条 + 名称 + 状态），点一下就切到那一页；主界面和悬浮窗各一套

        一行放不下就自动折行：DIP 缩放大的机器上五个胶囊会超宽，
        原来按 pack 排会把最后一个（Modbus TCP）挤出可视区，只能靠左栏下拉框切页。
        """
        out = {}
        chips = []
        # 胶囊单独放一个内层框：外层还要 pack 别的控件（悬浮窗那排按钮），
        # 同一个容器里 pack 和 grid 不能混用
        try:
            strip = tk.Frame(parent, bg=parent.cget("bg"))
        except Exception:
            strip = tk.Frame(parent, bg=PANEL)
        strip.pack(fill="x")
        for src in CHAN_KEYS:
            chip = tk.Frame(strip, bg=PANEL2, highlightthickness=1,
                            highlightbackground=BORDER, cursor="hand2")
            mark = tk.Frame(chip, bg=CHAN_COLOR[src], width=3, height=12)
            mark.pack(side="left")
            mark.pack_propagate(False)
            name = tk.Label(chip, text=CHIP_TITLE[src], bg=PANEL2, fg=TEXT,
                            font=TINY, cursor="hand2")
            name.pack(side="left", padx=(6, 3), pady=3)
            st = tk.Label(chip, text="○ 未启用", bg=PANEL2, fg=SUBTEXT, font=TINY,
                          cursor="hand2")
            st.pack(side="left", padx=(0, 6))
            for w in (chip, mark, name, st):     # 点名字、点状态、点空白都能跳过去
                w.bind("<Button-1>", lambda e, s=src: self._set_comm(s))
            st._chip = chip                  # 当前这一页高亮一下，免得看错页
            st._name = name
            out[src] = st
            chips.append(chip)

        def _reflow(_event=None):
            try:
                avail = max(1, strip.winfo_width())
            except Exception:
                return
            row = col = 0
            used = 0
            for c in chips:
                try:
                    cw = c.winfo_reqwidth() + 5
                except Exception:
                    cw = 120
                if used and used + cw > avail:      # 这一行放不下：换行
                    row += 1
                    col = 0
                    used = 0
                c.grid(row=row, column=col, sticky="w", padx=(0, 5), pady=1)
                col += 1
                used += cw

        strip.bind("<Configure>", _reflow, add="+")
        strip.after_idle(_reflow)
        return out

    def _parse_table(self, parent, on_click):
        """「协议 / # / 数据 / 单位 / 当前值」这张表，主界面和悬浮窗共用一个造法

        列宽可以拖表头分隔线改（松手就记住，下次开软件还是这个宽度）；只有最后一列
        吃剩余空间，所以「数据」列不会被拉得老长、把「单位 / 当前值」挤到最右边。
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
        tree.bind("<Button-3>", lambda e, tr=tree: self._on_parse_col_reset(e, tr))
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
        tree.tag_configure("odd", background="#1a2129")
        tree.tag_configure("bad", foreground=ERR)                  # 报警超限：红字
        tree.tag_configure("bad_odd", foreground=ERR, background="#1a2129")
        tree.bind("<Button-1>", on_click)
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
        # 两行排：上面按钮、下面协议状态胶囊。挤在一行时 1280 宽会把第三个协议裁掉
        brow = tk.Frame(bar, bg=PANEL)
        brow.pack(fill="x", padx=PAD, pady=(6, 0))
        ttk.Button(brow, text="复制数值", width=8,
                   command=self._copy_values).pack(side="right", padx=(6, 0))
        ttk.Button(brow, text="从记录文件导出", width=13,
                   command=self._export_from_record).pack(side="right", padx=(6, 0))
        ttk.Button(brow, text="弹出悬浮窗", width=10,
                   command=self._open_parse_float).pack(side="right", padx=(6, 0))

        # 三个协议的启用状态收成一行小胶囊，表里再用「协议」列区分每项数据
        crow = tk.Frame(bar, bg=PANEL)
        crow.pack(fill="x", padx=PAD, pady=(5, 6))
        self.pane_state = self._parse_chips(crow)
        tk.Frame(tab, bg=BORDER, height=1).pack(side="top", fill="x")

        holder = self._panel_slot(tab, "parse", fill="both", expand=True,
                                  padx=9, pady=9)

        # 一张表装三路：协议列在最前，读的时候先知道这行来自哪条链路
        tree = self._parse_table(holder, lambda e: self._on_parse_click(e, None))
        self.parse_tree = tree
        # 三路共用同一张表：旧的按通道取表的代码照样能跑
        self.ptrees = {src: tree for src in CHAN_KEYS}
        self._parse_empty = _ui_empty(holder, "等待数据…")
        self.pane_hint = {src: self._parse_empty for src in CHAN_KEYS}
        self.ppanes = {}
        self.parse_rows = []        # 表里当前的数据名称列表
        self.parse_units = []       # 对应的单位列表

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
        self._style_toplevel(top)
        top.title("解析结果")
        top.configure(bg=BG)
        top.geometry("620x420")
        top.minsize(460, 240)
        # 不设 transient：它是独立顶层窗口，主界面最小化不会把它一起收走

        hdr = tk.Frame(top, bg=PANEL)
        hdr.pack(side="top", fill="x")
        hrow = tk.Frame(hdr, bg=PANEL)
        hrow.pack(fill="x", padx=PAD, pady=6)
        chips = self._parse_chips(hrow)
        ttk.Button(hrow, text="复制数值", width=8,
                   command=self._copy_values).pack(side="right", padx=(6, 0))
        tk.Frame(top, bg=BORDER, height=1).pack(side="top", fill="x")

        # 这句先 pack 到 bottom：body 是 fill=both + expand，后 pack 的会被它挤掉
        tip = tk.Label(top, text="点「数据」列看曲线",
                       bg=BG, fg=SUBTEXT, font=SMALL)
        tip.pack(side="bottom", pady=(0, 6))

        body = tk.Frame(top, bg=BG)
        body.pack(fill="both", expand=True, padx=9, pady=(9, 4))
        tree = self._parse_table(body, self._on_float_click)
        empty = _ui_empty(body, "等待数据…")

        self.parse_float = {"win": top, "tree": tree, "empty": empty, "chips": chips}
        # 让状态刷新同时照顾到悬浮窗那三个胶囊（每个协议可能有多个标签）
        self.pane_state_extra = {src: [lbl] for src, lbl in chips.items()}
        top.protocol("WM_DELETE_WINDOW", self._close_parse_float)
        self._panel_fold("parse", True)      # 本体那张表先收起来
        self._float_rebuild()
        self._refresh_pane_state()

    def _close_parse_float(self):
        f = getattr(self, "parse_float", None)
        self.parse_float = None
        self.pane_state_extra = {}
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
        """悬浮窗里点「数据」列，同样打开该项的实时曲线"""
        f = self._float_alive()
        if f:
            self._on_parse_click(event, None, tree=f["tree"])

    @staticmethod
    def _new_chan(maxlen=None):
        """一个通道的数据容器：数据项 / 单位 / 当前值 / 每行刷新时刻 / 历史帧 / 计数"""
        return {"names": [], "units": [], "vals": [], "rowts": [],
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
                unit = ch["units"][i] if i < len(ch["units"]) else ""
                items.append({"src": src, "i": i, "name": nm, "unit": unit})
                v = vals[i] if i < len(vals) else "—"
                tree.insert("", "end", iid="%s%d" % (IID_PREFIX[src], i),
                            values=(self._chan_title(src), i + 1, nm, unit, v),
                            tags=("odd",) if i % 2 else ())
        _ui_empty_sync(tree, self._parse_empty)
        self.view = items
        self.view_map = {(it["src"], it["i"]): k for k, it in enumerate(items)}
        self.parse_rows = [it["name"] for it in items]
        self.parse_units = [it["unit"] for it in items]
        self._float_rebuild()       # 悬浮窗开着就整表跟着重建
        self._rebuild_latest()
        self._alarm_repaint()       # 行重建了：超限的项重新上色

    def _set_chan_items(self, src, names, units):
        """更新某个通道的数据项（名称/单位变化时重建行，已有数值不清）"""
        ch = self.chans[src]
        names = list(names)
        units = [(units[i] if i < len(units) else "") for i in range(len(names))]
        if names == ch["names"] and units == ch["units"]:
            return
        old_vals = list(ch["vals"])
        old_ts = list(ch["rowts"])
        n = len(names)
        ch["names"] = names
        ch["units"] = units
        ch["vals"] = [old_vals[i] if i < len(old_vals) else "—" for i in range(n)]
        ch["rowts"] = [old_ts[i] if i < len(old_ts) else 0.0 for i in range(n)]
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
                           font=SMALL, wraplength=800, justify="left")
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
        """报文流：整表弹成悬浮窗（跟着主表刷新，最多 500 条一样）"""
        return self._mirror_make("stream", "报文流", self.stream_tree,
                                 size="780x430", panel="stream")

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
        tree.tag_configure("odd", background="#1a2129")
        tree.tag_configure("bad", foreground=ERR)
        tree.tag_configure("bad_odd", foreground=ERR, background="#1a2129")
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
                       wraplength=300, justify="left")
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
            bg=BG, fg=SUBTEXT, font=SMALL, wraplength=620, justify="left")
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
                                 wraplength=740, justify="left")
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
        btns.pack(fill="x", padx=8, pady=(2, 8))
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
        edits = getattr(self, "_dash_edits", None)
        if edits is not None:
            live = getattr(self, "_dash_edit_live", None)
            if live is not None:
                live[id(c)] = set()       # 本轮的输入框清单，重画前清空
        w = max(c.winfo_width(), 40)
        cols = max(1, (w - DASH_GAP) // (DASH_W + DASH_GAP))
        # 姿态模型要看清 3D 得占大点：宽屏时 2×2 格，窄屏 1×2 格；其余仪表都是 1 格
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
            x = DASH_GAP + col * (DASH_W + DASH_GAP)
            y = DASH_GAP + row * (DASH_H + DASH_GAP)
            tw = sc * DASH_W + (sc - 1) * DASH_GAP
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
        """这块仪表占几格：姿态模型的 3D 飞机要看清，横竖都占 2 格；其余都是 1 格"""
        if it.get("kind") == "attitude" and cols >= 2:
            return (2, 2) if cols >= 3 else (1, 2)
        return (1, 1)

    def _dash_hint(self):
        if not hasattr(self, "dash_hint"):
            return
        if not self.dash_items:
            self.dash_hint.configure(text="还没有仪表")
            return
        self.dash_hint.configure(text="共 %d 块" % len(self.dash_items))

    def _dash_tile(self, c, x, y, it, sel, w=None, h=None):
        w = w or DASH_W
        h = h or DASH_H
        c.create_rectangle(x, y, x + w, y + h, fill=PANEL2,
                           outline=ACCENT if sel else BORDER, width=2 if sel else 1)
        kind = it.get("kind", "dial")
        title = it.get("name") or "仪表"
        c.create_text(x + 12, y + 15, text=title, anchor="w", fill=TEXT, font=TITLE_FONT)
        c.create_text(x + w - 12, y + 15, text=CHAN_PICK.get(it.get("chan"), "-"),
                      anchor="e", fill=SUBTEXT, font=TINY)
        v, txt, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        unit = self._dash_unit(it.get("chan"), it.get("idx", -1))
        if kind == "dial":
            self._dash_dial(c, x, y, w, h, it, v, unit)
        elif kind == "ring":
            self._dash_ring(c, x, y, w, h, it, v, unit)
        elif kind == "thermo":
            self._dash_thermo(c, x, y, w, h, it, v, unit)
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

    # ---------- 指示灯 / 按钮 / 读写卡片 ----------
    @staticmethod
    def _dash_mix(c1, c2, t):
        """两个 #rrggbb 颜色按 t 混一混（做高光 / 暗边用，不用图片）"""
        t = max(0.0, min(1.0, t))
        a = [int(c1[k:k + 2], 16) for k in (1, 3, 5)]
        b = [int(c2[k:k + 2], 16) for k in (1, 3, 5)]
        return "#%02x%02x%02x" % tuple(int(a[k] + (b[k] - a[k]) * t) for k in range(3))

    def _dash_rrect(self, c, x1, y1, x2, y2, r, **kw):
        """圆角矩形（Canvas 没有现成的，用平滑多边形凑）"""
        r = max(1.0, min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
               x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
               x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return c.create_polygon(pts, smooth=True, **kw)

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

    def _dash_face(self, c, x1, y1, x2, y2, base, pressed=False, r=11,
                   label="", font=None, sub=""):
        """一颗有立体感的按钮面：投影 + 上亮下暗的渐变 + 高光线 + 文字（按下时整体下沉）"""
        font = font or ("Microsoft YaHei UI", 12, "bold")
        if not pressed:
            self._dash_rrect(c, x1 + 1.5, y1 + 4.5, x2 + 1.5, y2 + 4.5, r,
                             fill="#080b0e", outline="")
        else:
            y1 += 2.5
            y2 += 2.5
        top = self._dash_mix(base, "#ffffff", 0.26 if not pressed else 0.12)
        bot = self._dash_mix(base, "#000000", 0.26)
        edge = self._dash_mix(base, "#000000", 0.60)
        self._dash_rrect(c, x1, y1, x2, y2, r, fill=bot, outline="")
        self._dash_vgrad(c, x1 + 1, y1 + 1, x2 - 1, y2 - 1, max(1, r - 1), top, bot)
        if not pressed:                        # 顶上那道高光，看着才像凸起来的
            c.create_line(x1 + r * 0.9, y1 + 1.8, x2 - r * 0.9, y1 + 1.8,
                          fill=self._dash_mix(base, "#ffffff", 0.70))
        c.create_line(x1 + r * 0.9, y2 - 1.0, x2 - r * 0.9, y2 - 1.0,
                      fill=self._dash_mix(base, "#000000", 0.30))
        self._dash_rrect(c, x1, y1, x2, y2, r, fill="", outline=edge)
        cy = (y1 + y2) / 2
        if label:
            c.create_text(x1 + (x2 - x1) / 2, cy + 1.2, text=label,
                          fill=self._dash_mix(base, "#000000", 0.72), font=font)
            c.create_text(x1 + (x2 - x1) / 2, cy, text=label, fill="#ffffff", font=font)
        if sub:
            c.create_text(x1 + (x2 - x1) / 2, y2 + 17, text=sub,
                          fill=SUBTEXT, font=TINY, width=(x2 - x1) - 6)
    def _dash_wkey(self, it):
        return "dash:%d" % id(it)

    def _dash_wstate(self, it):
        return self._dash_wres.get(self._dash_wkey(it)) or {}

    def _dash_wtarget_text(self, it):
        """仪表上的写入目标说明：RTU 01 · 线圈 12 ×2 ← 1"""
        short = "TCP" if it.get("wchan") == "mt" else "RTU"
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
        bw = max(96, min(200, w - 60))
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
        top = y + 40
        bot = y + h - 78
        cy = (top + bot) / 2
        cx = x + w / 2
        rad = max(18, min(56, (bot - top) / 2 - 8, w / 2 - 30))
        c.create_oval(cx - rad - 8, cy - rad - 8, cx + rad + 8, cy + rad + 8,
                      fill=PANEL, outline=BORDER)
        if on:                                       # 亮：外圈淡淡的光晕
            for k in (rad + 15, rad + 9):
                c.create_oval(cx - k, cy - k, cx + k, cy + k, fill="", outline=col, width=1)
            c.create_oval(cx - rad + 4, cy - rad + 4, cx + rad - 4, cy + rad - 4,
                          fill=col, outline=col)
            c.create_oval(cx - rad * 0.46, cy - rad * 0.62, cx - rad * 0.02, cy - rad * 0.18,
                          fill="#ffffff", outline="")
        else:
            c.create_oval(cx - rad + 4, cy - rad + 4, cx + rad - 4, cy + rad - 4,
                          fill="#232c36", outline=BORDER, width=2)
        c.create_text(cx, cy + rad + 30, text="亮" if on else "灭",
                      fill=col if on else SUBTEXT, font=("Microsoft YaHei UI", 11, "bold"))
        c.create_text(cx, cy + rad + 52,
                      text="%s %s（%s %.2f）" % (self._dash_num(v), unit,
                                                "≤" if it.get("linv") else "≥", thr),
                      fill=TEXT, font=("Consolas", 10, "bold"))
        _, _, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        c.create_text(cx, y + h - 14, text=nm or "（未绑定数据项）", fill=SUBTEXT, font=TINY)

    def _dash_btn(self, c, x, y, w, h, it):
        """按钮：点一下就把预设值写到从站的线圈 / 保持寄存器"""
        bx0, by0, bw, bh = self._dash_btn_rect(w, h)
        bx0, by0 = x + bx0, y + by0
        st = self._dash_wstate(it)
        pending = bool(st and st.get("pending"))
        ok = bool(st and st.get("ok"))
        base = ACCENT if ok else ("#1f4e86" if pending else "#2f6db8")
        mode = self._dash_btn_mode(it)
        lv = 1 if not self._btn_lv.get(self._dash_wkey(it), 0) else 0
        if mode == "latch":
            lab = "自锁 → %d" % lv          # 这次点下去要写的电平
            tip = "自锁：一下 1、一下 0"
        elif mode == "pulse":
            lab = "按住写 1"
            tip = "复位：按住写 1、松手写 0"
        else:
            lab = "写入 %s" % it.get("wval", "1")
            tip = "点一下按钮就写下去"
        self._dash_face(c, bx0, by0, bx0 + bw, by0 + bh, base, pressed=pending,
                        label=lab,
                        font=("Microsoft YaHei UI", 14, "bold"),
                        sub=self._dash_wtarget_text(it))
        ttxt, tcol = self._dash_wtime_text(it)
        c.create_text(x + w / 2, by0 + bh + 42, text=ttxt or tip,
                      fill=tcol, font=TINY, width=w - 24)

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

    def _dash_wcard(self, c, x, y, w, h, it, v, txt, unit):
        """读写卡片：大字实时值 + 单位 + 输入框（回车写）；读一次 / 持续读挪到按钮仪表的参数框里"""
        show = self._dash_num(v) if v is not None else (txt or "—")
        g = self._dash_card_geom(w, h)
        # 卡片面板：往里缩一圈、底色比仪表板亮一档，看着是「一张卡」
        self._dash_rrect(c, x + 8, y + 34, x + w - 8, y + h - 8, 12,
                         fill=PANEL2, outline=BORDER)
        c.create_line(x + 18, y + 35.2, x + w - 18, y + 35.2,
                      fill=self._dash_mix(PANEL2, "#ffffff", 0.13))
        c.create_text(x + w / 2, y + g["value"], text=show, fill=TEXT,
                      font=("Consolas",
                            self._dash_fit_size(show, w - 34, "Consolas", 30), "bold"))
        if unit:
            c.create_text(x + w / 2, y + g["unit"], text=unit, fill=SUBTEXT, font=SMALL)
        rx, ry, rw, rh = g["input"]
        # 输入框：凹下去的一格（里面放的是真 Entry，见 _dash_card_entry）
        self._dash_rrect(c, x + rx, y + ry, x + rx + rw, y + ry + rh, 7,
                         fill="#0a0e13", outline=self._dash_mix(BORDER, "#ffffff", 0.06))
        c.create_line(x + rx + 6, y + ry + 1.2, x + rx + rw - 6, y + ry + 1.2,
                      fill="#05080b")
        self._dash_card_entry(c, x, y, w, h, it)
        ttxt, tcol = self._dash_wtime_text(it)
        c.create_text(x + w / 2, y + g["target"], text=self._dash_wtarget_text(it),
                      fill=SUBTEXT, font=TINY, width=w - 20)
        c.create_text(x + w / 2, y + g["result"], text=ttxt or "输入数值后按回车",
                      fill=tcol, font=TINY, width=w - 24)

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
            e = tk.Entry(c, bg="#0a0e13", fg=TEXT, insertbackground=ACCENT,
                         relief="flat", bd=0, highlightthickness=1,
                         highlightbackground="#0a0e13", highlightcolor=ACCENT,
                         font=("Consolas", 13, "bold"), justify="center",
                         selectbackground=ACCENT2, selectforeground="#ffffff")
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
        """指针表盘：指针扫 270°，带刻度、绿黄红三区、中心读数（经典模拟表盘）"""
        r = self._dash_ratio(it, v)
        cx, cy = x + w / 2, y + h / 2 + 2
        rad = max(44, min(w / 2 - 26, h / 2 - 36))
        for a0, a1, col in ((0.0, 1.0, BORDER), (0.0, 0.70, ACCENT),
                            (0.70, 0.90, WARN), (0.90, 1.0, ERR)):
            c.create_arc(cx - rad, cy - rad, cx + rad, cy + rad, style="arc",
                         start=225 - 270 * a0, extent=-270 * max(0.0, a1 - a0),
                         outline=col, width=8)
        for k in range(11):                       # 11 根刻度，每 5 根一根长的
            t = k / 10.0
            major = (k % 5 == 0)
            ang = 225 - 270 * t
            p0 = self._dash_arc_pt(cx, cy, rad - (16 if major else 11), ang)
            p1 = self._dash_arc_pt(cx, cy, rad - 4, ang)
            c.create_line(p0[0], p0[1], p1[0], p1[1],
                          fill=SUBTEXT if major else "#3a4653",
                          width=2 if major else 1)
        c.create_text(*self._dash_arc_pt(cx, cy, rad - 30, 232),
                      text=self._dash_num(it.get("min")), fill=SUBTEXT, font=TINY)
        c.create_text(*self._dash_arc_pt(cx, cy, rad - 30, -52),
                      text=self._dash_num(it.get("max")), fill=SUBTEXT, font=TINY)
        col = ACCENT if r < 0.70 else (WARN if r < 0.90 else ERR)
        ang = 225 - 270 * r
        tip = self._dash_arc_pt(cx, cy, rad * 0.80, ang)
        tail = self._dash_arc_pt(cx, cy, 16, ang + 180)
        c.create_line(tip[0], tip[1], tail[0], tail[1], fill=col, width=3,
                      capstyle="round")
        c.create_oval(cx - 7, cy - 7, cx + 7, cy + 7, fill=PANEL2, outline=BORDER, width=2)
        c.create_oval(cx - 3, cy - 3, cx + 3, cy + 3, fill=col, outline="")
        c.create_text(cx, cy + 40, text="%s %s" % (self._dash_num(v), unit),
                      fill=TEXT, font=("Consolas", 15, "bold"))
        c.create_text(cx, cy + 60, text="%d%%" % round(r * 100), fill=col, font=TINY)
        _, _, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        c.create_text(x + w / 2, y + h - 14,
                      text=("数据项 %s" % nm) if nm else "（未绑定数据项）",
                      fill=SUBTEXT, font=TINY)

    def _dash_ring(self, c, x, y, w, h, it, v, unit):
        """圆环表：整圈按比例走一圈，圆头收口，中间百分比"""
        r = self._dash_ratio(it, v)
        cx, cy = x + w / 2, y + h / 2 + 2
        rad = max(38, min(w / 2 - 30, h / 2 - 34))
        th = max(8, min(16, rad * 0.20))
        c.create_oval(cx - rad, cy - rad, cx + rad, cy + rad, outline=BORDER, width=th)
        col = ACCENT if r < 0.70 else (WARN if r < 0.90 else ERR)
        if r > 0.004:
            c.create_arc(cx - rad, cy - rad, cx + rad, cy + rad, style="arc",
                         start=90, extent=-359.9 * r, outline=col, width=th)
            for ang in (90, 90 - 360 * r):
                p = self._dash_arc_pt(cx, cy, rad, ang)
                c.create_oval(p[0] - th / 2 + 1, p[1] - th / 2 + 1,
                              p[0] + th / 2 - 1, p[1] + th / 2 - 1,
                              fill=col, outline="")
        c.create_text(cx, cy - 8, text="%d%%" % round(r * 100), fill=TEXT,
                      font=("Consolas", 22, "bold"))
        c.create_text(cx, cy + 22, text="%s %s" % (self._dash_num(v), unit),
                      fill=col, font=("Consolas", 11, "bold"))
        _, _, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        c.create_text(x + w / 2, y + h - 14,
                      text=("数据项 %s" % nm) if nm else "（未绑定数据项）",
                      fill=SUBTEXT, font=TINY)

    def _dash_thermo(self, c, x, y, w, h, it, v, unit):
        """液位柱 / 温度计：底下圆球，管子从下往上灌，旁边读数"""
        r = self._dash_ratio(it, v)
        cx = x + w * 0.36
        top = y + 44
        bot = y + h - 56
        tw = 30
        br = 15
        c.create_oval(cx - tw / 2, top - tw / 2, cx + tw / 2, top + tw / 2,
                      fill=PANEL, outline=BORDER)
        self._dash_rrect(c, cx - tw / 2, top, cx + tw / 2, bot, tw / 2,
                         fill=PANEL, outline=BORDER)
        c.create_oval(cx - br, bot - br, cx + br, bot + br, fill=PANEL, outline=BORDER)
        col = ACCENT if r < 0.60 else (WARN if r < 0.85 else ERR)
        if r > 0.004:
            yv = bot - (bot - top) * r
            self._dash_rrect(c, cx - tw / 2 + 5, yv, cx + tw / 2 - 5, bot - 2, 4,
                             fill=col, outline="")
            c.create_oval(cx - br + 5, bot - br + 5, cx + br - 5, bot + br - 5,
                          fill=col, outline="")
        for k in range(5):                       # 右侧刻度
            t = k / 4.0
            yy = bot - (bot - top) * t
            c.create_line(cx + tw / 2 + 4, yy, cx + tw / 2 + (11 if k % 2 == 0 else 7), yy,
                          fill=SUBTEXT if k % 2 == 0 else "#3a4653")
        c.create_text(cx + tw / 2 + 15, top, text=self._dash_num(it.get("max")),
                      anchor="w", fill=SUBTEXT, font=TINY)
        c.create_text(cx + tw / 2 + 15, bot, text=self._dash_num(it.get("min")),
                      anchor="w", fill=SUBTEXT, font=TINY)
        c.create_text(x + w * 0.78, (top + bot) / 2 - 8,
                      text=self._dash_num(v), fill=TEXT, font=("Consolas", 20, "bold"))
        c.create_text(x + w * 0.78, (top + bot) / 2 + 16, text=unit, fill=SUBTEXT, font=SMALL)
        c.create_text(x + w * 0.78, (top + bot) / 2 + 36, text="%d%%" % round(r * 100),
                      fill=col, font=TINY)
        _, _, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        c.create_text(x + w / 2, y + h - 14,
                      text=("数据项 %s" % nm) if nm else "（未绑定数据项）",
                      fill=SUBTEXT, font=TINY)

    def _dash_num_card(self, c, x, y, w, h, it, v, txt, unit):
        show = self._dash_num(v) if v is not None else (txt or "—")
        c.create_text(x + w / 2, y + h / 2 - 6, text=show, fill=TEXT,
                      font=("Consolas", 26, "bold"))
        if unit:
            c.create_text(x + w / 2, y + h / 2 + 28, text=unit, fill=SUBTEXT, font=SMALL)
        _, _, nm = self._dash_val(it.get("chan"), it.get("idx", -1))
        c.create_text(x + w / 2, y + h - 16, text=nm or "（未绑定数据项）", fill=SUBTEXT, font=TINY)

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

        top = y + 34
        bot = y + h - 46
        side = max(64, min(w - 44, bot - top))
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

        # 一行一行铺天空/地面，天然被方框裁掉，不会画到别的仪表上；
        # 每行按离地平线的远近插值一次颜色，做出「天顶暗 → 地平线亮 → 地面渐深」的竖向渐变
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

        def clip_line(px, py, dx, dy):
            """把过 (px,py)、方向 (dx,dy) 的直线裁进方框"""
            t0, t1 = -1e9, 1e9
            for p, q in ((-dx, px - b0x), (dx, b1x - px), (-dy, py - b0y), (dy, b1y - py)):
                if abs(p) < 1e-9:
                    if q < 0:
                        return None
                else:
                    r = q / p
                    if p < 0:
                        t0 = max(t0, r)
                    else:
                        t1 = min(t1, r)
            if t0 > t1:
                return None
            return (px + dx * t0, py + dy * t0), (px + dx * t1, py + dy * t1)

        # 俯仰刻度（每 10° 一条）
        for k in (-30, -20, -10, 10, 20, 30):
            d = k * (side / 90.0)
            seg = clip_line(pcx + nx * d, pcy + ny * d, ux, uy)
            if not seg:
                continue
            frac = 1.0 if k % 20 == 0 else 0.62
            ax = cx + (seg[0][0] - cx) * frac
            ay = cy + (seg[0][1] - cy) * frac
            bx = cx + (seg[1][0] - cx) * frac
            by = cy + (seg[1][1] - cy) * frac
            c.create_line(ax, ay, bx, by, fill="#6d8093")
        seg = clip_line(pcx, pcy, ux, uy)
        if seg:
            c.create_line(seg[0][0], seg[0][1], seg[1][0], seg[1][1], fill=ACCENT, width=2)

        c.create_rectangle(b0x, b0y, b1x, b1y, outline=BORDER)
        # 方位参照：机头朝屏幕里侧 = 正北（N 在上边），向右 = 正东，用来对比航向读数
        c.create_text(cx, b0y + 13, text="N", fill="#5d6f82", font=TINY)
        c.create_text(b1x - 13, cy - 14, text="E", fill="#4d5c6d", font=TINY)
        c.create_text(cx, b1y - 13, text="S", fill="#4d5c6d", font=TINY)
        c.create_text(b0x + 13, cy - 14, text="W", fill="#4d5c6d", font=TINY)
        # 3D 飞机（跟着三轴转）；模型文件缺失时退回老的平面飞机符号
        if not self._dash_air(c, cx, cy, side * 0.352, roll, pitch, head,
                              box=(b0x, b0y, b1x, b1y), q=it.get("q") or "high"):
            c.create_line(b0x + side * 0.12, cy, cx - 10, cy, fill=WARN, width=2)
            c.create_line(cx + 10, cy, b1x - side * 0.12, cy, fill=WARN, width=2)
            c.create_line(cx, cy - 6, cx, cy + 6, fill=WARN, width=2)
            c.create_oval(cx - 2, cy - 2, cx + 2, cy + 2, fill=WARN, outline="")

        # 下方读数
        ty = b1y + 13
        u_r = self._dash_unit(it.get("chan"), it.get("idx", -1)) or "°"
        u_p = self._dash_unit(it.get("chan"), it.get("p2", -1)) or "°"
        u_h = self._dash_unit(it.get("chan"), it.get("p3", -1)) or "°"
        c.create_text(cx, ty, text="横滚 %s%s   俯仰 %s%s" % (
            self._dash_num(roll), u_r, self._dash_num(pitch), u_p), fill=TEXT, font=SMALL)
        if h_v is not None:
            c.create_text(cx, ty + 15, text="航向 %s%s" % (self._dash_num(head), u_h),
                          fill=SUBTEXT, font=TINY)
        if r_v is None and p_v is None:
            c.create_text(cx, cy, text="（还没绑横滚 / 俯仰项）", fill="#ffffff", font=TINY)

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
            # 半球环境光 + 方向光 + 一点高光：朝上的面亮、侧面中等、肚子暗
            kk = 0.17 + 0.33 * max(0.0, ny) + 0.44 * d
            spc = nx * hx + ny * hy + nz * hz
            if spc > 0.0:
                kk += 0.20 * (spc ** 28)
            base = AIR_RGB[min(len(AIR_RGB) - 1, int(AIR_FLAT[k] or 0))]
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
        self._dash_float_open(i)

    def _dash_rclick(self, event):
        ex, ey = self._dash_xy(event)
        i = self._dash_at(ex, ey)
        if i >= 0:
            self._dash_sel = i
            self._dash_draw()
            self._dash_float_open(i)

    def _dash_float_of(self, it):
        for f in list(self.dash_floats):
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
        self._style_toplevel(top)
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
        try:                                  # 别弹到屏幕外头去
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            px = max(0, min(px, sw - w0 - 16))
            py = max(0, min(py, sh - h0 - 52))
        except Exception:
            pass
        top.geometry("%dx%d+%d+%d" % (w0, h0, px, py))
        top.minsize(240, 200)
        # 不设 transient：主界面缩放 / 最小化都别牵连它
        cv = tk.Canvas(top, bg=PANEL, highlightthickness=0, bd=0)
        cv.pack(fill="both", expand=True, padx=8, pady=8)
        rec = {"item": it, "win": top, "canvas": cv}
        self.dash_floats.append(rec)
        self._dash_draw()                     # 本体那块让出位置
        cv.bind("<Configure>", lambda e, r=rec: self._dash_float_soon(r))
        cv.bind("<Button-1>", lambda e, r=rec: self._dash_float_click(e, r))
        cv.bind("<Double-1>", lambda e, r=rec: self._dash_float_dbl(r))
        cv.bind("<ButtonRelease-1>", lambda e, r=rec: self._dash_float_release(r))
        top.protocol("WM_DELETE_WINDOW", lambda r=rec: self._dash_float_close(r))
        self._dash_float_draw(rec)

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
            self._dash_tile(cv, 1, 1, it, False, w - 2, h - 2)
        except Exception:
            pass
        self._dash_edits_gc(cv)

    def _dash_float_draw_all(self):
        for rec in list(self.dash_floats):
            self._dash_float_draw(rec)

    def _dash_float_click(self, event, rec):
        """悬浮窗里的按钮 / 读一次 / 持续读照着能点（画布坐标 → 仪表内坐标，画在 1,1 起）"""
        cv = rec.get("canvas")
        try:
            w = max(cv.winfo_width(), 60)
            h = max(cv.winfo_height(), 60)
        except Exception:
            return
        act = self._dash_hot_hit(rec["item"], w - 2, h - 2, event.x - 1, event.y - 1)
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
                self._dash_dialog(i)
                return

    def _dash_float_close(self, rec):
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

    def _dash_float_prune(self):
        """仪表被删 / 被清空时，把对应的悬浮窗一起关掉"""
        for rec in list(self.dash_floats):
            if not any(rec["item"] is it for it in self.dash_items):
                self._dash_float_close(rec)

    def _dash_float_close_all(self):
        for rec in list(self.dash_floats):
            self._dash_float_close(rec)

    def _dash_dialog(self, index=None):
        cur = dict(self.dash_items[index]) if isinstance(index, int) and 0 <= index < len(self.dash_items) else {}
        top = tk.Toplevel(self.root)
        self._style_toplevel(top)
        top.title("修改仪表" if cur else "添加仪表")
        top.configure(bg=BG)
        top.transient(self.root)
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

        hint_lbl = tk.Label(body, text="", bg=BG, fg=SUBTEXT, font=TINY,
                            wraplength=345, justify="left")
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
                elif k == "lamp":
                    hint_lbl.configure(
                        text="值 ≥ 亮灯阈值就亮（勾反相则相反）；线圈 0 / 1 用阈值 0.5 即可")
                elif k == "btn":
                    hint_lbl.configure(
                        text="只写线圈：从站 / 地址 / 预设值 就是写入目标，个数 = 一次写几个。"
                             "方式有点一次写 / 自锁 / 复位；读线圈请在左栏加 01 报文。")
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
                hint_lbl.grid_configure(row=13)     # 按钮：提示放最底下，别压着写参数
            else:
                for wdg in (l1, cb1, l3, min_entry, l2, max_entry):
                    wdg.grid()
                for wdg in w_dup:
                    wdg.grid()
                w_chan_lbl.pack(side="left", before=w_kind_lbl)
                w_chan_box.pack(side="left", padx=(6, 12), before=w_kind_lbl)
                brow.grid_remove()
                hint_lbl.grid_configure(row=8)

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
            px = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - top.winfo_width()) // 2)
            py = self.root.winfo_rooty() + 120
            top.geometry("+%d+%d" % (px, py))
        except Exception:
            pass
        top.grab_set()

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
        if w <= 1:
            w = max(1240, self.root.winfo_reqwidth() + 4)
        ax, ay, aw, ah = self._work_area()
        w = min(w, aw - 24)
        h = min(max(700, left_need + overhead + 6), ah - 64, 900)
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
        self.stat_left = tk.Label(bar, text="就绪 · 设好端口后点「开始监听」", bg=PANEL,
                                  fg=SUBTEXT, font=SMALL, anchor="w")
        self.stat_left.pack(side="left", padx=14)
        self.stat_right = tk.Label(bar, text="收包 0 · 解析 0 · 丢弃 0", bg=PANEL,
                                   fg=SUBTEXT, font=("Consolas", 9))
        self.stat_right.pack(side="right", padx=14)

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
        lab.configure(text="未设置" if not n else "%d 条" % n)

    def _ip_mode(self, ip, src=None):
        """这一帧的解析方式：rule / defs / both；没命中返回 None（用那一页的开关）"""
        ip = str(ip or "").strip()
        star = None
        rows = self._rules(src).get("ip_modes") or []
        for it in rows:
            key = str(it.get("ip", "")).strip()
            if not key:
                continue
            mode = str(it.get("mode", "defs"))
            if mode not in ("rule", "defs", "both"):
                mode = "defs"
            if key == ip:
                return mode
            if key in ("*", "其他", "any") and star is None:
                star = mode
        return star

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
    def _merge_both_names(rule_names, def_names):
        """两套同时生效时的行名：规则字段在前，定义项在后；重名的定义项加后缀"""
        out = list(rule_names)
        for nm in def_names:
            if nm in out:
                base = "%s（定义）" % nm
                cand, k = base, 2
                while cand in out:
                    cand = "%s%d" % (base, k)
                    k += 1
                out.append(cand)
            else:
                out.append(nm)
        return out

    def _edit_ip_modes(self):
        """「按来源 IP 选择解析方式」小窗口：一行一个 IP，选数据定义 / 规则"""
        top = tk.Toplevel(self.root)
        self._style_toplevel(top)
        top.title("按来源 IP 选择解析方式")
        top.configure(bg=BG)
        top.transient(self.root)
        top.geometry("620x440")
        top.minsize(520, 340)

        tk.Label(top, bg=BG, fg=SUBTEXT, font=SMALL, justify="left", wraplength=576,
                 text="按来源 IP 指定解析方式，* = 其他 IP；没列到的按面板开关走。").pack(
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

        def add_row(ip="", mode="defs"):
            fr = tk.Frame(inner, bg=PANEL)
            fr.pack(fill="x", pady=3)
            iv = tk.StringVar(value=ip)
            mv = tk.StringVar(value="数据定义" if mode == "defs" else "规则")
            ttk.Entry(fr, textvariable=iv, font=MONO, width=20).pack(
                side="left", padx=(8, 6))
            ttk.Combobox(fr, textvariable=mv, values=("数据定义", "规则", "两者"),
                         state="readonly", width=10, font=SMALL).pack(
                side="left", padx=(0, 8))
            rec = {"frame": fr, "ip": iv, "mode": mv}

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
            add_row(str(it.get("ip", "")), str(it.get("mode", "defs")))
        if not rows:
            add_row("", "defs")

        def save():
            out, seen = [], set()
            for rec in rows:
                ip = rec["ip"].get().strip()
                if not ip or ip in seen:
                    continue
                seen.add(ip)
                txt = rec["mode"].get()
                mode = {"数据定义": "defs", "两者": "both",
                        "规则": "rule"}.get(txt, "defs")
                out.append({"ip": ip, "mode": mode})
            self.ip_modes = out
            self._refresh_ip_mode_hint()
            self._save_config()
            top.destroy()

        ttk.Button(bar, text="添加一行", width=9,
                   command=lambda: add_row("", "defs")).pack(side="left")
        ttk.Button(bar, text="保存", width=8, style="Accent.TButton",
                   command=save).pack(side="right")
        ttk.Button(bar, text="取消", width=8, command=top.destroy).pack(
            side="right", padx=(0, 8))
        top.bind("<Escape>", lambda e: top.destroy())

        top.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - top.winfo_width()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - top.winfo_height()) // 3
        top.geometry("+%d+%d" % (max(0, x), max(0, y)))
        self.ip_win = top
        return top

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
            if self.mb_thread:
                self._stop_mb()
            else:
                self._start_mb()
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

    # ==================== Modbus RTU 轮询 ====================
    def _start_mb(self):
        if self.mb_thread and self.mb_thread.is_alive():
            return                          # 已经在轮询，别开第二条线程
        p = self._mb_params("rtu")
        if p is None:
            return
        if not p["sim"] and serial is None:
            self._warn_box("缺少依赖", "没装 pyserial，无法打开串口。\n"
                                             "请执行：pip install pyserial\n"
                                             "或勾上「模拟从站」先用内部数据看界面。")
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
            text="%s %s ● %d 条报文 · %d 项数据 · 一轮约 %d ms%s"
                 % ("模拟从站" if p["sim"] else "串口轮询", p["port"], len(p["items"]),
                    len(p["names"]), p["poll_ms"],
                    "（独立模拟，不走串口）" if p["sim"] else ""))
        self._save_config()

    def _stop_mb(self):
        self.mb_stop.set()
        t, self.mb_thread = self.mb_thread, None
        if t:
            t.join(timeout=1.2)
        self._mb_live = ""
        self._update_run_state()
        self.stat_left.configure(text="RTU 轮询已停止")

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
        if not p["sim"]:
            par = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN,
                   "O": serial.PARITY_ODD, "M": serial.PARITY_MARK,
                   "S": serial.PARITY_SPACE}.get(p["parity"], serial.PARITY_NONE)
            try:
                ser = serial.Serial(p["port"], p["baud"], bytesize=p["bytesize"],
                                    parity=par, stopbits=p["stopbits"], timeout=0.35)
            except Exception as e:
                self.q.put(("mb", self._mb_payload(time.time(), None, b"", b"", False,
                                                   "打开串口 %s 失败：%s" % (p["port"], e),
                                                   p, items[0], last)))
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
                    if ser is not None:
                        ser.reset_input_buffer()
                        ser.write(req)
                        ser.flush()
                        resp = ser.read(r.get("resp_len") or 256)
                    else:
                        resp = self._mb_sim_response(r, t0)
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
                                mb_decode(r["kind"], regs, r["scale"], r["bias"])]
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

    def _wr_sim_resp(self, body, func, kind, addr, num):
        """模拟从站对写/读一次命令的应答"""
        if func in (5, 6, 15, 16):
            return mb_rtu_raw(body)                 # 写：原帧回显
        n = max(1, num or 1)
        if func in (1, 2):
            nbyte = (n + 7) // 8
            data = bytearray(nbyte)
            for i in range(n):
                if (addr + i) % 2 == 0:
                    data[i // 8] |= 1 << (i % 8)
            return mb_rtu_raw(bytes([body[0], func, nbyte]) + bytes(data))
        regs = [((addr + i) * 7) & 0xFFFF for i in range(n)]
        body2 = bytes([body[0], func, (n * 2) & 0xFF])
        body2 += b"".join(bytes([v >> 8 & 0xFF, v & 0xFF]) for v in regs)
        return mb_rtu_raw(body2)

    def _wr_exec_rtu(self, ser, src, op):
        """在 RTU 轮询线程里执行一条写 / 读一次命令"""
        read = op.get("op") == "read"
        if read:
            body, rlen, func = mb_read_body(op["kind"], op["slave"], op["addr"], op.get("num", 1))
        else:
            body, rlen, func = mb_write_body(op["kind"], op["slave"], op["addr"], op["values"])
        req = mb_rtu_raw(body)
        if ser is None:
            resp = self._wr_sim_resp(body, func, op["kind"], op["addr"], op.get("num", 1))
        else:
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

    def _mb_sim_response(self, r, ts):
        """模拟从站：按正弦造数据，拼出完全合法的 Modbus 响应帧（含 CRC）"""
        func = r["fd"]["func"]
        if func in (1, 2):                         # 读线圈：造一组交替的 0/1，看着像灯在闪
            n = max(1, r["count"])
            nbyte = (n + 7) // 8
            data = bytearray(nbyte)
            for i in range(n):
                if (int(ts * 1.5) + i) % 4 < 2:
                    data[i // 8] |= 1 << (i % 8)
            body = bytes([r["fd"]["slave"] & 0xFF, func & 0xFF, nbyte]) + bytes(data)
            crc = mb_crc16(body)
            return body + bytes([crc & 0xFF, (crc >> 8) & 0xFF])
        n = r["count"] if func in MB_REG_FUNCS else 1
        regs = []
        for i in range(n):
            ph = ts * 0.9 + (r["i"] * 3 + i) * 0.7      # 每条报文的波形错开，便于分辨
            regs.append(int(12000 + 9000 * math.sin(ph) + 900 * math.sin(ph * 2.3)) & 0xFFFF)
        body = bytes([r["fd"]["slave"] & 0xFF, func & 0xFF, (n * 2) & 0xFF])
        body += b"".join(bytes([x >> 8 & 0xFF, x & 0xFF]) for x in regs)
        crc = mb_crc16(body)
        return body + bytes([crc & 0xFF, (crc >> 8) & 0xFF])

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
            text="%s %s ● %d 条报文 · %d 项数据 · 一轮约 %d ms%s"
                 % ("模拟从站" if p["sim"] else "TCP 轮询",
                    "%s:%d" % (p["tcp_ip"], p["tcp_port"]), len(p["items"]),
                    len(p["names"]), p["poll_ms"],
                    "（独立模拟，不走网络）" if p["sim"] else ""))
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

    def _mt_sim_response(self, r, ts, tid):
        """模拟从站（TCP）：拿 RTU 模拟帧去掉从站地址和 CRC，只留 PDU，套上 MBAP 头"""
        rtu = self._mb_sim_response(r, ts)      # 从站地址 + PDU + CRC16
        pdu = rtu[1:-2]
        return struct.pack(">HHHB", tid & 0xFFFF, 0, len(pdu) + 1, r["fd"]["slave"] & 0xFF) + pdu

    def _wr_exec_tcp(self, sock, p, tid, op):
        """在 TCP 轮询线程里执行一条写 / 读一次命令"""
        read = op.get("op") == "read"
        if read:
            body, _rlen, func = mb_read_body(op["kind"], op["slave"], op["addr"], op.get("num", 1))
        else:
            body, _rlen, func = mb_write_body(op["kind"], op["slave"], op["addr"], op["values"])
        req = mb_tcp_frame(tid, None, body)
        if p["sim"] or sock is None:
            resp = mb_tcp_frame(tid, None, self._wr_sim_resp(body, func, op["kind"],
                                                             op["addr"], op.get("num", 1))[1:-2])
        else:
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
                        if sock is None and not p["sim"]:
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
                    if sock is None and not p["sim"]:
                        sock = socket.create_connection((p["tcp_ip"], p["tcp_port"]),
                                                        timeout=2.0)
                        sock.settimeout(1.0)
                    tid = (tid + 1) & 0xFFFF
                    req = mb_tcp_frame(tid, None, r["body"])   # 报文 + MBAP 头（单元号取首字节）
                    if p["sim"]:
                        resp = self._mt_sim_response(r, t0, tid)
                    else:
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
                                mb_decode(r["kind"], regs, r["scale"], r["bias"])]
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
                self._wr_exec_tcp(sock, {"sim": False}, 1, op)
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
        tag = "RTU" if src == "mb" else "TCP"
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
        tag = "RTU" if src == "mb" else "TCP"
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
            if "打开串口" in str(d["msg"]) and not getattr(self, "_warned_serial", False):
                # 串口打不开时线程会直接退出、状态又回到「未启用」，看着像没反应，这里明说一次
                self._warned_serial = True
                head = str(d["msg"]).split("：")[0]      # 后面那串 Python 异常对用户没意义
                self._warn_box("串口打不开", "%s。\n\n换个串口号（串口列表里刷新一下看看），"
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

    # ==================== 主循环 ====================
    def _pump(self):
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
                elif item and item[0] == "wr":
                    self._handle_write_result(item[1])
                else:
                    near, addr, data, src = item
                    self._handle_packet(near, addr, data, src)
        except queue.Empty:
            pass
        # 一次 tick 里可能攒了几十帧（只看第一帧的节流开关会漏画），这里统一补齐
        self._stream_draw_pending()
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
            self._check_threads()
            self._refresh_pane_state()
            if self._rec_base():
                self._refresh_rec_hint()
        self._pump_job = self.root.after(40, self._pump)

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
        tstr = time.strftime("%H:%M:%S", time.localtime(ts))
        label = "%s:%d" % (addr[0], addr[1])

        # 数据刷新节流：同一路在同一个刷新间隔内只写一次表，计数照常累加
        show = self._should_show(src)

        # 报文流（每条都进缓存，表格按数据刷新间隔补齐）
        self._stream_add(src, tstr, label, data, draw=show)

        # 解析：先按来源 IP 决定这一帧用「数据定义」还是「报文规则」（每页各自的规则）
        use_defs, both = self._decide_mode(self._ip_mode(addr[0], src), src)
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
        vals = self._scaled_fields([str(x).strip() for x in last.fields], use_defs, src)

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
        if src == self.comm:
            self._udp_def_off = off          # 兼容老写法（按当前页那一份）
        self._set_chan_items(src, fields, units)

        # 记入历史缓存（导出 CSV 与曲线都取这里；第二列是电脑时间 epoch 秒）
        wall = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        ch["hist"].append((wall, ts, list(vals)))
        self._rec_write(src, ts, fields, units, vals)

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
        """单击「数据」列 = 打开该项的实时曲线（三路合成一张表，行号自带来源前缀）"""
        tree = tree or self.parse_tree
        try:
            row = tree.identify_row(event.y)
            col = tree.identify_column(event.x)
            cols = list(tree.cget("columns"))
        except Exception:
            return
        # identify_column 给的是「#3」这种物理序号，按当前列顺序算出来才对得上
        name_id = ("#%d" % (cols.index("name") + 1)) if "name" in cols else ""
        if not row or col not in (name_id, "name"):
            return
        try:
            idx = self._iid_index(row)
        except Exception:
            return
        if idx is not None:
            self._open_curve(idx)

    def _iid_index(self, iid):
        """表格行号（u0/m1/t2…）→ view 里的下标"""
        if not iid:
            return None
        src = {"u": "udp", "c": "tcpc", "s": "tcps", "m": "mb", "t": "mt"}.get(iid[0])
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
        self._style_toplevel(top)
        top.title("%s · 实时曲线" % title)
        top.configure(bg=BG)
        top.geometry("720x420")
        top.minsize(460, 260)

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
        self._style_toplevel(top)
        top.title("导出历史数据")
        top.configure(bg=BG)
        top.resizable(False, False)
        top.transient(self.root)
        try:
            top.grab_set()
        except Exception:
            pass

        wrap = tk.Frame(top, bg=BG)
        wrap.pack(fill="both", expand=True, padx=14, pady=12)

        tk.Label(wrap, text="时间区段（可改，如 2026-11-18 10:30:00 或 10:30:00）",
                 bg=BG, fg=SUBTEXT, font=SMALL, wraplength=380, justify="left").pack(anchor="w")
        row = tk.Frame(wrap, bg=BG)
        row.pack(fill="x", pady=(4, 2))
        tk.Label(row, text="从", bg=BG, fg=TEXT, font=SMALL).pack(side="left")
        v_from = tk.StringVar(value=time.strftime(fmt, time.localtime(first_ts)))
        tk.Entry(row, textvariable=v_from, width=20, font=("Consolas", 9)).pack(side="left", padx=(4, 10))
        tk.Label(row, text="到", bg=BG, fg=TEXT, font=SMALL).pack(side="left")
        v_to = tk.StringVar(value=time.strftime(fmt, time.localtime(last_ts)))
        tk.Entry(row, textvariable=v_to, width=20, font=("Consolas", 9)).pack(side="left", padx=(4, 0))

        quick = tk.Frame(wrap, bg=BG)
        quick.pack(fill="x", pady=(2, 8))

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
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - top.winfo_width()) // 2)
        y = self.root.winfo_rooty() + 80
        top.geometry("+%d+%d" % (x, y))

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
        self._style_toplevel(top)
        top.title("从记录文件二次导出")
        top.configure(bg=BG)
        top.resizable(False, False)
        top.transient(self.root)
        try:
            top.grab_set()
        except Exception:
            pass

        wrap = tk.Frame(top, bg=BG)
        wrap.pack(fill="both", expand=True, padx=14, pady=12)

        tk.Label(wrap, text="记录文件：%s（共 %d 行，%s ~ %s）"
                            % (os.path.basename(path), len(rows),
                               time.strftime(fmt, time.localtime(first_ts)),
                               time.strftime(fmt, time.localtime(last_ts))),
                 bg=BG, fg=ACCENT, font=SMALL, wraplength=420,
                 justify="left").pack(anchor="w")
        tk.Label(wrap, text="时间区段（可改，如 2026-11-18 10:30:00 或 10:30:00）",
                 bg=BG, fg=SUBTEXT, font=SMALL, wraplength=380, justify="left").pack(anchor="w",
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
        quick.pack(fill="x", pady=(2, 8))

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
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - top.winfo_width()) // 2)
        y = self.root.winfo_rooty() + 80
        top.geometry("+%d+%d" % (x, y))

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
        base = os.path.dirname(os.path.abspath(sys.argv[0]))
        return os.path.join(base, CONFIG_NAME)

    @staticmethod
    def _cfg_ip_modes(cfg):
        """读「按来源 IP 分流」的配置，脏数据直接跳过"""
        out = []
        for it in (cfg.get("ip_modes") or []):
            if not isinstance(it, dict):
                continue
            ip = str(it.get("ip", "")).strip()
            if not ip:
                continue
            out.append({"ip": ip,
                        "mode": "defs" if str(it.get("mode", "defs")) == "defs" else "rule"})
        return out

    def _cfg_items(self, cfg):
        """读配置里的报文轮询表；老配置（单条报文 + 类型/系数/偏移/名称）自动升级成一行"""
        items = cfg.get("mb_items")
        out = []
        if isinstance(items, list):
            for it in items:
                if not isinstance(it, dict):
                    continue
                d = dict(DEFAULT_MB_ITEM)
                d.update({k: it[k] for k in DEFAULT_MB_ITEM if k in it})
                out.append(d)
        if out:
            return out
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
        self._loading = True
        try:
            self._apply_config()
        finally:
            self._loading = False

    def _apply_config(self):
        try:
            with open(self._config_path(), "r", encoding="utf-8") as fp:
                cfg = dict(DEFAULT_CFG, **json.load(fp))
        except Exception:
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
        self._refresh_ip_mode_hint()
        self.mb_items = self._cfg_items(cfg)
        self.mb_sim_var.set(bool(cfg.get("mb_sim", True)))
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
            _page = {"UDP": "udp", "Modbus RTU": "mb", "Modbus TCP": "mt"}.get(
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
        self._sec_fold_apply_all()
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
            "com": self.com_var.get(),
            "baud": self.baud_var.get(),
            "bytesize": self.bits_var.get(),
            "parity": self.parity_var.get(),
            "stopbits": self.stopbits_var.get(),
            "slave": "",          # 只显示用（「1…（2 个）」这类文字不进配置）
            "mb_items": [dict(it) for it in self.mb_items],
            "ip_modes": [dict(it) for it in getattr(self, "ip_modes", [])],
        "dash": [dict(x) for x in getattr(self, "dash_items", []) if isinstance(x, dict)],
            "sec_fold": {str(k): bool(v) for k, v in getattr(self, "sec_fold", {}).items()},
            "mb_sim": bool(self.mb_sim_var.get()),

            "tcp_ip": self.tcp_ip_var.get(),
            "tcp_port": self.tcp_port_var.get(),
            "hist_max": self._hist_max_value(),
            "stream_fmt": self.stream_fmt.get(),
            "rec_enable": self._any_rec_on(),
            "rec_path": self.rec_path_var.get(),
            "tab_order": list(getattr(self, "tab_order", []) or []),
            "rec_iv": self._rec_iv_value("udp"),
        "parse_cols": dict(getattr(self, "parse_cols", None) or {}),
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
        path = os.path.join(self._app_dir(), "运行锁.lock")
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
        if self.mb_thread:
            self._stop_mb()
        if self.mt_thread:
            self._stop_mt()
        if self.tcpc_thread:
            self._stop_tcpc()
        if self.tcps_thread:
            self._stop_tcps()
        self._rec_close_all()
        self._save_config()
        self.root.destroy()


def main():
    args = sys.argv[1:]
    app = App(selftest="--selftest" in args, autolisten="--listen" in args)
    app.run()


if __name__ == "__main__":
    main()
