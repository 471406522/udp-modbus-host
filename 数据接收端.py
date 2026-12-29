# -*- coding: utf-8 -*-
"""数据接收端（子软件）

配「多协议上位机」的数据转发用：
  · 主软件选「发给子软件」→ 每行「名称=值」，这里按名称归位，名称可自己改；
  · 主软件选「发给其他软件」→ 只有数值（逗号隔开、末尾回车），这里按列序落成 数据1、数据2…
  · 收 UDP（默认 6100）或者当 TCP 服务端；
  · 勾几项要记的，按间隔写 CSV（时间 + 自定义名）；
  · 界面用 tkwebui（Web 风格），右上角可切浅色 / 深色。

单独一个 exe，跟主软件互不影响；配置在同目录 config\\接收端配置.json
"""

import csv
import ctypes
import json
import os
import socket
import sys
import threading
import time

import ui_theme as skin          # 必须排在 tkinter 前面（里面先 import tkwebui）
import tkwebui as ui
import tkinter as tk
from tkinter import ttk, filedialog
from tkinter import font as tkfont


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
        """调用方是不是 tkwebui 自己：它内部已按缩放算好物理像素，别再乘一遍"""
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
    # 别去改 ttk.Style.configure 的 padding/rowheight/borderwidth：tkwebui 已经按
    # 缩放算过一遍，再乘会把下拉弹层的按钮内边距撑到 (48,32)，文字被挤没。


_dpi_enable()
_install_ui_scale()

APP_NAME = "数据接收端"
APP_VER = "1.1.4"

FONT_FAMILY = "Microsoft YaHei UI"
UI_FONT = (FONT_FAMILY, 10)
TITLE_FONT = (FONT_FAMILY, 14, "bold")
SUB_FONT = (FONT_FAMILY, 11, "bold")
SMALL = (FONT_FAMILY, 10)
TINY = (FONT_FAMILY, 9)
MONO = ("Consolas", 11)

# 当前调色板（浅色 / 深色），main() 里按配置换掉
P = skin.palette("light")
MODE = "light"

CFG_DIR = "config"
CFG_NAME = "接收端配置.json"
REC_DIR = "记录"
ICON_NAME = "报文解析上位机.ico"
DEFAULT_CFG = {"proto": "UDP", "port": "6100", "labels": {}, "pick": [],
               "rec": False, "rec_ms": "1000", "rec_dir": "", "auto": False,
               "theme": "light"}


# ==================== 收包核心（跟界面无关，方便脱离窗口测） ====================
class RecvCore:
    """把收到的文本拆成「名称 → 值」：界面只管照它画表，线程只管往里塞"""

    def __init__(self):
        self.lock = threading.Lock()
        self.rows = []            # [{"key": 名称, "val": 值, "ts": 时间戳}]
        self.index = {}           # 名称 → 在 rows 里的下标
        self.pkt = 0              # 收到几包（界面上显示用）
        self.bad = 0              # 空包 / 拆不出来的包

    # ---- 往里塞 ----
    def put(self, key, val, ts=None):
        key = (key or "").strip()
        if not key:
            return
        val = (val or "").strip()
        with self.lock:
            i = self.index.get(key)
            if i is None:
                self.index[key] = len(self.rows)
                self.rows.append({"key": key, "val": val, "ts": ts or time.time()})
            else:
                self.rows[i]["val"] = val
                self.rows[i]["ts"] = ts or time.time()

    def feed(self, data, addr=None):
        """喂一段（可能多行）文本：

        带「=」的行按名称归位（子软件模式）；
        纯逗号行按列序落成 数据1、数据2…（其他软件模式）。
        """
        if isinstance(data, (bytes, bytearray)):
            data = bytes(data).decode("utf-8", "replace")
        text = (data or "").replace("\r\n", "\n").replace("\r", "\n")
        got = False
        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue
            if "=" in line:
                k, v = line.split("=", 1)
                self.put(k, v)
                got = True
            else:
                vals = [x.strip() for x in line.split(",")]
                for i, v in enumerate(vals):
                    self.put("数据%d" % (i + 1), v)
                got = True
        with self.lock:
            if got:
                self.pkt += 1
            else:
                self.bad += 1

    def snapshot(self):
        with self.lock:
            return [dict(r) for r in self.rows], self.pkt, self.bad

    def clear(self):
        with self.lock:
            self.rows = []
            self.index = {}
            self.pkt = 0
            self.bad = 0


