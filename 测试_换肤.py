# -*- coding: utf-8 -*-
"""换肤相关的最小专项测试（只测本次改动：调色板读写 + 两个软件的主题切换）

运行：python 测试_换肤.py
"""
import ctypes
import json
import os
import sys
import tkinter as tk

ctypes.windll.shcore.SetProcessDpiAwareness(2)
# 测试按 1× 设计稿跑（布局断言都是设计像素写的），2× 的真实观感用截图验
os.environ["UH_NO_DPI"] = "1"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import ui_theme as skin          # noqa: E402
import 数据接收端 as rx          # noqa: E402
import udp_host as uh            # noqa: E402

OK, BAD = [], []


def case(name, fn):
    try:
        fn()
        OK.append(name)
        print("PASS ", name)
    except Exception as e:
        BAD.append((name, e))
        print("FAIL ", name, "->", e.__class__.__name__, e)


# ---------- 调色板本身 ----------
def t_palette_keys():
    keys = ("bg", "fg", "muted", "border", "accent", "panel", "zebra", "ok")
    for mode in ("light", "dark"):
        p = skin.palette(mode)
        for k in keys:
            assert k in p and str(p[k]).startswith("#"), (mode, k)
        assert p["bg"] != skin.palette("dark" if mode == "light" else "light")["bg"]


def t_theme_file_roundtrip():
    p = os.path.join(HERE, "_t_theme.json")
    skin.save_mode("dark", p)
    assert skin.load_mode(p) == "dark"
    skin.save_mode("light", p)
    assert skin.load_mode(p) == "light"
    os.remove(p)
    assert skin.load_mode(p, "dark") == "dark"      # 文件没了用默认值


def t_unknown_mode_falls_back():
    p = os.path.join(HERE, "_t_theme2.json")
    with open(p, "w", encoding="utf-8") as fp:
        json.dump({"theme": "紫色"}, fp, ensure_ascii=False)
    assert skin.load_mode(p, "light") == "light"
    os.remove(p)


# ---------- 接收端：切主题 = 存配置 + 重启 ----------
def t_rx_switch():
    cfg_file = rx.cfg_path()
    bak = cfg_file + ".t"
    if os.path.exists(cfg_file):
        with open(cfg_file, "rb") as a, open(bak, "wb") as b:
            b.write(a.read())
    calls = []
    old = skin.relaunch
    skin.relaunch = lambda root, delay_ms=0: calls.append(delay_ms)
    root = tk.Tk()
    try:
        app = rx.RecvApp(root)
        before = rx.MODE
        app.cfg["theme"] = before
        app._switch_theme()
        cfg = rx.load_cfg()
        assert cfg["theme"] == ("dark" if before == "light" else "light"), cfg["theme"]
        assert calls, "没触发重启"
        assert app.cfg["auto"] is False or app._running() is False
    finally:
        skin.relaunch = old
        try:
            root.destroy()
        except Exception:
            pass
        if os.path.exists(bak):
            with open(bak, "rb") as a, open(cfg_file, "wb") as b:
                b.write(a.read())
            os.remove(bak)


# ---------- 主软件：切主题 = 存主题文件 + 放锁 + 重启 ----------
def t_main_switch():
    theme_file = uh.THEME_FILE
    bak = theme_file + ".t"
    if os.path.exists(theme_file):
        with open(theme_file, "rb") as a, open(bak, "wb") as b:
            b.write(a.read())
    calls = []
    old = skin.relaunch
    skin.relaunch = lambda root, delay_ms=0: calls.append(delay_ms)
    try:
        app = uh.App()
    except Exception as e:
        print("起主窗口失败：", e)
        raise
    try:
        before = uh.THEME_MODE
        app._switch_theme()
        assert skin.load_mode(theme_file) == ("dark" if before == "light" else "light")
        assert calls, "没触发重启"
        assert app._closing is True
        assert uh.App._inst_lock is None, "运行锁没放开，重启后的自己会被当成第二个实例"
    finally:
        skin.relaunch = old
        try:
            app.root.destroy()
        except Exception:
            pass
        if os.path.exists(bak):
            with open(bak, "rb") as a, open(theme_file, "wb") as b:
                b.write(a.read())
            os.remove(bak)


for n, f in (("调色板键齐全（浅/深不同）", t_palette_keys),
             ("主题文件读写 / 缺失用默认", t_theme_file_roundtrip),
             ("主题值非法时回默认", t_unknown_mode_falls_back),
             ("接收端切主题：存配置 + 重启", t_rx_switch),
             ("主软件切主题：存文件 + 放锁 + 重启", t_main_switch)):
    case(n, f)

print("---- %d/%d 通过 ----" % (len(OK), len(OK) + len(BAD)))
sys.exit(0 if not BAD else 1)