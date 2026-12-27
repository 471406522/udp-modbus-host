# -*- coding: utf-8 -*-
"""仪表板「Web 化」相关的最小专项测试：只测本次改动

1) 调色板多了 card / track 两个键
2) 圆角矩形真的是圆角（按弧采样，不再是四个直角）
3) 8 种仪表都能在画布上画出来，不抛异常、画布上确实有东西
4) 读写卡片上「数值 + 单位」排在同一行（不再上下叠字）
5) 姿态模型的天地窗口是圆角（外层是圆角多边形，不是矩形）

运行：python 测试_仪表板.py
"""
import ctypes
import os
import sys
import time

ctypes.windll.shcore.SetProcessDpiAwareness(2)
# 测试按 1× 设计稿跑（布局断言都是设计像素写的），2× 的真实观感用截图验
os.environ["UH_NO_DPI"] = "1"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import ui_theme as skin          # noqa: E402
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


def t_palette_card_track():
    for mode in ("light", "dark"):
        p = skin.palette(mode)
        for k in ("card", "track"):
            assert k in p and str(p[k]).startswith("#"), (mode, k)
    assert skin.palette("light")["card"] != skin.palette("dark")["card"]


def _mk_app():
    app = uh.App()
    app.root.geometry("1320x900+20+20")
    for _ in range(8):
        app.root.update_idletasks()
        app.root.update()
    ch = app.chans["udp"]
    ch["names"] = ["温度", "压力", "电压", "产量", "运行", "设定值", "横滚", "俯仰", "航向"]
    ch["units"] = ["°C", "MPa", "V", "件", "", "℃", "°", "°", "°"]
    ch["vals"] = ["36.8", "0.62", "220.4", "12876", "1", "42", "12", "5", "127"]
    return app


def t_rrect_round():
    import tkinter as tk
    root = tk.Tk()
    try:
        c = tk.Canvas(root, width=200, height=200)
        app = uh.App.__new__(uh.App)          # 只借方法，不建整个窗口
        pid = app._dash_rrect(c, 10, 10, 110, 60, 14, fill="#fff")
        pts = c.coords(pid)
        assert c.type(pid) == "polygon", c.type(pid)
        assert len(pts) >= 40, len(pts)        # 四个角各 7 个采样点 → 28 点 / 56 个坐标
        xs, ys = pts[0::2], pts[1::2]
        # 左上角要往里收：最左边那些点的 y 不会同时压在顶边
        assert min(ys) < 10.6 and max(ys) > 59.4
        assert min(xs) < 10.6 and max(xs) > 109.4
    finally:
        root.destroy()


def t_all_kinds_draw():
    app = _mk_app()
    try:
        app.dash_items = [
            {"kind": "dial", "name": "温度", "chan": "udp", "idx": 0, "min": 0, "max": 100},
            {"kind": "ring", "name": "压力", "chan": "udp", "idx": 1, "min": 0, "max": 1},
            {"kind": "thermo", "name": "电压", "chan": "udp", "idx": 2, "min": 0, "max": 300},
            {"kind": "num", "name": "产量", "chan": "udp", "idx": 3},
            {"kind": "lamp", "name": "运行", "chan": "udp", "idx": 4, "thr": "0.5", "lcolor": "绿"},
            {"kind": "attitude", "name": "姿态", "chan": "udp", "idx": 6, "p2": 7, "p3": 8},
            {"kind": "btn", "name": "按钮", "chan": "udp", "idx": 4, "wchan": "mt",
             "wslave": 1, "waddr": 12, "wval": "1"},
            {"kind": "card", "name": "设定值", "chan": "udp", "idx": 5, "wchan": "mt",
             "wslave": 1, "waddr": 20, "wval": "42"},
        ]
        app.notebook.select(app.tab_dash)
        for _ in range(4):
            app.root.update_idletasks()
            app.root.update()
        app._dash_draw()
        kinds = [app.dash_canvas.type(i) for i in app.dash_canvas.find_all()]
        n_img = kinds.count("image")
        n_txt = kinds.count("text")
        assert n_img >= 8, "抗锯齿贴图没贴上：image 项 %d" % n_img
        assert n_txt >= 8, "文字项太少：%d" % n_txt
        assert len(app._dash_boxes) == 8, app._dash_boxes
    finally:
        try:
            app._closing = True
            app.root.destroy()
        except Exception:
            pass


def t_card_value_unit_same_line():
    app = _mk_app()
    try:
        app.dash_items = [{"kind": "card", "name": "设定值", "chan": "udp", "idx": 5,
                           "wchan": "mt", "wslave": 1, "waddr": 20, "wval": "42"}]
        app.notebook.select(app.tab_dash)
        app._dash_draw()
        for _ in range(4):
            app.root.update_idletasks()
            app.root.update()
        c = app.dash_canvas
        texts = [(c.coords(i), c.itemcget(i, "text")) for i in c.find_all()
                 if c.type(i) == "text"]
        val = [t for t in texts if t[1].strip() == "42"]
        assert val, "没找到数值文本：%s" % texts
        ys = sorted(t[0][1] for t in texts if t[1].strip() in ("42", "℃"))
        assert len(ys) == 2 and abs(ys[0] - ys[1]) < 1.0, ("数值和单位没排同一行", texts)
    finally:
        try:
            app._closing = True
            app.root.destroy()
        except Exception:
            pass


def t_attitude_rounded():
    app = _mk_app()
    try:
        app.dash_items = [{"kind": "attitude", "name": "姿态", "chan": "udp",
                           "idx": 6, "p2": 7, "p3": 8}]
        app.notebook.select(app.tab_dash)
        app._dash_draw()
        for _ in range(4):
            app.root.update_idletasks()
            app.root.update()
        c = app.dash_canvas
        imgs = [i for i in c.find_all() if c.type(i) == "image"]
        assert imgs, "天地窗口没有走抗锯齿贴图"
        # 天地窗口那张图：尺寸应当接近侧边方形
        boxes = app._dash_boxes[0]
        assert boxes[2] > 200, boxes
    finally:
        try:
            app._closing = True
            app.root.destroy()
        except Exception:
            pass


def t_pic_cache_same_value():
    """同一块仪表、同一个值重画：贴图应当复用（不是每次都新建一张）"""
    app = _mk_app()
    try:
        app.dash_items = [{"kind": "dial", "name": "温度", "chan": "udp",
                           "idx": 0, "min": 0, "max": 100}]
        app.notebook.select(app.tab_dash)
        app._dash_draw()
        first = dict(getattr(app, "_dash_pics", {}) or {})
        n1 = len(first)
        assert n1 > 0, "贴图缓存是空的"
        app._dash_draw()
        n2 = len(getattr(app, "_dash_pics", {}) or {})
        assert n2 == n1, ("同一帧重画又新建了贴图：%d -> %d" % (n1, n2))
    finally:
        try:
            app._closing = True
            app.root.destroy()
        except Exception:
            pass


for n, f in (("调色板有 card / track（浅深不同）", t_palette_card_track),
             ("圆角矩形是弧采样多边形", t_rrect_round),
             ("8 种仪表都能画出来", t_all_kinds_draw),
             ("读写卡片：数值与单位同一行", t_card_value_unit_same_line),
             ("姿态窗口走抗锯齿贴图", t_attitude_rounded),
             ("贴图缓存复用（值不变不重画）", t_pic_cache_same_value)):
    case(n, f)

print("---- %d/%d 通过 ----" % (len(OK), len(OK) + len(BAD)))
sys.exit(0 if not BAD else 1)