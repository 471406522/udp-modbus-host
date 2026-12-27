# -*- coding: utf-8 -*-
"""两个软件共用的换肤（tkwebui Web 风格主题 + 浅色/深色两套调色板）

必须在 import tkinter 之前 import 本模块（tkwebui 要先于 tkinter 加载）。

配色切换靠重启：窗口建好后再换主题，tkwebui 的元素已经注册过，重建会冲突，
所以切主题 = 存配置 → 用同一个命令重新拉起自己。
"""

import os
import subprocess
import sys

import tkwebui as ui

# 两套调色板，键跟 tkwebui.PALETTE 对齐；多出来的键给软件自己画的控件用
LIGHT = {
    "bg": "#FFFFFF",
    "sidebar": "#F5F5F7",
    "fg": "#16181D",
    "muted": "#697180",
    "border": "#E1E2E8",
    "hover": "#F1F1F4",
    "active": "#E5E5EB",
    "accent": "#087DFF",
    "accent_hover": "#066BDB",
    "blue": "#087DFF",
    "selected": "#EAF3FF",
    "disabled": "#B5BAC4",
    # 软件自用
    "panel": "#F7F8FA",       # 卡片/顶栏底
    "panel2": "#EEF0F4",      # 输入框/次级块
    "card": "#FFFFFF",        # 仪表卡片（比底色亮一档，Web 里就是白卡）
    "track": "#E7E9EF",       # 表盘底轨/进度槽
    "zebra": "#F7F8FA",       # 表格斑马行
    "row_sel": "#E6F0FF",
    "ok": "#12A150",          # 接收中/记录中
    "warn": "#D97706",
    "err": "#DC2626",
    "axis": "#8A93A2",
    "grid": "#EDEFF3",
    "title_bar": False,       # 系统标题栏是否刷深色
}

DARK = {
    "bg": "#16181D",
    "sidebar": "#1E2128",
    "fg": "#E6E8EE",
    "muted": "#9AA3B2",
    "border": "#2C313B",
    "hover": "#23272F",
    "active": "#2C313B",
    "accent": "#3B82F6",
    "accent_hover": "#2F6FE0",
    "blue": "#5B9DFF",
    "selected": "#24324A",
    "disabled": "#565D69",
    "panel": "#1C1F26",
    "panel2": "#242830",
    "card": "#21252D",
    "track": "#2A2F39",
    "zebra": "#1B1E25",
    "row_sel": "#26374F",
    "ok": "#3DD68C",
    "warn": "#F0A04B",
    "err": "#F4696B",
    "axis": "#6D7686",
    "grid": "#262B34",
    "title_bar": True,
}

MODES = ("light", "dark")
CN = {"light": "浅色", "dark": "深色"}


def palette(mode):
    return dict(DARK if str(mode).lower().startswith("d") else LIGHT)


def app_dir():
    """exe 所在目录（源码跑就是 py 所在目录）"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(sys.argv[0] or __file__))


def theme_path(folder="config", name="界面主题.json"):
    d = os.path.join(app_dir(), folder)
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return os.path.join(d, name)


def load_mode(path=None, default="light"):
    path = path or theme_path()
    try:
        import json
        with open(path, "r", encoding="utf-8") as fp:
            raw = json.load(fp)
        mode = str((raw or {}).get("theme") or "").strip().lower()
        if mode in MODES:
            return mode
    except Exception:
        pass
    return default


def save_mode(mode, path=None):
    path = path or theme_path()
    try:
        import json
        with open(path, "w", encoding="utf-8") as fp:
            json.dump({"theme": mode}, fp, ensure_ascii=False, indent=2)
    except Exception:
        pass


def apply(root, mode="light"):
    """把调色板塞给 tkwebui 再上主题；返回当前调色板"""
    p = palette(mode)
    ui.PALETTE.update({k: v for k, v in p.items()
                       if k in ("bg", "sidebar", "fg", "muted", "border", "hover",
                                "active", "accent", "accent_hover", "blue",
                                "selected", "disabled")})
    try:
        ui.apply_theme(root)
    except Exception:
        pass
    # 输入框里全选时不要出现系统那块惨白的高亮，用调色板的浅选中色
    try:
        from tkinter import ttk
        st = ttk.Style(root)
        for name in ("TEntry", "TSpinbox", "TCombobox"):
            st.configure(name, selectbackground=p["selected"],
                         selectforeground=p["fg"])
    except Exception:
        pass
    try:
        root.configure(background=p["bg"])
    except Exception:
        pass
    return p


def launch_args():
    """重新拉起自己用的命令行"""
    if getattr(sys, "frozen", False):
        return [sys.executable] + sys.argv[1:]
    return [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:]


def clean_env():
    """去掉 PyInstaller 塞进来的运行期环境变量，再拿去起子进程。

    单文件 exe 解包后会给自己设 _PYI_APPLICATION_HOME_DIR / _PYI_ARCHIVE_FILE /
    _PYI_PARENT_PROCESS_LEVEL 这些变量；子进程继承到就会被当成「父进程的下一层」，
    不去解包、直接按继承来的临时目录找模块，结果启动即崩
    （典型报错：Failed to execute script 'pyi_rth_inspect' … No module named 'enum'）。
    所以重新拉起自己之前必须把这些变量清干净。
    """
    env = dict(os.environ)
    for k in list(env):
        if k.startswith("_PYI") or k in ("_MEIPASS", "_MEIPASS2", "_PYI_APPLICATION_HOME_DIR"):
            env.pop(k, None)
    return env


def relaunch(root, delay_ms=120):
    """稍等再拉起新实例，让老窗口先关干净（端口、文件锁都放开）"""
    args = launch_args()
    try:
        kw = {"env": clean_env()}
        if os.name == "nt":
            kw["creationflags"] = 0x00000008       # DETACHED_PROCESS
        # 工作目录也钉在 exe / 源码所在目录，配置和记录才不会跑到别处
        subprocess.Popen(args, close_fds=True, cwd=app_dir(), **kw)
    except Exception:
        try:
            subprocess.Popen(args, close_fds=True, **kw)
        except Exception:
            pass
    try:
        root.after(delay_ms, root.destroy)
    except Exception:
        pass