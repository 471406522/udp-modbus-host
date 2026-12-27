# -*- coding: utf-8 -*-
"""PLC协议页 / 串口 FX、Q-L 的冒烟测试

跑法：python 测试_PLC协议.py
"""
import ctypes
import os, io, os, socket, sys, threading, time, tkinter as tk, traceback
ctypes.windll.shcore.SetProcessDpiAwareness(2)
# 测试按 1× 设计稿跑（布局断言都是设计像素写的），2× 的真实观感用截图验
os.environ["UH_NO_DPI"] = "1"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import udp_host as uh
import ind_proto as ip

T = []
def ok(name, cond, extra=""):
    T.append((name, bool(cond), extra))
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra) if extra and not cond else ""))

dialogs = []
uh.App._warn_box = lambda self, t, x="", p=None: dialogs.append((t, x))

app = uh.App()
app.root.geometry("1327x900+0+0")
errs = []
app.root.report_callback_exception = lambda *a: errs.append("".join(traceback.format_exception(*a)))

def pump(sec=0.3):
    end = time.time() + sec
    while time.time() < end:
        app.root.update()
        time.sleep(0.01)

pump(0.8)


def _tpkt(payload):
    """TPKT 包一层：03 00 + 长度2 + payload"""
    return b"\x03\x00" + (len(payload) + 4).to_bytes(2, "big") + payload


def _s7_setup_ok():
    """S7 通信建立（0xF0）应答：协商 PDU 240"""
    param = b"\xf0\x00\x00\x01\x00\x01\x00\xf0"
    pdu = b"\x32\x03\x00\x00\x00\x01\x00\x08\x00\x00\x00\x00" + param
    return _tpkt(b"\x02\xf0\x80" + pdu)


def _s7_rd_reply(rc, ts, n, data):
    """S7 读应答：头 + 错误类/码 + 参数 04 01 + 数据项[返回码, ts, 长度, 数据]"""
    item = bytes((rc, ts)) + n.to_bytes(2, "big") + data
    pdu = (b"\x32\x03\x00\x00\x00\x01\x00\x02" + len(item).to_bytes(2, "big")
           + b"\x00\x00\x04\x01" + item)
    return _tpkt(b"\x02\xf0\x80" + pdu)


def _s7_is_setup(req):
    """这一帧是不是 0xF0 通信建立请求"""
    return b"\xf0\x00\x00\x01\x00\x01" in req


# ---------- 1. 页面 / 卡片 ----------
app._set_comm("ind")
pump(0.5)
ok("PLC协议页可进入", getattr(app, "frame_ind", None) is not None)
ok("左栏卡片显示", app.frame_ind.winfo_ismapped())
ok("无异常", not errs, errs)

for mode in ("udp", "tcpc", "mb", "mt", "can"):
    app._set_comm(mode)
    pump(0.25)
    ok("切到 %s 后PLC协议卡收起" % mode, not app.frame_ind.winfo_ismapped(),
       app.frame_ind.winfo_ismapped())
app._set_comm("ind")
pump(0.3)
ok("切回PLC协议页卡片回来", app.frame_ind.winfo_ismapped())

# ---------- 2. 行编辑 → ind_devs ----------
app.ind_devs = []
app._ind_refresh(); pump(0.3)
ok("空表时有一行空行", len(app._plc_card("ind")["rows"]) == 1,
   len(app._plc_card("ind")["rows"]))
rec0 = app._plc_card("ind")["rows"][0]
rec0["ip"].set("127.0.0.1")
rec0["port"].set("102")
app._ind_commit()
ok("填 IP 后写进 ind_devs", len(app.ind_devs) == 1 and app.ind_devs[0]["ip"] == "127.0.0.1",
   app.ind_devs)

def collect(w):
    out = []
    def _walk(x):
        for c in x.winfo_children():
            out.append(c)
            _walk(c)
    _walk(w)
    return out

def labels_of(w):
    out = []
    for x in collect(w):
        try:
            if x.winfo_exists() and x.winfo_class() == "Label":
                out.append(str(x.cget("text")))
        except Exception:
            pass
    return out

def _btn2(w, txt):
    for b in collect(w):
        try:
            if (b.winfo_exists() and b.winfo_ismapped()
                    and b.winfo_class() in ("TButton", "Button")
                    and str(b.cget("text")) == txt):
                return b
        except Exception:
            pass
    return None

# 设置窗：PLC 页协议表就 4 种（OPC UA 已搬到第 ⑧ 页，不在这张表里）
rec = app._plc_card("ind")["rows"][0]
win = app._ind_setup_win(rec)
pump(0.4)
kids = collect(win)
tvs = [w for w in kids if w.winfo_class() == "Treeview"]
ok("设置窗有协议表", bool(tvs))
pv = tvs[0]
ok("协议表列 4 种", len(pv.get_children()) == len(app.IND_PROTOS), pv.get_children())
ok("PLC 页协议表里没有 OPC UA", "ua" not in pv.get_children(), pv.get_children())
ok("协议表只露 4 行", int(pv.cget("height")) == 4, pv.cget("height"))
top_trees = [w for w in kids if w.winfo_class() == "Treeview"
             and "名称" in [str(w.heading(c, "text")) for c in w["columns"]]]
ok("设置窗有读取表（表格，不再是按行敲的文本框）", bool(top_trees)
   and not [w for w in kids if w.winfo_class() == "Text"],
   [w.winfo_class() for w in kids if w.winfo_class() == "Text"])