# ==================== 记录：勾选的项按间隔写成一张宽表 ====================
class Recorder:
    """时间 + 自定义名…… 一行一拍；换一次记录就换一个文件，表头永不打架"""

    def __init__(self):
        self.fp = None
        self.w = None
        self.cols = []
        self.path = ""
        self.rows = 0

    @property
    def on(self):
        return self.fp is not None

    def open(self, folder, cols, label_of):
        cols = [str(k) for k in (cols or [])]
        if not cols:
            raise ValueError("先勾几项要记的数据")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder,
                            "接收记录_%s.csv" % time.strftime("%Y%m%d_%H%M%S"))
        fp = open(path, "w", encoding="utf-8-sig", newline="")
        w = csv.writer(fp)
        w.writerow(["时间"] + [(label_of(k) or k) for k in cols])
        fp.flush()
        self.close()
        self.fp, self.w, self.cols, self.path, self.rows = fp, w, cols, path, 0
        return path

    def write(self, values, ts=None):
        if self.fp is None:
            return False
        line = [time.strftime("%Y-%m-%d %H:%M:%S",
                              time.localtime(ts or time.time()))]
        line += [str((values or {}).get(k, "")) for k in self.cols]
        try:
            self.w.writerow(line)
            self.fp.flush()
            self.rows += 1
            return True
        except Exception:
            return False

    def close(self):
        try:
            if self.fp is not None:
                self.fp.close()
        except Exception:
            pass
        self.fp = None
        self.w = None