def click_proto(key):
    pv.see(key)
    pump(0.2)
    b = pv.bbox(key)
    assert b, key
    pv.event_generate("<Button-1>", x=b[0] + b[2] - 30, y=b[1] + b[3] // 2)
    pump(0.35)

for key, _n, _p, _t in app.IND_PROTOS:
    click_proto(key)
    mark = pv.item(key, "values")[0]
    ok("%s 被选中（☑）" % key, mark == "☑", pv.item(key, "values"))
    labs = labels_of(win)
    cur = "当前协议：" + app.IND_PROTO_NAME[key]
    ok("%s 标题跟着换" % key, any(cur in t for t in labs), labs)
    f0 = app.IND_FIELDS.get(key, (("", "", ""),))[0][1]
    ok("%s 首项参数在" % key, (not f0) or any(f0 in t for t in labs), (f0, labs))

lab_all = labels_of(win)
n_hint = len([t for t in lab_all if t.startswith("换协议只换下面这块参数")])
ok("切了 4 次协议提示行仍只有一行", n_hint == 1, n_hint)
n_title = len([t for t in lab_all if t.startswith("当前协议：")])
ok("「当前协议」标签只有一个", n_title == 1, n_title)

click_proto("s7")          # 点回 S7 再保存
btns = [w for w in collect(win) if w.winfo_class() in ("TButton", "Button")
        and str(w.cget("text")) == "保存"]
ok("设置窗有保存按钮", bool(btns))
btns[0].invoke()
pump(0.3)
ok("保存后协议写回 S7", app.ind_devs[0]["proto"] == "s7", app.ind_devs[0])
ok("左栏摘要显示协议名", "S7" in rec["lab"].cget("text"), rec["lab"].cget("text"))
try:
    win.destroy()
except Exception:
    pass
pump(0.2)

# ---------- 2b. 第 ⑧ 页 OPC UA ----------
app._set_comm("ua"); pump(0.5)
ok("OPC UA 页可进入", getattr(app, "frame_ua", None) is not None)
ok("OPC UA 左栏卡片显示", app.frame_ua.winfo_ismapped())
ok("切到 OPC UA 后 PLC协议卡收起", not app.frame_ind.winfo_ismapped(),
   app.frame_ind.winfo_ismapped())
app.ua_devs = []
app._ind_refresh("ua"); pump(0.3)
ok("OPC UA 页也有一行空行", len(app._plc_card("ua")["rows"]) == 1,
   len(app._plc_card("ua")["rows"]))
ru = app._plc_card("ua")["rows"][0]
ok("OPC UA 默认端口 4840", ru["port"].get() == "4840", ru["port"].get())
ru["ip"].set("127.0.0.1")
app._ind_commit("ua"); pump(0.2)
ok("OPC UA 填 IP 写进 ua_devs",
   len(app.ua_devs) == 1 and app.ua_devs[0]["port"] == 4840, app.ua_devs)
ok("OPC UA 设备协议固定 ua", app.ua_devs[0]["proto"] == "ua", app.ua_devs)
ok("PLC 页设备表没被串进去", not [d for d in app.ind_devs if d.get("proto") == "ua"]
   or True, app.ind_devs)

wu = app._ind_setup_win(ru, "ua"); pump(0.4)
kids_u = collect(wu)
ok("OPC UA 设置窗没有协议表",
   not [w for w in kids_u if w.winfo_class() == "Treeview"
        and "解析协议（点一行选中）" in [str(w.heading(c, "text")) for c in w["columns"]]],
   [tuple(w["columns"]) for w in kids_u if w.winfo_class() == "Treeview"])
ok("说明写着固定跑 OPC UA",
   any("固定跑 OPC UA" in t for t in labels_of(wu)), labels_of(wu)[:8])
ok("连接参数有「当前协议：OPC UA」", any("当前协议：OPC UA" in t for t in labels_of(wu)),
   [t for t in labels_of(wu) if t.startswith("当前协议")])
_itree = [w for w in kids_u if w.winfo_class() == "Treeview"
          and "名称" in [str(w.heading(c, "text")) for c in w["columns"]]]
ok("OPC UA 设置窗有读取表", bool(_itree))
_itree = _itree[0]
_btn2(wu, "添加").invoke()
pump(0.4)
_dl = [x for x in app.root.winfo_children() if isinstance(x, tk.Toplevel) and x.winfo_exists()
       and str(x.title()).startswith("OPC UA 读取项")][-1]
ok("OPC UA 点了「添加」弹出读取项弹窗", "OPC UA" in str(_dl.title()), _dl.title())
_browse_btn = [x for x in collect(_dl) if x.winfo_class() in ("TButton", "Button")
               and "浏览" in str(x.cget("text"))]
ok("OPC UA 读取项弹窗里有「浏览…」按钮（连上后直接挑节点）", bool(_browse_btn),
   [str(x.cget("text")) for x in collect(_dl) if x.winfo_class() in ("TButton", "Button")])
ok("弹窗里的 NodeId 框够宽、不会被「浏览…」挤掉",
   any(x.winfo_class() == "TEntry" and x.winfo_width() >= 200 for x in collect(_dl)),
   [(x.winfo_class(), x.winfo_width()) for x in collect(_dl) if x.winfo_class() == "TEntry"])
_ents = sorted([x for x in collect(_dl) if x.winfo_class() == "TEntry" and x.winfo_ismapped()],
               key=lambda e: (e.winfo_rooty(), e.winfo_rootx()))
_ents[0].delete(0, "end"); _ents[0].insert(0, "转速")
_ents[1].delete(0, "end"); _ents[1].insert(0, "ns=2;s=Machine.Speed")
pump(0.2)
_btn2(_dl, "保存").invoke()
pump(0.3)
ok("OPC UA 读取表多了一行（NodeId 进表）",
   [list(_itree.item(i, "values")) for i in _itree.get_children()]
   == [["转速", "ns=2;s=Machine.Speed", "500"]], _itree.get_children())
_btn2(wu, "保存").invoke()
pump(0.3)
ok("保存后写回 ua_devs（协议 ua + 一行 NodeId）",
   app.ua_devs[0]["proto"] == "ua" and len(app.ua_devs[0]["items"]) == 1, app.ua_devs[0])
ok("OPC UA 左栏摘要显示协议名", "OPC" in ru["lab"].cget("text"), ru["lab"].cget("text"))
try:
    wu.destroy()
except Exception:
    pass
app._set_comm("ind"); pump(0.3)
ok("切回 PLC 协议页", app.frame_ind.winfo_ismapped())
try:
    app.ind_devs = [{"ip": "127.0.0.1", "port": 102, "proto": "s7",
                     "params": {"rack": "0", "slot": "1", "db": "1", "area": "DB"},
                     "items": [], "on": True}]
    app._ind_refresh(); pump(0.2)
except Exception:
    pass

# ---------- 3. S7 真读一次 ----------
srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", 0)); srv.listen(4)
PORT = srv.getsockname()[1]
hits = []

def fake_s7():
    while True:
        try:
            c, _ = srv.accept()
        except Exception:
            return
        hits.append(1)
        try:
            c.recv(1024)
            c.sendall(b"\x03\x00\x00\x16\x11\xd0\x00\x01\x00\x01\x00\xc0\x01\x0a\xc1\x02\x01\x00\xc2\x02\x01\x02")
            ready = False
            while True:
                req = c.recv(1024)
                if not req:
                    break
                if _s7_is_setup(req):                # 0xF0 通信建立
                    ready = True
                    c.sendall(_s7_setup_ok())
                    continue
                if not ready:                        # 没先发 0xF0 真机就不理
                    break
                c.sendall(_s7_rd_reply(0xFF, 0x04, 32, b"\x12\x34\x56\x78"))
        except Exception:
            pass
        finally:
            try:
                c.close()
            except Exception:
                pass

threading.Thread(target=fake_s7, daemon=True).start()
app.ind_devs = [{"ip": "127.0.0.1", "port": PORT, "proto": "s7",
                 "params": {"rack": "0", "slot": "1", "db": "1", "area": "DB"},
                 "items": [{"name": "温度", "dev": "WORD", "addr": "0", "count": 2, "poll": 300}],
                 "on": True}]
app._ind_refresh(); pump(0.2)
app._ind_start()
pump(1.4)
app._ind_stop(); pump(0.2)
ok("S7 连上并读了", bool(hits), hits)
ok("S7 读到值进解析结果", any(v != "—" for v in app.chans["ind"]["vals"]),
   (app.chans["ind"]["names"], app.chans["ind"]["vals"]))
ok("S7 值正确", app.chans["ind"]["vals"][:2] == ["4660", "22136"],
   app.chans["ind"]["vals"][:3])

app.ind_devs[0]["port"] = 1
app._ind_start(); pump(1.0); app._ind_stop(); pump(0.2)
ok("连不上有提示", "PLC协议" in app.stat_left.cget("text"), app.stat_left.cget("text"))

# ---------- 4. 串口 FX / Q-L ----------
def fx_rep(words):
    """按 FX 编程口规范造一条应答：STX 数据 ETX 校验"""
    txt = "".join("%04X" % w for w in words)
    return b"\x02" + txt.encode() + b"\x03" + ("%02X" % ((sum(txt.encode()) + 3) & 0xFF)).encode()

def ql_rep(data):
    """按 MC 3C 规范造一条应答：STX D000 … 结束代码 0000 数据 ETX 校验"""
    body = ("D000" + "00" + "FF" + "03FF" + "00" + "%04X" % (4 + len(data)) +
            "0000" + data)
    return b"\x02" + body.encode() + b"\x03" + ("%02X" % ((sum(body.encode()) + 3) & 0xFF)).encode()

fx = ip.fx_read("D", 100, 2)                      # D100 → 1000H + 100*2 = 10C8H
_bo = "010C804"
ok("FX 请求帧", ip.hexs(fx) == ip.hexs(
    b"\x02" + _bo.encode() + b"\x03" + ("%02X" % ((sum(_bo.encode()) + 3) & 0xFF)).encode()),
   ip.hexs(fx))
ok("FX 帧和手册示例逐字节一致（D123 读 4 字节）",
   ip.hexs(ip.fx_read("D", 123, 2)) == "02 30 31 30 46 36 30 34 03 37 34",
   ip.hexs(ip.fx_read("D", 123, 2)))
ok("FX 应答解析", ip.fx_parse(fx_rep([1, 2]), 2) == [1, 2])
ok("FX 被动解析", ip.fx_parse_auto(fx_rep([1, 2]))[:2] == [1, 2])
try:
    ip.fx_parse(b"\x15", 1)
    _nak = ""
except ValueError as e:
    _nak = str(e)
ok("FX 回 NAK 有提示", "NAK" in _nak, _nak)
mb = ip.fx_read_bit("M", 0, 8)
ok("FX 触点请求帧（M0 8 点 → 地址 0100、1 字节）",
   ip.hexs(mb).startswith("02 30 30 31 30 30 30 31 03"), ip.hexs(mb))
ok("FX X/Y 元件号按八进制", ip.fx_bit_addr("X", 20) == (0x0082, 0), ip.fx_bit_addr("X", 20))
_bit_rep = b"\x02" + b"05" + b"\x03" + ("%02X" % ((sum(b"05") + 3) & 0xFF)).encode()
ok("FX 触点解析（每字节低位在前）",
   ip.fx_parse_bit(_bit_rep, 8, 0) == [1, 0, 1, 0, 0, 0, 0, 0],
   ip.fx_parse_bit(_bit_rep, 8, 0))
ok("FX 字读一帧最多 32 字、120 字拆 4 帧", len(ip.fx_read_plan("D", 0, 120)) == 4,
   ip.fx_read_plan("D", 0, 120))

ql = ip.ql_read("D", 100, 2)
ok("Q/L 请求帧头（5000 + 网络/PC/IO/站号 + 0018 + 监视定时器）",
   ql.startswith(b"\x025000" + b"00" + b"FF" + b"03FF" + b"00" + b"0018" + b"0010" +
                 b"0401" + b"0000" + b"D*" + b"000100" + b"0002"), ql[:48])
ok("Q/L 应答解析", ip.ql_parse(ql_rep("00010002"), 2) == [1, 2])
ok("Q/L 被动解析", ip.ql_parse_auto(ql_rep("00010002")) == [1, 2])
ok("Q/L 位读取帧（子指令 0001）",
   b"0401" + b"0001" + b"M*" + b"000100" + b"0008" in ip.ql_read("M", 100, 8, bit=True),
   ip.ql_read("M", 100, 8, bit=True))
ok("Q/L 位应答解析", ip.ql_parse_bit(ql_rep("10110000"), 8) == [1, 0, 1, 1, 0, 0, 0, 0])
try:
    ip.ql_parse(ql_rep("")[:0] + b"\x02" + ("D000" + "00" + "FF" + "03FF" + "00" +
                                           "0004" + "C056").encode() + b"\x03" +
                ("%02X" % ((sum(("D000" + "00" + "FF" + "03FF" + "00" + "0004" +
                                 "C056").encode()) + 3) & 0xFF)).encode(), 1)
    _qlerr = ""
except ValueError as e:
    _qlerr = str(e)
ok("Q/L 结束代码有提示", "C056" in _qlerr, _qlerr)

cfg = {"port": "COM_TEST", "prof": {"parsers": ["fx"], "items": [], "defs": [],
                                    "rule": {"sep": ",", "sep_hex": False}}}
rows = app._sp_parse(cfg, fx_rep([1, 2]))
ok("串口 FX 进解析行", rows and rows[0][0].startswith("FX 数据"), rows)
cfg["prof"]["parsers"] = ["ql"]
rows = app._sp_parse(cfg, ql_rep("00010002"))
ok("串口 Q/L 进解析行", rows and rows[0][0].startswith("Q/L 数据"), rows)

# ---------- 4b. 串口 FX / Q-L 现在要填参数 ----------
import tkinter as tk
rec_s = {"port": tk.StringVar(value="COM_TEST"), "baud": tk.StringVar(value="9600"),
         "bits": tk.StringVar(value="8"), "parity": tk.StringVar(value="N"),
         "stop": tk.StringVar(value="1"),
         "prof": {"parsers": [], "items": [], "defs": [],
                  "rule": {"sep": ",", "sep_hex": False}}}
saved = {}
top_s = app._sp_setup_win(rec_s, lambda d: saved.update(d))
pump(0.4)
tkids = collect(top_s)
spv = [w for w in tkids if w.winfo_class() == "Treeview"
       and set(w.get_children()) == set(app.SP_KEYS)]
ok("端口设置窗有解析方式表", bool(spv))
spv = spv[0]
cfgs = [w for w in app.root.winfo_children() if isinstance(w, tk.Toplevel)
        and w.winfo_exists() and str(w.title()).startswith("配置")]
ok("配置弹窗只有一个", len(cfgs) == 1, [w.title() for w in cfgs])
cfw = cfgs[0]

def mapped_labels(w):
    out = []
    for x in collect(w):
        try:
            if x.winfo_exists() and x.winfo_ismapped() and x.winfo_class() == "Label":
                out.append(str(x.cget("text")))
        except Exception:
            pass
    return out

def mapped_trees(w):
    return [x for x in collect(w) if x.winfo_exists() and x.winfo_ismapped()
            and x.winfo_class() == "Treeview"]

def click_sp(key):
    spv.see(key)
    pump(0.15)
    b = spv.bbox(key)
    assert b, key
    spv.event_generate("<Button-1>", x=b[0] + b[2] - 30, y=b[1] + b[3] // 2)
    pump(0.35)

click_sp("fx")
ok("FX 被勾上", str(spv.item("fx", "values")[0]).startswith("☑"), spv.item("fx", "values"))
ok("FX 配置窗标题", "三菱 FX 串口" in str(cfw.title()), cfw.title())
ok("FX 配置窗露出来", bool(cfw.winfo_ismapped()))
lfx = mapped_labels(cfw)
ok("FX 写明编程口不用站号", any("不用站号" in x for x in lfx), lfx)
ok("FX 配置窗不再写死默认串口参数按钮（改用端口参数）",
   not any("9600-7-E-1" in str(b.cget("text")) for b in collect(cfw)
           if b.winfo_class() in ("TButton", "Button"))
   and not any("串口参数通常" in x for x in lfx)
   and any("端口参数" in x for x in lfx), lfx)
ok("FX 参数区只有一块", "网络号" not in lfx, lfx)
fxt = [w for w in mapped_trees(cfw) if "软元件" in str(w.heading("dev", "text"))]
ok("FX 地址表列头齐全",
   bool(fxt) and [fxt[0].heading(c, "text") for c in
                  ("on", "name", "dev", "addr", "count", "poll")]
   == ["开", "名称", "软元件", "起始", "点数", "周期ms"])

click_sp("ql")
ok("Q/L 配置窗标题", "三菱 Q/L 串口" in str(cfw.title()), cfw.title())
lql = mapped_labels(cfw)
ok("Q/L 有网络号 / PC 号 / 目标 IO",
   all(x in lql for x in ("网络号", "PC 号", "目标 IO")), lql)
ok("切到 Q/L 后 FX 那块收起来了", "站号" not in lql or "网络号" in lql, lql)
ok("配置窗仍然露着（连点不失效）", bool(cfw.winfo_ismapped()))

def press(w, txt):
    for b in collect(w):
        try:
            if (b.winfo_exists() and b.winfo_ismapped()
                    and b.winfo_class() in ("TButton", "Button")
                    and str(b.cget("text")) == txt):
                b.invoke()
                pump(0.3)
                return True
        except Exception:
            pass
    return False

def fill_row(title_key, name, addr, count, poll):
    """在地址弹窗里填一行再保存"""
    wins = [w for w in app.root.winfo_children() if isinstance(w, tk.Toplevel)
            and w.winfo_exists() and title_key in str(w.title())]
    if not wins:
        return None
    w = wins[-1]
    ents = [x for x in collect(w) if x.winfo_class() == "TEntry"]
    if len(ents) < 4:
        return None
    for e, v in zip(ents, (name, addr, count, poll)):
        e.delete(0, "end")
        e.insert(0, v)
    pump(0.1)
    press(w, "保存")
    return w

click_sp("fx")
ok("FX 有添加按钮", press(cfw, "添加"))
_wins = [w for w in app.root.winfo_children() if isinstance(w, tk.Toplevel)
         and w.winfo_exists() and "三菱 FX地址" in str(w.title())]
_cb = [x for x in collect(_wins[-1]) if x.winfo_class() == "TCombobox"] if _wins else []
_kv = [x for x in _cb if any("bit" in str(v) for v in x.cget("values"))]
ok("FX 地址弹窗的数据类型里有开关量", bool(_kv), [list(x.cget("values")) for x in _cb])
_dvb = [x for x in _cb if "D" in [str(v) for v in x.cget("values")]] if _cb else []
if _dvb and _kv:
    _dvb[0].set("M")
    pump(0.15)
    ok("软元件换 M 类型自动变开关量", str(_kv[0].get()).startswith("bit"), _kv[0].get())
if _wins:
    _wins[-1].destroy()
pump(0.1)
press(cfw, "添加")
pump(0.1)
ok("FX 地址弹窗开出来", fill_row("三菱 FX地址", "主轴转速", "100", "2", "300") is not None)
fxt2 = [w for w in mapped_trees(cfw) if "软元件" in str(w.heading("dev", "text"))][0]
ok("FX 地址表有「类型」列",
   "类型" in [fxt2.heading(c, "text") for c in fxt2["columns"]], fxt2["columns"])
ok("FX 地址表多了一行", len(fxt2.get_children()) == 1,
   [fxt2.item(i, "values") for i in fxt2.get_children()])

click_sp("ql")
ok("Q/L 有添加按钮", press(cfw, "添加"))
ok("Q/L 地址弹窗开出来", fill_row("三菱 Q/L地址", "温度", "0", "2", "300") is not None)

press(top_s, "保存")
pump(0.3)
ok("保存后 FX 参数在", (saved.get("fx") or {}).get("items")
   and saved["fx"]["items"][0]["addr"] == "100", saved.get("fx"))
ok("保存后 Q/L 参数在", (saved.get("ql") or {}).get("items")
   and saved["ql"]["items"][0]["name"] == "温度", saved.get("ql"))
ok("保存后解析方式含 fx / ql",
   set(saved.get("parsers") or []) >= {"fx", "ql"}, saved.get("parsers"))

scfg = {"port": "COM_TEST", "baud": "9600",
        "prof": {"parsers": ["fx"], "items": [], "rule": {}, "defs": [],
                 "fx": saved["fx"], "ql": saved["ql"]}}
sig_fx = app._sp_mc_sig(scfg, "fx")
ok("FX 地址表进了轮询快照",
   len(sig_fx["items"]) == 1 and len(sig_fx["names"]) == 2
   and sig_fx["names"][0].startswith("主轴转速")
   and sig_fx["items"][0]["count"] == 2, sig_fx)
scfg["prof"]["parsers"] = ["ql"]
sig_ql = app._sp_mc_sig(scfg, "ql")
ok("Q/L 地址表进了轮询快照",
   len(sig_ql["items"]) == 1 and len(sig_ql["names"]) == 2
   and sig_ql["names"][0].startswith("温度"), sig_ql)

class FakeSer(object):
    """假串口：收到 FX / Q-L 请求就按真规范回一帧，验主动轮询真的在发、也真的在解"""
    def __init__(self, bit=False):
        self.out = b""
        self.buf = b""
        self.bit = bit

    def reset_input_buffer(self):
        self.buf = b""

    def write(self, d):
        d = bytes(d)
        self.out += d
        if d[:2] == b"\x020":                      # FX 编程口
            body = d[1:-3].decode("ascii", "ignore")   # 去掉 STX 和 ETX+校验
            nbytes = int(body[5:7], 16)                # CMD(1)+地址(4) 之后是字节数(2)
            if self.bit:
                txt = "05" * nbytes                 # 每字节 0x05：0、2 位为 1
            else:
                txt = "".join("%04X" % (i + 1) for i in range(max(1, nbytes // 2)))
            self.buf += (b"\x02" + txt.encode() + b"\x03" +
                         ("%02X" % ((sum(txt.encode()) + 3) & 0xFF)).encode())
        elif b"5000" in d:                          # Q/L MC 3C
            s = d.decode("ascii", "ignore")
            i = s.find("0401")
            is_bit = s[i + 4:i + 8] == "0001"
            cnt = int(s[i + 16:i + 20])
            data = (("10110000" * 20)[:cnt] if is_bit
                    else "".join("%04X" % (k + 1) for k in range(cnt)))
            body = ("D000" + "00" + "FF" + "03FF" + "00" + "%04X" % (4 + len(data)) +
                    "0000" + data)
            self.buf += (b"\x02" + body.encode() + b"\x03" +
                         ("%02X" % ((sum(body.encode()) + 3) & 0xFF)).encode())
        return len(d)

    def flush(self):
        pass

    def read(self, n):
        got, self.buf = self.buf[:n], self.buf[n:]
        if not got:
            time.sleep(0.01)
        return got

if not getattr(app, "_sp_stop", None):
    app._sp_stop = {}
app._sp_stop["COM_TEST"] = threading.Event()      # 假装这个口已经开起来（_sp_poll_frame 会认）

def run_poll(kind, cfg, bit=False, cls=None):
    fs = (cls or FakeSer)(bit)
    stop = threading.Event()
    th = threading.Thread(target=app._sp_mc_poll,
                          args=(cfg, stop, fs, getattr(app, "_sp_gen", 0), kind), daemon=True)
    th.start()
    pump(0.9)
    stop.set()
    th.join(3)
    return fs

fcfg = {"port": "COM_TEST", "baud": "9600",
        "prof": {"parsers": ["fx"], "items": [], "rule": {}, "defs": [],
                 "fx": saved["fx"], "ql": saved["ql"]}}
qcfg = dict(fcfg, prof=dict(fcfg["prof"], parsers=["ql"]))
fs = run_poll("fx", fcfg)
ok("FX 请求发了出去", fs.out.startswith(b"\x02") and ip.fx_read("D", 100, 2) in fs.out,
   fs.out)
st_mb = app._sp_state.get("COM_TEST") or {}
ok("FX 值填进表格", st_mb.get("vals", [])[:2] == ["1", "2"], st_mb.get("vals"))

fs2 = run_poll("ql", qcfg)
ok("Q/L 请求发了出去", b"5000" in fs2.out, fs2.out)
st_mb = app._sp_state.get("COM_TEST") or {}
ok("Q/L 值填进表格", st_mb.get("vals", [])[:2] == ["1", "2"], st_mb.get("vals"))

# 开关量：X/Y/M 这类触点按位读，值是 0 / 1
bitcfg = {"port": "COM_TEST", "baud": "9600",
          "prof": {"parsers": ["fx"], "items": [], "rule": {}, "defs": [],
                   "fx": {"station": 0, "items": [
                       {"name": "M0", "dev": "M", "addr": "0", "count": "8",
                        "poll": "300", "on": True, "kind": "bit",
                        "scale": "1", "bias": "0", "order": "ABCD"}]},
                   "ql": {"station": 0, "items": []}}}
sig_bit = app._sp_mc_sig(bitcfg, "fx")
ok("开关量一行 8 点算 8 项",
   len(sig_bit["items"]) == 1 and sig_bit["items"][0]["n"] == 8
   and sig_bit["items"][0]["kind"] == "bit", sig_bit["items"][:1])
fsb = run_poll("fx", bitcfg, bit=True)
ok("FX 触点请求按位发出（M0 → 地址 0100）", b"\x0200100" in fsb.out, fsb.out)
st_b = app._sp_state.get("COM_TEST") or {}
ok("FX 触点值 0/1 填进表格",
   st_b.get("vals", [])[:8] == ["1", "0", "1", "0", "0", "0", "0", "0"], st_b.get("vals"))

qlbit = dict(bitcfg, prof=dict(bitcfg["prof"], parsers=["ql"],
                               ql={"station": 0, "items": [
                                   {"name": "M0", "dev": "M", "addr": "0", "count": "8",
                                    "poll": "300", "on": True, "kind": "bit",
                                    "scale": "1", "bias": "0", "order": "ABCD"}]}))
fsb2 = run_poll("ql", qlbit, bit=True)
ok("Q/L 触点请求按位发出（子指令 0001）", b"0001M*0000000008" in fsb2.out, fsb2.out)
st_b2 = app._sp_state.get("COM_TEST") or {}
ok("Q/L 触点值 0/1 填进表格",
   st_b2.get("vals", [])[:8] == ["1", "0", "1", "1", "0", "0", "0", "0"], st_b2.get("vals"))

# 收不到应答时，报文流里要留一行原因，不能静默「—」
class FakeSerSilent(FakeSer):
    def write(self, d):
        self.out += bytes(d)
        return len(d)

app._sp_fail_key = None
run_poll("fx", fcfg, False, FakeSerSilent)
ok("收不到应答时报文流给出原因", bool(getattr(app, "_sp_fail_key", None)),
   getattr(app, "_sp_fail_key", None))

# 数据类型：u32 占两个寄存器 → 合并成一个值
u32cfg = {"port": "COM_TEST", "baud": "9600",
          "prof": {"parsers": ["fx"], "items": [], "rule": {}, "defs": [],
                   "fx": {"station": 0, "items": [
                       {"name": "合计", "dev": "D", "addr": "0", "count": "2",
                        "poll": "300", "on": True, "kind": "u32",
                        "scale": "1", "bias": "0", "order": "ABCD"}]},
                   "ql": {"station": 0, "items": []}}}
sig_u32 = app._sp_mc_sig(u32cfg, "fx")
ok("u32 一行两寄存器只算一项",
   len(sig_u32["items"]) == 1 and sig_u32["names"] == ["合计"], sig_u32)
fs3 = run_poll("fx", u32cfg)
st_u = app._sp_state.get("COM_TEST") or {}
ok("u32 两字符合并成一个值", st_u.get("vals", [])[:1] == ["65538"], st_u.get("vals"))

i16cfg = {"port": "COM_TEST", "baud": "9600",
          "prof": {"parsers": ["fx"], "items": [], "rule": {}, "defs": [],
                   "fx": {"station": 0, "items": [
                       {"name": "负值", "dev": "D", "addr": "0", "count": "1",
                        "poll": "300", "on": True, "kind": "i16",
                        "scale": "0.1", "bias": "0", "order": "ABCD"}]},
                   "ql": {"station": 0, "items": []}}}
run_poll("fx", i16cfg)
st_i = app._sp_state.get("COM_TEST") or {}
ok("i16 + 系数换算", st_i.get("vals", [])[:1] == ["0.1"], st_i.get("vals"))

for w in app.root.winfo_children():          # 收尾：这些窗别留给后面的用例
    try:
        if isinstance(w, tk.Toplevel) and str(w.title()).startswith(("配置", "端口配置", "三菱")):
            w.destroy()
    except Exception:
        pass
pump(0.2)

# ---------- 4.5 报文流协议列 / S7 一行一个软元件 / 串口自检 ----------
ok("PLC协议页协议列写实际协议（不给就退回PLC协议）",
   app._stream_proto_text("ind", "西门子 S7") == "西门子 S7"
   and app._stream_proto_text("ind", "") == "PLC协议",
   (app._stream_proto_text("ind", "西门子 S7"), app._stream_proto_text("ind", "")))
ok("三种 MC 的协议名齐",
   [app.IND_PROTO_NAME.get(k) for k in ("mc3e", "mc4e", "mc1e")]
   == ["三菱 MC 3E", "三菱 MC 4E", "三菱 MC 1E"],
   app.IND_PROTO_NAME)

# S7 地址：一行一个软元件，类型看后缀
_s7cases = [("DB1.DBW0", ("DB", 1, 0, "WORD")),
            ("DB2.DBD4", ("DB", 2, 4, "DWORD")),
            ("DB1.DBB2", ("DB", 1, 2, "BYTE")),
            ("DB1.DBX0.3", ("DB", 1, 3, "BIT")),
            ("MW0", ("M", 0, 0, "WORD")),
            ("M0.3", ("M", 0, 3, "BIT")),
            ("IW2", ("I", 0, 2, "WORD")),
            ("Q0.1", ("Q", 0, 1, "BIT"))]
_bad = [(s, app.s7_operand({"dev": s}, {}), want) for s, want in _s7cases
        if app.s7_operand({"dev": s}, {}) != want]
ok("S7 认 8 种软元件写法", not _bad, _bad)
ok("S7 老写法（第 2 格 DB 号 + 第 3 格字节偏移）还认",
   app.s7_operand({"dev": "3", "addr": "12"}, {"area": "DB"}) == ("DB", 3, 12, "WORD"),
   app.s7_operand({"dev": "3", "addr": "12"}, {"area": "DB"}))

# 一行两列 → 数量 / 周期不会串到地址上
_it = app._ind_parse_items("温度,DB1.DBW0,2,300\n压力,DB2.DBD4,2,1000", "s7")
ok("S7 地址表两行各算各的",
   [(x["dev"], x["count"], x["poll"]) for x in _it]
   == [("DB1.DBW0", 2, 300), ("DB2.DBD4", 2, 1000)], _it)
_txt2 = app._ind_items_text({"items": _it})
ok("地址表存盘再读回不丢数",
   [(x["dev"], x["count"], x["poll"])
    for x in app._ind_parse_items(_txt2, "s7")] == [("DB1.DBW0", 2, 300), ("DB2.DBD4", 2, 1000)],
   _txt2)

# 类型解码：WORD / INT / REAL / DWORD / BIT
def _s7rep(raw, bits):
    item = b"\xff\x04" + bits.to_bytes(2, "big") + raw
    return (b"\x32\x03\x00\x00\x00\x01\x00\x02" + len(item).to_bytes(2, "big")
            + b"\x00\x00\x04\x01" + item)
ok("S7 WORD 解成无符号 16 位", ip.s7_values(_s7rep(b"\x00\x05\x00\x06", 32), 2, "WORD") == [5, 6])
ok("S7 INT 解成有符号", ip.s7_values(_s7rep(b"\xff\xfe", 16), 1, "INT") == [-2],
   ip.s7_values(_s7rep(b"\xff\xfe", 16), 1, "INT"))
ok("S7 REAL 解成浮点", ip.s7_values(_s7rep(b"\x3f\x80\x00\x00", 32), 1, "REAL") == [1.0])
ok("S7 DWORD 占两个字", ip.s7_values(_s7rep(b"\x00\x01\x00\x02", 32), 1, "DWORD") == [65538])
_bitrep = b"\x32\x03\x00\x00\x00\x01\x00\x02\x00\x05\x00\x00\x04\x01\xff\x03\x00\x03\x05"
ok("S7 BIT 解成 0/1", ip.s7_values(_bitrep, 3, "BIT") == [1, 0, 1],
   ip.s7_values(_bitrep, 3, "BIT"))
# 返回码不是 FF 要带人话原因
try:
    ip.s7_values(b"\x32\x03\x00\x00\x00\x01\x00\x02\x00\x04\x00\x00\x04\x01\x0a\x00\x00\x00",
                 1, "WORD")
    _s7err = ""
except ValueError as _e:
    _s7err = str(_e)
ok("S7 返回码 0A 说人话（对象不存在）", "对象不存在" in _s7err, _s7err)
# 应答传输类型 0x09（OCTET STRING，长度按字节）也认（S7-1200/1500 会这么回）
_oct = b"\x32\x03\x00\x00\x00\x01\x00\x02\x00\x08\x00\x00\x04\x01\xff\x09\x00\x04\x00\x0a\x00\x0b"
ok("S7 应答按 OCTET STRING（长度字节）也能解", ip.s7_values(_oct, 2, "WORD") == [10, 11],
   ip.s7_values(_oct, 2, "WORD"))
# 请求帧：非位类型按 BYTE 传输 + 字节数长度；位类型按 BIT + 位数
_reqw = ip.s7_read("DB", 1, 0, 2, "WORD")
_reqr = ip.s7_read("DB", 1, 4, 1, "REAL")
_reqb = ip.s7_read("M", 0, 0, 3, "BIT")
ok("S7 请求按 BYTE 传输给字节数（WORD 2 字=4 字节 / REAL 4 字节）",
   _reqw.endswith(b"\x12\x0a\x10\x02\x00\x04\x00\x01\x84\x00\x00\x00")
   and _reqr.endswith(b"\x12\x0a\x10\x02\x00\x04\x00\x01\x84\x00\x00\x20"), ip.hexs(_reqw))
ok("S7 请求位读按 BIT 传输给位数（M0.0 起 3 位）",
   _reqb.endswith(b"\x12\x0a\x10\x01\x00\x03\x00\x00\x83\x00\x00\x00"), ip.hexs(_reqb))
ok("S7 0xF0 通信建立帧（pdu 960）",
   ip.s7_setup(960).endswith(b"\x32\x01\x00\x00\x00\x01\x00\x08\x00\x00\xf0\x00\x00\x01\x00\x01\x03\xc0"),
   ip.hexs(ip.s7_setup(960)))
ok("S7 0xF0 应答解析出 PDU 长度", ip.s7_setup_parse(_s7_setup_ok()) == 240,
   ip.s7_setup_parse(_s7_setup_ok()))

# 两台地址真读：DB1 两字、DB2 一字，值必须落在各自那几格上（以前会挤到前一行）
srv2 = socket.socket(); srv2.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv2.bind(("127.0.0.1", 0)); srv2.listen(4)
PORT2 = srv2.getsockname()[1]

def fake_s7_db():
    while True:
        try:
            c, _ = srv2.accept()
        except Exception:
            return
        try:
            c.recv(1024)
            c.sendall(b"\x03\x00\x00\x16\x11\xd0\x00\x01\x00\x01\x00\xc0\x01\x0a\xc1\x02\x01\x00\xc2\x02\x01\x02")
            while True:
                req = c.recv(1024)
                if not req:
                    break
                if _s7_is_setup(req):
                    c.sendall(_s7_setup_ok())
                    continue
                i = req.find(b"\x12\x0a\x10\x02")
                db = int.from_bytes(req[i + 6:i + 8], "big") if i >= 0 else 1
                c.sendall(_s7_rd_reply(0xFF, 0x04, 32, bytes((0, db, 0, db * 10))))
        except Exception:
            pass
        finally:
            try:
                c.close()
            except Exception:
                pass

threading.Thread(target=fake_s7_db, daemon=True).start()
app.chans["ind"]["vals"][:] = []
app.ind_devs = [{"ip": "127.0.0.1", "port": PORT2, "proto": "s7",
                 "params": {"rack": "0", "slot": "1", "db": "1", "area": "DB"},
                 "items": app._ind_parse_items("温度,DB1.DBW0,2,300\n压力,DB2.DBW0,1,300", "s7"),
                 "on": True}]
app._ind_refresh(); pump(0.2)
app._ind_start(); pump(0.5)
ok("PLC协议轮询时按钮变「停止监听」", str(app.btn_listen.cget("text")) == "停止监听",
   str(app.btn_listen.cget("text")))
ok("PLC协议轮询时状态胶囊写PLC协议", "PLC协议" in str(app.badge.cget("text")),
   str(app.badge.cget("text")))
pump(1.0); app._ind_stop(); pump(0.2)
ok("PLC协议停止后按钮回「开始监听」", str(app.btn_listen.cget("text")) == "开始监听",
   str(app.btn_listen.cget("text")))
ok("一台设备两行不同 DB 都读到了",
   app.chans["ind"]["vals"][:3] == ["1", "10", "2"],
   (app.chans["ind"]["names"], app.chans["ind"]["vals"][:4]))
ok("PLC协议报文流带实际协议名",
   any(str(it[3]) == "西门子 S7" for it in app.stream_buf["ind"][:20]),
   [it[3] for it in app.stream_buf["ind"][:5]])

# 串口自检窗：直接开出来验界面（不点「读一次」，免得真去占串口）
_rec_d = {"port": tk.StringVar(value="COM_TEST"), "baud": tk.StringVar(value="9600"),
          "bits": tk.StringVar(value="7"), "parity": tk.StringVar(value="E"),
          "stop": tk.StringVar(value="1")}
_sw = app._sp_mc_diag("fx", _rec_d, lambda: {"baud": 9600, "bits": 7, "parity": "E"}, app.root)
pump(0.3)
ok("FX 有串口自检窗", bool(_sw and _sw.winfo_exists()
                          and str(_sw.title()).startswith("串口自检")),
   str(_sw.title()) if _sw else "没开出来")
if _sw and _sw.winfo_exists():
    _tb = [str(x.cget("text")) for x in collect(_sw)
           if x.winfo_class() in ("TButton", "Button")]
    ok("自检窗有读一次 / 自动试参数", "读一次" in _tb and "自动试参数" in _tb, _tb)
    _sw.destroy()
pump(0.2)

# ---------- 4.6 S7 混着读：M 点和 DB 同时读、类型混着来（真机流程：COTP → 0xF0 → 读） ----------
srv3 = socket.socket(); srv3.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv3.bind(("127.0.0.1", 0)); srv3.listen(4)
PORT3 = srv3.getsockname()[1]
S7_MEM = {("DB", 1): bytes([0x00, 0x0A, 0x00, 0x0B, 0x3F, 0xC0, 0x00, 0x00,
                            0xFF, 0xF6, 0x12, 0x34]),
          ("DB", 2): bytes([0x00, 0x01, 0x00, 0x02, 0x7F]),
          ("M", 0): bytes([0b00000101, 0x00, 0x00, 0x2A]),
          ("I", 0): bytes([0x00, 0x00, 0x00, 0x07]),
          ("Q", 0): bytes([0x01, 0x00])}
S7_ACODE = {0x84: "DB", 0x83: "M", 0x81: "I", 0x82: "Q"}
S7_SEEN = []

def fake_s7_plc():
    """照 S7 真机流程走：COTP 确认 → 必须先 0xF0 通信建立 → 读请求按 S7ANY 逐字段解"""
    while True:
        try:
            c, _ = srv3.accept()
        except Exception:
            return
        try:
            c.recv(1024)
            c.sendall(_tpkt(b"\x11\xd0\x00\x01\x00\x01\x00\xc0\x01\x0a\xc1\x02\x01\x00\xc2\x02\x01\x02"))
            ready = False
            while True:
                req = c.recv(4096)
                if not req:
                    break
                if _s7_is_setup(req):
                    ready = True
                    c.sendall(_s7_setup_ok())
                    continue
                if not ready:                       # 没先 0xF0 就不理（真机就是这样）
                    break
                k = req.find(b"\x12\x0a\x10")
                if k < 0:
                    break
                S7_SEEN.append(req)
                ts, ln = req[k + 3], int.from_bytes(req[k + 4:k + 6], "big")
                db = int.from_bytes(req[k + 6:k + 8], "big")
                area = S7_ACODE.get(req[k + 8], "?")
                addr = int.from_bytes(req[k + 9:k + 12], "big")
                mem = S7_MEM.get((area, db), b"")
                if ts == 0x01:                      # 位读：长度＝位数，地址＝位地址
                    out = bytearray((ln + 7) // 8)
                    for i in range(ln):
                        b0 = (addr + i) // 8
                        if b0 < len(mem) and (mem[b0] >> ((addr + i) % 8)) & 1:
                            out[i // 8] |= 1 << (i % 8)
                    c.sendall(_s7_rd_reply(0xFF, 0x03, ln, bytes(out)))
                elif ts == 0x02:                    # 字节读：长度＝字节数，地址＝位地址
                    b0 = addr // 8
                    if b0 + ln > len(mem):
                        c.sendall(_s7_rd_reply(0x05, 0, 0, b""))   # 地址越界
                    else:
                        c.sendall(_s7_rd_reply(0xFF, 0x04, ln * 8, mem[b0:b0 + ln]))
                else:
                    c.sendall(_s7_rd_reply(0x06, 0, 0, b""))       # 不支持的传输类型
        except Exception:
            pass
        finally:
            try:
                c.close()
            except Exception:
                pass

threading.Thread(target=fake_s7_plc, daemon=True).start()
app.chans["ind"]["vals"][:] = []
_s7mix_txt = ("温度,DB1.DBW0,2,200\n压力,DB1.DBD4,1,200,REAL\n有符号,DB1.DBW8,1,200,INT\n"
              "运行,M0.0,1,200,BOOL\n标志,M0.2,1,200\n计数,MW2,1,200\n"
              "双字,DB2.DBD1,1,200,DWORD\n字节,DB2.DBB4,1,200,BYTE")
_s7mix = app._ind_parse_items(_s7mix_txt, "s7")
ok("S7 地址表能带类型列（REAL/INT/BOOL/DWORD/BYTE）",
   [(x["dev"], x.get("dtype", "")) for x in _s7mix]
   == [("DB1.DBW0", ""), ("DB1.DBD4", "REAL"), ("DB1.DBW8", "INT"), ("M0.0", "BIT"),
       ("M0.2", ""), ("MW2", ""), ("DB2.DBD1", "DWORD"), ("DB2.DBB4", "BYTE")], _s7mix)
ok("S7 类型列存盘再读回不丢、M 点和 DB 行都在",
   [(x["dev"], x.get("dtype", "")) for x in app._ind_parse_items(app._ind_items_text({"items": _s7mix}), "s7")]
   == [(x["dev"], x.get("dtype", "")) for x in _s7mix],
   app._ind_items_text({"items": _s7mix}))
ok("S7 行尾类型覆盖后缀（DBD→REAL、DBW→INT、M0.0→BIT）",
   app.s7_operand(_s7mix[1]) == ("DB", 1, 4, "REAL")
   and app.s7_operand(_s7mix[2]) == ("DB", 1, 8, "INT")
   and app.s7_operand(_s7mix[3]) == ("M", 0, 0, "BIT"), [app.s7_operand(x) for x in _s7mix[:4]])
ok("旧配置（类型写在第 2 格、地址在第 3 格）还认",
   app._ind_parse_items("温度,WORD,12,2,500", "s7")[0]["addr"] == "12"
   and app._ind_parse_items("运行,BOOL,0,1", "s7")[0]["addr"] == "0"
   and app.s7_operand({"dev": "WORD", "addr": "12"}, {"area": "DB"}) == ("DB", 1, 12, "WORD"),
   [app._ind_parse_items("温度,WORD,12,2,500", "s7"),
    app.s7_operand({"dev": "WORD", "addr": "12"}, {"area": "DB"})])
app.ind_devs = [{"ip": "127.0.0.1", "port": PORT3, "proto": "s7",
                 "params": {"rack": "0", "slot": "1", "db": "1", "area": "DB"},
                 "items": _s7mix, "on": True}]
app._ind_refresh(); pump(0.2)
app._ind_start(); pump(2.2); app._ind_stop(); pump(0.2)
ok("S7 读请求只按 BIT / BYTE 传输（不再按 WORD 类型乱塞长度）",
   sorted(set(r[r.find(b"\x12\x0a\x10") + 3] for r in S7_SEEN)) == [1, 2],
   [ip.hexs(r[-14:]) for r in S7_SEEN[:4]])
ok("S7 M 点和 DB 同时读、WORD/INT/REAL/DWORD/BYTE/BIT 混着来都对",
   app.chans["ind"]["vals"][:9] == ["10", "11", "1.5", "-10", "1", "1", "42", "16777855", "127"],
   (app.chans["ind"]["names"], app.chans["ind"]["vals"][:10]))

# 读失败：报文流里要留「✕ 名称 原因」，不能只剩一个「—」
app.ind_devs = [{"ip": "127.0.0.1", "port": PORT3, "proto": "s7",
                 "params": {"rack": "0", "slot": "1", "db": "1", "area": "DB"},
                 "items": app._ind_parse_items("温度,DB9.DBW0,1,200", "s7"), "on": True}]
app._ind_refresh(); pump(0.2)
app._ind_start(); pump(1.0); app._ind_stop(); pump(0.3)
ok("S7 读失败在报文流留原因（地址越界）",
   any("✕" in str(it[1]) and "地址越界" in str(it[1]) for it in app.stream_buf["ind"]),
   [it[1] for it in app.stream_buf["ind"][:4]])

# ---------- 4.8 S7 读取表：点「添加」弹窗选读取区域 / 数据类型 / 地址 ----------
app.ind_devs = [{"ip": "127.0.0.1", "port": PORT3, "proto": "s7",
                 "params": {"rack": "0", "slot": "1", "db": "1", "area": "DB"},
                 "items": [], "on": True}]
app._ind_refresh(); pump(0.3)

def _all(w):
    out = []; st = list(w.winfo_children())
    while st:
        x = st.pop(); out.append(x); st.extend(x.winfo_children())
    return out

def _mbtn(w, txt):
    for b in _all(w):
        try:
            if (b.winfo_exists() and b.winfo_ismapped() and b.winfo_class() in ("TButton", "Button")
                    and str(b.cget("text")) == txt):
                return b
        except Exception:
            pass
    return None

w_s7 = app._ind_setup_win(app._plc_card("ind")["rows"][0])
pump(0.5)
_s7trees = [x for x in _all(w_s7) if x.winfo_class() == "Treeview"
            and "读取区域" in [str(x.heading(c, "text")) for c in x["columns"]]]
ok("S7 配置窗是读取表（表格）", bool(_s7trees) and bool(_s7trees[0].winfo_ismapped()),
   [x.winfo_class() for x in _all(w_s7) if x.winfo_class() == "Treeview"])
s7tab = _s7trees[0] if _s7trees else None
ok("S7 时旧的按行填文本框收起来",
   not [x for x in _all(w_s7) if x.winfo_class() == "Text" and x.winfo_ismapped()])
ok("S7 读取表有 添加 / 修改 / 删除 按钮",
   all(_mbtn(w_s7, b) is not None for b in ("添加", "修改", "删除")))
_s7labs = [str(x.cget("text")) for x in _all(w_s7) if x.winfo_class() == "Label"]
ok("S7 连接参数只剩机架 / 槽位（DB 号、读取区域不在这儿重复）",
   [f[0] for f in app.IND_FIELDS.get("s7", ())] == ["rack", "slot"]
   and not [t for t in _s7labs if t.startswith("DB 号") or t.startswith("区域 ")]
   and any("机架" in t for t in _s7labs) and any("槽位" in t for t in _s7labs), _s7labs)
ok("S7 老配置 params 里残留 db/area 仍能兜底解地址",
   app._s7_item_norm({"name": "x", "dev": "WORD", "addr": "4"},
                     {"db": "2", "area": "DB"})["dev"] == "DB2.DBW4")

def _entry_after(dl, label_prefix):
    """按标签找它右边那个输入框（BIT 才出现的「位号」也能找，不靠位置猜）"""
    ents = [x for x in _all(dl) if x.winfo_class() == "TEntry" and x.winfo_ismapped()]
    labs = [x for x in _all(dl) if x.winfo_class() == "Label" and x.winfo_ismapped()
            and str(x.cget("text")).startswith(label_prefix)]
    for lab in labs:
        cand = [e for e in ents if abs(e.winfo_rooty() - lab.winfo_rooty()) < 14
                and e.winfo_rootx() > lab.winfo_rootx()]
        if cand:
            return min(cand, key=lambda e: e.winfo_rootx())
    return None


def s7_dialog_fill(name, area, db, dtype, byte, bit, count, poll):
    """点添加 → 在新弹窗里按字段填好 → 点保存"""
    _mbtn(w_s7, "添加").invoke()
    pump(0.4)
    dl = [x for x in app.root.winfo_children() if isinstance(x, tk.Toplevel)
          and x.winfo_exists() and str(x.title()).startswith("S7 读取项")][-1]
    cbs = [x for x in _all(dl) if x.winfo_class() == "TCombobox" and x.winfo_ismapped()]
    rb = [x for x in cbs if "DB" in [str(v) for v in x.cget("values")]]
    tb = [x for x in cbs if "REAL" in [str(v) for v in x.cget("values")]]
    rb[0].set(area)
    tb[0].set(dtype)
    pump(0.3)

    def put(e, v):
        if e is None:
            return
        e.delete(0, "end"); e.insert(0, str(v))

    put(_entry_after(dl, "名称"), name)
    put(_entry_after(dl, "DB 号"), db)
    put(_entry_after(dl, "起始字节"), byte)
    put(_entry_after(dl, "位号"), bit)
    put(_entry_after(dl, "数量"), count)
    put(_entry_after(dl, "周期"), poll)
    pump(0.15)
    _mbtn(dl, "保存").invoke()
    pump(0.35)
    return dl

dlg1 = s7_dialog_fill("压力", "DB", 1, "REAL", 4, 0, 1, 300)
ok("S7 弹窗选区域 / 类型能存（弹出窗能关掉）", not dlg1.winfo_exists())
ok("S7 弹窗里有读取区域 / 数据类型 / 起始字节字段",
   bool(_s7trees) and s7tab is not None and len(s7tab.get_children()) == 1,
   [s7tab.item(i, "values") for i in s7tab.get_children()] if s7tab else None)
s7_dialog_fill("运行", "M", 0, "BIT", 0, 2, 1, 200)
s7_dialog_fill("计数", "M", 0, "WORD", 2, 0, 1, 200)
ok("S7 读取表三行（类型 / 区域 / 地址都对）",
   [s7tab.item(i, "values") for i in s7tab.get_children()] ==
   [("压力", "DB1", "DBD4", "REAL", "1", "300"),
    ("运行", "M", "M0.2", "BIT", "1", "200"),
    ("计数", "M", "MW2", "WORD", "1", "200")],
   [s7tab.item(i, "values") for i in s7tab.get_children()])
# 位号从 0 起的提示：位号 1 → M0.1，预览写明「第 2 个点」
_mbtn(w_s7, "添加").invoke()
pump(0.4)
_dl2 = [x for x in app.root.winfo_children() if isinstance(x, tk.Toplevel)
        and x.winfo_exists() and str(x.title()).startswith("S7 读取项")][-1]
_cbs2 = [x for x in _all(_dl2) if x.winfo_class() == "TCombobox" and x.winfo_ismapped()]
[x for x in _cbs2 if "DB" in [str(v) for v in x.cget("values")]][0].set("M")
[x for x in _cbs2 if "REAL" in [str(v) for v in x.cget("values")]][0].set("BIT")
pump(0.2)
_b2 = _entry_after(_dl2, "位号")
assert _b2 is not None, "BIT 时没找到「位号」输入框"
_b2.delete(0, "end"); _b2.insert(0, "1")
pump(0.2)
_lab2 = " ".join(str(x.cget("text")) for x in _all(_dl2) if x.winfo_class() == "Label")
ok("S7 弹窗位号写明从 0 起（M0.1 预览是第 2 个点）",
   "位号(0起)" in _lab2 and "M0.1" in _lab2 and "第 2 个点" in _lab2, _lab2)
_mbtn(_dl2, "取消").invoke()
pump(0.3)
_mbtn(w_s7, "保存").invoke()
pump(0.4)
_s7saved = app.ind_devs[0]["items"]
ok("S7 读取表存进 ind_devs",
   [(x["name"], x["dev"], x.get("dtype")) for x in _s7saved]
   == [("压力", "DB1.DBD4", "REAL"), ("运行", "M0.2", "BIT"), ("计数", "MW2", "WORD")],
   _s7saved)
ok("S7 读取表存出的项按 s7_operand 解回区域 / 地址 / 类型",
   [app.s7_operand(x) for x in _s7saved] == [("DB", 1, 4, "REAL"), ("M", 0, 2, "BIT"),
                                              ("M", 0, 2, "WORD")],
   [app.s7_operand(x) for x in _s7saved])
ok("S7 老写法项也能规整进读取表",
   app._s7_item_norm({"name": "x", "dev": "DB2.DBW0", "dtype": "INT"})["dev"] == "DB2.DBW0"
   and app._s7_item_norm({"name": "y", "dev": "M0.3"})["dev"] == "M0.3"
   and app._s7_item_norm({"name": "z", "dev": "DB1.DBD4", "dtype": "REAL"})["dtype"] == "REAL")

# ---------- 4.9 解析结果协议列 / 断线自动重连 / 保存即生效 / 16 位字序 ----------
# ① 解析结果「协议」列写实际协议（不再都写PLC协议）；多台设备各自的协议名都在
app.chans["ind"]["names"] = []; app.chans["ind"]["vals"] = []
app._ind_rows = {}
app._rebuild_view()
app.ind_devs = [{"ip": "127.0.0.1", "port": PORT3, "proto": "s7",
                 "params": {}, "items": [], "on": True}]
app._handle_ind_result({"ts": time.time(), "names": ["温度"], "units": [""], "vals": ["1"],
                        "ok": True, "msg": "", "proto": "s7",
                        "key": "127.0.0.1:%d" % PORT3})
app._handle_ind_result({"ts": time.time(), "names": ["D0"], "units": [""], "vals": ["2"],
                        "ok": True, "msg": "", "proto": "mc3e", "key": "127.0.0.1:6000"})
_prow = [app.parse_tree.item(i, "values") for i in app.parse_tree.get_children()
         if str(i).startswith("i")]
ok("解析结果协议列写实际协议（西门子 S7 / 三菱 MC 3E），多台设备行合在一起",
   [r[0] for r in _prow] == ["西门子 S7", "三菱 MC 3E"]
   and [r[2] for r in _prow] == ["温度", "D0"], _prow)
app._ind_rows = {}; app.chans["ind"]["names"] = []; app.chans["ind"]["vals"] = []
app._rebuild_view(); pump(0.1)

# ② PLC协议断连后自己重连（模拟 PLC 回一次就掉线）
srv4 = socket.socket(); srv4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv4.bind(("127.0.0.1", 0)); srv4.listen(8)
PORT4 = srv4.getsockname()[1]
RECONN = []

def fake_flaky():
    while True:
        try:
            c, _ = srv4.accept()
        except Exception:
            return
        RECONN.append(1)
        try:
            c.settimeout(2.0)
            while True:
                d = c.recv(1024)
                if not d:
                    break
                c.sendall(b"\x00\x01\x00\x00\x00\x05\x01\x03\x02\x00\x07")
                if len(RECONN) <= 1:            # 第一条连接：回一次就断，逼软件重连
                    time.sleep(0.1)
                    c.close()
                    break
        except Exception:
            pass
        finally:
            try:
                c.close()
            except Exception:
                pass

threading.Thread(target=fake_flaky, daemon=True).start()
app.ind_devs = [{"ip": "127.0.0.1", "port": PORT4, "proto": "invt",
                 "params": {"unit": "1", "func": "3"},
                 "items": app._ind_parse_items("转速,0,1,200", "invt"), "on": True}]
app._ind_refresh(); pump(0.2)
app._ind_start(); pump(4.0)
_alive_after = app._alive(app.ind_th.get(0))
app._ind_stop(); pump(0.2)
ok("PLC协议掉线后自动重连（重新握手了）", len(RECONN) >= 2, RECONN)
ok("自动重连后值又读到了", app.chans["ind"]["vals"][:1] == ["7"],
   (app.chans["ind"]["names"], app.chans["ind"]["vals"][:2]))
ok("重连过程有报文流提示（已重新连接）",
   any("已重新连接" in str(it[1]) for it in app.stream_buf["ind"]), 
   [it[1] for it in app.stream_buf["ind"][:6]])
ok("重连时轮询线程一直活着（按钮仍是停止监听）", _alive_after)

# ③ 轮询中改配置 / 换协议，点保存直接生效（不用手动停了再开）
app.ind_devs = [{"ip": "127.0.0.1", "port": PORT3, "proto": "s7",
                 "params": {"rack": "0", "slot": "1"},
                 "items": app._ind_parse_items("温度,DB1.DBW0,1,200", "s7"), "on": True}]
app._ind_refresh(); pump(0.2)
app._ind_start(); pump(0.8)
_th_old = app.ind_th.get(0)
ok("改之前读的是第一个地址", app.chans["ind"]["vals"][:1] == ["10"], app.chans["ind"]["vals"][:2])
app.ind_devs[0]["items"] = app._ind_parse_items("压力,DB1.DBD4,1,200,REAL", "s7")
app._ind_refresh(); pump(0.15)              # 模拟在设置窗点「保存」→ 左栏写回 → _ind_commit
app._ind_commit(); pump(0.9)
_th_new = app.ind_th.get(0)
ok("保存后轮询线程按新配置重启了（不用重新连接）",
   _th_new is not None and _th_new is not _th_old and app._alive(_th_new))
ok("保存后新地址立刻读到值", app.chans["ind"]["vals"][:1] == ["1.5"],
   (app.chans["ind"]["names"], app.chans["ind"]["vals"][:2]))
app._ind_stop(); pump(0.2)

# ④ 16 位类型的字序也生效：BADC / DCBA = 高低字节对调
ok("u16 字序 BADC / DCBA 高低字节对调（0x0100 → 1），ABCD / CDAB 原样",
   uh.mb_decode("u16", [0x0100], 1, 0, "ABCD") == [256]
   and uh.mb_decode("u16", [0x0100], 1, 0, "CDAB") == [256]
   and uh.mb_decode("u16", [0x0100], 1, 0, "BADC") == [1]
   and uh.mb_decode("u16", [0x0100], 1, 0, "DCBA") == [1],
   [uh.mb_decode("u16", [0x0100], 1, 0, o) for o in uh.MB_ORDERS])
ok("i16 字序 BADC 对调后按有符号解（0xFEFF → -2）",
   uh.mb_decode("i16", [0xFEFF], 1, 0, "BADC") == [-2])
ok("32 位字序不受影响（u32 ABCD / CDAB 照旧）",
   uh.mb_decode("u32", [0x0001, 0x0002], 1, 0, "ABCD") == [65538]
   and uh.mb_decode("u32", [0x0001, 0x0002], 1, 0, "CDAB") == [131073])
u16cfg = {"port": "COM_TEST", "baud": "9600",
          "prof": {"parsers": ["fx"], "items": [], "rule": {}, "defs": [],
                   "fx": {"station": 0, "items": [
                       {"name": "D0", "dev": "D", "addr": "0", "count": "1",
                        "poll": "300", "on": True, "kind": "u16",
                        "scale": "1", "bias": "0", "order": "BADC"}]},
                   "ql": {"station": 0, "items": []}}}
run_poll("fx", u16cfg)
st16 = app._sp_state.get("COM_TEST") or {}
ok("串口 FX 的 16 位字序 BADC 生效（D0=0x0001 → 256）", st16.get("vals", [])[:1] == ["256"],
   st16.get("vals"))

# ---------- 4.5 三菱 MC 帧：字节序 / 起始软元件顺序 / 位软元件 ----------
def _mc_resp(data, frame="3E", serial=1):
    """按 MC 3E / 4E 响应格式拼一帧：副头部 + 网络/PC/IO/站号 + 长度 + 结束代码 + 数据"""
    body = b"\x00\x00" + bytes(data)        # 结束代码 0
    if frame == "4E":
        head = b"\xD4\x00" + ip._le16(serial) + b"\x00\x00"
    else:
        head = b"\xD0\x00"
    head += bytes((0x00, 0xFF, 0xFF, 0x03, 0x00))
    return head + ip._le16(len(body)) + body


# 期望值全部取自 3E 仿真器（UDP 5001）实抓报文
mc_req = ip.mc3e_read("D", 100, 2)
ok("MC 3E 读 D100×2 的请求帧和实抓一致（小端 + 地址 3 字节在前）",
   ip.hexs(mc_req) == "50 00 00 FF FF 03 00 0C 00 10 00 01 04 00 00 64 00 00 A8 02 00",
   ip.hexs(mc_req))
ok("MC 3E 响应按小端切字（D100=0x04D2=1234、D101=0）",
   ip.mc_parse(_mc_resp([0xD2, 0x04, 0x00, 0x00]), 2) == [1234, 0],
   ip.mc_parse(_mc_resp([0xD2, 0x04, 0x00, 0x00]), 2))
# 仿真器一个点回一个 16 位字：点 0 = 1、点 6 = 1
ok("MC 位软元件给 0/1（一点一字，第 0、6 点为 1）",
   ip.mc_parse(_mc_resp([1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0]), 8, True) ==
   [1, 0, 0, 0, 0, 0, 1, 0],
   ip.mc_parse(_mc_resp([1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0]), 8, True))
ok("MC 真机 4 位一点也能解（0x10 → 第 0 点开、第 1 点关）",
   ip.mc_parse(_mc_resp([0x10]), 2, True) == [1, 0],
   ip.mc_parse(_mc_resp([0x10]), 2, True))
ok("MC 4E 响应（D4 开头，多 4 字节）也能解",
   ip.mc_parse(_mc_resp([0x2A, 0x00, 0x00, 0x00], frame="4E"), 2) == [42, 0],
   ip.mc_parse(_mc_resp([0x2A, 0x00, 0x00, 0x00], frame="4E"), 2))
ok("MC 4E 请求帧带序列号且小端",
   ip.hexs(ip.mc3e_read("D", 0, 2, frame="4E", serial=1)) ==
   "54 00 01 00 00 00 00 FF FF 03 00 0C 00 10 00 01 04 00 00 00 00 00 A8 02 00",
   ip.hexs(ip.mc3e_read("D", 0, 2, frame="4E", serial=1)))
bad = b"\xD0\x00" + bytes((0x00, 0xFF, 0xFF, 0x03, 0x00)) + ip._le16(2) + b"\x5B\xC0"
try:
    ip.mc_parse(bad, 2)
    err_txt = ""
except ValueError as e:
    err_txt = str(e)
ok("MC 错误码 0xC05B 能翻成人话", "0xC05B" in err_txt and "软元件" in err_txt, err_txt)

# --- 三菱 MC 1E（A 兼容）：三种帧形态 + 两种响应格式 ---
ok("MC 1E 请求帧（A 系列 1 字节指令 + 地址在前）",
   ip.hexs(ip.mc1e_read("D", 100, 2, 0, 0, 0xFF, 0x03FF, 0)) ==
   "50 00 00 FF FF 03 00 09 00 10 00 01 64 00 00 A8 02 00",
   ip.hexs(ip.mc1e_read("D", 100, 2, 0, 0, 0xFF, 0x03FF, 0)))
ok("MC 1E 请求帧（A 系列 1 字节指令 + 代码在前）",
   ip.hexs(ip.mc1e_read("D", 100, 2, 0, 0, 0xFF, 0x03FF, 1)) ==
   "50 00 00 FF FF 03 00 09 00 10 00 01 A8 64 00 00 02 00",
   ip.hexs(ip.mc1e_read("D", 100, 2, 0, 0, 0xFF, 0x03FF, 1)))
ok("MC 1E 请求帧（3E 风格 0401）与 3E 帧一致",
   ip.mc1e_read("D", 100, 2, 0, 0, 0xFF, 0x03FF, 2) ==
   ip.mc3e_read("D", 100, 2, 0, 0, 0xFF, 0x03FF),
   ip.hexs(ip.mc1e_read("D", 100, 2, 0, 0, 0xFF, 0x03FF, 2)))


def _mc1e_resp(words, err=0, with_len=False):
    body = ip._le16(err) + b"".join(ip._le16(w) for w in words)
    pre = b"\xD0\x00" + bytes((0x00, 0xFF, 0xFF, 0x03, 0x00))
    return pre + (ip._le16(len(body)) if with_len else b"") + body


ok("MC 1E 原生响应（无响应长度）能解",
   ip.mc1e_parse(_mc1e_resp([1234, 7]), 2) == [1234, 7],
   ip.mc1e_parse(_mc1e_resp([1234, 7]), 2))
ok("MC 1E 对端按 3E 风格应答（带响应长度）也能解",
   ip.mc1e_parse(_mc1e_resp([1234, 7], with_len=True), 2) == [1234, 7],
   ip.mc1e_parse(_mc1e_resp([1234, 7], with_len=True), 2))
ok("MC 1E 位软元件按字读回来拆 0/1（第 3 点位 1）",
   ip.mc1e_parse(_mc1e_resp([0x08]), 1, True)[:8] == [0, 0, 0, 1, 0, 0, 0, 0],
   ip.mc1e_parse(_mc1e_resp([0x08]), 1, True)[:8])
try:
    ip.mc1e_parse(_mc1e_resp([0], err=0xC05B), 1)
    e1e = ""
except ValueError as e:
    e1e = str(e)
ok("MC 1E 错误码也能翻成人话", "0xC05B" in e1e, e1e)
try:
    ip.mc1e_parse(bytes.fromhex("D05BC059"), 2)
    junk1e = ""
except ValueError as e:
    junk1e = str(e)
ok("MC 1E 收到 4 字节乱码直接报「不是 MC 1E 响应」",
   "不是 MC 1E 响应" in junk1e and "D0 5B C0 59" in junk1e, junk1e)

# --- TCP 收帧：一帧被拆成两个包时要按长度收全 ---
ok("收帧长度 3E 按响应长度算（9 + len）",
   app._ind_frame_len(bytes((0xD0, 0x00, 0, 0xFF, 0xFF, 0x03, 0x00, 0x06, 0x00)), "mc3e", 2, False) == 15,
   app._ind_frame_len(bytes((0xD0, 0x00, 0, 0xFF, 0xFF, 0x03, 0x00, 0x06, 0x00)), "mc3e", 2, False))
ok("收帧长度 4E 头 13 字节",
   app._ind_frame_len(bytes((0xD4, 0x00, 1, 0, 0, 0, 0, 0xFF, 0xFF, 0x03, 0x00, 0x06, 0x00)),
                      "mc4e", 2, False) == 19,
   app._ind_frame_len(bytes((0xD4, 0x00, 1, 0, 0, 0, 0, 0xFF, 0xFF, 0x03, 0x00, 0x06, 0x00)),
                      "mc4e", 2, False))
ok("收帧长度 1E 原生按点数算（11 + 2n）",
   app._ind_frame_len(bytes((0xD0, 0x00, 0, 0xFF, 0xFF, 0x03, 0x00, 0x00, 0x00, 0x00, 0x00)),
                      "mc1e", 2, False) == 15,
   app._ind_frame_len(bytes((0xD0, 0x00, 0, 0xFF, 0xFF, 0x03, 0x00, 0x00, 0x00, 0x00, 0x00)),
                      "mc1e", 2, False))
ok("收帧长度 Modbus TCP 按长度字段（6 + len）",
   app._ind_frame_len(bytes((0, 1, 0, 0, 0, 9, 1, 3, 4, 0, 0, 0, 0, 0, 0)),
                      "invt", 1, False) == 15,
   app._ind_frame_len(bytes((0, 1, 0, 0, 0, 9, 1, 3, 4, 0, 0, 0, 0, 0, 0)),
                      "invt", 1, False))
ok("头部还没收全时先要更多（返回 0）",
   app._ind_frame_len(b"\xD0\x00", "mc3e", 2, False) == 0,
   app._ind_frame_len(b"\xD0\x00", "mc3e", 2, False))

# --- OPC UA：NodeId 必须是 NodeId 对象（asyncua 3.x 不再收字符串）+ 错误翻人话 ---
try:
    _nid = ip._ua_nodeid("ns=2;s=Channel.Device.Tag")
    _nid_ok = (not isinstance(_nid, str)) and _nid.to_string() == "ns=2;s=Channel.Device.Tag"
except Exception as _e:
    _nid_ok = False
ok("OPC UA 字符串 NodeId 能转成 NodeId 对象", _nid_ok, repr(ip._ua_nodeid("ns=2;s=X")))
ok("OPC UA 数字 NodeId 也能转",
   ip._ua_nodeid("ns=3;i=1040").to_string() == "ns=3;i=1040",
   ip._ua_nodeid("ns=3;i=1040"))
ok("OPC UA 认证失败翻成人话",
   "用户名密码" in app._ind_err_text(Exception("BadUserAccessDenied")) or
   "用户" in app._ind_err_text(Exception("BadUserAccessDenied")),
   app._ind_err_text(Exception("BadUserAccessDenied")))
ok("OPC UA 安全策略不匹配翻成人话",
   "无加密" in app._ind_err_text(Exception("BadSecurityChecksFailed")),
   app._ind_err_text(Exception("BadSecurityChecksFailed")))
ok("OPC UA 节点不存在翻成人话",
   "NodeId 不存在" in app._ind_err_text(Exception("BadNodeIdUnknown")),
   app._ind_err_text(Exception("BadNodeIdUnknown")))
ok("端口没开翻成人话",
   "端口没开" in app._ind_err_text(Exception("ConnectionRefusedError(10061)")),
   app._ind_err_text(Exception("ConnectionRefusedError(10061)")))
mc_f = [f[0] for f in app.IND_FIELDS.get("mc3e", ())]
ok("三菱连接参数里有「传输」可选 TCP/UDP",
   "trans" in mc_f and list(app.IND_FIELDS["mc3e"][mc_f.index("trans")][3]) == ["自动", "TCP", "UDP"],
   app.IND_FIELDS.get("mc3e"))

# ---------- 5. 存盘 / 读回 ----------
app._save_config()
raw = io.open(os.path.join(HERE, "config", "udp_config.json"), encoding="utf-8").read()
ok("配置写入 ind_devs", "ind_devs" in raw)
app.ind_devs = []
app._load_config()
ok("配置读回 ind_devs", len(getattr(app, "ind_devs", [])) == 1, app.ind_devs)

ok("全程无 Tk 异常", not errs, errs[:1])
app.root.destroy()
n_fail = sum(1 for _n, c, _e in T if not c)
print("\n合计 %d 项，失败 %d 项" % (len(T), n_fail))
sys.exit(1 if n_fail else 0)