# ==================== 配置 ====================
def app_dir():
    """exe 所在目录（源码跑就是 py 所在目录）"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def asset(name):
    """打包后资源在解压目录，源码跑在脚本目录"""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def cfg_path():
    d = os.path.join(app_dir(), CFG_DIR)
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return os.path.join(d, CFG_NAME)


def load_cfg():
    cfg = dict(DEFAULT_CFG, labels={}, pick=[])
    try:
        with open(cfg_path(), "r", encoding="utf-8") as fp:
            raw = json.load(fp)
        if isinstance(raw, dict):
            cfg.update({k: v for k, v in raw.items() if k in DEFAULT_CFG})
    except Exception:
        pass
    if not isinstance(cfg.get("labels"), dict):
        cfg["labels"] = {}
    if not isinstance(cfg.get("pick"), list):
        cfg["pick"] = []
    cfg["pick"] = [str(x) for x in cfg["pick"]]
    if cfg.get("theme") not in skin.MODES:
        cfg["theme"] = "light"
    return cfg


def save_cfg(cfg):
    try:
        with open(cfg_path(), "w", encoding="utf-8") as fp:
            json.dump(cfg, fp, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ==================== 界面 ====================
class RecvApp:
    def __init__(self, root):
        global P, MODE
        self.root = root
        self.cfg = load_cfg()
        MODE = self.cfg.get("theme") or "light"
        P = skin.apply(root, MODE)
        self.core = RecvCore()
        self.sock = None
        self.srv = None
        self.stop_evt = None
        self.thread = None
        self.conns = []
        self.last_from = ""
        self.rec = Recorder()
        self.rec_job = None

        root.title(APP_NAME)
        root.geometry("%dx%d" % (_dp(1060), _dp(820)))
        root.minsize(_dp(880), _dp(620))
        try:
            p = asset(ICON_NAME)
            if os.path.exists(p):
                root.iconbitmap(default=p)
        except Exception:
            pass
        self._style()
        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Control-t>", lambda _e: self._switch_theme())   # Ctrl+T 切浅色/深色
        self.root.after(200, self._drain)
        self._refresh_rows()
        self._refresh_rec_line()
        # 上次关窗时正在接收的话，开机自动接着收（这是常驻监听的小工具）
        if self.cfg.get("auto"):
            self.root.after(400, self._start)
            # 上次还开着记录的话，等自动接收起来后接着记（表里没勾项就只弹一句提示）
            if self.cfg.get("rec"):
                self.root.after(1500, self._rec_auto)

    # ---------- 样式：主题之外只补表格行高 ----------
    def _style(self):
        st = ttk.Style()
        try:
            _rh = tkfont.Font(font=SMALL).metrics("linespace") + _dp(14)
        except Exception:
            _rh = _dp(30)
        st.configure("Treeview", rowheight=_rh, borderwidth=0, font=SMALL)
        st.configure("Treeview.Heading", font=TINY, relief="flat", borderwidth=0,
                     padding=(_dp(8), _dp(8)))
        st.configure("Title.TLabel", font=TITLE_FONT, background=P["bg"],
                     foreground=P["fg"])
        st.configure("Sub.TLabel", font=SUB_FONT, background=P["bg"],
                     foreground=P["fg"])
        st.configure("Card.TFrame", background=P["bg"])

    # ---------- 布局 ----------
    def _build(self):
        page = ttk.Frame(self.root, padding=(14, 12, 14, 12))
        page.pack(fill="both", expand=True)

        # ---- 顶栏卡片：标题 / 方式端口 / 开始停止 / 状态 ----
        head = ttk.Frame(page, style="Card.TFrame")
        head.pack(side="top", fill="x", pady=(0, 10))
        r1 = ttk.Frame(head)
        r1.pack(fill="x", padx=12, pady=(10, 2))
        ttk.Label(r1, text=APP_NAME, style="Title.TLabel").pack(side="left")
        ttk.Label(r1, text="接收「多协议上位机」转发的数据",
                  style="Muted.TLabel").pack(side="left", padx=(10, 0), pady=(4, 0))
        self.theme_btn = ttk.Button(r1, text=self._theme_text(), width=8,
                                    style="Quiet.TButton", command=self._switch_theme)
        self.theme_btn.pack(side="right")

        r2 = ttk.Frame(head)
        r2.pack(fill="x", padx=12, pady=(6, 2))
        ttk.Label(r2, text="方式", style="Muted.TLabel").pack(side="left")
        _p0 = "TCP 服务端" if str(self.cfg.get("proto") or "").startswith("TCP") \
            else "UDP"
        self.proto_var = tk.StringVar(value=_p0)
        self.proto_box = ttk.Combobox(r2, textvariable=self.proto_var, width=11,
                                      state="readonly", values=("UDP", "TCP 服务端"),
                                      font=SMALL)
        self.proto_box.pack(side="left", padx=(8, 18))
        ttk.Label(r2, text="端口", style="Muted.TLabel").pack(side="left")
        self.port_var = tk.StringVar(value=str(self.cfg.get("port") or "6100"))
        ttk.Entry(r2, textvariable=self.port_var, width=9,
                  font=MONO).pack(side="left", padx=(8, 18))
        self.start_btn = ttk.Button(r2, text="开始接收", width=10,
                                    style="Primary.TButton", command=self._start)
        self.start_btn.pack(side="left")
        ttk.Button(r2, text="停止", width=7,
                   command=self._stop).pack(side="left", padx=(8, 0))

        r3 = ttk.Frame(head)
        r3.pack(fill="x", padx=12, pady=(4, 10))
        self.state_lbl = ttk.Label(r3, text="未开始", font=SMALL, anchor="w",
                                   foreground=P["muted"], background=P["bg"])
        self.state_lbl.pack(side="left")

        # ---- 底部记录条（先占住，窗口矮也挤不掉）----
        foot = ttk.Frame(page, style="Card.TFrame")
        foot.pack(side="bottom", fill="x", pady=(10, 0))
        f1 = ttk.Frame(foot)
        f1.pack(fill="x", padx=12, pady=(10, 4))
        self.rec_var = tk.BooleanVar(value=bool(self.cfg.get("rec")))
        self.rec_ck = ttk.Checkbutton(f1, text="   记录到 CSV", variable=self.rec_var,
                                      style="Switch.TCheckbutton",
                                      command=self._rec_toggle)
        self.rec_ck.pack(side="left")
        ttk.Label(f1, text="间隔", style="Muted.TLabel").pack(side="left", padx=(18, 0))
        self.ms_var = tk.StringVar(value=str(self.cfg.get("rec_ms") or "1000"))
        ttk.Entry(f1, textvariable=self.ms_var, width=8,
                  font=MONO).pack(side="left", padx=(8, 4))
        ttk.Label(f1, text="ms", style="Muted.TLabel").pack(side="left")
        ttk.Button(f1, text="选目录", width=8,
                   command=self._pick_dir).pack(side="right")
        ttk.Button(f1, text="打开目录", width=9,
                   command=self._open_dir).pack(side="right", padx=(0, 8))
        self.rec_lbl = ttk.Label(foot, text="", font=TINY, anchor="w",
                                 foreground=P["muted"], background=P["bg"],
                                 justify="left")
        self.rec_lbl.pack(fill="x", padx=12, pady=(0, 10))
        foot.bind("<Configure>",
                  lambda e: self.rec_lbl.configure(wraplength=max(220, e.width - 24)))

        # ---- 中间表格卡片 ----
        mid = ttk.Frame(page, style="Card.TFrame")
        mid.pack(fill="both", expand=True)
        bar = ttk.Frame(mid)
        bar.pack(fill="x", padx=12, pady=(10, 6))
        ttk.Label(bar, text="收到的数据", style="Sub.TLabel").pack(side="left")
        self.cnt_lbl = ttk.Label(bar, text="", style="Muted.TLabel")
        self.cnt_lbl.pack(side="left", padx=(12, 0))
        ttk.Button(bar, text="清空", width=7,
                   command=self._clear).pack(side="right")
        ttk.Button(bar, text="全选记录", width=10,
                   command=lambda: self._pick_all(True)).pack(side="right", padx=(0, 8))
        ttk.Button(bar, text="全不选", width=8,
                   command=lambda: self._pick_all(False)).pack(side="right", padx=(0, 8))

        holder = ttk.Frame(mid)
        # 提示行先 pack 到底部：holder 是 expand 的，先 pack 会把提示挤成 0 高
        tip = ttk.Label(mid, text="点「记录」列勾上要记的项 ｜ 双击「名称」改名字",
                        style="Muted.TLabel")
        tip.pack(side="bottom", fill="x", padx=12, pady=(4, 10))
        holder.pack(fill="both", expand=True, padx=12, pady=(0, 2))
        cols = ("pick", "key", "val", "ts")
        tree = ttk.Treeview(holder, columns=cols, show="headings", height=9,
                            selectmode="browse")
        for cid, txt, wd, anc, stretch in (("pick", "记录", 64, "center", False),
                                           ("key", "名称", 320, "w", True),
                                           ("val", "值", 210, "center", True),
                                           ("ts", "更新时间", 130, "center", False)):
            tree.heading(cid, text=txt, anchor=anc)
            tree.column(cid, width=wd, anchor=anc, stretch=stretch)
        sb = ttk.Scrollbar(holder, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        tree.tag_configure("odd", background=P["zebra"])
        tree.bind("<Button-1>", self._click)
        tree.bind("<Double-1>", self._dbl)
        tree.bind("<Configure>", self._fit_cols)
        self.tree = tree

    def _theme_text(self):
        return "深色" if MODE == "light" else "浅色"

    def _switch_theme(self):
        """切浅色 / 深色：存配置 + 存当前接收状态，然后重启自己（主题只能建窗时定）"""
        new = "dark" if MODE == "light" else "light"
        self.cfg["theme"] = new
        self.cfg["proto"] = "TCP" if self.proto_var.get().startswith("TCP") else "UDP"
        self.cfg["port"] = (self.port_var.get() or "").strip()
        self.cfg["rec"] = bool(self.rec_var.get())
        self.cfg["rec_ms"] = (self.ms_var.get() or "1000").strip()
        self.cfg["auto"] = self._running()
        save_cfg(self.cfg)
        self._rec_close()
        self._stop(keep_auto=True)
        skin.relaunch(self.root)

    def _col_w(self, px):
        """tree.column 的 width 会被 DPI 补丁再乘一次缩放，这里先除回去（本函数的宽度已是真实像素）"""
        try:
            return max(1, int(round(px / (UI_SCALE if UI_SCALE > 1.01 else 1.0))))
        except Exception:
            return px

    def _fit_cols(self, ev=None):
        """列宽跟着字号走，名称列吃掉剩下的宽度（值列居中，别把数字挤到边上）"""
        try:
            f = tkfont.Font(font=SMALL)
        except Exception:
            return
        w = (ev.width if ev is not None else self.tree.winfo_width()) - 4
        if w < 200:
            return
        pick = max(f.measure("记录") + 30, 60)
        ts = max(f.measure("00:00:00") + 34, 110)
        val = max(f.measure("000000.000") + 56, 176)
        key = max(200, w - pick - ts - val)
        for cid, cw in (("pick", pick), ("key", key), ("val", val), ("ts", ts)):
            try:
                self.tree.column(cid, width=self._col_w(cw))
            except Exception:
                pass

    # ---------- 深色标题栏（只有深色主题才刷） ----------
    def _dark_title(self, win=None):
        """把系统标题栏也刷成深色（Windows 10/11），跟主软件一个观感"""
        if os.name != "nt" or not P.get("title_bar"):
            return
        win = win or self.root

        def _wrap(hx):
            hx = hx.lstrip("#")
            r, g, b = int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
            return ctypes.c_uint(r | (g << 8) | (b << 16))     # COLORREF = 0x00BBGGRR

        try:
            win.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) \
                or win.winfo_id()
            one = ctypes.c_int(1)
            for attr in (20, 19):
                try:
                    if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                            hwnd, attr, ctypes.byref(one), ctypes.sizeof(one)) == 0:
                        break
                except Exception:
                    break
            for attr, col in ((35, P["bg"]), (36, P["fg"]), (34, P["border"])):
                try:
                    c = _wrap(col)
                    ctypes.windll.dwmapi.DwmSetWindowAttribute(
                        hwnd, attr, ctypes.byref(c), ctypes.sizeof(c))
                except Exception:
                    pass
        except Exception:
            pass

    # ---------- 收：UDP / TCP 服务端 ----------
    def _start(self):
        if self._running():
            return
        port = (self.port_var.get() or "").strip()
        if not port.isdigit() or not (0 < int(port) < 65536):
            self._warn("端口要填 1~65535（现在是「%s」）" % port)
            return
        proto = "TCP" if self.proto_var.get().startswith("TCP") else "UDP"
        self.cfg["proto"] = proto
        self.cfg["port"] = port
        save_cfg(self.cfg)
        self.stop_evt = threading.Event()
        try:
            if proto == "TCP":
                self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.srv.bind(("0.0.0.0", int(port)))
                self.srv.listen(8)
                self.srv.settimeout(0.5)
            else:
                self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.sock.bind(("0.0.0.0", int(port)))
                self.sock.settimeout(0.5)
        except Exception as e:
            self._close_socks()
            self._warn("端口 %s 打不开：%s\n（被占用就换一个）" % (port, e))
            return
        self.thread = threading.Thread(target=self._loop, args=(proto,),
                                       daemon=True)
        self.thread.start()
        self.cfg["auto"] = True            # 关窗后下次开机自动接着收
        save_cfg(self.cfg)
        self.state_lbl.configure(text="接收中 · %s %s" % (proto, port),
                                 foreground=P["ok"])
        self.start_btn.configure(state="disabled")

    def _running(self):
        return bool(self.thread and self.thread.is_alive())

    def _loop(self, proto):
        if proto == "TCP":
            self._tcp_loop()
        else:
            self._udp_loop()

    def _udp_loop(self):
        stop = self.stop_evt
        while stop is not None and not stop.is_set() and self.sock is not None:
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except Exception:
                break
            self.last_from = "%s:%s" % (addr[0], addr[1])
            self.core.feed(data, addr)
        self._close_socks()

    def _tcp_loop(self):
        stop = self.stop_evt
        while stop is not None and not stop.is_set() and self.srv is not None:
            try:
                conn, addr = self.srv.accept()
            except socket.timeout:
                continue
            except Exception:
                break
            conn.settimeout(0.5)
            th = threading.Thread(target=self._conn_loop, args=(conn, addr),
                                  daemon=True)
            th.start()
            self.conns.append(th)
        self._close_socks()

    def _conn_loop(self, conn, addr):
        stop = self.stop_evt
        buf = b""
        self.last_from = "%s:%s" % (addr[0], addr[1])
        while stop is not None and not stop.is_set():
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                continue
            except Exception:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                self.core.feed(line)
        try:
            conn.close()
        except Exception:
            pass

    def _stop(self, keep_auto=False):
        if self.stop_evt is not None:
            self.stop_evt.set()
        self._close_socks()
        th = self.thread
        if th and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.5)
        self.thread = None
        try:
            self.state_lbl.configure(text="已停止", foreground=P["muted"])
            self.start_btn.configure(state="normal")
        except Exception:
            pass
        if not keep_auto:
            self.cfg["auto"] = False
            save_cfg(self.cfg)

    def _close_socks(self):
        for s in (self.sock, self.srv):
            try:
                if s is not None:
                    s.close()
            except Exception:
                pass
        self.sock = None
        self.srv = None

    # ---------- 表格：刷 / 勾 / 改名 ----------
    def _row_label(self, key):
        return (self.cfg.get("labels") or {}).get(key) or ""

    def _refresh_rows(self):
        rows, pkt, bad = self.core.snapshot()
        have = set(self.tree.get_children())
        want = set()
        for i, r in enumerate(rows):
            key = r["key"]
            iid = "k" + str(i)
            want.add(iid)
            lab = self._row_label(key)
            picked = key in (self.cfg.get("pick") or [])
            ts = time.strftime("%H:%M:%S", time.localtime(r["ts"] or time.time()))
            vals = ("☑" if picked else "☐", lab or key, r["val"], ts)
            if self.tree.exists(iid):
                self.tree.item(iid, values=vals)
            else:
                self.tree.insert("", "end", iid=iid, values=vals,
                                 tags=("odd",) if i % 2 else ())
        for iid in have - want:
            try:
                self.tree.delete(iid)
            except Exception:
                pass
        # 名字变了（新来的项 / 改过名）就按新字号重算一次列宽
        sig = tuple((r["key"], self._row_label(r["key"])) for r in rows)
        if sig != getattr(self, "_name_sig", None):
            self._name_sig = sig
            self._fit_cols()
        self.cnt_lbl.configure(
            text="%d 项 · 收到 %d 包%s" % (len(rows), pkt,
                                        (" · 丢弃 %d" % bad) if bad else ""))
        if self._running():
            self.state_lbl.configure(
                text="接收中 · %s %s%s" % (
                    self.cfg.get("proto"), self.port_var.get(),
                    (" ｜ 来自 " + self.last_from) if self.last_from else ""),
                foreground=P["ok"])

    def _drain(self):
        try:
            self._refresh_rows()
        except Exception:
            pass
        self.root.after(250, self._drain)

    def _row_key(self, iid):
        rows, _p, _b = self.core.snapshot()
        try:
            idx = int(str(iid)[1:])
        except Exception:
            return None
        return rows[idx]["key"] if 0 <= idx < len(rows) else None

    def _click(self, event):
        if self.tree.identify_column(event.x) != "#1":
            return
        iid = self.tree.identify_row(event.y)
        key = self._row_key(iid) if iid else None
        if not key:
            return
        picks = list(self.cfg.get("pick") or [])
        if key in picks:
            picks.remove(key)
        else:
            picks.append(key)
        self.cfg["pick"] = picks
        save_cfg(self.cfg)
        self._refresh_rows()

    def _pick_all(self, on):
        rows, _p, _b = self.core.snapshot()
        self.cfg["pick"] = [r["key"] for r in rows] if on else []
        save_cfg(self.cfg)
        self._refresh_rows()

    def _dbl(self, event):
        """双击「名称」列 → 弹窗改名（回车保存，Esc 取消）"""
        if self.tree.identify_column(event.x) != "#2":
            return
        iid = self.tree.identify_row(event.y)
        key = self._row_key(iid) if iid else None
        if key:
            self._rename_win(key)

    def _rename_win(self, key):
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title("改名称")
        win.configure(bg=P["bg"])
        win.transient(self.root)
        win.resizable(False, False)

        # 底部按钮先占住，窗口再矮也不会被挤出画面
        foot = ttk.Frame(win)
        foot.pack(side="bottom", fill="x", padx=16, pady=(0, 14))
        frow = ttk.Frame(foot)
        frow.pack(fill="x")
        ok = ttk.Button(frow, text="保存", width=8, style="Primary.TButton")
        ok.pack(side="right")
        ttk.Button(frow, text="取消", width=8,
                   command=win.destroy).pack(side="right", padx=(0, 8))

        box = ttk.Frame(win)
        box.pack(side="top", fill="both", expand=True, padx=16, pady=(16, 10))
        ttk.Label(box, text="收到的是「%s」" % key,
                  style="Muted.TLabel").pack(fill="x", pady=(0, 2))
        ttk.Label(box, text="改成什么名字？（清空＝恢复原名）",
                  font=SMALL).pack(fill="x", pady=(2, 8))
        var = tk.StringVar(value=self._row_label(key) or key)
        ent = ttk.Entry(box, textvariable=var, font=SMALL)
        ent.pack(fill="x")

        def _save(*_a):
            txt = (var.get() or "").strip()
            labels = dict(self.cfg.get("labels") or {})
            if txt and txt != key:
                labels[key] = txt
            else:
                labels.pop(key, None)          # 跟原名一样 / 清空 → 不留映射
            self.cfg["labels"] = labels
            save_cfg(self.cfg)
            self._refresh_rows()
            self._refresh_rec_line()
            win.destroy()

        ok.configure(command=_save)
        win.bind("<Return>", _save)
        win.bind("<Escape>", lambda e: win.destroy())
        win.protocol("WM_DELETE_WINDOW", win.destroy)

        self._place_over(win, self.root, 520, 240)
        self._top_show(win)
        try:
            self._dark_title(win)
        except Exception:
            pass
        ent.focus_set()
        ent.select_range(0, "end")

    def _place_over(self, win, parent, w, h):
        """摆在主窗中间，别跑到屏幕角落"""
        try:
            parent.update_idletasks()
            x = parent.winfo_rootx() + max(0, (parent.winfo_width() - w) // 2)
            y = parent.winfo_rooty() + max(0, (parent.winfo_height() - h) // 3)
            win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            win.geometry("%dx%d" % (w, h))

    def _top_show(self, win):
        """弹窗统一「先藏后显」：不闪白、不闪一下就没"""
        try:
            win.deiconify()
            win.lift()
            win.focus_force()
            win.grab_set()
        except Exception:
            pass

    def _clear(self):
        self.core.clear()
        self.tree.delete(*self.tree.get_children())
        self._refresh_rows()

    # ---------- 记录 ----------
    def _rec_dir(self):
        d = (self.cfg.get("rec_dir") or "").strip()
        if not d:
            d = os.path.join(app_dir(), REC_DIR)
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass
        return d

    def _refresh_rec_line(self):
        if self.rec_var.get() and self.rec.on:
            self.rec_lbl.configure(
                text="记录中 · 已写 %d 行 · %s（点「打开目录」看文件）"
                     % (self.rec.rows, os.path.basename(self.rec.path)),
                foreground=P["ok"])
        else:
            d = self._rec_dir()
            if len(d) > 52:                      # 路径太长会把底部条撑成两行
                d = d[:3] + "…" + d[-46:]
            self.rec_lbl.configure(text="记录目录：" + d, foreground=P["muted"])

    def _rec_toggle(self):
        if self.rec_var.get():
            self._rec_open()
        else:
            self._rec_close()
        self.cfg["rec"] = bool(self.rec_var.get())
        self.cfg["rec_ms"] = (self.ms_var.get() or "1000").strip()
        save_cfg(self.cfg)
        self._refresh_rec_line()

    def _rec_auto(self, tries=0):
        """开机自动开始接收后，把上次开着的记录也接上（等第一包到了再开，最多等 12 秒）"""
        if not self.rec_var.get() or self.rec.on:
            return
        if self._rec_cols():
            self._rec_open(silent=True)
            self._refresh_rec_line()
            return
        if tries < 15:
            self.root.after(800, lambda: self._rec_auto(tries + 1))

    def _rec_cols(self):
        rows, _p, _b = self.core.snapshot()
        picks = set(self.cfg.get("pick") or [])
        return [r["key"] for r in rows if r["key"] in picks]

    def _rec_open(self, silent=False):
        cols = self._rec_cols()
        if not cols:
            self.rec_var.set(False)
            if not silent:
                self._warn("先在表的「记录」列勾几项要记的数据")
            return
        try:
            self.rec.open(self._rec_dir(), cols, self._row_label)
        except Exception as e:
            self.rec_var.set(False)
            if not silent:
                self._warn("记录文件建不出来：%s" % e)
            return
        self._rec_tick()

    def _rec_ms(self):
        try:
            ms = int((self.ms_var.get() or "1000").strip())
        except Exception:
            ms = 1000
        return max(100, min(3600000, ms))

    def _rec_tick(self):
        self.rec_job = None
        if not self.rec_var.get() or not self.rec.on:
            return
        rows, _p, _b = self.core.snapshot()
        self.rec.write(dict((r["key"], r["val"]) for r in rows))
        self._refresh_rec_line()
        self.rec_job = self.root.after(self._rec_ms(), self._rec_tick)

    def _rec_close(self):
        if self.rec_job:
            try:
                self.root.after_cancel(self.rec_job)
            except Exception:
                pass
            self.rec_job = None
        self.rec.close()

    def _pick_dir(self):
        d = filedialog.askdirectory(initialdir=self._rec_dir(), parent=self.root,
                                    title="选记录目录")
        if not d:
            return
        self.cfg["rec_dir"] = d
        save_cfg(self.cfg)
        self._refresh_rec_line()

    def _open_dir(self):
        d = self._rec_dir()
        try:
            os.startfile(d)          # 只在 Windows 上跑
        except Exception:
            self._warn("打不开目录：%s" % d)

    # ---------- 小提示 ----------
    def _warn(self, text):
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title(APP_NAME)
        win.configure(bg=P["bg"])
        win.resizable(False, False)
        ttk.Label(win, text=text, font=UI_FONT, justify="left",
                  wraplength=380).pack(padx=20, pady=(18, 10), anchor="w")
        row = ttk.Frame(win)
        row.pack(fill="x", padx=20, pady=(0, 14))
        ttk.Button(row, text="知道了", width=8, style="Primary.TButton",
                   command=win.destroy).pack(side="right")
        win.bind("<Return>", lambda e: win.destroy())
        win.bind("<Escape>", lambda e: win.destroy())
        win.update_idletasks()
        w = max(340, win.winfo_reqwidth())
        h = win.winfo_reqheight()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - w) // 2)
        y = self.root.winfo_rooty() + max(60, (self.root.winfo_height() - h) // 2)
        win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        win.deiconify()
        win.lift()
        try:
            win.grab_set()
            win.focus_force()
        except Exception:
            pass
        try:
            self._dark_title(win)
        except Exception:
            pass

    # ---------- 关 ----------
    def _on_close(self):
        self.cfg["proto"] = "TCP" if self.proto_var.get().startswith("TCP") else "UDP"
        self.cfg["port"] = (self.port_var.get() or "").strip()
        self.cfg["rec"] = bool(self.rec_var.get())
        self.cfg["rec_ms"] = (self.ms_var.get() or "1000").strip()
        self.cfg["auto"] = self._running()      # 下次开机接着收
        save_cfg(self.cfg)
        self._rec_close()
        self._stop(keep_auto=True)
        self.root.destroy()


def main():
    ui.enable_dpi_awareness()          # 高分屏别让系统拉伸，字会发虚
    root = tk.Tk()
    app = RecvApp(root)
    try:
        app._dark_title()
    except Exception:
        pass
    if "--selftest" in sys.argv[1:]:
        root.after(600, root.destroy)
    root.mainloop()


if __name__ == "__main__":
    main()
