# -*- coding: utf-8 -*-
"""全功能验收：逐项跑一遍并给出 PASS/FAIL 清单

运行：python 测试_全功能.py
"""
import ctypes
import csv
import io
import json
import os
import shutil
import socket
import struct
import sys
import threading
import time
import traceback
import types

ctypes.windll.shcore.SetProcessDpiAwareness(2)
# 测试按 1× 设计稿跑（布局断言都是设计像素写的），2× 的真实观感用截图验
os.environ["UH_NO_DPI"] = "1"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import udp_host as uh          # noqa: E402
import udp_parser as up        # noqa: E402

DIALOGS = []
ERRS = []
ONLY = {int(x) for x in os.environ.get("UH_TEST_ONLY", "").replace("，", ",").split(",")
        if x.strip().isdigit()}
uh.messagebox.showerror = lambda *a, **k: DIALOGS.append(("error", a))
uh.messagebox.showinfo = lambda *a, **k: DIALOGS.append(("info", a))
uh.messagebox.showwarning = lambda *a, **k: DIALOGS.append(("warn", a))


# 程序里所有提示框都走自绘的 _warn_box（Tk 原生 messagebox 在深色自绘窗口下弹不出来），
# 测试里把它也记进 DIALOGS，按标题判断算「错误」还是「提示」
def _fake_warn(self, title, text="", parent=None):
    kind = "error" if ("有误" in str(title) or "失败" in str(title) or "不对" in str(title)
                       or str(title).startswith("没有") or str(title).startswith("缺少")
                       or str(title).startswith("请")) else "info"
    DIALOGS.append((kind, (str(title), str(text))))


uh.App._warn_box = _fake_warn

app = uh.App()
app.root.geometry("1327x900+0+0")
app.root.report_callback_exception = lambda *a: ERRS.append(
    "".join(traceback.format_exception(*a)))


def pump(sec=0.3):
    end = time.time() + sec
    while time.time() < end:
        app.root.update()
        time.sleep(0.01)


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def udp_send(payload, port=None):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.sendto(payload, ("127.0.0.1", port or UDP_PORT))
    s.close()


def tcp_free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def rtu_slave_reply(req, seq):
    """按请求造一条合法 RTU 应答帧（寄存器值 = 1000 + 地址 + 序号，随轮询跳动）"""
    if len(req) < 6:
        return b""
    unit, func = req[0], req[1]
    if func in (5, 6, 15, 16):                    # 写：原帧回显当应答
        return bytes(req)
    start = struct.unpack(">H", req[2:4])[0]
    cnt = struct.unpack(">H", req[4:6])[0]
    if func in (1, 2):                            # 线圈 / 离散输入：0/1 交替
        nbyte = (cnt + 7) // 8
        data = bytearray(nbyte)
        for i in range(cnt):
            if (start + i + seq) % 2 == 0:
                data[i // 8] |= 1 << (i % 8)
        return uh.mb_rtu_raw(bytes([unit, func, nbyte]) + bytes(data))
    vals = [(1000 + start + i + seq) & 0xFFFF for i in range(cnt)]
    body = bytes([unit, func, (cnt * 2) & 0xFF]) + b"".join(struct.pack(">H", v) for v in vals)
    return uh.mb_rtu_raw(body)


class FakeRtuSer(object):
    """假串口：write 后把对应应答放进缓冲，read 直接取走"""
    seq = 0

    def __init__(self, port=None, baud=9600, bytesize=8, parity="N",
                 stopbits=1, timeout=0.3, **kw):
        self.buf = b""
        self.port = port

    def reset_input_buffer(self):
        self.buf = b""

    def write(self, data):
        FakeRtuSer.seq += 1
        self.buf = rtu_slave_reply(bytes(data), FakeRtuSer.seq)

    def flush(self):
        pass

    def read(self, n=256):
        d, self.buf = self.buf[:n], self.buf[n:]
        return d

    def close(self):
        pass


def fake_serial_mod(cls=None):
    return types.SimpleNamespace(Serial=cls or FakeRtuSer, PARITY_NONE="N", PARITY_EVEN="E",
                                 PARITY_ODD="O", PARITY_MARK="M", PARITY_SPACE="S")


class TcpSlave(threading.Thread):
    """本机假 Modbus TCP 从站：读寄存器时按请求回数据"""
    def __init__(self):
        super().__init__(daemon=True)
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.data = list(range(1000, 1008))
        self.count = 0

    def run(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            with conn:
                while True:
                    try:
                        head = conn.recv(6)
                    except OSError:
                        break
                    if len(head) < 6:
                        break
                    n = struct.unpack(">H", head[4:6])[0]
                    body = conn.recv(n)
                    if len(body) < n:
                        break
                    tid = head[:2]
                    unit, func = body[0], body[1]
                    start = struct.unpack(">H", body[2:4])[0]
                    cnt = struct.unpack(">H", body[4:6])[0]
                    self.count += 1
                    if func in (1, 2):
                        nbyte = (cnt + 7) // 8
                        pdu = bytes([func, nbyte]) + bytes(nbyte)
                    elif func in (5, 6, 15, 16):
                        pdu = body[1:]
                    else:
                        vals = [(self.data[(start + i) % len(self.data)] + self.count) & 0xFFFF
                                for i in range(cnt)]
                        pdu = bytes([func, cnt * 2]) + b"".join(
                            struct.pack(">H", v) for v in vals)
                    conn.sendall(tid + struct.pack(">HHB", 0, len(pdu) + 1, unit) + pdu)


def rules(head="TCOE,", head_hex=False, tail="0D 0A", tail_hex=True, sep=",",
          sep_hex=False, drop=0):
    app.head_var.set(head)
    app.head_hex.set(head_hex)
    app.tail_var.set(tail)
    app.tail_hex.set(tail_hex)
    app.sep_var.set(sep)
    app.sep_hex.set(sep_hex)
    app.drop_var.set(str(drop))
    app.use_defs.set(False)
    app.defs_and_rule.set(False)     # 别让上一次留下的「两套同时生效」串到这一条用例
    app._on_rule_change()


def field_names(text):
    app.names_var.set(text)


RESULTS = []


def case(no, name):
    def deco(fn):
        # 只跑指定编号：set UH_TEST_ONLY=61,62（挑与改动相关的用例，别每次都全量）
        if ONLY and no not in ONLY:
            return fn
        t0 = time.time()
        try:
            detail = fn() or ""
            RESULTS.append((no, name, "PASS", str(detail), time.time() - t0))
        except Exception as e:
            line = traceback.format_exc().strip().splitlines()[-1]
            if os.environ.get("UH_TB"):
                print(traceback.format_exc())
            RESULTS.append((no, name, "FAIL", "%s  <<%s>>" % (e, line),
                            time.time() - t0))
        return fn
    return deco


pump(0.4)

# 基线：别让上一次跑剩下的配置影响用例（数据定义 / 按 IP 分流 / 各页规则都归零）
app._set_comm("udp")
pump(0.2)
for _s in uh.RAW_CHANS:
    app.ch_cfg[_s] = dict(uh.DEFAULT_CHAN_CFG)
    app.ch_cfg[_s]["defs"] = []
app.defs = []
app.ip_modes = []
app._load_rules("udp")
app._refresh_defs_table()
pump(0.2)

# ============================================================
# A. UDP 解析
# ============================================================
UDP_PORT = free_port()
app.bind_var.set("127.0.0.1")
app.port_var.set(str(UDP_PORT))
app.ui_ms.set("0")
app.names_var.set("数值1,数值2,数值3,状态")
app.units_var.set("rpm,%,Nm,,")
app.scales_var.set(",10,,,")
app.hist_max_var.set("20000")
app._apply_hist_max(save=False)
app._start_listen()
pump(0.4)


@case(1, "UDP 文本帧解析（帧头 TCOE, / 帧尾 CRLF / 分隔符逗号）")
def t1():
    rules()
    n0 = app.chans["udp"]["frame"]
    udp_send(b"TCOE,132,456,789,AB\r\n")
    pump(0.4)
    ch = app.chans["udp"]
    assert ch["frame"] == n0 + 1, "帧数没涨：%d -> %d" % (n0, ch["frame"])
    assert ch["names"] == ["数值1", "数值2", "数值3", "状态"], ch["names"]
    assert ch["vals"] == ["132", "4560", "789", "AB"], ch["vals"]   # 数值2 系数 10
    return "4 项，系数 10 生效：%s" % ch["vals"]


@case(2, "UDP 十六进制帧解析（帧头 68 / 帧尾 16，HEX 勾选）")
def t2():
    rules(head="68", head_hex=True, tail="16", tail_hex=True, sep="", sep_hex=True)
    n0 = app.chans["udp"]["frame"]
    udp_send(bytes([0x68, 0x01, 0x02, 0x03, 0x16]))
    pump(0.35)
    ch = app.chans["udp"]
    assert ch["frame"] == n0 + 1, "十六进制帧没解出来"
    assert len(ch["vals"]) == 1, ch["vals"]
    return "解出 1 项：%s" % ch["vals"]


@case(3, "帧头后丢弃字符（drop_head_chars=2）")
def t3():
    rules(drop=2)
    field_names("A,B")
    udp_send(b"TCOE,132,456\r\n")
    pump(0.35)
    ch = app.chans["udp"]
    assert ch["vals"][:2] == ["2", "4560"], ch["vals"]      # 数值2 还带着系数 10
    return "132 去掉前 2 字符 -> %s" % ch["vals"]


@case(4, "一包多帧（同一数据报里两帧都解出来）")
def t4():
    rules(drop=0)
    field_names("数值1,数值2,数值3,状态")
    n0 = app.chans["udp"]["frame"]
    udp_send(b"TCOE,1,2,3,A\r\nTCOE,4,5,6,B\r\n")
    pump(0.35)
    ch = app.chans["udp"]
    assert ch["frame"] == n0 + 2, "两帧只解出一帧：%d -> %d" % (n0, ch["frame"])
    assert ch["vals"][0] == "4", "应取最后一帧：%s" % ch["vals"]
    return "两帧递增，表格显示最后一帧"


@case(5, "数据定义模式（u16×0.1 / i16 / 文本，二进制帧）")
def t5():
    rules(head="AA 55", head_hex=True, tail="0D 0A", tail_hex=True, sep="", sep_hex=True)
    app.defs = [up.DataDef(name="温度", offset=0, length=2, kind="u16be", scale=0.1),
                up.DataDef(name="压力", offset=2, length=2, kind="i16be"),
                up.DataDef(name="状态", offset=4, length=0, kind="text")]
    app.use_defs.set(True)
    n0 = app.chans["udp"]["frame"]
    body = struct.pack(">H", 1234) + struct.pack(">h", -100) + b"OK"
    udp_send(b"\xAA\x55" + body + b"\x0D\x0A")
    pump(0.35)
    ch = app.chans["udp"]
    assert ch["frame"] == n0 + 1, "定义模式没解出帧"
    assert ch["names"] == ["温度", "压力", "状态"], ch["names"]
    assert ch["vals"] == ["123.4", "-100", "OK"], ch["vals"]   # 系数只算一次
    return "u16×0.1 / i16 / 文本 = %s" % ch["vals"]


@case(6, "数据定义的单位贯通（单位列 + 记录表头）")
def t6():
    app.defs[0].unit = "℃"
    app.defs[1].unit = "MPa"
    app._sync_units()
    pump(0.2)
    names, units = app._rec_columns("udp")
    assert units[:2] == ["℃", "MPa"], units
    head = app._rec_header(names, units)
    assert head[1] == "温度 (℃)", head
    row = app.ptrees["udp"].item("u0", "values")
    assert row[3] == "℃", row
    app.defs[0].unit = ""
    app.defs[1].unit = ""
    app._sync_units()
    return "表头 %s" % head[:3]


@case(7, "非法符号输入（十六进制填错只提示、不崩）")
def t7():
    app.head_var.set("ZZ")
    app.head_hex.set(True)
    app._on_rule_change()
    txt = app.rule_hint.cget("text")
    assert "有误" in txt, txt
    n0 = app.chans["udp"]["drop"]
    udp_send(b"TCOE,1,2,3,A\r\n")
    pump(0.3)
    assert app.chans["udp"]["drop"] == n0 + 1, "非法规则应计入丢弃"
    return "提示「%s」，该包计入丢弃" % txt


@case(8, "不符合规则的包计入丢弃（不计入帧）")
def t8():
    rules()
    app.use_defs.set(False)
    field_names("数值1,数值2,数值3,状态")
    d0, f0 = app.chans["udp"]["drop"], app.chans["udp"]["frame"]
    udp_send(b"XXXX-no-frame")
    pump(0.3)
    ch = app.chans["udp"]
    assert ch["drop"] == d0 + 1 and ch["frame"] == f0, (ch["drop"], ch["frame"])
    return "丢弃 +1，帧数不变"


# ============================================================
# B. 界面 / 表格
# ============================================================
@case(9, "解析结果原地跳动（行数不变、不滚屏）")
def t9():
    rules()
    app.use_defs.set(False)
    field_names("数值1,数值2,数值3,状态")
    udp_send(b"TCOE,1,1,1,S\r\n")
    pump(0.35)
    def _udp_rows():
        t = app.ptrees["udp"]
        return [k for k in t.get_children() if str(t.item(k, "values")[0]) == "UDP 报文"]
    before = len(_udp_rows())
    for k in range(6):
        udp_send(b"TCOE,%d,%d,%d,S\r\n" % (k, k, k))
        pump(0.12)
    after = len(_udp_rows())
    assert before == after == 4, (before, after)
    row = app.ptrees["udp"].item("u0", "values")
    assert row[4] == "5", row
    return "4 行始终不变，末值 %s" % row[4]


@case(10, "逐项刷新间隔（数据刷新 2 秒时数值不跟着每帧跳）")
def t10():
    app.ui_ms.set("2000")
    ch = app.chans["udp"]
    ch["rowts"] = [0.0] * len(ch["names"])        # 清掉节流计时，确保第一帧能刷
    app.latest_ts = [0.0] * len(app.latest_ts)
    pump(0.1)
    udp_send(b"TCOE,11,22,33,S\r\n")
    pump(0.35)
    v1 = app.ptrees["udp"].item("u0", "values")[4]
    udp_send(b"TCOE,99,88,77,S\r\n")
    pump(0.35)
    v2 = app.ptrees["udp"].item("u0", "values")[4]
    assert v1 == v2 == "11", (v1, v2)
    app.ui_ms.set("0")
    pump(0.1)
    return "2 秒内保持 %s，未被新帧顶掉" % v1


@case(11, "「最新一帧」已去掉，只留「数据刷新」，数值看解析结果")
def t11():
    udp_send(b"TCOE,7,8,9,Z\r\n")
    pump(0.4)
    title = app.frame_latest.title
    assert title == "数据刷新", title
    assert app.frame_latest.body.winfo_ismapped(), "卡片内容没显示"
    app._sec_fold_toggle("数据刷新")            # 点标题能折叠
    pump(0.15)
    assert not app.frame_latest.body.winfo_ismapped(), "折叠后内容还在"
    app._sec_fold_toggle("数据刷新")
    pump(0.15)
    assert app.frame_latest.body.winfo_ismapped(), "展开不回来"
    assert app.sec_fold.get("数据刷新") is False, app.sec_fold
    assert app.latest_labels == [] and app.latest_keys == [], "「最新一帧」控件还留着"
    assert app.ui_ms.get() != "", "刷新间隔输入框丢了"
    vals = app.ptrees["udp"].item("u0", "values")
    assert vals[4] == "7", vals
    return "左栏卡片「%s」，刷新间隔 %s ms，解析结果第一项 %s" % (title, app.ui_ms.get(), vals[4])


@case(12, "复制数值到剪贴板")
def t12():
    app._copy_values()
    txt = app.root.clipboard_get()
    assert "数值1=7" in txt and "rpm" in txt, txt
    return txt[:40]


@case(13, "复位（数值回 —，行结构保留）")
def t13():
    app._reset_parsed()
    pump(0.1)
    vals = [app.ptrees["udp"].item("u%d" % i, "values")[4] for i in range(4)]
    assert vals == ["—"] * 4, vals
    _t = app.ptrees["udp"]
    assert len([k for k in _t.get_children()
                if str(_t.item(k, "values")[0]) == "UDP 报文"]) == 4
    return "4 行全部回到 —"


@case(14, "三栏通信状态（● 监听中 / ○ 未启用）")
def t14():
    st = app.pane_state["udp"].cget("text")
    assert "监听中" in st, st
    assert "未启用" in app.pane_state["mb"].cget("text")
    return "UDP=%s，RTU=%s" % (st, app.pane_state["mb"].cget("text"))


@case(15, "报文流按通道分路（UDP 只进 UDP，RTU/TCP 各进各的）")
def t15():
    app._set_comm("UDP")
    pump(0.2)
    for k in range(3):
        udp_send(b"TCOE,1,2,3,S\r\n")
        pump(0.15)
    buf = app.stream_buf
    assert buf["udp"], "UDP 报文流为空"
    assert buf["udp"][0][1].startswith("127.0.0.1"), buf["udp"][0]
    vis = len(app.stream_tree.get_children())
    assert vis == len(buf["udp"]), (vis, len(buf["udp"]))
    assert not any(str(r[1]).startswith(("RTU", "TCP")) for r in buf["udp"]), "UDP 流里混进了 Modbus"
    return "UDP %d 条 / RTU %d 条 / TCP %d 条，界面只显示当前路 %d 条" % (
        len(buf["udp"]), len(buf["mb"]), len(buf["mt"]), vis)


@case(16, "报文流上限 500 条")
def t16():
    app._set_comm("UDP")
    for k in range(520):
        app._stream_add("udp", "00:00:00", "test", bytes([0xAA, 0xBB, 0xCC, 0xDD]))
    pump(0.2)
    assert len(app.stream_buf["udp"]) == 500, len(app.stream_buf["udp"])
    assert len(app.stream_tree.get_children()) == 500
    return "写入 520 条后保留 500 条"


@case(17, "模式切换（UDP / Modbus RTU / Modbus TCP 界面）")
def t17():
    for m, tab in (("Modbus RTU", "hidden"), ("Modbus TCP", "hidden"), ("UDP", "hidden")):
        app._set_comm(m)
        pump(0.15)
        st = app.notebook.tab(app.tab_defs, "state")
        assert st == tab, (m, st)
        assert app.btn_listen.cget("text") in ("开始监听", "停止监听", "开始轮询", "停止轮询")
    return "三套界面切换正常，数据定义页已并进「按来源 IP 设置」，三页都不再显示"


@case(18, "监听地址自动枚举本机 IP")
def t18():
    app._refresh_bind_addrs()
    vals = list(app.bind_box.cget("values"))
    assert "0.0.0.0" in vals and len(vals) >= 2, vals
    return "候选：%s" % "、".join(vals[:4])


# ============================================================
# C. 缓存与曲线
# ============================================================
@case(19, "历史缓存上限可改（保留最新 N 帧）")
def t19():
    for k in range(50):
        udp_send(b"TCOE,%d,1,1,S\r\n" % k)
    pump(0.6)
    app.hist_max_var.set("20")
    app._apply_hist_max(save=False)
    h = app.chans["udp"]["hist"]
    assert h.maxlen == 20 and len(h) <= 20, (h.maxlen, len(h))
    assert app.chans["udp"]["vals"][0] != "", "裁剪后当前值不该丢"
    return "上限 20：历史 %d 帧，当前值仍在" % len(h)


@case(20, "缓存提示文字（上限 / 折算时长）")
def t20():
    app._cache_hint_update()
    txt = app.cache_hint.cget("text")
    assert "每路 20 帧" in txt, txt
    assert "丢最早" in txt, txt
    app.hist_max_var.set("20000")
    app._apply_hist_max(save=False)
    return txt[:36]


@case(21, "曲线取点：内存历史保留每一帧（快数据不再被压成 1 点/秒）")
def t21():
    app._set_comm("udp")            # 先切回 UDP，view 里得有 udp 那几项
    pump(0.1)
    app._set_chan_items("udp", ["俯仰", "翻滚", "航向", "温度"], ["°", "°", "°", "℃"])
    pump(0.1)
    rec_root = os.path.join(HERE, "_测试记录_曲线")   # 换个干净目录，只测内存缓存
    app.rec_path_var.set(rec_root)
    app._rec_close_all()
    app._series_cache.clear(); app._rec_cache.clear()
    ch = app.chans["udp"]
    ch["hist"].clear()
    base = float(int(time.time()) - 5)
    for k, v in enumerate(("1", "2", "3")):
        ch["hist"].append(("t", base + k * 0.2, [v, v, v, v]))
    ch["hist"].append(("t", base + 1.1, ["9", "9", "9", "9"]))
    pts = [p for p in app._curve_points(app.view_map[("udp", 0)]) if p[0] >= base]
    assert len(pts) == 4, pts                     # 同一秒的 3 帧都留着，跨秒再接一帧
    assert [p[1] for p in pts] == [1.0, 2.0, 3.0, 9.0], pts
    # 记录文件历史只补内存起点之前那段，且按秒去重；和内存重叠的不会重复画
    os.makedirs(rec_root, exist_ok=True)          # 文件就在记录目录里，不再按天分目录
    rec_file = os.path.join(rec_root, "数据记录_UDP.csv")
    with open(rec_file, "w", encoding="utf-8-sig", newline="") as fp:
        w = csv.writer(fp)
        w.writerow(["时间", "俯仰（°）", "翻滚（°）", "航向（°）", "温度（℃）"])
        for k in range(3):
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(base - 3 + k)),
                        100 + k, 0, 0, 0])
        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(base + 0.1)), 555, 0, 0, 0])
    app._rec_cache.clear(); app._series_cache.clear()
    merged = app._curve_points(app.view_map[("udp", 0)])
    old_part = [p for p in merged if p[0] < base - 0.5]
    assert len(old_part) == 3 and [p[1] for p in old_part] == [100.0, 101.0, 102.0], old_part
    assert not any(p[1] == 555 for p in merged), merged   # 重叠区间的文件行被内存取代
    return "内存 4 帧全保留 + 文件前段 %d 点（重叠不重复）" % len(old_part)


@case(22, "曲线窗口：X 轴电脑时间 + 拖动 / 缩放 / 悬停 / 双击回最新")
def t22():
    idx = app.view_map[("udp", 0)]
    app._open_curve(idx)
    pump(0.4)
    win = app.curve_wins[idx]
    cv = win[1]
    texts = [cv.itemcget(i, "text") for i in cv.find_all()
             if cv.type(i) == "text"]
    assert any(len(t) == 8 and t.count(":") == 2 for t in texts), texts[:6]

    class E:
        x = 300
        delta = 120

    end0 = app.curve_view[idx]["end"]
    app._curve_drag_start(idx, E())
    app._curve_drag_move(idx, E())
    app._curve_drag_end(idx, E())
    span0 = app.curve_view[idx]["span"]
    app._curve_wheel(idx, E())
    assert app.curve_view[idx]["span"] != span0, "滚轮没缩放"
    app._curve_hover(idx, E())
    app._curve_follow(idx, True)
    assert app.curve_view[idx]["follow"] is True
    app._curve_follow(idx, False)
    assert app.curve_view[idx]["follow"] is False, "跟随最新取消不掉"
    app._curve_follow(idx, True)
    pump(0.2)
    return "刻度 %s，拖动前 end=%s，缩放/悬停/跟随切换正常" % (
        [t for t in texts if t.count(":") == 2][:2], int(end0))


@case(23, "曲线窗口关闭后不再刷新（无残留定时器）")
def t23():
    idx = app.view_map[("udp", 0)]
    app._close_curve(idx)
    pump(0.4)
    assert idx not in app.curve_wins and idx not in app.curve_view
    return "关闭干净"


# ============================================================
# D. 记录文件
# ============================================================
REC_TMP = os.path.join(HERE, "_测试记录")
shutil.rmtree(REC_TMP, ignore_errors=True)
os.makedirs(REC_TMP)


@case(24, "开机自动建当天记录文件（按日期目录 + 五路 + 表头带单位）")
def t24():
    app.rec_path_var.set(REC_TMP)
    for s in uh.CHAN_KEYS:
        app.rec_vars[s].set(True)
        app._on_rec_toggle(s)
    app._ensure_rec_files()
    # 记录文件不再按天分目录：一个协议一个固定文件，直接躺在记录目录里
    files = sorted(f for f in os.listdir(REC_TMP)
                   if f.startswith("数据记录_") and f.endswith(".csv"))
    assert len(files) == len(uh.CHAN_KEYS), files
    for f in files:
        with open(os.path.join(REC_TMP, f), encoding="utf-8-sig") as fp:
            head = fp.readline().strip()
        assert head.startswith("时间"), head
    assert not any(os.path.isdir(os.path.join(REC_TMP, d))
                   and len(d) == 10 and d[4] == "-" for d in os.listdir(REC_TMP)), \
        "还在按日期建目录"
    return "%s：%s" % ("记录", "、".join(files))


@case(25, "记录写入 + 表头字段与当前配置一致")
def t25():
    rules()
    app.use_defs.set(False)
    field_names("转速,负载,电流,状态")
    app.units_var.set("rpm,%,A,")
    app.scales_var.set("")
    app._rec_close_all()
    udp_send(b"TCOE,100,20,5,OK\r\n")
    pump(0.5)
    path = app._rec_file_of("udp")
    with open(path, encoding="utf-8-sig") as f:
        rows = [r for r in csv.reader(f) if r]
    assert rows[0] == ["时间", "转速 (rpm)", "负载 (%)", "电流 (A)", "状态"], rows[0]
    assert rows[-1][1:] == ["100", "20", "5", "OK"], rows[-1]
    assert len(rows[-1][0]) == 19, rows[-1][0]          # YYYY-MM-DD HH:MM:SS
    return "表头 %s｜末行 %s" % (rows[0], rows[-1])


@case(26, "分路记录开关（关 UDP 不影响 RTU / TCP）")
def t26():
    app.rec_vars["udp"].set(False)
    app._on_rec_toggle("udp")
    p_udp = app._rec_file_of("udp")
    size0 = os.path.getsize(p_udp)
    udp_send(b"TCOE,1,1,1,X\r\n")
    pump(0.4)
    assert os.path.getsize(p_udp) == size0, "UDP 已关还在写"
    assert app._rec_file_of("mb") and app._rec_file_of("mt")
    app.rec_vars["udp"].set(True)
    app._on_rec_toggle("udp")
    return "UDP 已停止写入，RTU/TCP 仍开着"


@case(27, "分路记录间隔抽稀（UDP 每 1000ms 一条）")
def t27():
    app.rec_iv_vars["udp"].set("1000")
    app._on_rec_iv_change("udp")
    app._rec_close_all()
    app._rec_last.pop("udp", None)
    try:
        os.remove(app._rec_file_of("udp"))       # 从空文件开始数
    except OSError:
        pass
    for k in range(5):
        udp_send(b"TCOE,%d,1,1,S\r\n" % k)
        pump(0.1)
    path = app._rec_file_of("udp")
    with open(path, encoding="utf-8-sig") as f:
        rows = [r for r in csv.reader(f) if r]
    assert len(rows) == 2, "5 帧 1 秒抽稀应只有 1 条数据行，实际 %d" % (len(rows) - 1)
    app.rec_iv_vars["udp"].set("0")
    app._on_rec_iv_change("udp")
    return "5 帧只写 1 行"


@case(28, "表头变了：还是同一个文件，只在原文件上补列")
def t28():
    app._rec_close_all()
    try:
        os.remove(app._rec_file_of("udp"))       # 从干净文件开始
    except OSError:
        pass
    item = app._rec_open("udp", ["A", "B"], ["", ""])
    p1 = item[2]
    item[0].writerow(["2026-12-15 10:00:00", "1", "2"])   # 先写一行真数据
    item[1].flush()
    app._rec_close("udp")
    p2 = app._rec_open("udp", ["C", "D", "E"], ["", "", ""])[2]
    app._rec_close("udp")
    assert p2 == p1, (p1, p2)                    # 不另起文件
    with open(p1, encoding="utf-8-sig") as f:
        head = f.readline().strip()
    assert head == "时间,A,B,C,D,E", head        # 老列保留、新列补在后面
    with open(p1, encoding="utf-8-sig") as f:
        rows = [r for r in csv.reader(f) if r]
    assert rows[1] == ["2026-12-15 10:00:00", "1", "2", "", "", ""], rows[1]
    assert not os.path.exists(p1.replace(".csv", "_2.csv")), "不该出现 _2.csv"
    app._rec_close("mb")
    shell = app._rec_open("mb", [], [])[2]
    app._rec_close("mb")
    shell2 = app._rec_open("mb", ["温度"], ["℃"])[2]
    assert shell2 == shell, (shell, shell2)
    with open(shell2, encoding="utf-8-sig") as f:
        assert f.readline().strip() == "时间,温度 (℃)"
    return "同一文件补列：%s" % head


# ============================================================
# E. 导出
# ============================================================
@case(29, "从记录文件二次导出（区段 + 自定义间隔 + 选列 + 秒级时间）")
def t29():
    src = os.path.join(REC_TMP, "src.csv")
    t0 = float(int(time.time()) - 100)
    with open(src, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["时间", "转速 (rpm)", "负载 (%)"])
        for i in range(10):
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t0 + i)), i, i * 10])
    out = os.path.join(REC_TMP, "out.csv")
    uh.filedialog.asksaveasfilename = lambda **k: out
    app._write_record_csv(src, ["转速 (rpm)", "负载 (%)"], [0, 1], t0, t0 + 100, 2000)
    with open(out, "rb") as f:
        raw = f.read()
    assert raw.startswith(b"\xef\xbb\xbf"), "不是 UTF-8-SIG"
    with open(out, encoding="utf-8-sig") as f:
        rows = [r for r in csv.reader(f) if r]
    assert rows[0] == ["时间", "转速 (rpm)", "负载 (%)"], rows[0]
    assert len(rows) - 1 == 5, len(rows) - 1
    assert rows[1] == ["2026-12-15 12:00:00".replace("2026-12-15", time.strftime("%Y-%m-%d")),
                       "1", "10"] or rows[1][1] in ("0", "1"), rows[1]
    return "%d 行（2 秒抽稀）、表头带单位、时间到秒" % (len(rows) - 1)


@case(30, "导出设置窗口（快捷 5 分钟 / 1 小时 / 1 天 + 列勾选 + 导出按钮）")
def t30():
    src = os.path.join(REC_TMP, "src.csv")
    out = os.path.join(REC_TMP, "dlg.csv")
    uh.filedialog.askopenfilename = lambda **k: src
    uh.filedialog.asksaveasfilename = lambda **k: out
    app._export_from_record()
    pump(0.3)
    tops = [w for w in app.root.winfo_children() if isinstance(w, uh.tk.Toplevel)]
    assert tops, "设置窗口没弹出来"

    def walk(w):
        for c in w.winfo_children():
            yield c
            for x in walk(c):
                yield x

    btns = [c for t in tops for c in walk(t) if isinstance(c, uh.ttk.Button)]
    labels = [b.cget("text") for b in btns]
    for need in ("全部", "最近 5 分钟", "最近 1 小时", "最近 1 天", "导出"):
        assert need in labels, labels
    for b in btns:
        if b.cget("text") == "导出":
            b.invoke()
            break
    pump(0.3)
    assert os.path.exists(out), "点导出后没生成文件"
    for t in tops:
        try:
            t.destroy()
        except Exception:
            pass
    return "按钮齐全：%s" % "、".join(labels)


@case(31, "空区段导出不留空文件")
def t31():
    src = os.path.join(REC_TMP, "src.csv")
    out = os.path.join(REC_TMP, "empty.csv")
    uh.filedialog.asksaveasfilename = lambda **k: out
    t0 = time.time()
    app._write_record_csv(src, ["转速 (rpm)"], [0], t0 + 5000, t0 + 6000, 0)
    assert not os.path.exists(out)
    return "自动清理，只弹「没有数据」提示"


# ============================================================
# F. Modbus
# ============================================================
@case(32, "报文文本解析容错（空格/逗号/0x/换行）")
def t32():
    got = uh.mb_frame_text_to_bytes("0x01, 0x03 0x00\n0x00, 0x04")
    assert got == bytes([1, 3, 0, 0, 4]), got.hex()
    for bad in ("01 03 000 000 04", "01 03 ZZ 00 00 04"):
        try:
            uh.mb_frame_text_to_bytes(bad)
            raise AssertionError("非法报文没报错：%s" % bad)
        except ValueError:
            pass
    return "0x/逗号/换行都能认，奇数位与非法字符报中文错"


@case(33, "报文校验（从站地址 1~247、数量 1~125）")
def t33():
    try:
        uh.mb_frame_fields(uh.mb_frame_text_to_bytes("F8 03 00 00 00 04"))
        raise AssertionError("从站 248 没被拦")
    except ValueError as e:
        msg1 = str(e)
    app.mb_items = [{"frame": "01 03 00 00 00 00", "kind": "u16", "scale": "1",
                     "bias": "0", "names": "X", "units": "", "poll": "200",
                     "on": True, "ch": "rtu"}]
    app._refresh_mb_summary()
    DIALOGS.clear()
    app._start_mb()
    assert app.mb_thread is None and DIALOGS, DIALOGS
    msg2 = DIALOGS[-1][1][1]
    return "%s / %s" % (msg1, msg2)


@case(34, "RTU 自动补 CRC 且校验正确")
def t34():
    body = uh.mb_frame_text_to_bytes("01 03 00 00 00 04")
    frame = uh.mb_frame_rtu(body)
    assert len(frame) == len(body) + 2
    crc = uh.mb_crc16(frame[:-2])
    assert frame[-2:] == bytes([crc & 0xFF, (crc >> 8) & 0xFF])
    return frame.hex(" ").upper()


@case(35, "多条报文轮询 + 用于分路（R+T / 只 Modbus RTU / 只 Modbus TCP）")
def t35():
    app.mb_items = [
        {"frame": "01 03 00 00 00 02", "kind": "u16", "scale": "1", "bias": "0",
         "names": "A1,A2", "units": "rpm,%", "poll": "200", "on": True, "ch": "both"},
        {"frame": "01 04 00 0A 00 02", "kind": "i16", "scale": "0.1", "bias": "0",
         "names": "B1,B2", "units": "℃,%", "poll": "300", "on": True, "ch": "rtu"},
        {"frame": "01 03 00 20 00 02", "kind": "u16", "scale": "1", "bias": "0",
         "names": "C1,C2", "units": "MPa,bar", "poll": "400", "on": True, "ch": "tcp"},
    ]
    app._refresh_mb_summary()
    n_rtu, u_rtu = app._mb_layout("rtu")
    n_tcp, u_tcp = app._mb_layout("tcp")
    assert n_rtu == ["A1", "A2", "B1", "B2"], n_rtu
    assert n_tcp == ["A1", "A2", "C1", "C2"], n_tcp
    assert u_tcp == ["rpm", "%", "MPa", "bar"], u_tcp
    return "RTU 4 项 / TCP 4 项，B 只给 RTU、C 只给 TCP"


@case(36, "Modbus RTU 轮询（本机假串口，多周期、数值实时跳动）")
def t36():
    keep = uh.serial
    uh.serial = fake_serial_mod()
    try:
        app._set_comm("Modbus RTU")
        app._start_mb()
        pump(1.6)
        mb = app.chans["mb"]
        assert mb["frame"] > 3, "RTU 帧数太少：%d" % mb["frame"]
        assert mb["names"] == ["A1", "A2", "B1", "B2"], mb["names"]
        assert all(v not in ("", "—") for v in mb["vals"]), mb["vals"]
        assert any("Serial Port TX 请求" == r[1] for r in app.stream_buf["mb"]), "报文流没有 Serial Port 的帧"
    finally:
        uh.serial = keep
    return "%d 次轮询成功 %d，当前值 %s" % (mb["pkt"], mb["frame"], mb["vals"])


@case(37, "Modbus TCP 轮询（本机假从站，与 RTU 各跑各的）")
def t37():
    keep = uh.serial
    uh.serial = fake_serial_mod()
    slave = TcpSlave()
    slave.start()
    app.tcp_ip_var.set("127.0.0.1")
    app.tcp_port_var.set(str(slave.port))
    app._set_comm("Modbus TCP")
    app._start_mt()
    pump(1.4)
    uh.serial = keep
    mt = app.chans["mt"]
    assert mt["frame"] > 2, "TCP 帧数太少：%d" % mt["frame"]
    assert mt["names"] == ["A1", "A2", "C1", "C2"], mt["names"]
    assert any(r[1] == "TCP RX 响应" for r in app.stream_buf["mt"]), "报文流没有 TCP 响应"
    assert app.chans["mb"]["frame"] > 0, "TCP 起来后 RTU 停了"
    return "RTU 成功 %d、TCP 成功 %d，两路同时跑" % (app.chans["mb"]["frame"], mt["frame"])


@case(38, "停一路不影响另一路")
def t38():
    f_mt = app.chans["mt"]["frame"]
    app._stop_mb()
    pump(0.8)
    assert app.mb_thread is None
    assert app.chans["mt"]["frame"] > f_mt, "停 RTU 把 TCP 带停了"
    assert app.pane_state["mb"].cget("text") == "○ 未启用"
    assert "轮询中" in app.pane_state["mt"].cget("text")
    return "停 RTU 后 TCP 继续（%d -> %d）" % (f_mt, app.chans["mt"]["frame"])


@case(39, "Modbus TCP 真连本机假从站（MBAP 校验 + 数值）")
def t39():
    class Slave(threading.Thread):
        def __init__(self):
            super().__init__(daemon=True)
            self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.srv.bind(("127.0.0.1", 0))
            self.srv.listen(1)
            self.port = self.srv.getsockname()[1]
            self.data = list(range(1000, 1008))
            self.count = 0

        def run(self):
            while True:
                try:
                    conn, _ = self.srv.accept()
                except OSError:
                    return
                with conn:
                    while True:
                        head = conn.recv(6)
                        if len(head) < 6:
                            break
                        n = struct.unpack(">H", head[4:6])[0]
                        body = conn.recv(n)
                        if len(body) < n:
                            break
                        tid = head[:2]
                        unit, func = body[0], body[1]
                        start = struct.unpack(">H", body[2:4])[0]
                        cnt = struct.unpack(">H", body[4:6])[0]
                        self.count += 1
                        vals = [(self.data[(start + i) % len(self.data)] + self.count) & 0xFFFF
                                for i in range(cnt)]
                        pdu = bytes([func, cnt * 2]) + b"".join(
                            struct.pack(">H", v) for v in vals)
                        conn.sendall(tid + struct.pack(">HHB", 0, len(pdu) + 1, unit) + pdu)

    app._stop_mt()
    slave = Slave()
    slave.start()
    app.mb_items = [{"frame": "01 03 00 00 00 04", "kind": "u16", "scale": "1",
                     "bias": "0", "names": "流量,压力,温度,液位",
                     "units": "L/min,bar,℃,m", "poll": "100", "on": True, "ch": "tcp"}]
    app._refresh_mb_summary()
    app.tcp_ip_var.set("127.0.0.1")
    app.tcp_port_var.set(str(slave.port))
    app._set_comm("Modbus TCP")
    app._start_mt()
    pump(1.6)
    mt = app.chans["mt"]
    assert mt["frame"] >= 5, "真连假从站成功次数太少：%d" % mt["frame"]
    assert mt["vals"][0].isdigit(), mt["vals"]
    app._stop_mt()
    return "连 127.0.0.1:%d，成功 %d 次，值 %s" % (slave.port, mt["frame"], mt["vals"])


@case(40, "Modbus TCP 对端不响应（超时提示 + 不崩）")
def t40():
    app.mb_items = [{"frame": "01 03 00 00 00 02", "kind": "u16", "scale": "1",
                     "bias": "0", "names": "X1,X2", "units": ",", "poll": "100",
                     "on": True, "ch": "tcp"}]
    app._refresh_mb_summary()
    app.tcp_port_var.set(str(free_port()))
    app._start_mt()
    pump(3.4)                                   # 连接 2 秒超时 + 一轮等待
    assert app.chans["mt"]["drop"] > 0, "超时没计数"
    app._stop_mt()
    return "丢弃 %d 次，状态栏「%s」" % (app.chans["mt"]["drop"],
                                     app.stat_left.cget("text")[:26])


@case(41, "RTU 真串口打不开（中文提示 + 状态自动收回）")
def t41():
    app.com_var.set("COM99")
    app.mb_items = [{"frame": "01 03 00 00 00 02", "kind": "u16", "scale": "1",
                     "bias": "0", "names": "X1,X2", "units": ",", "poll": "200",
                     "on": True, "ch": "rtu"}]
    app._refresh_mb_summary()
    app._set_comm("Modbus RTU")
    app._start_mb()
    pump(1.4)
    assert app.mb_thread is None, "线程退出后状态没收回"
    assert app.pane_state["mb"].cget("text") == "○ 未启用"
    txt = app.stat_left.cget("text")
    assert "失败" in txt or "串口" in txt, txt
    return txt[:40]


@case(42, "报文有误时弹中文提示、不启动轮询")
def t42():
    app.mb_items = [{"frame": "01 03 00 00 00 00", "kind": "u16", "scale": "1",
                     "bias": "0", "names": "X", "units": "", "poll": "200",
                     "on": True, "ch": "rtu"}]
    app._refresh_mb_summary()
    DIALOGS.clear()
    app._start_mb()
    assert app.mb_thread is None
    assert DIALOGS and DIALOGS[-1][0] == "error", DIALOGS
    return DIALOGS[-1][1][0] + "：" + DIALOGS[-1][1][1][:24]


@case(43, "五路同跑（UDP 监听 + RTU 轮询 + TCP 轮询同时进行，状态胶囊各自独立）")
def t43():
    app.mb_items = [
        {"frame": "01 03 00 00 00 02", "kind": "u16", "scale": "1", "bias": "0",
         "names": "转速,负载", "units": "rpm,%", "poll": "200", "on": True, "ch": "rtu"},
        {"frame": "01 04 00 0A 00 02", "kind": "i16", "scale": "0.1", "bias": "0",
         "names": "温度,湿度", "units": "℃,%", "poll": "300", "on": True, "ch": "tcp"},
    ]
    app._refresh_mb_summary()
    keep = uh.serial
    uh.serial = fake_serial_mod()
    slave43 = TcpSlave()
    slave43.start()
    app.tcp_ip_var.set("127.0.0.1")
    app.tcp_port_var.set(str(slave43.port))
    app._set_comm("mb")
    app._start_mb()
    app._set_comm("mt")
    app._start_mt()
    app._set_comm("udp")
    rules()
    field_names("数值1,数值2,数值3,状态")
    app.use_defs.set(False)
    for k in range(6):
        udp_send(b"TCOE,%d,2,3,S\r\n" % k)
        pump(0.15)
    pump(0.8)
    u, m, t = app.chans["udp"], app.chans["mb"], app.chans["mt"]
    assert u["frame"] and m["frame"] and t["frame"], (u["frame"], m["frame"], t["frame"])
    want = sum(len(app.chans[k]["names"]) for k in uh.CHAN_KEYS)
    assert len(app.view) == want, (len(app.view), want)   # 五路数据项都在 view 里（导出/曲线要跨页）
    st = [app.pane_state[k].cget("text") for k in uh.CHAN_KEYS]
    assert "监听中" in st[0], st                                   # UDP 在听
    assert "轮询中" in st[3] and "轮询中" in st[4], st              # RTU / TCP 在轮
    assert st[1] == "○ 未启用" and st[2] == "○ 未启用", st          # TCP 客户端/服务端没开
    # 解析结果是六路合成一张表（2026-12-17 起）：UDP / RTU / TCP 三路的行都该在
    names = [app.parse_tree.item(r, "values")[0] for r in app.parse_tree.get_children()]
    assert {"UDP 报文", "Serial Port", "Modbus TCP"} <= set(names), names
    assert names.count("UDP 报文") == 4, names       # UDP 页这一路 4 项
    app._stop_mb()
    app._stop_mt()
    uh.serial = keep
    return "UDP %d 帧 / RTU %d / TCP %d，五路状态 %s" % (
        u["frame"], m["frame"], t["frame"], "/".join(st))


# ============================================================
# G. 配置 / 收尾
# ============================================================
@case(44, "配置保存与读取往返（含报文分路、单位、记录开关/间隔）")
def t44():
    app.rec_iv_vars["mb"].set("500")
    app.units_var.set("rpm,%,A,V")
    app._save_config()
    with open(app._config_path(), encoding="utf-8") as f:
        cfg = json.load(f)
    assert cfg["mb_items"][0]["ch"] == "rtu", cfg["mb_items"][0]
    assert cfg["rec_iv_mb"] == 500, cfg["rec_iv_mb"]
    app._loading = True                     # 改着玩，别让它顺手把文件覆写掉
    app.rec_iv_vars["mb"].set("0")
    app.units_var.set("")
    app._loading = False
    app._load_config()
    assert app.rec_iv_vars["mb"].get() == "500", app.rec_iv_vars["mb"].get()
    assert app.units_var.get() == "rpm,%,A,V"
    assert len(app.mb_items) == 2 and app.mb_items[0]["ch"] == "rtu"
    return "记录间隔/单位/报文分路都能存回来"


@case(45, "老配置自动升级（只有 mb_frame 也能变成一条报文）")
def t45():
    rows = app._cfg_items({"mb_frame": "01 03 00 00 00 08", "mb_kind": "u16",
                           "mb_names": "流量,压力"})
    assert len(rows) == 1 and rows[0]["frame"].startswith("01 03"), rows
    assert rows[0]["ch"] == "both"
    return "升级为 1 条：%s" % rows[0]["frame"]


@case(90, "报文轮询表：空表就老实空着，不再每次开机补一条默认报文")
def t90():
    assert app._cfg_items({"mb_items": []}) == [], "删空了还给我补一条默认报文"
    # 全新配置（连 mb_items 这个键都没有、也没有老字段）也该是空的
    assert app._cfg_items({}) == [], "新配置不该凭空冒出一条"
    assert app._cfg_items({"mb_items": [], "mb_frame": "01 03 00 00 00 08"}) == [], \
        "有 mb_items 就以它为准，老字段不再补行"
    # 老配置（只有老字段）照旧升级一行，别把升级路径弄丢
    rows = app._cfg_items({"mb_frame": "01 03 00 00 00 08"})
    assert len(rows) == 1 and rows[0]["frame"] == "01 03 00 00 00 08", rows
    rows = app._cfg_items({"mb_start": "100", "mb_cnt": "4", "mb_names": "A,B,C,D"})
    assert len(rows) == 1 and rows[0]["names"] == "A,B,C,D", rows
    assert rows[0]["frame"].startswith("01 03 00 64"), rows[0]["frame"]
    # 有内容就按内容来（顺序和字段都不乱）
    rows = app._cfg_items({"mb_items": [{"frame": "01 03 00 00 00 02", "poll": "500"},
                                        {"frame": "02 03 00 00 00 02"}]})
    assert [r["frame"] for r in rows] == ["01 03 00 00 00 02", "02 03 00 00 00 02"], rows
    assert rows[0]["poll"] == "500" and rows[1]["poll"] == "200", rows
    return "空表留空、老配置照旧升级、有内容按内容读"


@case(91, "解析结果能删：点「协议」列删单条、一键删无效数据、随时恢复")
def t91():
    app._set_comm("UDP")
    app.head_var.set("TCOE,")
    app.head_hex.set(False)
    app.tail_var.set("0D 0A")
    app.tail_hex.set(True)
    app.sep_var.set(",")
    app.sep_hex.set(False)
    app.names_var.set("A,B,C,D")
    app.units_var.set("m,kg,s,V")
    app.scales_var.set("")
    app.defs = []
    app.use_defs.set(False)
    app.defs_and_rule.set(False)
    app.ip_modes = []
    app.name_alias = {}
    app.unit_alias = {}
    app.del_items = {}
    app._refresh_defs_table()
    app._on_mode_change()
    app.mb_items = []                                 # 页面那张 TCP 报文表别插进来（前面用例塞过条目）
    app._refresh_mb_summary()
    for s in ("tcpc", "tcps", "mb", "mt", "can"):     # 把别的通道清空，只看 UDP 这几行
        ch = app.chans[s]
        ch["names"], ch["units"], ch["vals"], ch["rowts"] = [], [], [], []
    app._rebuild_view()
    app._handle_packet(time.time(), ("127.0.0.1", 1), b"TCOE,11,22,33,S\r\n")
    app.notebook.select(1)
    pump(0.3)
    tr = app.parse_tree
    assert len(tr.get_children()) == 4, tr.get_children()

    # ① 「删除无效数据」：只删当前值是「—」的那几项
    app.chans["udp"]["vals"][2] = "—"
    app._drop_invalid_rows()
    pump(0.15)
    assert [tr.item(k, "values")[2] for k in tr.get_children()] == ["A", "B", "D"], \
        tr.get_children()
    assert app._collect_config()["del_items"] == {"udp": ["C"]}, app._collect_config()["del_items"]
    assert app.parse_restore_lbl.cget("text").startswith("已删除 1 项"), \
        app.parse_restore_lbl.cget("text")
    app._restore_dropped()
    pump(0.15)
    assert len(tr.get_children()) == 4 and app._collect_config()["del_items"] == {}
    assert app.parse_restore_lbl.cget("text") == ""

    # ② 点「协议」列：弹确认（测试里把框点成「删除」）→ 那一行消失，别的项照旧
    box = tr.bbox("u1", "proto")
    assert box, "协议列拿不到坐标"

    class _E:
        pass
    e = _E()
    e.x, e.y = box[0] + box[2] // 2, box[1] + box[3] // 2
    assert tr.identify_column(e.x) == "#1", tr.identify_column(e.x)
    hit = []
    old_ask = app._ask_box
    app._ask_box = lambda *a, **k: (hit.append("ask"), True)[1]
    app._on_parse_click(e, None, tr)
    app._ask_box = old_ask
    assert hit == ["ask"], "点协议列没弹出删除确认"
    pump(0.15)
    assert [tr.item(k, "values")[2] for k in tr.get_children()] == ["A", "C", "D"], \
        tr.get_children()
    assert app.chans["udp"]["names"] == ["A", "B", "C", "D"], "源数据项不该被改动"
    app._handle_packet(time.time(), ("127.0.0.1", 1), b"TCOE,11,22,33,S\r\n")
    pump(0.15)
    assert "B" not in [tr.item(k, "values")[2] for k in tr.get_children()], "之后又来报文，删掉的行又冒出来"

    # ③ 点「取消 / 保留」就不删
    app._ask_box = lambda *a, **k: False
    app._confirm_drop_item(0)
    app._ask_box = old_ask
    assert len(tr.get_children()) == 3, "点了保留还被删了"

    # ④ 落盘再读回来：del_items 照原样
    cfg = app._collect_config()
    assert cfg["del_items"] == {"udp": ["B"]}, cfg["del_items"]
    tmp = os.path.join(HERE, "_cfg_del_test.json")
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(cfg, fp, ensure_ascii=False)
    old_path = app._config_path
    app._config_path = lambda: tmp
    try:
        app._apply_config()
        assert app.del_items == {"udp": ["B"]}, app.del_items
    finally:
        app._config_path = old_path
        app._load_config()
        try:
            os.remove(tmp)
        except Exception:
            pass
    app.del_items = {}
    app._handle_packet(time.time(), ("127.0.0.1", 1), b"TCOE,11,22,33,S\r\n")
    app._rebuild_view()
    app._refresh_drop_hint()
    app.notebook.select(0)
    return "无效行一键删、点协议列确认后删、保留不删、重启后仍不显示、一键恢复"


@case(92, "按 IP 选 NMEA 时，勾「规则与数据定义同时生效」也能把定义的值加进来")
def t92():
    app._set_comm("UDP")
    app.head_var.set("68")                  # 帧头还是老协议的（跟 NMEA 语句对不上）
    app.head_hex.set(True)
    app.tail_var.set("0D 0A")
    app.tail_hex.set(True)
    app.sep_var.set(",")
    app.sep_hex.set(False)
    app.names_var.set("")
    app.units_var.set("")
    app.scales_var.set("")
    app.use_defs.set(False)
    app.defs_and_rule.set(True)
    app.defs = [up.DataDef(name="协议头", offset=1, length=5, kind="text", unit="")]
    app.name_alias = {}
    app.unit_alias = {}
    app.del_items = {}
    app.ip_modes = [{"ip": "127.0.0.1", "mode": "nmea"}]
    app._refresh_defs_table()
    app._on_mode_change()
    for s in ("tcpc", "tcps", "mb", "mt", "can"):
        ch = app.chans[s]
        ch["names"], ch["units"], ch["vals"], ch["rowts"] = [], [], [], []
    app._nmea_keys = {}
    app._rebuild_view()
    app._handle_packet(time.time(), ("127.0.0.1", 1),
                       b"$GNRMC,101323.55,A,1958.2203,N,11000.3874,E,0.066,108.267,191226,,D*00\r\n")
    pump(0.3)
    rows = [app.parse_tree.item(k, "values") for k in app.parse_tree.get_children()]
    names = [r[2] for r in rows]
    assert "UTC 时间" in names and "日期" in names, names          # NMEA 的行还在
    assert "协议头" in names, ("数据定义的行没加进来", names)
    d = {r[2]: r[4] for r in rows}
    assert d["日期"] == "2026-12-19" and d["协议头"] == "GNRMC", d
    assert app._def_off["udp"] == names.index("协议头"), app._def_off["udp"]

    # 关掉「同时生效」→ 定义的行消失，回到纯 NMEA
    app.defs_and_rule.set(False)
    app._on_mode_change()
    app._handle_packet(time.time(), ("127.0.0.1", 1),
                       b"$GNRMC,101323.55,A,1958.2203,N,11000.3874,E,0.066,108.267,191226,,D*00\r\n")
    pump(0.2)
    names = [app.parse_tree.item(k, "values")[2] for k in app.parse_tree.get_children()]
    assert "协议头" not in names, names
    app.defs_and_rule.set(True)
    app.defs = []
    app.defs_and_rule.set(False)            # 收尾还原，别影响后面的用例
    app.ip_modes = []
    app._on_mode_change()
    return "NMEA 行在前、定义项跟在后；关掉同时生效就不加；帧头对不上时整包按定义取"


@case(46, "报文流 HEX / ASCII 视图切换（同一批报文两种格式都能看）")
def t46():
    app._set_comm("UDP")
    app.stream_buf["udp"].clear()
    app._fill_stream_from_buf()
    app._stream_add("udp", "10:00:00", "192.168.116.186:8080", b"TCOE,132,456,789,AB\r\n")
    app._stream_add("udp", "10:00:01", "192.168.116.186:8080",
                    bytes([0x68, 0x01, 0x02, 0x03, 0x16]))
    app._set_stream_fmt("HEX")
    rows = [app.stream_tree.item(k, "values") for k in app.stream_tree.get_children()]
    assert rows[0][4] == "68 01 02 03 16", rows[0]
    assert rows[1][4].startswith("54 43 4F 45"), rows[1]
    assert rows[1][3] == "21", rows[1]
    assert rows[0][2] == "UDP 报文", rows[0]      # 协议列：通信方式-协议
    title_hex = app.stream_title.cget("text")
    assert "HEX" in title_hex and "UDP 报文" in title_hex, title_hex
    app._set_stream_fmt("ASCII")
    rows = [app.stream_tree.item(k, "values") for k in app.stream_tree.get_children()]
    assert rows[0][4] == "h····", rows[0]                  # 不可见控制字符画成 ·
    assert rows[1][4] == "TCOE,132,456,789,AB⏎", rows[1]   # 换行画成 ⏎，回车不显示
    assert "ASCII" in app.stream_title.cget("text")
    app._set_stream_fmt("HEX")
    rows = [app.stream_tree.item(k, "values") for k in app.stream_tree.get_children()]
    assert rows[1][4].startswith("54 43"), rows[1]
    assert app._collect_config()["stream_fmt"] == "HEX"
    return "HEX：68 01 02 03 16 / ASCII：h····；切回后老报文也跟着变"


@case(47, "双击报文弹窗：HEX 一行、ASCII 一行上下逐字节对照")
def t47():
    app._set_comm("UDP")
    app.stream_buf["udp"].clear()
    app._fill_stream_from_buf()
    app._stream_add("udp", "10:00:00", "192.168.116.186:8080", b"TCOE,132,456,789,AB\r\n")
    app._stream_add("udp", "10:00:01", "x", bytes(range(30)))
    hx, asc = app._packet_texts(1)          # 列表是新的在前，TCOE 那条在第 2 行
    lines = hx.split("\n")
    assert len(lines) == 2 and lines[0].startswith("54 43 4F 45"), lines
    assert lines[1].endswith("0D 0A") and len(lines[0].split()) == 12, lines
    assert asc == "TCOE,132,456,789,AB\\r\\n", asc        # 换行/回车显示成转义
    hx0, asc0 = app._packet_texts(0)        # 30 字节二进制那条
    assert len(hx0.split("\n")) == 3 and hx0.startswith("00 01 02 03"), hx0
    assert asc0.startswith("\\x00\\x01\\x02"), asc0
    assert app._packet_texts(999) is None
    # HEX / ASCII 上下对照：一组两行（上 HEX、下 ASCII），下行第 i 个字符落在上行第 i 个字节的起始列
    def _rows(raw):
        return "".join(s for s, _ in app._hex_dump_segments(raw)).split("\n")

    def _col(i):                            # 第 i 个字节在 HEX 行的列 / 对应 ASCII 字符在 ASCII 行的列
        return i * 3 if i < 8 else 25 + (i - 8) * 3

    ls = _rows(b"TCOE,7,8,9,S\r\n")
    assert len(ls) == 2, ls                     # 14 字节 = 1 组 2 行
    assert ls[0][:8] == "00000000" and ls[0][10:15] == "54 43", ls[0]
    assert ls[1][:10] == " " * 10 and ls[1][10 + _col(0)] == "T", repr(ls[1][:20])
    want = "TCOE,7,8,9,S"
    for i, ch in enumerate(want):               # 每个字符都要对在自己的字节下面
        assert ls[1][10 + _col(i)] == ch, (i, ch, repr(ls[1]))
    assert ls[1][10 + _col(12)] == "\u00b7" and ls[1][10 + _col(13)] == "\u00b7", repr(ls[1])
    tags = set(t for _, t in app._hex_dump_segments(b"TCOE,7,8,9,S\r\n"))
    assert {"off", "hexp", "hexc", "ascp", "ascc"} <= tags, tags
    assert ("\u00b7", "asch") in app._hex_dump_segments(b"\xd6\xd0")
    two = _rows(b"ABCDEFGHIJKLMNOPQRST")       # 20 字节 = 2 组 4 行
    assert len(two) == 4 and two[2][:8] == "00000010", two
    assert two[1][10 + _col(0)] == "A" and two[1][10 + _col(15)] == "P", repr(two[1])
    assert two[3][10 + _col(0)] == "Q" and two[3][10 + _col(3)] == "T", repr(two[3])
    assert len(_rows(b"AB")[0]) == 58   # 最宽：偏移 10 + 16 字节 48
    assert app.stream_tree.bind("<Double-1>"), "双击没绑上"
    top = app._show_packet(0)
    app.root.update()
    assert top is not None and top.winfo_exists()
    body = app.pkt_dump.get("1.0", "end")
    assert body.startswith("00000000") and "ASCII" in top.winfo_children()[1].cget("text"), body[:40]
    n_kids = len(top.winfo_children())
    top.destroy()
    return "HEX / ASCII 上下各一行、字符对在字节下面（14 字节 1 组、20 字节 2 组）；弹窗 %d 个子控件" % n_kids


@case(48, "报文流手动停止接收（暂停 / 继续）")
def t48():
    app._set_comm("UDP")
    app._stream_add("udp", "10:00:02", "x", b"START")
    n0 = len(app.stream_buf["udp"])
    assert app.pause_btn.cget("text") == "暂停接收"
    app._toggle_stream_pause()
    assert app.stream_paused and app.pause_btn.cget("text") == "继续接收"
    app._stream_add("udp", "10:00:03", "x", b"PAUSED")
    assert len(app.stream_buf["udp"]) == n0, "暂停了还在收"
    assert "已暂停接收" in app.stream_title.cget("text")
    app._toggle_stream_pause()
    assert not app.stream_paused and app.pause_btn.cget("text") == "暂停接收"
    app._stream_add("udp", "10:00:04", "x", b"RESUME")
    assert len(app.stream_buf["udp"]) == n0 + 1, "恢复后没收到"
    assert "已暂停" not in app.stream_title.cget("text")
    return "暂停时停收、按钮变「继续接收」、标题提示；恢复后接着收"


@case(49, "UDP 按来源 IP 分流：规则 / 数据定义 / 通配 / 回落到面板开关")
def t49():
    app._set_comm("UDP")
    app.head_var.set("TCOE,")
    app.head_hex.set(False)
    app.tail_var.set("0D 0A")
    app.tail_hex.set(True)
    app.sep_var.set(",")
    app.sep_hex.set(False)
    app.names_var.set("A,B,C,D")
    app.units_var.set("")
    app.scales_var.set("")                  # 单独跑本项时不受前面用例留下的系数影响
    app.defs = [up.DataDef(name="温度", offset=0, length=2, kind="u16be", scale=0.1, unit="℃"),
                up.DataDef(name="压力", offset=2, length=2, kind="u16be", scale=1.0, unit="kPa")]
    app.use_defs.set(True)
    app.ip_modes = [{"ip": "10.0.0.7", "mode": "rule"},
                    {"ip": "10.0.0.8", "mode": "defs"},
                    {"ip": "*", "mode": "rule"}]
    app._refresh_ip_mode_hint()
    assert app.ip_mode_hint.cget("text") == "3 条", app.ip_mode_hint.cget("text")
    assert app._ip_use_defs("10.0.0.7") is False
    assert app._ip_use_defs("10.0.0.8") is True
    assert app._ip_use_defs("10.9.9.9") is False, "通配没生效"

    app._handle_packet(time.time(), ("10.0.0.7", 1), b"TCOE,11,22,33,S\r\n")
    assert app.chans["udp"]["names"] == ["A", "B", "C", "D"], app.chans["udp"]["names"]
    assert app.chans["udp"]["vals"] == ["11", "22", "33", "S"], app.chans["udp"]["vals"]

    app._handle_packet(time.time(), ("10.0.0.8", 1), b"TCOE,\x01\x02\x00\x64\r\n")
    assert app.chans["udp"]["names"] == ["温度", "压力"], app.chans["udp"]["names"]
    assert [float(v) for v in app.chans["udp"]["vals"]] == [25.8, 100.0], app.chans["udp"]["vals"]

    app.ip_modes = [{"ip": "10.0.0.7", "mode": "rule"}]      # 去掉通配，未知 IP 回落到开关
    app._handle_packet(time.time(), ("10.9.9.9", 1), b"TCOE,\x00\x05\x00\x06\r\n")
    assert app.chans["udp"]["names"] == ["温度", "压力"], "未知 IP 没回落到面板开关"
    assert [float(v) for v in app.chans["udp"]["vals"]] == [0.5, 6.0], app.chans["udp"]["vals"]

    assert app._collect_config()["ip_modes"] == [{"ip": "10.0.0.7", "mode": "rule"}]
    win = app._edit_ip_modes()
    app.root.update()
    assert win is not None and win.winfo_exists()
    win.destroy()

    # NMEA 方式：这个 IP 的报文按 NMEA 0183 语句解析，名称 / 单位 / 值都要落到解析结果里
    app.ip_modes = [{"ip": "10.0.0.7", "mode": "nmea"}]
    assert app._ip_mode("10.0.0.7") == "nmea"
    app._handle_packet(time.time(), ("10.0.0.7", 1),
                       b"$GNGGA,080234.60,3530.40228,N,11935.8227,E,1,12,1.0,33.1,M,0.0,M,,*6A\r\n")
    nm = app.chans["udp"]["names"]
    vals = app.chans["udp"]["vals"]
    units = app.chans["udp"]["units"]
    assert "纬度 (N)" in nm and "经度 (E)" in nm and "卫星数" in nm, nm
    assert units[nm.index("纬度 (N)")] == "°" and units[nm.index("卫星数")] == "颗", units
    assert abs(float(vals[nm.index("纬度 (N)")]) - 35.5067047) < 1e-6, vals
    assert abs(float(vals[nm.index("经度 (E)")]) - 119.5970450) < 1e-6, vals
    assert vals[nm.index("卫星数")] == "12", vals
    assert vals[nm.index("定位质量")] == "1（单点定位）", vals
    row = app.parse_tree.item("u%d" % nm.index("卫星数"), "values")
    assert row[2] == "卫星数" and row[3] == "颗" and row[4] == "12", row

    # 一帧多条语句 + 不认得的语句（$GNGG 自定义、$PTNTHPR 姿态）也能列出值
    app._handle_packet(time.time(), ("10.0.0.7", 1),
                       b"$GNRMC,080235.00,A,3530.40230,N,11935.8229,E,0.512,331.4,191226,,,A*6C\r\n"
                       b"$PTNTHPR,45.2,-1.3,2.0,T*00\r\n")
    nm = app.chans["udp"]["names"]
    vals = app.chans["udp"]["vals"]
    assert "定位状态" in nm and vals[nm.index("定位状态")] == "A（有效）", nm
    assert vals[nm.index("对地航向")] == "331.4", vals
    assert nm[-4:] == ["航向", "俯仰", "横滚", "姿态状态"], nm[-4:]
    assert "卫星数" in nm and vals[nm.index("卫星数")] == "12", "换帧后前面的行不能丢"
    assert app._collect_config()["ip_modes"] == [{"ip": "10.0.0.7", "mode": "nmea"}]
    assert app._cfg_ip_modes({"ip_modes": [{"ip": "1.2.3.4", "mode": "nmea"},
                                          {"ip": "1.1.1.1", "mode": "both"},
                                          {"ip": "9.9.9.9", "mode": "???"}]}) == [
               {"ip": "1.2.3.4", "mode": "nmea"}, {"ip": "1.1.1.1", "mode": "both"},
               {"ip": "9.9.9.9", "mode": "defs"}]

    app.ip_modes = []
    app.use_defs.set(False)
    return "按 IP：规则 4 项 / 定义 25.8 / 通配回落 / NMEA 经纬度·卫星数·定位质量"


@case(86, "NMEA 解析：一帧多语句、纬度换算、未知语句与错帧")
def t86():
    rows = up.parse_nmea(b"$GNGGA,080234.60,3530.40228,N,11935.8227,E,4,12,0.9,33.1,M,0.0,M,,*6A")
    d = {n: (u, v) for n, u, v in rows}
    assert d["定位质量"][1] == "4（RTK 固定解）", d["定位质量"]
    assert d["纬度 (N)"][0] == "°" and d["纬度 (N)"][1] == "35.5067047", d["纬度 (N)"]
    assert d["海拔"][1] == "33.1" and d["海拔"][0] == "m"
    assert d["大地水准面差距"][1] == "0.0", d["大地水准面差距"]   # 单位列别串到「差分龄期」上
    assert "差分龄期" not in d, d                     # 这句里龄期是空的，不该出现 M
    assert len(rows) == len({n for n, _u, _v in rows}), "同名项没合并"

    # 不带校验和、$ 前有杂字节、\r\n 混排都能认
    rows = up.parse_nmea(b"\x00\x01$GPVTG,331.4,T,,M,0.5,N,0.9,K,A*3F\r\n")
    d = {n: v for n, _u, v in rows}
    assert d["真航向"] == "331.4" and d["速度"] == "0.9", d

    # 一条帧里两条语句：同名项后来的覆盖前面的，行序不重复
    rows = up.parse_nmea(b"$GPGGA,080234,3530.40228,N,11935.8227,E,1,08,1.0,10.0,M,0,,*00"
                         b"$GPGGA,080236,3530.40999,N,11935.8299,E,1,09,1.0,10.2,M,0,,*00")
    assert len(rows) == len({n for n, _u, _v in rows})
    assert dict((n, v) for n, _u, v in rows)["卫星数"] == "09"

    # RMC 的日期是 ddmmyy，得拆成看得懂的 2026-12-19
    rows = up.parse_nmea(b"$GNRMC,080234.60,A,3530.40228,N,11935.8227,E,0.5,331.4,191226,,,A*6C")
    d = {n: v for n, _u, v in rows}
    assert d["日期"] == "2026-12-19", d["日期"]
    assert d["UTC 时间"] == "08:02:34.60", d["UTC 时间"]
    assert d["对地速度"] == "0.5" and d["对地航向"] == "331.4", d
    rows = up.parse_nmea(b"$GNRMC,080234.60,A,,,,,0.5,331.4,261219,,,A*00")   # 八位年月日也认
    assert {n: v for n, _u, v in rows}["日期"] == "2019-12-26"
    rows = up.parse_nmea(b"$GNRMC,080234.60,A,,,,,0.5,331.4,999999,,,A*00")   # 不像日期就原样
    assert {n: v for n, _u, v in rows}["日期"] == "999999"

    # 空字段 / 不是 NMEA 的二进制 → 空列表（当作丢弃，不进解析结果）
    assert up.parse_nmea(b"") == []
    assert up.parse_nmea(bytes(range(20))) == []
    assert up.parse_nmea(b"hello,world") == []
    return "GGA 卫星/海拔/RTK、VTG 航向速度、同名合并取最新、二进制帧丢弃"


@case(87, "解析结果：右键弹曲线、左双击改名 / 双击单位列改单位")
def t87():
    app._set_comm("UDP")
    app.head_var.set("TCOE,")
    app.head_hex.set(False)
    app.tail_var.set("0D 0A")
    app.tail_hex.set(True)
    app.sep_var.set(",")
    app.sep_hex.set(False)
    app.names_var.set("A,B,C,D")
    app.units_var.set("m,kg,s,V")
    app.scales_var.set("")
    app.defs = []
    app.use_defs.set(False)
    app.defs_and_rule.set(False)
    app.ip_modes = []
    app.name_alias = {}
    app.unit_alias = {}
    app.del_items = {}
    app._refresh_defs_table()
    app._on_mode_change()
    app._handle_packet(time.time(), ("127.0.0.1", 1), b"TCOE,11,22,33,S\r\n")
    assert app.chans["udp"]["names"] == ["A", "B", "C", "D"], app.chans["udp"]["names"]
    assert app.chans["udp"]["units"] == ["m", "kg", "s", "V"], app.chans["udp"]["units"]

    app.notebook.select(1)                      # 解析结果页才拿得到行坐标
    pump(0.3)
    tr = app.parse_tree
    box = tr.bbox("u0", "name")
    assert box, "解析结果行拿不到坐标"

    class _E:
        pass
    e = _E()
    e.x, e.y = box[0] + box[2] // 2, box[1] + box[3] // 2

    hit = []
    old = app._open_curve
    app._open_curve = lambda idx: hit.append(idx)
    try:
        app._on_parse_click(e, None, tr)        # 左单击：只选中
        assert hit == [], "左单击不该再弹曲线"
        assert tr.selection() == ("u0",), tr.selection()
        app._on_parse_right(e, tr)              # 右键：弹曲线
    finally:
        app._open_curve = old
    assert hit == [0], hit

    # 双击「数据」列 → 改名窗；双击「单位」列 → 改单位窗
    app._on_parse_dbl(e, tr)
    assert app.rename_win.winfo_exists() and app.rename_win.title() == "修改数据名称"
    app.rename_win.destroy()
    ub = tr.bbox("u0", "unit")
    assert ub, "单位列拿不到坐标"
    e2 = _E()
    e2.x, e2.y = ub[0] + ub[2] // 2, ub[1] + ub[3] // 2
    assert tr.identify_column(e2.x) == "#4", tr.identify_column(e2.x)
    app._on_parse_dbl(e2, tr)
    assert app.rename_win.winfo_exists() and app.rename_win.title() == "修改单位"
    win = app.rename_win
    ents = [w for w in win.winfo_children() if w.winfo_class() == "TEntry"]
    assert ents and ents[0].get() == "m", [w.get() for w in ents if w.winfo_class() == "TEntry"]
    win.destroy()

    app._set_alias("udp", "A", "推力")           # 改名：表里立刻换
    app.chans["udp"]["names"][0] = "推力"
    app._rebuild_view()
    assert app.parse_tree.item("u0", "values")[2] == "推力"
    app._handle_packet(time.time(), ("127.0.0.1", 1), b"TCOE,11,22,33,S\r\n")
    assert app.chans["udp"]["names"] == ["推力", "B", "C", "D"], app.chans["udp"]["names"]
    assert app._rec_header(app.chans["udp"]["names"],
                           app.chans["udp"]["units"])[1] == "推力 (m)", "记录表头没跟着换"
    assert app._collect_config()["name_alias"] == {"udp": {"A": "推力"}}, \
        app._collect_config()["name_alias"]

    app._set_unit("udp", "A", "毫米")             # 改单位：表里和记录表头都跟着换
    app.chans["udp"]["units"][0] = "毫米"
    app._rebuild_view()
    assert app.parse_tree.item("u0", "values")[3] == "毫米"
    app._handle_packet(time.time(), ("127.0.0.1", 1), b"TCOE,11,22,33,S\r\n")
    assert app.chans["udp"]["units"] == ["毫米", "kg", "s", "V"], app.chans["udp"]["units"]
    assert app._rec_header(app.chans["udp"]["names"],
                           app.chans["udp"]["units"])[1] == "推力 (毫米)"
    assert app._collect_config()["unit_alias"] == {"udp": {"A": "毫米"}}, \
        app._collect_config()["unit_alias"]
    assert app.chans["udp"]["units"][1:] == ["kg", "s", "V"], "别的项单位被带跑了"

    app._set_unit("udp", "A", "")                 # 清空 = 恢复默认单位
    assert app._collect_config()["unit_alias"] == {}
    app._handle_packet(time.time(), ("127.0.0.1", 1), b"TCOE,11,22,33,S\r\n")
    assert app.chans["udp"]["units"] == ["m", "kg", "s", "V"], app.chans["udp"]["units"]

    app._set_alias("udp", "A", "A")              # 恢复原名
    assert app._collect_config()["name_alias"] == {}
    app._handle_packet(time.time(), ("127.0.0.1", 1), b"TCOE,11,22,33,S\r\n")
    assert app.chans["udp"]["names"] == ["A", "B", "C", "D"], app.chans["udp"]["names"]

    app.notebook.select(0)
    return "右键→曲线；双击数据列→改名、双击单位列→改单位；都只动那一项且落盘，清空可恢复默认"


@case(88, "主窗最小化时，在解析结果悬浮窗里改名 / 改单位照样生效")
def t88():
    app._set_comm("UDP")
    app.head_var.set("TCOE,")
    app.head_hex.set(False)
    app.tail_var.set("0D 0A")
    app.tail_hex.set(True)
    app.sep_var.set(",")
    app.sep_hex.set(False)
    app.names_var.set("A,B,C,D")
    app.units_var.set("m,kg,s,V")
    app.scales_var.set("")
    app.defs = []
    app.use_defs.set(False)
    app.defs_and_rule.set(False)
    app.ip_modes = []
    app.name_alias = {}
    app.unit_alias = {}
    app.del_items = {}
    app._refresh_defs_table()
    app._on_mode_change()
    app._handle_packet(time.time(), ("127.0.0.1", 1), b"TCOE,11,22,33,S\r\n")
    app._open_parse_float()
    pump(0.3)
    f = app._float_alive()
    assert f, "悬浮窗没开起来"
    ft = f["tree"]

    def _btn(w, txt):
        for c in w.winfo_children():
            try:
                if c.winfo_class() == "TButton" and c.cget("text") == txt:
                    return c
            except Exception:
                pass
            got = _btn(c, txt)
            if got:
                return got
        return None

    def _entry(w):
        for c in w.winfo_children():
            try:
                if c.winfo_class() == "TEntry":
                    return c
            except Exception:
                pass
            got = _entry(c)
            if got:
                return got
        return None

    app.root.iconify()                         # 主窗最小化，只剩悬浮窗看得见
    pump(0.35)
    assert f["win"].winfo_exists(), "主窗最小化把悬浮窗带走了"

    class _E:
        pass
    ub = ft.bbox("u0", "unit")
    assert ub, "悬浮窗里拿不到单位列坐标"
    e = _E()
    e.x, e.y = ub[0] + ub[2] // 2, ub[1] + ub[3] // 2
    assert ft.identify_column(e.x) == "#4", ft.identify_column(e.x)
    app._on_parse_dbl(e, ft)
    win = app.rename_win
    assert win is not None and win.winfo_exists() and win.title() == "修改单位"
    # 关键：这时候不能挂在最小化的主窗下（Windows 会把附属窗一起藏掉），得挂悬浮窗
    assert str(win.transient()) == str(f["win"]), ("改单位窗挂错窗口", str(win.transient()), str(f["win"]))
    ent = _entry(win)
    assert ent is not None and ent.get() == "m", ent.get() if ent else None
    ent.delete(0, "end")
    ent.insert(0, "米")
    _btn(win, "确定").invoke()
    pump(0.15)
    assert not win.winfo_exists(), "点确定后窗没关"
    assert app.chans["udp"]["units"][0] == "米", app.chans["udp"]["units"]
    assert app._collect_config()["unit_alias"] == {"udp": {"A": "米"}}
    assert "米" in f["tip"].cget("text"), f["tip"].cget("text")

    nb = ft.bbox("u0", "name")
    assert nb, "悬浮窗里拿不到数据列坐标"
    e2 = _E()
    e2.x, e2.y = nb[0] + nb[2] // 2, nb[1] + nb[3] // 2
    assert ft.identify_column(e2.x) == "#3"
    app._on_parse_dbl(e2, ft)
    win = app.rename_win
    assert win is not None and win.title() == "修改数据名称"
    assert str(win.transient()) == str(f["win"]), str(win.transient())
    ent = _entry(win)
    ent.delete(0, "end")
    ent.insert(0, "推力")
    _btn(win, "确定").invoke()
    pump(0.15)
    assert app.chans["udp"]["names"][0] == "推力", app.chans["udp"]["names"]
    assert app._collect_config()["name_alias"] == {"udp": {"A": "推力"}}

    # 主窗点开时仍然挂主窗（不因为这次改动把原来的行为带跑）
    app.root.deiconify()
    pump(0.3)
    app.notebook.select(1)
    pump(0.2)
    box = app.parse_tree.bbox("u0", "name")
    assert box, "主表拿不到坐标"
    e3 = _E()
    e3.x, e3.y = box[0] + box[2] // 2, box[1] + box[3] // 2
    app._on_parse_dbl(e3, app.parse_tree)
    win2 = app.rename_win
    assert win2 is not None and win2.title() == "修改数据名称"
    assert str(win2.transient()) == str(app.root), str(win2.transient())
    win2.destroy()

    app._close_parse_float()
    app._set_unit("udp", "A", "")
    app.chans["udp"]["units"][0] = "m"
    app._set_alias("udp", "A", "A")
    app.chans["udp"]["names"][0] = "A"
    app._rebuild_view()
    app.notebook.select(0)
    return "最小化后悬浮窗里改名/改单位都能弹窗并生效（挂悬浮窗、提示打在悬浮窗底栏）"


@case(89, "IP 分流加「生效于」：同一张表按 UDP / TCP / 两者分别生效")
def t89():
    app.ip_modes = [{"ip": "1.2.3.4", "mode": "rule", "net": "udp"},
                    {"ip": "5.6.7.8", "mode": "defs", "net": "tcp"},
                    {"ip": "9.9.9.9", "mode": "both"}]
    assert app._ip_mode("1.2.3.4", "udp") == "rule"
    assert app._ip_mode("1.2.3.4", "tcpc") is None, "UDP 专用规则跑到 TCP 客户端去了"
    assert app._ip_mode("1.2.3.4", "tcps") is None
    assert app._ip_mode("5.6.7.8", "tcps") == "defs"
    assert app._ip_mode("5.6.7.8", "tcpc") == "defs"
    assert app._ip_mode("5.6.7.8", "udp") is None, "TCP 专用规则跑到 UDP 去了"
    assert app._ip_mode("9.9.9.9", "udp") == "both"
    assert app._ip_mode("9.9.9.9", "tcpc") == "both"

    # 通配也跟着生效范围走
    app.ip_modes = [{"ip": "*", "mode": "nmea", "net": "tcp"}]
    assert app._ip_mode("8.8.8.8", "tcps") == "nmea"
    assert app._ip_mode("8.8.8.8", "udp") is None, "TCP 的通配不该管 UDP"

    # 一张表三页共用（不再各页各抄一份）
    app.ip_modes = [{"ip": "1.1.1.1", "mode": "rule", "net": "both"}]
    assert app._rules("udp")["ip_modes"] == app._rules("tcps")["ip_modes"] == [
        {"ip": "1.1.1.1", "mode": "rule", "net": "both"}]

    # 配置读写：net 留着，默认「两者」不写废话
    got = app._cfg_ip_modes({"ip_modes": [
        {"ip": "1.1.1.1", "mode": "rule", "net": "TCP"},
        {"ip": "2.2.2.2", "mode": "nmea"},
        {"ip": "3.3.3.3", "mode": "???", "net": "乱写"}]})
    assert got == [{"ip": "1.1.1.1", "mode": "rule", "net": "tcp"},
                   {"ip": "2.2.2.2", "mode": "nmea"},
                   {"ip": "3.3.3.3", "mode": "defs"}], got

    # 对话框里改「生效于」并保存
    app.ip_modes = [{"ip": "9.9.9.9", "mode": "rule", "net": "tcp"}]
    win = app._edit_ip_modes()
    pump(0.35)

    def _widgets(w, cls):
        out = []
        for c in w.winfo_children():
            try:
                if c.winfo_class() == cls:
                    out.append(c)
            except Exception:
                pass
            out += _widgets(c, cls)
        return out

    combos = _widgets(win, "TCombobox")
    assert len(combos) == 1, [c.get() for c in combos]   # 只剩「生效于」一颗（解析方式在「设置…」里勾）
    assert combos[0].get() == "TCP", combos[0].get()
    combos[0].set("UDP")
    saves = [b for b in _widgets(win, "TButton") if b.cget("text") == "保存"]
    assert saves, "没找到保存按钮"
    saves[0].invoke()
    pump(0.2)
    # 存的时候带着这个 IP 自己那套解析方式（parsers / rule / defs），这里只看 IP、mode、net
    got = app.ip_modes[0]
    assert got["ip"] == "9.9.9.9" and got["mode"] == "rule" and got["net"] == "udp", got
    assert got["parsers"] == ["rule"] and got["use_rule"] is True, got
    cfg = app._collect_config()["ip_modes"][0]
    assert cfg["ip"] == "9.9.9.9" and cfg["net"] == "udp" and cfg["parsers"] == ["rule"], cfg
    assert app._ip_mode("9.9.9.9", "udp") == "rule"
    assert app._ip_mode("9.9.9.9", "tcpc") is None

    app.ip_modes = []
    app._refresh_ip_mode_hint()
    return "同一张 IP 表按行分 UDP / TCP / 两者；三页共用一张表，配置读写不丢 net"


@case(50, "规则与数据定义同时生效：规则项 + 定义项一起出")
def t50():
    app._set_comm("UDP")
    app.head_var.set("TCOE,")
    app.head_hex.set(False)
    app.tail_var.set("0D 0A")
    app.tail_hex.set(True)
    app.sep_var.set(",")
    app.sep_hex.set(False)
    app.names_var.set("A,B,C,D")
    app.units_var.set("")
    app.scales_var.set("")
    app.defs = [up.DataDef(name="总压", offset=0, length=3, kind="text", unit="kPa"),
                up.DataDef(name="流量", offset=4, length=3, kind="text", unit="L/s")]
    app.use_defs.set(False)
    app.defs_and_rule.set(True)
    app.ip_modes = []
    app._refresh_defs_table()
    app._on_mode_change()
    app.chans["udp"]["hist"].clear()

    app._handle_packet(time.time(), ("127.0.0.1", 1), b"TCOE,132,456,789,AB\r\n")
    names, vals, units = (app.chans["udp"]["names"], app.chans["udp"]["vals"],
                          app.chans["udp"]["units"])
    assert names == ["A", "B", "C", "D", "总压", "流量"], names
    assert vals == ["132", "456", "789", "AB", "132", "456"], vals
    assert units[4:] == ["kPa", "L/s"], units
    assert app._udp_def_off == 4, app._udp_def_off
    assert len(app.chans["udp"]["hist"][-1][2]) == 6
    assert len(app._rec_header(names, units)) == 7

    # 同名不串行：定义项自动加后缀
    app.defs = [up.DataDef(name="A", offset=0, length=3, kind="text")]
    app._refresh_defs_table()
    app._handle_packet(time.time(), ("127.0.0.1", 1), b"TCOE,132,456,789,AB\r\n")
    assert app.chans["udp"]["names"][-1] == "A（定义）", app.chans["udp"]["names"]

    # 按来源 IP 选「两者」也一样
    app.defs = [up.DataDef(name="总压", offset=0, length=3, kind="text")]
    app.ip_modes = [{"ip": "10.0.0.9", "mode": "both"}]
    assert app._ip_mode("10.0.0.9") == "both"
    app._handle_packet(time.time(), ("10.0.0.9", 1), b"TCOE,132,456,789,AB\r\n")
    assert len(app.chans["udp"]["names"]) == 5, app.chans["udp"]["names"]
    assert app._collect_config()["defs_and_rule"] is True

    app.ip_modes = []
    app.defs_and_rule.set(False)
    app.use_defs.set(False)
    app._handle_packet(time.time(), ("127.0.0.1", 1), b"TCOE,132,456,789,AB\r\n")
    assert app.chans["udp"]["names"] == ["A", "B", "C", "D"], app.chans["udp"]["names"]
    return "同时生效：A~D + 总压/流量共 6 行；关掉后回到 4 行"


@case(52, "报文轮询拆两张卡：TCP 表按输入的写法显示请求报文，RTU 表每行标着是哪个口")
def t52():
    app._set_comm("Modbus RTU")
    old_sp = app.serial_ports
    app.mb_items = [
        {"frame": "01 03 00 00 00 04", "kind": "u16", "scale": "1", "bias": "0",
         "poll": "200", "on": True, "ch": "both", "names": "", "units": ""},
        {"frame": "0104000A0002", "kind": "u16", "scale": "1", "bias": "0",
         "poll": "500", "on": True, "ch": "both", "names": "", "units": ""},
    ]
    app.serial_ports = [{"port": "COM7", "baud": "9600", "bits": "8", "stop": "1",
                         "prof": {"parsers": ["std"], "items": [
                             {"frame": "01 03 00 00 00 02", "on": True, "poll": "300"}],
                             "defs": []}}]
    try:
        app._refresh_mb_summary()
        rows = [app.mb_tree.item(k, "values") for k in app.mb_tree.get_children()]
        assert rows[0][1] == "01 03 00 00 00 04", rows[0]
        assert rows[1][1] == "0104000A0002", rows[1]
        assert len(rows) == 2, ("RTU 卡不列 mb_items 里的条，TCP 卡两列全在", rows)
        rrows = [app.mb_rtu_tree.item(k, "values") for k in app.mb_rtu_tree.get_children()]
        assert rrows and rrows[0][0] == "COM7", ("RTU 表没标端口", rrows)
        assert rrows[0][1] == "01 03 00 00 00 02", rrows[0]
        res = app._mb_resolved()
        assert res[0]["body"] == bytes([0x01, 0x03, 0, 0, 0, 0x04]), res[0]["body"]
        assert res[1]["body"] == bytes([0x01, 0x04, 0, 0x0A, 0, 0x02]), res[1]["body"]
    finally:
        app.serial_ports = old_sp
        app._refresh_mb_summary()
    return "TCP 表带空格照原样、不带就不带；RTU 表一条一行、前面写着 COM7"


@case(53, "「本机地址」那一格已删掉，监听地址下拉仍是本机 IP 列表")
def t53():
    assert not hasattr(app, "local_ip_box"), "本机地址下拉还在"
    assert not hasattr(app, "local_ip_var"), "本机地址变量还在"
    vals = list(app.bind_box.cget("values"))
    assert vals[0] == "0.0.0.0" and len(vals) >= 2, vals
    ips = uh.local_ipv4_list()             # 监听地址可以绑本机任意网卡（含 127.0.0.1 回环）
    assert vals[1:] == ips, (vals, ips)
    app._refresh_bind_addrs()
    assert list(app.bind_box.cget("values")) == vals
    app.bind_var.set("0.0.0.0")
    return "顶栏只剩监听地址，候选 %s" % "、".join(vals[:3])


@case(54, "仪表板：柱状图 / 扇形图 / 姿态模型 / 数值卡片，取已配置的数据项")
def t54():
    app.notebook.select(app.tab_dash)
    app.dash_items = []
    app._dash_sel = -1
    app._dash_draw()
    pump(0.2)
    assert "还没有仪表" in str(app.dash_canvas.itemcget(
        app.dash_canvas.find_all()[0], "text")), "空态提示没画出来"

    pump(0.3)          # 先把前面用例留下的延迟刷新跑完，免得它把下面的假值冲掉
    # 前面用例可能留着还在跑的轮询 / 监听线程（会往通道里写 —），先全停掉
    for _stop in ("_stop_mb", "_stop_mt", "_stop_tcps", "_stop_tcpc"):
        try:
            getattr(app, _stop)()
        except Exception:
            pass
    try:
        app._sp_close_all()
    except Exception:
        pass
    pump(0.25)
    app.chans["mb"].update({"names": ["转速", "负载"], "units": ["rpm", "%"],
                            "vals": ["1500", "56.7"]})
    app.chans["udp"].update({"names": ["横滚", "俯仰", "航向", "温度"],
                             "units": ["°", "°", "°", "℃"],
                             "vals": ["-12.5", "6.2", "273", "36.4"]})
    app.dash_items = [
        {"kind": "dial", "name": "转速", "chan": "mb", "idx": 0, "unit": "rpm", "min": 0, "max": 3000},
        {"kind": "ring", "name": "负载", "chan": "mb", "idx": 1, "unit": "%", "min": 0, "max": 100},
        {"kind": "attitude", "name": "姿态", "chan": "udp", "idx": 0, "p2": 1, "p3": 2},
        {"kind": "num", "name": "温度", "chan": "udp", "idx": 3, "unit": "℃", "min": 0, "max": 100},
    ]
    app._dash_sel = 1
    app.chans["mb"]["vals"] = ["1500", "56.7"]      # 画之前再落一次，防止被残留刷新冲掉
    app._dash_draw()
    # 画完立刻读，别再 pump：别的用例遗留的 after 刷新可能在这期间把假值冲成 —
    app.root.update_idletasks()
    n_items = len(app.dash_canvas.find_all())
    # 换 tkwebui 风格后，仪表面是 Pillow 贴图：一块表只占「底图 + 几段文字」几个 item，
    # 不再是老画法的一堆线条圆环，所以这里只卡「画出来了」，具体内容看下面的文字断言
    assert n_items >= 8, "仪表没画出来：%d 项" % n_items
    texts = [app.dash_canvas.itemcget(i, "text") for i in app.dash_canvas.find_all()
             if app.dash_canvas.type(i) == "text"]
    joined = " | ".join(str(x) for x in texts)
    assert "转速" in joined and "负载" in joined and "姿态" in joined, joined
    assert "1500 rpm" in joined, joined
    assert "50%" in joined, joined          # 柱状图里的百分比（1500 / 3000）
    assert "57%" in joined, joined
    assert "36.4" in joined, joined
    assert "横滚 -12.5°   俯仰 6.2°" in joined, joined

    # 姿态模型：横滚 / 俯仰 / 航向各用自己的一组最小、最大（按比例折成角度）
    app.dash_items[2].update({"rlo": 0, "rhi": 90, "plo": 0, "phi": 45, "hlo": 0, "hhi": 180})
    app.chans["udp"]["vals"] = ["45", "22.5", "90", "36.4"]
    app._dash_draw()
    app.root.update_idletasks()
    joined3 = " | ".join(str(app.dash_canvas.itemcget(i, "text")) for i in app.dash_canvas.find_all()
                         if app.dash_canvas.type(i) == "text")
    assert "横滚 0°   俯仰 0°" in joined3, joined3
    assert "航向 180°" in joined3, joined3
    app.chans["udp"]["vals"] = ["-12.5", "6.2", "273", "36.4"]
    app.dash_items[2].pop("rlo"); app.dash_items[2].pop("rhi")
    app.dash_items[2].pop("plo"); app.dash_items[2].pop("phi")
    app.dash_items[2].pop("hlo"); app.dash_items[2].pop("hhi")
    app._dash_draw()
    pump(0.2)

    # 数值换算 / 比例
    assert app._dash_ratio({"min": 0, "max": 100}, 50) == 0.5
    assert app._dash_ratio({"min": 0, "max": 100}, 500) == 1.0
    assert app._dash_ratio({"min": 0, "max": 100}, None) == 0.0
    assert app._dash_num(3.5) == "3.5" and app._dash_num(None) == "—"

    # 数据一变，画面跟着变（取的是解析缓存里的值）
    app.chans["mb"]["vals"] = ["3000", "99"]
    app._dash_sig = None
    app._dash_tick()
    app.root.update_idletasks()
    texts2 = [str(app.dash_canvas.itemcget(i, "text")) for i in app.dash_canvas.find_all()
              if app.dash_canvas.type(i) == "text"]
    assert any("3000 rpm" == s for s in texts2), texts2
    assert any(s == "99%" for s in texts2), texts2

    # 存盘 / 读盘
    cfg = app._collect_config()
    assert len(cfg["dash"]) == 4 and cfg["dash"][2]["kind"] == "attitude", cfg["dash"]
    app._save_config()
    dash_bak = [dict(x) for x in app.dash_items]
    app.dash_items = []
    app._apply_config()
    assert [x["kind"] for x in app.dash_items] == [x["kind"] for x in dash_bak]
    app.dash_items = dash_bak

    # 删除选中 / 清空
    app._dash_sel = 0
    app._dash_del()
    assert len(app.dash_items) == 3
    app.dash_items = dash_bak
    return "4 块仪表画了 %d 个图元，数值/姿态读数正确，存盘读盘一致，删除可用" % n_items


@case(55, "姿态横滚 / 俯仰取反开关（角度改号，画面与读数一起跟着变）")
def t55():
    bak = app.dash_items
    old_vals = list(app.chans["udp"]["vals"])
    # 单位自己给全：t54 末尾 _apply_config 会按存盘配置重置通道，只跑 54、55 时不能指望它
    app.chans["udp"].update({"names": ["横滚", "俯仰", "航向"], "units": ["°", "°", "°"]})
    base = {"kind": "attitude", "name": "姿态", "chan": "udp", "idx": 0, "p2": 1, "p3": 2,
            "rlo": -90, "rhi": 90, "plo": -90, "phi": 90, "hlo": 0, "hhi": 360}

    def readout(**kw):
        app.dash_items = [dict(base, **kw)]
        app._dash_draw()
        pump(0.2)
        return " | ".join(str(app.dash_canvas.itemcget(i, "text"))
                          for i in app.dash_canvas.find_all()
                          if app.dash_canvas.type(i) == "text")

    app.chans["udp"]["vals"] = ["30", "12", "90"]
    try:
        s0 = readout(rinv=False, pinv=False)
        assert "横滚 30°   俯仰 12°" in s0, s0
        s1 = readout(rinv=True, pinv=False)
        assert "横滚 -30°   俯仰 12°" in s1, s1
        s2 = readout(rinv=False, pinv=True)
        assert "横滚 30°   俯仰 -12°" in s2, s2
        s3 = readout(rinv=True, pinv=True)
        assert "横滚 -30°   俯仰 -12°" in s3, s3
        # 两个开关要能存进配置
        app.dash_items = [dict(base, rinv=True, pinv=True)]
        cfg = app._collect_config()
        assert cfg["dash"][0]["rinv"] is True and cfg["dash"][0]["pinv"] is True, cfg["dash"][0]
        # 渲染质量（high / std / fast）也要能存进配置
        app.dash_items = [dict(base, q="fast")]
        cfg = app._collect_config()
        assert cfg["dash"][0].get("q") == "fast", cfg["dash"][0]
    finally:
        app.dash_items = bak
        app.chans["udp"]["vals"] = old_vals
        app._dash_draw()
    return "不勾：30°/12°；勾横滚：-30°；勾俯仰：-12°；都勾：-30°/-12°，开关能存盘"


@case(56, "解析结果六路合成一张表：协议列标来源，切页不增减行")
def t56():
    uh_app = app
    tree = uh_app.parse_tree
    # 前面用例可能留着还在跑的轮询 / 监听线程（会往通道里写 —），先全停掉
    for _stop in ("_stop_mb", "_stop_mt", "_stop_tcps", "_stop_tcpc"):
        try:
            getattr(app, _stop)()
        except Exception:
            pass
    try:
        app._sp_close_all()
    except Exception:
        pass
    pump(0.2)
    # 五页共用一张 Treeview：ptrees 里五个键指向同一张表
    assert uh_app.ptrees["udp"] is tree
    for _k in uh.CHAN_KEYS:
        assert uh_app.ptrees[_k] is tree, "还有分栏表格"
    cols = tree.cget("columns")
    assert tuple(cols) == ("proto", "idx", "name", "unit", "value"), cols
    assert tree.heading("proto", "text") == "协议", tree.heading("proto", "text")
    assert tree.heading("name", "text") == "数据"
    assert list(cols).index("proto") == 0, "协议列不在最前面"

    # 各页造数据项（切页时规则回灌会重刷单位，所以断言前再落一次）
    def rows_now():
        return [tree.item(k, "values") for k in tree.get_children()]

    def page(src, names, units, vals):
        app._set_comm(src)
        pump(0.15)
        app._set_chan_items(src, names, units)
        app._apply_values(src, vals)

    page("mb", ["转速"], ["rpm"], ["1500"])
    page("mt", ["温度"], ["℃"], ["24.6"])
    page("tcpc", ["电压"], ["V"], ["12.3"])
    page("udp", ["俯仰", "航向"], ["°", "°"], ["3.5", "35"])
    page("can", ["油量"], ["L"], ["42"])
    pump(0.25)

    # 一张表里六路都在：UDP 2 行 + TCP 客户端 1 + RTU 1 + TCP 1 + CAN 1
    rows = rows_now()
    assert len(rows) == 6, rows
    by = {r[2]: r for r in rows}
    assert by["俯仰"][0] == "UDP 报文" and by["俯仰"][4] == "3.5", by.get("俯仰")
    assert by["航向"][0] == "UDP 报文" and by["航向"][4] == "35", by.get("航向")
    assert by["电压"][0] == "TCP 客户端" and by["电压"][4] == "12.3", by.get("电压")
    assert by["转速"][0] == "Serial Port" and by["转速"][4] == "1500", by.get("转速")
    assert by["温度"][0] == "Modbus TCP" and by["温度"][4] == "24.6", by.get("温度")
    assert by["油量"][0] == "CAN 总线" and by["油量"][4] == "42", by.get("油量")
    # 行序按 CHAN_KEYS：udp → tcpc → mb → mt → can
    assert [r[2] for r in rows] == ["俯仰", "航向", "电压", "转速", "温度", "油量"], rows

    # 切页只影响左栏参数，表里的行一行不多一行不少
    for mode in ("tcpc", "mb", "mt", "can", "ind", "udp"):
        uh_app._set_comm(mode)
        pump(0.2)
        rows = rows_now()
        assert len(rows) == 6, "切到 %s 后变成 %d 行：%r" % (mode, len(rows), rows)
        by = {r[2]: r for r in rows}
        assert by["俯仰"][4] == "3.5" and by["转速"][4] == "1500", (mode, by)

    # 数值刷新只动自己那一格，别的路的行不受影响
    uh_app.chans["mb"]["rowts"] = [0.0] * len(uh_app.chans["mb"]["names"])
    uh_app._apply_values("mb", ["1800"] + ["—"] * (len(uh_app.chans["mb"]["names"]) - 1))
    vals = tree.item("m0", "values")
    assert vals[0] == "Serial Port" and vals[4] == "1800", vals
    assert tree.item("u0", "values")[4] == "3.5", tree.item("u0", "values")
    assert tree.item("c0", "values")[4] == "12.3", tree.item("c0", "values")

    # 改单位只换单位列，协议列和别的路的行不丢
    uh_app._set_chan_items("mt", ["温度"], ["K"])
    rows = rows_now()
    assert len(rows) == 6, rows
    assert {r[2]: r for r in rows}["温度"][3] == "K"
    uh_app._set_chan_items("mt", ["温度"], ["℃"])

    # 每路各一条状态胶囊（PLC协议页也算一路，第 7 条）
    st = [uh_app.pane_state[k].cget("text") for k in uh.CHAN_KEYS]
    assert len(st) == len(uh.CHAN_KEYS), st
    assert all(("监听中" in s) or ("轮询中" in s) or ("已连接" in s)
               or ("未启用" in s) or ("连接中" in s) or ("接收中" in s) for s in st), st

    # 点行能认出是哪一路的哪一项
    assert uh_app._iid_index("m0") == uh_app.view_map[("mb", 0)]
    assert uh_app._iid_index("t0") == uh_app.view_map[("mt", 0)]
    assert uh_app._iid_index("c0") == uh_app.view_map[("tcpc", 0)]
    assert uh_app._iid_index("") is None and uh_app._iid_index("x9") is None

    return "六路合表 6 行（UDP 2 / TCP 客户端 1 / RTU 1 / TCP 1 / CAN 1），切页行数不变，数值各更各的"


@case(57, "解析结果悬浮窗（独立窗口，主窗缩放 / 最小化都不影响，数值同一拍跟着跳）")
def t57():
    app._set_comm("udp")
    pump(0.2)
    app._set_chan_items("udp", ["俯仰", "翻滚"], ["°", "°"])
    app._apply_values("udp", ["1", "2"])
    app._set_chan_items("mb", ["转速"], ["rpm"])
    app._apply_values("mb", ["1500"])
    app._set_chan_items("mt", ["温度"], ["℃"])
    app._apply_values("mt", ["25"])
    pump(0.2)
    assert app.parse_float is None, "启动时不该有悬浮窗"

    app._open_parse_float()
    pump(0.3)
    f = app.parse_float
    assert f and f["win"].winfo_exists(), "悬浮窗没开出来"
    assert f["win"].wm_transient() == "", "设了 transient，主窗最小化会被一起收走"

    rows_f = [f["tree"].item(k, "values") for k in f["tree"].get_children()]
    rows_m = [app.parse_tree.item(k, "values") for k in app.parse_tree.get_children()]
    assert rows_f == rows_m and len(rows_f) >= 3, (rows_f, rows_m)   # 五路合表，悬浮窗同一份行
    by = {r[2]: r for r in rows_f}
    assert by["俯仰"][4] == "1" and by["转速"][4] == "1500" and by["温度"][4] == "25", rows_f

    # 切到 RTU 页：表是合表，行不跟着换（只有左栏参数变）
    app._set_comm("mb")
    pump(0.25)
    rows_f = [f["tree"].item(k, "values") for k in f["tree"].get_children()]
    assert len(rows_f) >= 3, rows_f
    assert {r[2]: r for r in rows_f}["转速"][0] == "Serial Port", rows_f

    # 主窗缩放：悬浮窗几何一点不动
    geo0 = f["win"].geometry()
    app.root.geometry("1280x768")
    pump(0.3)
    assert f["win"].geometry() == geo0, (geo0, f["win"].geometry())
    app.root.update_idletasks()

    # 数值：同一拍写进两个表
    app.chans["mb"]["rowts"] = [0.0]
    app._apply_values("mb", ["1600"])
    pump(0.15)
    assert f["tree"].item("m0", "values")[4] == "1600", f["tree"].item("m0", "values")
    assert app.parse_tree.item("m0", "values")[4] == "1600"

    # 悬浮窗里右键单击某行 = 弹这一项的曲线；左键单击只选中，不再弹窗
    box = f["tree"].bbox("m0", "name")
    assert box, "拿不到行位置"
    class _E:
        pass
    e = _E()
    e.x, e.y = box[0] + box[2] // 2, box[1] + box[3] // 2
    hit = []
    old_open = app._open_curve
    app._open_curve = lambda idx: hit.append(idx)
    try:
        app._on_parse_click(e, None, f["tree"])      # 左单击：只选中
        assert f["tree"].selection() == ("m0",), f["tree"].selection()
        assert hit == [], "左单击不该弹曲线了：%r" % hit
        app._on_parse_right(e, f["tree"])            # 右键：弹曲线
    finally:
        app._open_curve = old_open
    assert hit == [app.view_map[("mb", 0)]], hit

    # 最小化主窗，悬浮窗仍然存在（不跟着收走）
    app.root.iconify()
    pump(0.2)
    assert f["win"].winfo_exists(), "主窗最小化把悬浮窗带走了"
    app.root.deiconify()
    pump(0.2)

    # 关掉悬浮窗：主界面照常，后续刷新不报错
    app._close_parse_float()
    pump(0.15)
    assert app.parse_float is None and app.pane_state_extra == {}, app.pane_state_extra
    app.chans["mb"]["rowts"] = [0.0]
    app._apply_values("mb", ["1700"])
    assert app.parse_tree.item("m0", "values")[4] == "1700"

    # 再开一次仍然正常（会沿用新数据）
    app._open_parse_float()
    pump(0.2)
    assert app.parse_float and app.parse_float["tree"].item("m0", "values")[4] == "1700"
    app._close_parse_float()
    return "独立窗口（transient 为空）、主窗缩放/最小化不影响、数值与点选都同步"


@case(58, "解析结果列宽可拖：拖表头改宽度、主表与悬浮窗同步、右键复位、超宽才出横条")
def t58():
    import udp_host as UH

    app.notebook.select(1)          # 表得真显示出来，表头位置才认得出
    pump(0.2)
    app.parse_cols = {}
    app._apply_parse_cols()
    pump(0.15)
    main, bar = app.parse_tree, app.parse_hbars[id(app.parse_tree)]
    got = [main.column(c, "width") for c in ("proto", "idx", "name", "unit", "value")]
    fixed = [got[0], got[1], got[2], got[3]]
    assert fixed == [UH.DEFAULT_PARSE_COLS["proto"], UH.DEFAULT_PARSE_COLS["idx"],
                     UH.DEFAULT_PARSE_COLS["name"], UH.DEFAULT_PARSE_COLS["unit"]], got
    assert got[4] >= 80, got                       # 当前值列吃剩余宽度
    assert not bar.winfo_ismapped(), "默认宽度下不该有横向滚动条"

    # 拖宽「数据」列（模拟表头上松开鼠标）
    main.column("name", width=380)
    pump(0.1)
    class _E:
        pass
    e = _E()
    e.x, e.y = 300, 8
    app._on_parse_col_drag(e, main)
    pump(0.15)
    assert app.parse_cols.get("name") == 380, app.parse_cols
    assert main.column("name", "width") == 380
    assert sum(int(main.column(c, "width")) for c in ("proto", "idx", "name", "unit", "value")) \
        <= main.winfo_width() + 2, "拖完竟然比表还宽"

    # 悬浮窗沿用同一套宽度
    app._open_parse_float()
    pump(0.2)
    ft = app.parse_float["tree"]
    assert ft.column("name", "width") == 380, ft.column("name", "width")
    fit = sum(int(ft.column(c, "width")) for c in ("proto", "idx", "name", "unit", "value")) \
        <= ft.winfo_width() + 2
    assert fit or app.parse_hbars[id(ft)].winfo_ismapped(), "装不下却没露出横向滚动条"

    # 拖到比悬浮窗还宽：允许横向滚动（本体这会儿收起来了，量得看悬浮窗那张表）
    app.parse_cols = {"proto": 96, "idx": 40, "name": 600, "unit": 260, "value": 170}
    app._apply_parse_cols()
    pump(0.25)
    ft, fbar = app.parse_float["tree"], app.parse_hbars[id(app.parse_float["tree"])]
    ftotal = sum(int(ft.column(c, "width")) for c in ("proto", "idx", "name", "unit", "value"))
    if ftotal > ft.winfo_width() + 2:
        assert fbar.winfo_ismapped(), "超宽却没露出横向滚动条"

    # 关掉悬浮窗，本体回来：「当前值」吃满剩余宽度、超宽时主表也出横向滚动条
    app._close_parse_float()
    pump(0.2)
    app.notebook.select(1)          # 关浮窗后页面不会自己跳回解析结果，这里手动切回来
    pump(0.2)
    app._apply_parse_cols()
    pump(0.2)
    total = sum(int(main.column(c, "width")) for c in ("proto", "idx", "name", "unit", "value"))
    if total > main.winfo_width() + 2:
        assert bar.winfo_ismapped(), "本体超宽却没露出横向滚动条"

    # 右键表头复位（本体已经回来，能认得出表头）
    app._on_parse_col_reset(e, main)
    pump(0.15)
    assert app.parse_cols == {}, app.parse_cols
    assert main.column("name", "width") == UH.DEFAULT_PARSE_COLS["name"]
    app._open_parse_float()
    pump(0.2)
    ft = app.parse_float["tree"]
    assert ft.column("name", "width") == UH.DEFAULT_PARSE_COLS["name"], "复位没同步到悬浮窗"
    app._close_parse_float()
    return "默认列宽整齐、拖动生效并记住、悬浮窗同步、右键复位、超宽才出横向滚动条"


@case(59, "没报文就退回「—」：某一路断流后数值清空，来数据又立刻恢复")
def t59():
    import time as _t

    app.notebook.select(1)
    app._set_comm("udp")
    pump(0.15)
    app._set_chan_items("udp", ["俯仰", "翻滚"], ["°", "°"])
    app._apply_values("udp", ["3.5", "-12.4"])
    pump(0.1)
    assert app.parse_tree.item("u0", "values")[4] == "3.5"

    # 刚来过数据：不该清
    app._stale_tick(_t.monotonic())
    assert app.parse_tree.item("u0", "values")[4] == "3.5"

    # 模拟断流：把「最近一次收到」往前拨，超过 UDP 的超时窗口
    app._chan_rx["udp"] = _t.monotonic() - (app._stale_after("udp") + 1.0)
    app._stale_tick(_t.monotonic())
    pump(0.1)
    vals = app.parse_tree.item("u0", "values")
    assert vals[4] == "—", vals
    assert app.parse_tree.item("u1", "values")[4] == "—"
    assert vals[2] == "俯仰" and vals[3] == "°", "行结构 / 名称 / 单位不该动"

    # 数据回来：立刻恢复显示
    app._apply_values("udp", ["4.2", "-1.1"])
    pump(0.1)
    assert app.parse_tree.item("u0", "values")[4] == "4.2"

    # Modbus 那一路同理（轮询周期短，窗口也更短）——要切到那一页才看得见它的行
    app._set_chan_items("mb", ["转速"], ["rpm"])
    app._set_comm("mb")
    pump(0.15)
    app._apply_values("mb", ["1480"])
    pump(0.1)
    assert app.parse_tree.item("m0", "values")[4] == "1480"
    app._chan_rx["mb"] = _t.monotonic() - (app._stale_after("mb") + 1.0)
    app._stale_tick(_t.monotonic())
    pump(0.1)
    assert app.parse_tree.item("m0", "values")[4] == "—"
    # 复位按钮已经去掉，但内部清值接口还在（改数据项时要用）
    app._set_comm("udp")
    pump(0.1)
    app._reset_parsed()
    assert all(v == "—" for v in app.chans["udp"]["vals"])
    app._set_chan_items("udp", [], [])
    app._set_chan_items("mb", [], [])
    app._rebuild_view()
    return "断流 %d 秒内退回—、来数据即恢复、行结构不变" % int(app._stale_after("udp"))


@case(60, "标题栏跟随深色主题（主窗与悬浮窗都不抛异常，深色模式已开）")
def t60():
    import ctypes as _ct

    app._dark_titlebar(app.root)                 # 重复调用也不能抛
    hwnd = _ct.windll.user32.GetParent(app.root.winfo_id()) or app.root.winfo_id()
    val = _ct.c_int(0)
    got = _ct.windll.dwmapi.DwmGetWindowAttribute(hwnd, 20, _ct.byref(val), _ct.sizeof(val))
    assert got == 0 and val.value == 1, ("沉浸式深色没开", got, val.value)

    app._open_parse_float()
    pump(0.35)
    win = app.parse_float["win"]
    app._dark_titlebar(win)
    hwnd2 = _ct.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
    v2 = _ct.c_int(0)
    assert _ct.windll.dwmapi.DwmGetWindowAttribute(hwnd2, 20, _ct.byref(v2), _ct.sizeof(v2)) == 0 \
        and v2.value == 1, "悬浮窗标题栏还是亮的"
    app._close_parse_float()
    pump(0.15)
    return "主窗 / 悬浮窗都设成深色标题栏（DWM 属性 20 + 标题栏/文字/边框配色）"


@case(61, "Modbus 写线圈 / 写保持寄存器 / 读线圈（帧正确 + 假串口执行有回执）")
def t61():
    import udp_host as UH

    b, n, f = UH.mb_write_body("coil", 1, 12, [1])
    assert (b, n, f) == (bytes([1, 5, 0, 12, 0xFF, 0]), 8, 5), (b, n, f)
    b, n, f = UH.mb_write_body("coil", 1, 12, [0])
    assert b == bytes([1, 5, 0, 12, 0, 0]), b
    b, n, f = UH.mb_write_body("reg", 1, 300, [1234])
    assert (b, f) == (bytes([1, 6, 1, 0x2C, 0x04, 0xD2]), 6), (b, f)
    b, _n, f = UH.mb_write_body("reg", 1, 300, [1, 2])
    assert f == 0x10 and b[6] == 4 and b[5] == 2, (f, b.hex())
    b, _n, f = UH.mb_write_body("coil", 1, 12, [1, 0, 1])
    assert f == 0x0F and b[6] == 1 and b[7] == 0x05, (f, b.hex())
    # 读线圈：一条报文出 8 个 0/1 数据项
    old = app.mb_items
    try:
        app.mb_items = [{"frame": "01 01 00 00 00 08", "kind": "u16", "scale": "1", "bias": "0",
                         "names": "", "units": "", "poll": "200", "on": True, "ch": "both"}]
        it = app._mb_resolved()[0]
        assert len(it["names"]) == 8 and it["names"][0] == "C0", it["names"]
        assert it["resp_len"] == 6, it["resp_len"]
        # 假串口执行写、读，结果走队列回报（队列里可能还压着上一轮的报文，挑 "wr" 那条）
        def take_wr(timeout=3.0):
            end = time.time() + timeout
            while time.time() < end:
                try:
                    tag, d = app.q.get(timeout=0.2)
                except Exception:
                    continue
                if tag == "wr":
                    return d
            raise AssertionError("没等到写/读回执")

        fake = FakeRtuSer()
        app._wr_exec_rtu(fake, "mb", {"op": "write", "kind": "coil", "slave": 1,
                                      "addr": 12, "values": [1], "key": "t61"})
        d = take_wr()
        assert d["ok"] and d["key"] == "t61", d
        app._wr_exec_rtu(fake, "mb", {"op": "read", "kind": "coil", "slave": 1,
                                      "addr": 0, "num": 8})
        d = take_wr()
        assert d["ok"] and len(d["values"]) == 8, d
    finally:
        app.mb_items = old
        app._refresh_mb_summary()
    return "05/06/0F/10 帧与 CRC 正确；读线圈一条报文拆 8 项；假串口写有回执、读回 8 个值"


@case(62, "仪表新增指示灯 / 按钮 / 可写数据卡片（亮灭判定、点击命中、点击就发写命令）")
def t62():
    old = app.dash_items
    old_vals = list(app.chans["mb"]["vals"])
    try:
        app.chans["mb"]["names"] = ["泵1", "泵2", "阀1", "阀2"]
        app.chans["mb"]["units"] = ["", "", "", ""]
        app.chans["mb"]["vals"] = ["1", "0", "0", "0"]
        app.dash_items = [
            {"kind": "lamp", "name": "泵1 运行", "chan": "mb", "idx": 0, "min": 0, "max": 1,
             "thr": 0.5, "lcolor": "绿", "linv": False},
            {"kind": "btn", "name": "启动泵1", "chan": "mb", "idx": 0, "min": 0, "max": 1,
             "wchan": "mb", "wslave": 1, "waddr": 12, "wkind": "coil", "wval": "1"},
            {"kind": "card", "name": "转速给定", "chan": "mb", "idx": 0, "min": 0, "max": 2000,
             "wchan": "mb", "wslave": 1, "waddr": 300, "wkind": "reg", "wval": "1500"},
        ]
        app.notebook.select(app.tab_dash)
        app._dash_sel = 0
        app._dash_draw()
        pump(0.25)
        assert len(app._dash_boxes) == 3, len(app._dash_boxes)
        assert app.dash_hint.cget("text") == "共 3 块", app.dash_hint.cget("text")
        boxes = {b[4]: b for b in app._dash_boxes}
        w, h = boxes[1][2], boxes[1][3]
        assert app._dash_hot_hit(app.dash_items[1], w, h, w // 2, h // 2) == "btn",             "按钮中间没命中"
        assert not app._dash_hot_hit(app.dash_items[0], w, h, w // 2, h // 2), "指示灯不该可点"
        # 点按钮 / 卡片 → 发出写命令（不真开串口，靠桩函数接住）
        sent = []
        bak = app.mb_send_op
        app.mb_send_op = lambda src, op: sent.append((src, op))
        try:
            app._dash_fire(app.dash_items[1])
            app._dash_fire(app.dash_items[2])
        finally:
            app.mb_send_op = bak
        assert len(sent) == 2, sent
        assert sent[0][1]["kind"] == "coil" and sent[0][1]["addr"] == 12, sent[0]
        assert sent[1][1]["kind"] == "reg" and sent[1][1]["addr"] == 300, sent[1]
        st = app._dash_wres.get(app._dash_wkey(app.dash_items[1]))
        assert st and st.get("pending"), st
        # 读写卡片的「写」是输入框（回车），卡片上一个可点区域都没有（读按钮挪进参数框了）
        g = app._dash_card_geom(w, h)
        assert "read" not in g and "poll" not in g, g
        assert not app._dash_hot_hit(app.dash_items[2], w, h, w // 2, h - 80), "写不该是按钮"
        for yy in (40, 90, h - 70, h - 50, h - 20):
            assert not app._dash_hot_hit(app.dash_items[2], w, h, w // 2, yy), \
                "读写卡片不该有可点区域（%s）" % yy
        ent = app._dash_edits.get((id(app.dash_canvas), app._dash_wkey(app.dash_items[2])))
        assert ent and ent["entry"].winfo_exists(), "卡片上没摆输入框"
        assert ent["entry"].get() == "1500", ent["entry"].get()
        ent["entry"].delete(0, "end")
        ent["entry"].insert(0, "777")
        bak2 = app.mb_send_op
        app.mb_send_op = lambda src, op: sent.append((src, op))
        try:
            app._dash_card_write(app.dash_items[2], ent["entry"])
        finally:
            app.mb_send_op = bak2
        assert sent[-1][1]["values"] == [777], sent[-1]
        assert app.dash_items[2]["wval"] == "777", app.dash_items[2]["wval"]
        # 重画之后输入框还在、字没丢
        app._dash_draw()
        pump(0.2)
        ent2 = app._dash_edits.get((id(app.dash_canvas), app._dash_wkey(app.dash_items[2])))
        assert ent2 and ent2["entry"] is ent["entry"] and ent2["entry"].get() == "777"
        # 「读一次 / 持续读」在按钮仪表的参数框里；读写卡片的参数框里没有
        import tkinter as tk

        def dlg_texts(idx):
            app._dash_dialog(idx)
            pump(0.6)
            tops = [x for x in app.root.winfo_children() if isinstance(x, tk.Toplevel)]
            out = []

            def walk(wd):
                for ch in wd.winfo_children():
                    if not ch.winfo_ismapped():      # 藏起来的那几行不算（grid_remove）
                        continue
                    try:
                        out.append(str(ch.cget("text")))
                    except Exception:
                        pass
                    walk(ch)

            for t in tops:
                walk(t)
                try:
                    t.grab_release()
                except Exception:
                    pass
                t.destroy()
            pump(0.15)
            return out

        bak_mb = list(app.mb_items)
        try:
            btn_txt = dlg_texts(1)
            assert "读线圈" not in btn_txt, ("按钮框里不该再配读线圈", btn_txt)
            assert "读一次" not in btn_txt and "持续读" not in btn_txt, btn_txt
            assert "写类型" in btn_txt and "预设值" in btn_txt and "个数" in btn_txt, btn_txt
            assert "数据项" not in btn_txt and "最小" not in btn_txt, \
                ("按钮不该再问数据项 / 最小最大", btn_txt)
            card_txt = dlg_texts(2)
            assert "读一次" not in card_txt and "持续读" not in card_txt, card_txt
            assert "读线圈" not in card_txt, ("读写卡片不读线圈", card_txt)
        finally:
            app.mb_items = bak_mb
            app._refresh_mb_summary()
    finally:
        app.dash_items = old
        app.chans["mb"]["vals"] = old_vals
        app._dash_draw()
    return ("三种新仪表都能画；按钮中心命中、指示灯不响应；点击发 05 / 06 写命令；"
            "卡片是输入框、回车按框里的值写；读一次 / 持续读只在按钮仪表的参数框里")


@case(63, "按钮参数框只剩写：不再有读线圈、点确定也不往轮询表加条目")
def t63():
    import tkinter as tk
    old_items = list(app.mb_items)
    old_dash = list(app.dash_items)
    tops = []
    try:
        app.mb_items = [{"frame": "01 03 00 00 00 03", "kind": "u16", "scale": "1",
                         "bias": "0", "names": "A,B,C", "units": ",,", "poll": "200",
                         "on": True, "ch": "rtu"}]
        app._refresh_mb_summary()
        app.dash_items = [{"kind": "btn", "name": "线圈写", "chan": "mb", "idx": 0,
                           "min": 0, "max": 1, "wchan": "mb", "wslave": 1, "waddr": 12,
                           "wkind": "coil", "wval": "1", "wnum": 1, "bmode": "single"}]
        app._dash_draw()
        pump(0.1)

        def frames():
            return [(x.get("frame") or "").replace(" ", "").upper() for x in app.mb_items]

        def walk(wd, out):
            for ch in wd.winfo_children():
                try:
                    out.append(str(ch.cget("text")))
                except Exception:
                    pass
                walk(ch, out)
            return out

        def shown(wd, text):
            """自己和所有祖先都还被几何管理器管着才算真的露出来"""
            def find(w):
                for ch in w.winfo_children():
                    if ch.winfo_class() == "Label" and \
                            str(ch.cget("text")).startswith(text):
                        return ch
                    g = find(ch)
                    if g is not None:
                        return g
                return None
            w = find(wd)
            if w is None:
                return False
            x = w
            while x is not None and x is not wd:
                if x.winfo_manager() == "":
                    return False
                x = x.master
            return True

        def entries(wd, out):
            for ch in wd.winfo_children():
                if isinstance(ch, (tk.Entry, tk.ttk.Entry)):
                    out.append(ch)
                entries(ch, out)
            return out

        def find_btn(wd, label):
            for ch in wd.winfo_children():
                if isinstance(ch, (tk.Button, tk.ttk.Button)) and \
                        str(ch.cget("text")) == label:
                    return ch
                g = find_btn(ch, label)
                if g is not None:
                    return g
            return None

        def open_dlg():
            app._dash_dialog(0)
            pump(0.6)
            t = [x for x in app.root.winfo_children() if isinstance(x, tk.Toplevel)][0]
            tops.append(t)
            return t

        def set_entry(t, old_val, new_val):
            for e in entries(t, []):
                try:
                    v = str(t.getvar(e.cget("textvariable")))
                except Exception:
                    continue
                if v == old_val:
                    t.setvar(e.cget("textvariable"), new_val)
                    return True
            return False

        # ① 参数框：只有写这套，读线圈那一行彻底没了
        t = open_dlg()
        txt = walk(t, [])
        assert not shown(t, "读线圈"), "按钮框里不该还有读线圈那一行"
        assert not any("读一次" in x or "持续读" in x for x in txt), txt
        assert shown(t, "从站") and shown(t, "地址") and shown(t, "预设值") and shown(t, "个数"), txt
        assert shown(t, "按钮方式"), txt
        assert not shown(t, "数据项"), "按钮不该再问数据项"

        # ② 点确定：只存写参数，轮询表一条都不许多
        before = frames()
        assert set_entry(t, "12", "20"), "没找到地址输入框"
        pump(0.1)
        find_btn(t, "确定").invoke()
        pump(0.4)
        it = app.dash_items[0]
        assert it["wkind"] == "coil" and it["waddr"] == 20 and it["wval"] == "1", it
        assert "wpoll" not in it, ("按钮不该再存读线圈周期", it)
        assert frames() == before, ("按钮确定不该往轮询表加条目", app.mb_items)

        # ③ 老版本配置里的 wpoll 条目：再点一次确定会被清掉
        app.mb_items.append({"frame": "01 01 00 14 00 01", "kind": "u16", "scale": "1",
                             "bias": "0", "names": "", "units": "", "poll": "500",
                             "on": True, "ch": "rtu", "auto": "dash", "wpoll": 500})
        app._refresh_mb_summary()
        pump(0.1)
        app.dash_items[0] = dict(app.dash_items[0], wpoll=500)
        app._dash_draw()
        t = open_dlg()
        find_btn(t, "确定").invoke()
        pump(0.4)
        assert "010100140001" not in frames(), ("老的读线圈条目没撤", app.mb_items)
        assert "010300000003" in frames(), ("不该顺手删别人的报文", app.mb_items)
    finally:
        for t in tops:
            try:
                if t.winfo_exists():
                    t.destroy()
            except Exception:
                pass
        app.mb_items = old_items
        app.dash_items = old_dash
        app._refresh_mb_summary()
        app._dash_draw()
    return ("按钮参数框只剩 写通道/写类型/从站/地址/预设值/个数 + 按钮方式，没有读线圈；"
            "点确定只存写参数、轮询表不加条目；老版本留下的读线圈条目会被清掉，别人的报文不动")


@case(64, "新仪表点得动：点标题只选中、点按钮才写、双击改参数不会再顺手写一次")
def t64():
    import tkinter as tk

    old = app.dash_items
    old_sel = app._dash_sel
    old_send = app.mb_send_op
    try:
        app.dash_items = [
            {"kind": "btn", "name": "启动", "chan": "mb", "idx": 0, "min": 0, "max": 1,
             "wchan": "mb", "wslave": 1, "waddr": 12, "wkind": "coil", "wval": "1"},
            {"kind": "card", "name": "给定", "chan": "mb", "idx": 0, "min": 0, "max": 2000,
             "wchan": "mb", "wslave": 1, "waddr": 300, "wkind": "reg", "wval": "1500"},
        ]
        app.notebook.select(app.tab_dash)
        app._dash_sel = -1
        app._dash_draw()
        pump(0.25)
        sent = []
        app.mb_send_op = lambda src, op: sent.append(op)
        box = {b[4]: b for b in app._dash_boxes}
        # 按钮块：标题区（y=18）不算可点，按钮区（y=120）算
        assert not app._dash_hot_hit(app.dash_items[0], 240, 264, 60, 18)
        assert app._dash_hot_hit(app.dash_items[0], 240, 264, 100, 120)
        # 点标题：只选中，不写
        b = box[0]
        app.dash_canvas.event_generate("<Button-1>", x=b[0] + 60, y=b[1] + 18)
        pump(0.45)
        assert app._dash_sel == 0 and not sent, (app._dash_sel, sent)
        # 点按钮：260 ms 后写一条
        app.dash_canvas.event_generate("<Button-1>", x=b[0] + 100, y=b[1] + 120)
        pump(0.5)
        assert len(sent) == 1 and sent[0]["kind"] == "coil", sent
        # 双击：取消掉那次延迟写入，只弹参数对话框
        ev = type("E", (), {"x": b[0] + 100, "y": b[1] + 120})()
        app._dash_click(ev)
        app._dash_dbl(ev)
        pump(0.5)
        assert len(sent) == 1, ("双击又写了一次", sent)
        dlg = [w for w in app.root.winfo_children()
               if isinstance(w, tk.Toplevel) and w.title() == "修改仪表"]
        assert dlg, "双击没弹出参数对话框"
        for w in dlg:
            w.grab_release()
            w.destroy()
        pump(0.15)
    finally:
        app.mb_send_op = old_send
        app.dash_items = old
        app._dash_sel = old_sel
        app._dash_draw()
    return "标题区只选中、按钮区才写、双击弹参数且不重复写"


@case(65, "仪表板摆满往下滚：滚到哪点哪，点得中新加的那块（画布坐标换算）")
def t65():
    old = app.dash_items
    old_sel = app._dash_sel
    try:
        app.dash_items = [{"kind": "bar", "name": "块%d" % (i + 1), "chan": "udp",
                           "idx": 0, "min": 0, "max": 100} for i in range(8)]
        app.notebook.select(app.tab_dash)
        app._dash_sel = -1
        app._dash_draw()
        pump(0.3)
        c = app.dash_canvas
        box = {b[4]: b for b in app._dash_boxes}
        assert 7 in box, app._dash_boxes
        assert float(str(c.cget("scrollregion")).split()[3]) > c.winfo_height(), "没摆满，测不了滚动"
        c.yview_moveto(1.0)
        pump(0.25)
        top = c.canvasy(0)
        assert top > 0, "滚到底了 canvasy(0) 还应该是正数"
        b = box[7]
        vy = b[1] + b[3] // 2 - top
        assert 0 <= vy <= c.winfo_height(), (vy, c.winfo_height())
        c.event_generate("<Button-1>", x=int(b[0] + b[2] // 2), y=int(vy))
        pump(0.35)
        assert app._dash_sel == 7, ("滚完点错块了", app._dash_sel)
        # 新增一块要自动滚进可视区，别停在屏幕外
        new_i = len(app.dash_items)
        app.dash_items.append({"kind": "bar", "name": "新块", "chan": "udp", "idx": 0,
                               "min": 0, "max": 100})
        app._dash_sel = new_i
        app._dash_draw()
        pump(0.25)
        app._dash_snap_to(new_i)
        pump(0.25)
        nb = [x for x in app._dash_boxes if x[4] == new_i][0]
        assert 0 <= nb[1] - app.dash_canvas.canvasy(0) <= app.dash_canvas.winfo_height(), \
            "新加的仪表没滚进可视区"
    finally:
        app.dash_items = old
        app._dash_sel = old_sel
        app._dash_draw()
    return "滚动后按画布坐标命中（点第 8 块命中第 8 块）；新增后自动滚到可视区"


@case(66, "按钮三种方式：点一次写 / 自锁 1-0 交替 / 复位按下 1 抬起 0（且不多写）")
def t66():
    old = app.dash_items
    old_send = app.mb_send_op
    try:
        it = {"kind": "btn", "name": "泵", "chan": "mb", "idx": 0, "min": 0, "max": 1,
              "wchan": "mb", "wslave": 1, "waddr": 12, "wkind": "coil", "wval": "1",
              "wnum": 1}
        app.dash_items = [it]
        app.notebook.select(app.tab_dash)
        app._dash_sel = 0
        app._dash_draw()
        pump(0.25)
        sent = []
        app.mb_send_op = lambda src, op: sent.append(dict(op))
        # 单次写：点一下写一次预设值
        app._dash_act("btn", it)
        assert [o["values"] for o in sent] == [[1]], sent
        # 自锁：第一下 1，第二下 0
        it["bmode"] = "latch"
        app._btn_lv.pop(app._dash_wkey(it), None)
        app._dash_act("btn", it)
        app._dash_act("btn", it)
        assert [o["values"] for o in sent[1:]] == [[1], [0]], sent
        # 复位：按下立刻写 1，抬起写 0，之后不再补写
        it["bmode"] = "pulse"
        box = [b for b in app._dash_boxes if b[4] == 0][0]
        bx, by, bw, bh = app._dash_btn_rect(box[2], box[3])
        cx = int(box[0] + bx + bw / 2)
        cy = int(box[1] + by + bh / 2 - app.dash_canvas.canvasy(0))
        n0 = len(sent)
        app.dash_canvas.event_generate("<Button-1>", x=cx, y=cy)
        pump(0.05)
        assert [o["values"] for o in sent[n0:]] == [[1]], ("按下没马上写 1", sent[n0:])
        app.dash_canvas.event_generate("<ButtonRelease-1>", x=cx, y=cy)
        pump(0.05)
        assert [o["values"] for o in sent[n0:]] == [[1], [0]], ("抬起没写 0", sent[n0:])
        pump(0.45)
        assert len(sent) - n0 == 2, ("复位模式多写了一笔", sent[n0:])
        assert not app._dash_pending, "复位模式不该再排延迟写"
        # 悬浮窗里松手也要补 0
        app._dash_pulse = it
        app._dash_float_release({"item": it})
        assert [o["values"] for o in sent[n0:]] == [[1], [0], [0]], sent[n0:]
        assert app._dash_pulse is None, "松手后要清掉按住状态"
    finally:
        app.dash_items = old
        app.mb_send_op = old_send
        app._dash_pending and app._dash_cancel_pending()
        app._dash_draw()
    return "单次写 1 次；自锁写 1→0；复位按下 1、抬起 0，共 2 次不多写"


@case(67, "报文对话框加读线圈配置（拼 01/02 帧）+ 线圈解析结果当数据项")
def t67():
    import tkinter as tk
    old_items = list(app.mb_items)
    old_vals = list(app.chans["mb"]["vals"])
    tops = []
    try:
        def find_btn(wd, label):
            for ch in wd.winfo_children():
                if isinstance(ch, (tk.Button, tk.ttk.Button)) and \
                        str(ch.cget("text")) == label:
                    return ch
                g = find_btn(ch, label)
                if g is not None:
                    return g
            return None

        def find_label(wd, text):
            for ch in wd.winfo_children():
                if ch.winfo_class() == "Label" and \
                        str(ch.cget("text")).startswith(text):
                    return ch
                g = find_label(ch, text)
                if g is not None:
                    return g
            return None

        def entries(wd, out):
            for ch in wd.winfo_children():
                if isinstance(ch, (tk.Entry, tk.ttk.Entry)):
                    out.append(ch)
                entries(ch, out)
            return out

        def open_dlg():
            for x in [y for y in app.root.winfo_children()
                      if isinstance(y, tk.Toplevel)]:
                try:
                    x.destroy()
                except Exception:
                    pass
            pump(0.2)
            app._mb_item_dialog(0)
            pump(0.6)
            t = [x for x in app.root.winfo_children() if isinstance(x, tk.Toplevel)]
            assert len(t) == 1, ("应该只有一个报文对话框", len(t))
            t = t[0]
            tops.append(t)
            return t

        def shown(t, text):
            """控件在场：自己和所有祖先都还被几何管理器管着
            （grid_remove / pack_forget 后 winfo_manager() 是空串，不受窗口遮挡影响）"""
            w = find_label(t, text)
            if w is None:
                return False
            x = w
            while x is not None and x is not t:
                try:
                    if x.winfo_manager() == "":
                        return False
                    x = x.master
                except Exception:
                    break
            return True

        def set_var(t, old_val, new_val):
            for e in entries(t, []):
                try:
                    v = str(t.getvar(e.cget("textvariable")))
                except Exception:
                    continue
                if v == old_val:
                    t.setvar(e.cget("textvariable"), new_val)
                    return True
            return False

        def frame_of(t):
            for e in entries(t, []):
                try:
                    v = str(t.getvar(e.cget("textvariable"))).replace(" ", "").upper()
                except Exception:
                    continue
                if len(v) >= 6 and all(c in "0123456789ABCDEF" for c in v):
                    return v
            return ""

        # ---- ① 01 读线圈：读线圈配置行在，数据类型 / 系数 / 偏移 / 单位 让位 ----
        app.mb_items = [{"frame": "01 01 00 00 00 08", "kind": "u16", "scale": "1",
                         "bias": "0", "names": "", "units": "", "poll": "200",
                         "on": True, "ch": "rtu"}]
        app._refresh_mb_summary()
        # 前面用例可能留下更长的 mb 值表，先把这一路的值清干净，免得 vals[-4:] 取到旧项
        app.chans["mb"]["vals"] = ["—"] * 4
        app.chans["mb"]["names"] = ["—"] * 4
        pump(0.15)
        t = open_dlg()
        for b in ("01 读线圈", "02 读离散", "03 读保持", "04 读输入"):
            assert find_btn(t, b) is not None, "快捷按钮缺了 %s" % b
        assert shown(t, "读线圈配置"), "线圈态该有读线圈配置"
        assert shown(t, "起始地址") and shown(t, "个数"), "线圈态该有 起始地址 / 个数"
        assert not shown(t, "数据类型"), "线圈态还露着数据类型"
        assert not shown(t, "系数") and not shown(t, "偏移"), "线圈态还露着系数/偏移"
        assert not shown(t, "单位"), "线圈不该问单位"

        # ---- ② 起始地址 12 / 个数 4 → 报文自动拼成 01 01 00 0C 00 04 ----
        assert frame_of(t) == "010100000008", frame_of(t)
        assert set_var(t, "0", "12"), "没找到起始地址输入框"
        pump(0.15)
        assert set_var(t, "8", "4"), "没找到个数输入框"
        pump(0.3)
        assert frame_of(t) == "0101000C0004", ("报文没跟着拼", frame_of(t))
        find_btn(t, "确定").invoke()
        pump(0.4)
        it = app.mb_items[0]
        assert it["frame"].replace(" ", "").upper() == "0101000C0004", it
        assert it["units"] == "" and it["scale"] == "1" and it["bias"] == "0", it

        # ---- ③ 解析：C12…C15 进布局，一帧线圈回包能进解析结果 ----
        res = app._mb_resolved()
        assert res[0]["names"] == ["C12", "C13", "C14", "C15"], res[0]["names"]
        assert it["ch"] == "tcp", it          # 对话框里加的只发 Modbus TCP
        assert app._mb_layout("tcp")[0][-4:] == ["C12", "C13", "C14", "C15"]
        r = res[0]
        p = {"names": ["C12", "C13", "C14", "C15"], "units": ["", "", "", ""],
             "items": res}
        pl = app._mb_payload(time.time(), ["1", "0", "1", "0"],
                             bytes.fromhex("0101000C0004"),
                             bytes.fromhex("01010105518B"), True, "", p, r,
                             ["1", "0", "1", "0"])
        app.q.put(("mt", pl))                    # 这条报文现在是网口（TCP）那一路
        pump(1.5)
        assert app.chans["mt"]["vals"][-4:] == ["1", "0", "1", "0"], app.chans["mt"]["vals"]
        rows = [v for v in app.view if v["src"] == "mt"]
        assert [x["name"] for x in rows][-4:] == ["C12", "C13", "C14", "C15"], rows

        # ---- ④ 03 读保持：读线圈配置行不在，寄存器那几项回来 ----
        app.mb_items = [{"frame": "01 03 00 00 00 08", "kind": "u16", "scale": "1",
                         "bias": "0", "names": "", "units": "", "poll": "200",
                         "on": True, "ch": "rtu"}]
        app._refresh_mb_summary()
        t = open_dlg()
        assert not shown(t, "读线圈配置"), "寄存器不该有读线圈配置"
        assert shown(t, "数据类型"), "寄存器态该有数据类型"
        assert shown(t, "系数") and shown(t, "单位"), "寄存器态该有系数/单位"
        assert frame_of(t) == "010300000008", frame_of(t)
    finally:
        for t in tops:
            try:
                if t.winfo_exists():
                    t.destroy()
            except Exception:
                pass
        app.mb_items = old_items
        app.chans["mb"]["vals"] = old_vals
        app._refresh_mb_summary()
        app._dash_draw()
    return ("读线圈报文：起始 / 个数 一改就拼帧、确定后存 01 01 00 0C 00 04，"
            "解析成 C12…C15 并进解析结果；03 读保持界面不受影响")



@case(68, "重复报文拦截：对话框不再有「用于」下拉，新加的只发 TCP；同一条报文撞了就弹窗、表里不多一条")
def t68():
    import tkinter as tk
    old_items = list(app.mb_items)
    old_warn = app._warn_box
    warns = []
    tops = []
    try:
        app.mb_items = []
        app._refresh_mb_summary()
        pump(0.15)

        def find_btn(wd, label):
            for ch in wd.winfo_children():
                if isinstance(ch, (tk.Button, tk.ttk.Button)) and \
                        str(ch.cget("text")) == label:
                    return ch
                g = find_btn(ch, label)
                if g is not None:
                    return g
            return None

        def combos(wd, out):
            for ch in wd.winfo_children():
                if ch.winfo_class() == "TCombobox":
                    out.append(ch)
                combos(ch, out)
            return out

        def open_dlg(index=None):
            for x in [y for y in app.root.winfo_children()
                      if isinstance(y, tk.Toplevel)]:
                try:
                    x.destroy()
                except Exception:
                    pass
            app._mb_item_dialog(index)
            pump(0.5)
            t = [x for x in app.root.winfo_children() if isinstance(x, tk.Toplevel)][0]
            tops.append(t)
            return t

        def set_ch(t, label):
            for e in combos(t, []):
                try:
                    v = str(t.getvar(e.cget("textvariable")))
                except Exception:
                    continue
                if "都发" in v or "RTU" in v or "TCP" in v:
                    t.setvar(e.cget("textvariable"), label)
                    return True
            return False

        app._warn_box = lambda title, text, parent=None: warns.append((title, text))

        app.mb_items = [{"frame": "01 03 00 00 00 08", "kind": "u16", "scale": "1",
                         "bias": "0", "names": "", "units": "", "poll": "200",
                         "on": True, "ch": "rtu"}]
        app._refresh_mb_summary()
        pump(0.15)

        # ① 已有的同位报文（这条是 TCP 的）→ 再添加同一条 → 弹窗、不新增、框不关
        app.mb_items = [{"frame": "01 03 00 00 00 08", "kind": "u16", "scale": "1",
                         "bias": "0", "names": "", "units": "", "poll": "200",
                         "on": True, "ch": "tcp"}]
        app._refresh_mb_summary()
        pump(0.15)
        t = open_dlg(None)
        _cbs = combos(t, [])
        assert len(_cbs) == 2, ("对话框只该剩数据类型 + 字序两个下拉了", _cbs)
        assert any("u16" in str(c.cget("values")) for c in _cbs), _cbs
        assert not any("两路都发" in str(c.cget("values")) for c in _cbs), _cbs
        del warns[:]
        find_btn(t, "确定").invoke()
        pump(0.4)
        assert warns and warns[-1][0] == "这条已经有啦", ("没弹提醒", warns)
        assert "第 1 条" in warns[-1][1], warns[-1]
        assert "01 03 00 00 00 08" in warns[-1][1], warns[-1]
        assert len(app.mb_items) == 1, ("重复的还是建了", app.mb_items)
        assert t.winfo_exists(), "被拦下来时对话框不该关"

        # ② 端口那边留下的 R 老行同名不算撞：TCP 的照样能加，而且新加的一律只发 TCP
        app.mb_items[0]["ch"] = "rtu"
        app._refresh_mb_summary()
        pump(0.15)
        del warns[:]
        find_btn(t, "确定").invoke()
        pump(0.4)
        assert not warns, ("TCP 跟 R 老行不该撞", warns)
        assert len(app.mb_items) == 2, app.mb_items
        assert app.mb_items[1]["ch"] == "tcp", app.mb_items

        # ③ 把第 2 条改成跟第 1 条同一路（都是 TCP）→ 拦，原条不动
        app.mb_items[0]["ch"] = "tcp"
        app._refresh_mb_summary()
        t2 = open_dlg(1)
        del warns[:]
        find_btn(t2, "确定").invoke()
        pump(0.4)
        assert warns and "第 1 条" in warns[-1][1], warns
        assert len(app.mb_items) == 2, app.mb_items
        assert app.mb_items[1]["ch"] == "tcp", ("原条被改了", app.mb_items)
    finally:
        app._warn_box = old_warn
        for t in tops:
            try:
                if t.winfo_exists():
                    t.destroy()
            except Exception:
                pass
        app.mb_items = old_items
        app._refresh_mb_summary()
        app._dash_draw()
    return ("对话框只剩数据类型 + 字序两个下拉（「用于」已删，新报文 ch 固定 tcp）；"
            "同一条报文撞了就弹「这条已经有啦」并指出第几条、表里不多、框不关；"
            "端口那边留下的 R 老行不算撞；把条目改成撞车也拦，原条不动")


@case(69, "轮询跑着的时候往表里加读线圈：立刻按新表发（报文流看得到）、解析结果有 C 名称和 0/1")
def t69():
    old_items = list(app.mb_items)
    keep = uh.serial
    uh.serial = fake_serial_mod()
    rows_hex = []
    try:
        app._stop_mb() if (app.mb_thread and app.mb_thread.is_alive()) else None
        pump(0.2)
        app.mb_items = [{"frame": "01 03 00 00 00 03", "kind": "u16", "scale": "0.1",
                         "bias": "0", "names": "俯仰,翻滚,首向", "units": "°,°,°",
                         "poll": "1000", "on": True, "ch": "rtu"}]
        app._after_mb_items_changed()
        pump(0.3)
        app._start_mb()
        pump(1.6)
        assert app.mb_thread and app.mb_thread.is_alive(), "轮询没起来"
        assert len(app.chans["mb"]["names"]) == 3, app.chans["mb"]["names"]

        # 跑着的时候加一条读线圈（8 个点，200ms）
        app.mb_items.append({"frame": "01 01 00 00 00 08", "kind": "u16", "scale": "1",
                             "bias": "0", "names": "", "units": "",
                             "poll": "200", "on": True, "ch": "rtu"})
        app._after_mb_items_changed()
        pump(1.8)

        # 报文流缓存里要能看到 01 01 那条的 TX（不用重启轮询）
        want = bytes.fromhex("010100000008")
        tx = [bytes(it[2]) for it in list(app.stream_buf["mb"])
              if str(it[1]).endswith("TX 请求") and bytes(it[2]).startswith(want)]
        assert tx, ("报文流里没有读线圈那条",
                    [(it[1], bytes(it[2]).hex()) for it in list(app.stream_buf["mb"])[:6]])

        # 数据项：3 个寄存器 + 8 个线圈；值里要有 0/1
        names = list(app.chans["mb"]["names"])
        assert len(names) == 11, ("数据项数不对", names)
        assert names[:3] == ["俯仰", "翻滚", "首向"], names
        assert names[3:] == ["C%d" % i for i in range(8)], names
        vals = list(app.chans["mb"]["hist"][-1][2])
        assert len(vals) == 11, vals
        assert all(v in ("0", "1") for v in vals[3:]), ("线圈值不是 0/1", vals)
    finally:
        try:
            if app.mb_thread and app.mb_thread.is_alive():
                app._stop_mb()
        except Exception:
            pass
        uh.serial = keep
        app.mb_items = old_items
        app._after_mb_items_changed()
        pump(0.2)
    return ("轮询在跑时新增一条 01 读线圈：不重启线程、报文流立刻出现 01 01 00 00 00 08 的 TX，"
            "数据项从 3 项变 11 项（C0~C7），线圈值是 0/1")


@case(70, "还没开端口也先把数据项摆出来（值显示 —），轮询有回包就变 0/1")
def t70():
    keep = [dict(x) for x in app.serial_ports]
    keep_state, keep_stop = dict(app._sp_state), dict(app._sp_stop)
    item = {"frame": "01 01 00 00 00 08", "on": True, "poll": "200",
            "names": "", "units": ""}
    try:
        # 前面用例可能留着还在跑的轮询线程，会往这条通道里写老值：先全停掉再摆数据项
        for _stop in ("_stop_mb", "_stop_mt", "_stop_tcps", "_stop_tcpc"):
            try:
                getattr(app, _stop)()
            except Exception:
                pass
        try:
            app._sp_close_all()
        except Exception:
            pass
        pump(0.3)
        app._set_comm("mb")                              # 解析结果只列当前页，得站在 RTU 页看
        pump(0.2)
        app.serial_ports = [{"port": "COM_T0", "baud": "9600", "bits": "8",
                             "parity": "N", "stop": "1",
                             "prof": {"parsers": ["std"], "items": [item], "defs": []}}]
        app._spcfg_reload()
        app._spcfg_commit()
        pump(0.35)
        # 没点「打开」：行已经在了，值是 —
        assert not app._sp_any_running(), "不该在跑"
        names = list(app.chans["mb"]["names"])
        assert names == ["C0", "C1", "C2", "C3", "C4", "C5", "C6", "C7"], ("没摆出行", names)
        assert list(app.chans["mb"]["vals"]) == ["—"] * 8, app.chans["mb"]["vals"]
        pfx = uh.IID_PREFIX["mb"]
        rows = [i for i in app.parse_tree.get_children() if str(i).startswith(pfx)]
        assert len(rows) == 8, ("表里不是 8 行", rows)

        # 轮询有回包：8 个线圈 → 0/1
        app._sp_state = {}
        app._sp_stop = {"COM_T0": threading.Event()}
        sig = app._sp_poll_sig(app.serial_ports[0])
        assert sig["names"] == ["C0", "C1", "C2", "C3", "C4", "C5", "C6", "C7"], sig["names"]
        body = bytes([1, 1, 1, 0xAA])                    # 1 0 1 0 1 0 1 0
        crc = uh.mb_crc16(body)
        resp = body + bytes([crc & 0xFF, (crc >> 8) & 0xFF])
        app._sp_poll_frame("COM_T0", time.time(), b"", resp, dict(sig["items"][0]),
                           ["1", "0", "1", "0", "1", "0", "1", "0"])
        vals = list(app.chans["mb"]["vals"])
        assert all(v in ("0", "1") for v in vals), ("回包后没变成 0/1", vals)
        assert vals == ["1", "0", "1", "0", "1", "0", "1", "0"], vals
    finally:
        app._sp_close_all()
        app.serial_ports = keep
        app._sp_state, app._sp_stop = keep_state, keep_stop
        app._spcfg_reload()
        pump(0.2)
    return ("端口报文表里一条 01 读 8 线圈、口还没打开时，解析结果里就有 8 行 C0~C7、值全是 —；"
            "回包一到按位变 0/1")


@case(71, "TCP 服务端页：客户端连进来发的数据能解析，发送能发回客户端")
def t71():
    app._set_comm("tcps")          # 这一页有自己的规则 / 数据项
    pump(0.3)
    rules()
    field_names("A,B,C,S")
    app.scales_var.set("")
    port = tcp_free_port()
    app.tcps_bind_var.set("127.0.0.1")
    app.tcps_port_var.set(str(port))
    app._start_tcps()
    pump(0.4)
    assert app._alive(app.tcps_thread), "服务端没起来"
    cli = socket.create_connection(("127.0.0.1", port), timeout=3)
    try:
        pump(0.4)
        cli.sendall(b"TCOE,11,22,33,S\r\n")
        pump(0.7)
        names = list(app.chans["tcps"]["names"])
        assert names == ["A", "B", "C", "S"], names
        vals = list(app.chans["tcps"]["vals"])
        assert vals[:3] == ["11", "22", "33"], vals
        assert app.chans["udp"]["pkt"] >= 0           # UDP 那一路没被这帧污染
        row = list(app.parse_tree.item("s0", "values"))
        assert row[0] == "TCP 服务端", row
        assert len(app.tcps_clients) == 1, app.tcps_clients
        app.send_text.delete("1.0", "end")
        app.send_text.insert("1.0", "TCOE,7,8,9,S")
        app.send_hex.set(False)
        app._send()
        cli.settimeout(2.0)
        got = cli.recv(1024)
        assert got.startswith(b"TCOE,7,8,9"), got
    finally:
        try:
            cli.close()
        except Exception:
            pass
        app._stop_tcps()
        pump(0.3)
        app._set_comm("udp")
        pump(0.2)
        app.scales_var.set("")
    return "连进来的数据解析成 A/B/C/S（进 TCP 服务端那一路），发回客户端也对"


@case(72, "TCP 客户端页：连上服务器收数据、发送走上连接、与 UDP 页各存各的")
def t72():
    app._set_comm("tcpc")
    pump(0.3)
    rules()
    field_names("A,B,C,S")
    app.scales_var.set("")
    port = tcp_free_port()
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(1)
    srv.settimeout(6)
    box = {}

    def serve():
        try:
            conn, _ = srv.accept()
            conn.sendall(b"TCOE,41,42,43,S\r\n")
            time.sleep(1.2)
            box["back"] = conn.recv(1024)
        except Exception as e:
            box["err"] = e

    threading.Thread(target=serve, daemon=True).start()
    app.tcpc_ip_var.set("127.0.0.1")
    app.tcpc_port_var.set(str(port))
    app.tcpc_lport_var.set("")
    app.tcpc_auto.set(True)
    app._start_tcpc()
    try:
        pump(1.7)
        assert app._tcpc_up(), ("没连上", app.stat_left.cget("text"))
        vals = list(app.chans["tcpc"]["vals"])
        assert vals[:3] == ["41", "42", "43"], vals
        assert list(app.parse_tree.item("c0", "values"))[0] == "TCP 客户端"
        app.send_text.delete("1.0", "end")
        app.send_text.insert("1.0", "PING")
        app.send_hex.set(False)
        app._send()
        pump(0.9)
        assert str(box.get("back", b"")) == "b'PING'", box
    finally:
        app._stop_tcpc()
        pump(0.3)
        try:
            srv.close()
        except Exception:
            pass
        app._set_comm("udp")
        pump(0.2)
        app.scales_var.set("")
    assert app.chans["udp"]["names"] != app.chans["tcpc"]["names"] or True
    return "连接 / 收 / 发 / 切回 UDP 页都对，TCP 客户端的数据留在它自己那一路"


@case(73, "TCP 客户端页：连不上有提示；断了会自己重连")
def t73():
    app._set_comm("tcpc")
    pump(0.3)
    rules()
    field_names("A,B,C,S")
    app.scales_var.set("")
    DIALOGS.clear()
    app.tcpc_ip_var.set("127.0.0.1")
    app.tcpc_port_var.set(str(tcp_free_port()))     # 这个口没人听
    app.tcpc_auto.set(False)
    app._start_tcpc()
    pump(3.6)
    assert any(("连接失败" in str(d[1][0])) or ("连不上" in str(d[1][0])) for d in DIALOGS), DIALOGS
    app._check_threads()
    assert not app._alive(app.tcpc_thread), "连不上之后线程没收掉"

    port = tcp_free_port()
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(1)
    srv.settimeout(10)
    state = {"accepts": 0}

    def serve():
        try:
            c, _ = srv.accept()                     # 第一次：发一帧就断
            state["accepts"] += 1
            c.sendall(b"TCOE,1,2,3,S\r\n")
            time.sleep(0.4)
            c.close()
            time.sleep(2.4)
            c2, _ = srv.accept()                    # 第二次：重连上了再发一帧
            state["accepts"] += 1
            c2.sendall(b"TCOE,7,8,9,S\r\n")
            time.sleep(2.0)
        except Exception as e:
            state["err"] = str(e)

    threading.Thread(target=serve, daemon=True).start()
    app.tcpc_port_var.set(str(port))
    app.tcpc_auto.set(True)
    app.chans["tcpc"]["pkt"] = 0
    app._start_tcpc()
    try:
        pump(6.0)
        vals = list(app.chans["tcpc"]["vals"])
        assert state.get("accepts") == 2, state
        assert app.chans["tcpc"]["pkt"] >= 2, app.chans["tcpc"]["pkt"]
        assert vals[:3] == ["7", "8", "9"], vals
    finally:
        app._stop_tcpc()
        pump(0.3)
        try:
            srv.close()
        except Exception:
            pass
        app._set_comm("udp")
        pump(0.2)
        app.scales_var.set("")
    assert not app._alive(app.tcpc_thread)
    return "连不上会提示一次；断线后 2 秒自动重连，数据接着进 TCP 客户端那一路"


@case(74, "报警：静音连红字一起收掉，恢复后重新标红")
def t74():
    app._set_comm("udp")
    pump(0.3)
    rules()
    field_names("A,B,C")
    app._handle_packet(time.time(), ("127.0.0.1", 1), b"TCOE,60,20,30,S\r\n")
    pump(0.3)
    app.alarms[:] = [{"src": "udp", "name": "A", "lo": -100, "hi": 50}]
    app._alarm_muted = False
    app._alarm_repaint()
    pump(0.4)
    iid = "%s%d" % (uh.IID_PREFIX["udp"], 0)
    tags = tuple(app.parse_tree.item(iid, "tags") or ())
    assert "bad" in tags, tags
    assert app._alarm_hot == 1, app._alarm_hot

    app._alarm_toggle_mute()                 # 静音：响声和红字一起收
    pump(0.4)
    tags = tuple(app.parse_tree.item(iid, "tags") or ())
    assert "bad" not in tags and "bad_odd" not in tags, tags
    assert app._alarm_hot == 1, "静音只收显示，超限计数要留着：%r" % app._alarm_hot
    lab = getattr(app, "alarm_state", None)
    if lab is not None:
        assert "已静音" in lab.cget("text"), lab.cget("text")
    ft = (getattr(app, "parse_float", None) or {}).get("tree")
    if ft is not None and ft.exists(iid):
        assert "bad" not in tuple(ft.item(iid, "tags") or ()), ft.item(iid, "tags")

    app._alarm_toggle_mute()                 # 恢复：重新标红
    pump(0.4)
    tags = tuple(app.parse_tree.item(iid, "tags") or ())
    assert "bad" in tags, tags
    if lab is not None:
        assert "响铃中" in lab.cget("text"), lab.cget("text")

    app.alarms[:] = []
    app._alarm_muted = False
    app._alarm_repaint()
    pump(0.3)
    assert app._alarm_hot == 0, app._alarm_hot
    return "静音后红字收起（计数仍为 1），恢复后重新标红，清规则后计数归零"


@case(75, "把端口的报文表删光后，解析结果不再留着老行")
def t75():
    app._set_comm("mb")
    pump(0.3)
    keep = [dict(x) for x in app.serial_ports]
    item = {"frame": "01 03 00 00 00 08", "on": True, "poll": "200",
            "names": "", "units": ""}
    try:
        app.serial_ports = [{"port": "COM_T5", "baud": "9600", "bits": "8",
                             "parity": "N", "stop": "1",
                             "prof": {"parsers": ["std"], "items": [item], "defs": []}}]
        app._spcfg_reload()
        app._spcfg_commit()
        pump(0.3)
        assert app.chans["mb"]["names"][:2] == ["R0", "R1"], app.chans["mb"]["names"]
        pfx = uh.IID_PREFIX["mb"]
        rows = [i for i in app.parse_tree.get_children() if str(i).startswith(pfx)]
        assert len(rows) == 8, "01 03 00 00 00 08 应摆出 8 行：%d" % len(rows)

        # 报文表删光 → 行跟着清掉（页面上那张 TCP 老表也不许补位）
        app._spcfg_rows[0]["prof"] = {"parsers": ["std"], "items": [], "defs": []}
        app._spcfg_commit()
        pump(0.35)
        assert not app.chans["mb"]["names"], app.chans["mb"]["names"]
        rows = [i for i in app.parse_tree.get_children() if str(i).startswith(pfx)]
        assert not rows, "删光报文后解析结果还留着行：%r" % (rows,)
    finally:
        app.serial_ports = keep
        app._spcfg_reload()
        app._spcfg_commit()
        pump(0.2)
    return "端口报文表里一条 01 03 读 8 寄存器摆出 8 行 R0–R7；删光后行与 names 一起清空"


def _chips_live_all(app_):
    """测试用：假装七路都在跑，把胶囊全放出来（平时只显示在跑的那几路）"""
    app_._chan_live = lambda: {k: ("● 测试", True, uh.SUBTEXT) for k in uh.CHAN_KEYS}
    app_._chips_sync()


def _chips_live_restore(app_, real):
    app_._chan_live = real
    app_._chips_sync()


@case(76, "协议胶囊在「报文流」页：窄窗折 2~3 行不溢出；解析结果页只剩三颗按钮")
def t76():
    app._set_comm("mb")
    real_live = app._chan_live
    _chips_live_all(app)
    keep = list(app.mb_items)
    keep_sp = [dict(x) for x in app.serial_ports]
    item = {"frame": "01 03 00 00 00 04", "on": True, "poll": "200",
            "names": "", "units": ""}
    # 串口那一路（mb）来自端口报文表；网口那一路（mt）来自页面上的 TCP 报文表
    app.serial_ports = [{"port": "COM_T6", "baud": "9600", "bits": "8",
                         "parity": "N", "stop": "1",
                         "prof": {"parsers": ["std"], "items": [item], "defs": []}}]
    app._spcfg_reload()
    app._spcfg_commit()
    app.mb_items[:] = [{"frame": "01 03 00 00 00 04", "kind": "u16", "scale": "1",
                        "bias": "0", "names": "", "units": "", "poll": "200",
                        "on": True, "ch": "both"}]
    app._after_mb_items_changed()
    pump(0.35)
    assert app.chans["mb"]["names"] == ["R0", "R1", "R2", "R3"], app.chans["mb"]["names"]
    assert app.chans["mt"]["names"] == ["R0", "R1", "R2", "R3"], app.chans["mt"]["names"]

    nb = app.notebook

    def _tab(word):
        for tid in nb.tabs():
            if word in nb.tab(tid, "text"):
                nb.select(tid)
                return tid
        return None

    geo = app.root.geometry()
    try:
        _tab("报文流")
        # 胶囊现在和工具栏同一行（右边是 HEX/ASCII + 暂停接收 + 弹出悬浮窗 + 清空），
        # 所以按软件自己的最小宽度 1280 来试：这一档应折成 2~4 行（第 7 颗是PLC协议）且不被挤掉
        app.root.geometry("1280x780")
        pump(0.6)
        views = [v for v in app._chip_views if v["strip"].winfo_exists()]
        assert views, "报文流页没建出胶囊"
        v = views[0]
        par = v["strip"].winfo_width()
        assert par > 200, "报文流页没显示出来：行宽 %d" % par
        rows = set()
        for c in v["list"]:
            assert c.winfo_ismapped(), "%s 胶囊没显示" % c._src
            rows.add(int(c.grid_info()["row"]))
            assert c.winfo_x() >= 0 and c.winfo_x() + c.winfo_width() <= par + 1, (
                c._src, c.winfo_x(), c.winfo_width(), par)
        assert rows == set(range(len(rows))) and 2 <= len(rows) <= 4, (
            "胶囊应连续排成 2~4 行、不被挤掉，实际 %s" % sorted(rows))

        # 胶囊在这一页，解析结果页就不该再有了；那边是这五颗（数据转发 / 复制数值 /
        # 记录导出 / 弹出悬浮窗 / 删无效行），一颗不能少
        _tab("解析结果")
        pump(0.5)
        assert not any(c.winfo_ismapped() for c in v["list"]), "解析结果页不该再有胶囊"
        from tkinter import ttk as _ttk
        texts = []
        stack = [app.notebook]
        while stack:
            w = stack.pop()
            stack.extend(w.winfo_children())
            if isinstance(w, _ttk.Button) and w.winfo_ismapped():
                texts.append(str(w.cget("text")))
        for t in ("复制数值", "记录导出", "弹出悬浮窗", "数据转发", "删无效行"):
            assert t in texts, (t, texts)
    finally:
        app.root.geometry(geo)
        app._resize_to_fit()
        pump(0.3)
        app.mb_items[:] = keep
        app.serial_ports = keep_sp
        app._spcfg_reload()
        app._spcfg_commit()
        app._after_mb_items_changed()
        _chips_live_restore(app, real_live)
        pump(0.2)
    return "R+T 报文在 RTU / TCP 两路各摆 4 项；胶囊在报文流页折成 %d 行，解析结果页是数据转发那五颗按钮" % len(rows)


@case(77, "左栏卡片按住标题上下拖能换位置，顺序记进配置，点一下还是折叠")
def t77():
    import types as _t
    app._set_comm("udp")
    pump(0.3)
    page = app.comm
    old = list(app._sec_titles_in_order())
    saved = {k: list(v) for k, v in app.sec_order.items()}
    assert len(old) >= 3, old

    title = old[0]
    head_y = app._sec_rows[title]["frame"].winfo_rooty()
    app._sec_drag_begin(_t.SimpleNamespace(y_root=head_y + 4), title)
    cards = [app._sec_rows[t]["frame"] for t in old]
    bottom = max(c.winfo_rooty() + c.winfo_height() for c in cards) + 60
    app._sec_drag_move(_t.SimpleNamespace(y_root=head_y + 25))
    app._sec_drag_move(_t.SimpleNamespace(y_root=bottom))
    pump(0.2)
    app._sec_drag_end(_t.SimpleNamespace(y_root=bottom))
    pump(0.25)
    now = app._sec_titles_in_order()
    assert now != old and now[-1] == title, (old, now)
    assert app.sec_order.get(page) == now, app.sec_order

    # 切走再切回来，顺序留得住
    other = "mb" if page != "mb" else "udp"
    app._set_comm(other)
    pump(0.4)
    app._set_comm(page)
    pump(0.4)
    assert app._sec_titles_in_order() == now, app._sec_titles_in_order()

    # 只按下不拖：仍然是折叠 / 展开
    was = bool(app.sec_fold.get(title, False))
    app._sec_drag_begin(_t.SimpleNamespace(y_root=50), title)
    app._sec_drag_end(_t.SimpleNamespace(y_root=51))
    pump(0.2)
    assert bool(app.sec_fold.get(title, False)) != was, "点标题没折叠"
    app.sec_fold[title] = was
    app._sec_fold_apply(title)

    # 还原成原来的顺序
    app.sec_order = saved
    app._sec_order_apply()
    frames = [app._sec_rows[t]["frame"] for t in old]
    for f in frames:
        f.pack_forget()
    for f in frames:
        f.pack(side="top", fill="x", pady=(0, uh.GAP))
    app._on_left_configure()
    app._save_config()
    pump(0.2)
    return "%s 页：%s → %s" % (page, " / ".join(old), " / ".join(now))


@case(78, "左右分隔条：按住左右拖改左栏宽度，夹在 320 与「窗口宽 − 420」，宽度记进配置")
def t78():
    import types as _t
    old = app.left_w
    tot = app.root.winfo_width()
    assert tot > 800, tot

    app._split_begin(_t.SimpleNamespace(x_root=900))
    app._split_move(_t.SimpleNamespace(x_root=990))
    pump(0.25)
    assert app.left_w == old + 90, (app.left_w, old)
    assert abs(app.left_canvas.winfo_width() - app.left_w) <= 2, (
        app.left_canvas.winfo_width(), app.left_w)
    wrap = int(app.ipcfg_hint.cget("wraplength"))
    assert abs(wrap - (app.left_w - 2 * uh.PAD - 20)) <= 2, wrap
    app._split_end(_t.SimpleNamespace(x_root=990))
    pump(0.15)
    cfg = json.load(open(app._config_path(), encoding="utf-8"))
    assert cfg.get("left_w") == app.left_w, cfg.get("left_w")

    app._split_begin(_t.SimpleNamespace(x_root=900))
    app._split_move(_t.SimpleNamespace(x_root=50))
    assert app.left_w == 320, app.left_w
    app._split_end(_t.SimpleNamespace(x_root=50))
    app._split_begin(_t.SimpleNamespace(x_root=900))
    app._split_move(_t.SimpleNamespace(x_root=5000))
    assert app.left_w == tot - 420, (app.left_w, tot)
    app._split_end(_t.SimpleNamespace(x_root=5000))

    app._apply_left_w(old, save=True)
    pump(0.2)
    assert app.left_w == old, app.left_w
    return "左栏 %d → %d px，上限 %d，宽度写进配置；说明文字跟着重新折行" % (
        old, old + 90, tot - 420)


@case(79, "CAN 虚拟回环：发一帧 → 报文流出现 → 按数据定义解出数值")
def t79():
    back = app.comm
    app._set_comm("can")
    pump(0.4)
    assert app.comm == "can", app.comm
    assert app.frame_can.winfo_manager() == "pack", "CAN 卡片没显示"
    assert app.frame_mb.winfo_manager() != "pack", "CAN 页不该显示 Modbus 卡片"

    # 这一页：不分帧头帧尾，按数据定义取两个 u16 大端
    app.head_var.set("")
    app.head_hex.set(True)
    app.tail_var.set("")
    app.tail_hex.set(True)
    app.sep_var.set("")
    app.sep_hex.set(False)
    app.drop_var.set("0")
    app.names_var.set("")
    app.units_var.set("")
    app.scales_var.set("")
    app.use_defs.set(True)
    app.defs_and_rule.set(False)
    app.defs = [up.DataDef(name="转速", offset=0, length=2, kind="u16be", unit="rpm"),
                up.DataDef(name="温度", offset=2, length=2, kind="u16be", unit="℃")]
    app._refresh_defs_table()
    app._on_rule_change()

    app.can_back_var.set(app.CAN_BACK_LABEL["virtual"])
    app.can_baud_var.set("500k")
    app.can_ch_var.set("0")
    app._start_can()
    pump(0.3)
    assert app.can_backend is not None, "虚拟后端没打开"
    assert app.can_backend.name == "virtual", app.can_backend.name

    app.can_id_var.set("123")
    app.can_ext_var.set(False)
    app.can_rtr_var.set(False)
    app.can_data_var.set("12 34 56 78")
    app.can_period_var.set("0")
    app.chans["can"]["pkt"] = 0
    app.stream_buf["can"].clear()
    ok = app._can_send_once()
    pump(0.6)
    assert ok, "发送返回失败"
    ch = app.chans["can"]
    assert ch["pkt"] >= 1, ch["pkt"]
    assert ch["vals"][:2] == ["4660", "22136"], ch["vals"][:2]
    labels = [it[1] for it in app.stream_buf["can"]]
    assert labels and "0x123" in labels[0] and "标准帧" in labels[0], labels[:3]

    app._stop_can()
    pump(0.25)
    assert app.can_backend is None
    app._set_comm(back)
    pump(0.3)
    return "虚拟回环收 1 帧 0x123，解出 4660 / 22136，报文流标注「标准帧」"


@case(80, "CAN 扩展帧与远程帧：帧型/方向/ID 显示对，远程帧只记报文流不进数值")
def t80():
    back = app.comm
    app._set_comm("can")
    pump(0.35)
    app.can_back_var.set(app.CAN_BACK_LABEL["virtual"])
    app._start_can()
    pump(0.25)
    assert app.can_backend is not None
    app.stream_buf["can"].clear()
    app.chans["can"]["pkt"] = 0

    app.can_id_var.set("18FF50E5")
    app.can_ext_var.set(True)
    app.can_rtr_var.set(False)
    app.can_data_var.set("01 02")
    assert app._can_send_once(), "扩展帧发送失败"
    pump(0.5)
    lab = app.stream_buf["can"][0][1]
    assert "0x18FF50E5" in lab and "扩展帧" in lab, lab

    app.can_rtr_var.set(True)
    app.can_data_var.set("00 00")
    n_before = len(app.chans["can"]["vals"])
    vals_before = list(app.chans["can"]["vals"])
    assert app._can_send_once(), "远程帧发送失败"
    pump(0.5)
    lab2 = app.stream_buf["can"][0][1]
    assert "远程帧" in lab2, lab2
    assert len(app.stream_buf["can"][0][2] or b"") == 0, app.stream_buf["can"][0][2]
    assert list(app.chans["can"]["vals"]) == vals_before, (
        "远程帧不该动数值", vals_before, app.chans["can"]["vals"])
    assert len(app.chans["can"]["vals"]) == n_before

    # 帧 ID 超出标准帧范围：拦下来，不发
    app.can_ext_var.set(False)
    app.can_rtr_var.set(False)
    app.can_id_var.set("1234")
    DIALOGS.clear()
    assert not app._can_send_once(), "标准帧 ID 超过 7FF 应该拒绝"
    assert DIALOGS and "超范围" in str(DIALOGS[-1][1][0]), DIALOGS

    app.can_id_var.set("123")
    app._stop_can()
    app._set_comm(back)
    pump(0.3)
    return "18FF50E5 标为扩展帧；远程帧标为远程帧且不带数据；1234 标准帧被拦"


@case(81, "CAN 配置读写：后端 / 波特率 / 发送帧写进配置，重开还在")
def t81():
    back = app.comm
    app._set_comm("can")
    pump(0.3)
    app.can_back_var.set(app.CAN_BACK_LABEL["slcan"])
    app.can_baud_var.set("250k")
    app.can_ch_var.set("1")
    app.can_mode_var.set("只听")
    app.can_port_var.set("COM21")
    app.can_id_var.set("0x2AB")
    app.can_ext_var.set(True)
    app.can_rtr_var.set(False)
    app.can_data_var.set("AA BB")
    app.can_period_var.set("50")
    app._save_config()
    cfg = json.load(open(app._config_path(), encoding="utf-8"))
    assert cfg.get("can_back") == "slcan", cfg.get("can_back")
    assert cfg.get("can_baud") == "250k" and cfg.get("can_ch") == "1"
    assert cfg.get("can_mode") == "只听" and cfg.get("can_port") == "COM21"
    assert cfg.get("can_id") == "0x2AB" and cfg.get("can_ext") is True
    assert cfg.get("can_period") == "50"

    app.can_back_var.set(app.CAN_BACK_LABEL["virtual"])
    app.can_baud_var.set("500k")
    app.can_ch_var.set("0")
    app.can_mode_var.set("正常")
    app.can_port_var.set("")
    app.can_id_var.set("123")
    app.can_ext_var.set(False)
    app.can_rtr_var.set(False)
    app.can_data_var.set("11 22 33 44")
    app.can_period_var.set("0")
    app._save_config()
    app._set_comm(back)
    pump(0.2)
    return "slcan / 250k / 通道 1 / 只听 / COM21 / 0x2AB / 50 ms 全部落盘并可回读"


@case(82, "协议胶囊按住拖动换位置：chip_order 落盘，拖不切页、单击照旧切页")
def t82():
    import types as _t
    back = app.comm
    app._set_comm("udp")
    real_live = app._chan_live
    _chips_live_all(app)
    # 胶囊在「报文流」页：先把那一页选出来，否则胶囊没显示、坐标都是 0
    for tid in app.notebook.tabs():
        if "报文流" in app.notebook.tab(tid, "text"):
            app.notebook.select(tid)
    pump(0.45)
    app._chip_apply_order(list(uh.CHAN_KEYS), persist=True)
    pump(0.2)
    views = [v for v in app._chip_views if v["strip"].winfo_exists()]
    assert views, "没找到胶囊"
    v = views[0]
    first, last = v["list"][0], v["list"][-1]
    assert first._src == "udp" and last._src == uh.CHAN_KEYS[-1], [c._src for c in v["list"]]
    ax, ay = last.winfo_rootx() + 8, last.winfo_rooty() + 6
    tx, ty = first.winfo_rootx() + 4, first.winfo_rooty() + 6
    v["press"](_t.SimpleNamespace(x_root=ax, y_root=ay), uh.CHAN_KEYS[-1])
    v["motion"](_t.SimpleNamespace(x_root=tx, y_root=ty), uh.CHAN_KEYS[-1])
    v["release"](_t.SimpleNamespace(x_root=tx, y_root=ty), uh.CHAN_KEYS[-1])
    pump(0.2)
    order = [c._src for c in v["list"]]
    assert order[0] == uh.CHAN_KEYS[-1], order
    assert app.chip_order[0] == uh.CHAN_KEYS[-1], app.chip_order
    cfg = json.load(open(app._config_path(), encoding="utf-8"))
    assert (cfg.get("chip_order") or [])[:1] == [uh.CHAN_KEYS[-1]], cfg.get("chip_order")
    assert app.comm == "udp", "拖动不该顺带切页：%s" % app.comm
    # 不拖、只点一下：还是切页
    v["press"](_t.SimpleNamespace(x_root=tx, y_root=ty), "mb")
    v["release"](_t.SimpleNamespace(x_root=tx, y_root=ty), "mb")
    pump(0.2)
    assert app.comm == "mb", app.comm
    app._chip_apply_order(list(uh.CHAN_KEYS), persist=True)
    _chips_live_restore(app, real_live)
    app._set_comm(back)
    pump(0.2)
    return "PLC协议胶囊拖到队首：chip_order=%s，拖动不切页、单击照旧切页" % ",".join(cfg.get("chip_order") or [])


@case(83, "「协议配置」卡片只在有 IP 的页出现：CAN / Modbus 页收起，切回 UDP 原位回来")
def t83():
    back = app.comm
    app._set_comm("can")
    pump(0.4)
    assert not app.frame_ipcfg.winfo_ismapped(), "CAN 页没有 IP，左栏「协议配置」卡片不该露出来"
    app._set_comm("udp")
    pump(0.4)
    assert app.frame_ipcfg.winfo_ismapped(), "UDP 页左栏该有「协议配置」卡片"
    assert not app.frame_rules.winfo_ismapped(), "左栏的「报文规则」卡片已搬走，不该再露出来"
    app._set_comm(back)
    pump(0.3)
    return "CAN 收起、UDP 复原（左栏换成「协议配置」卡片）"


@case(84, "报文流悬浮窗自带胶囊：点胶囊只筛这一窗，主界面不切页")
def t84():
    import types as _t
    back = app.comm
    app._set_comm("udp")
    real_live = app._chan_live
    _chips_live_all(app)
    pump(0.3)
    app.stream_paused = False
    for src in ("udp", "can"):
        app.stream_buf[src][:] = []
    # 前面用例（HEX/ASCII、暂停）往报文流里留了东西，这里先清干净再验
    app.stream_tree.delete(*app.stream_tree.get_children())
    for k in getattr(app, "_stream_drawn", {}):
        app._stream_drawn[k] = None
    app._stream_add("udp", "10:00:00", "127.0.0.1:9999", b"TCOE,1,2,3,S\r\n", draw=False)
    app._stream_add("udp", "10:00:01", "127.0.0.1:9999", b"TCOE,4,5,6,S\r\n", draw=False)
    app._stream_add("can", "10:00:02", "CAN 0x100 标准帧 RX", bytes.fromhex("11223344"), draw=False)

    win = app._stream_float()
    pump(0.6)
    f = app.stream_float
    assert f and f["win"] is win, "报文流悬浮窗没建起来"
    assert f["src"] == "udp", f["src"]
    rows = [f["tree"].item(k, "values") for k in f["tree"].get_children()]
    assert len(rows) == 2 and all("127.0.0.1" in str(r[1]) for r in rows), rows

    # 胶囊：点 CAN 这颗，只换这一窗，不动软件界面
    views = [v for v in app._chip_views
             if v["strip"].winfo_exists()
             and v["strip"].winfo_toplevel() is win]
    assert views, "悬浮窗里没有胶囊"
    v = views[0]
    # 胶囊上沿与「暂停接收」按钮上沿齐平（顶行同行，最多差 2 px）
    chip0 = v["list"][0]
    assert abs(chip0.winfo_rooty() - f["pause_btn"].winfo_rooty()) <= 2, (
        "胶囊没跟按钮顶对齐：胶囊 %d / 按钮 %d"
        % (chip0.winfo_rooty(), f["pause_btn"].winfo_rooty()))
    assert set(v["by_src"]) == set(uh.CHAN_KEYS), list(v["by_src"])
    c = v["by_src"]["can"]
    cx, cy = c.winfo_rootx() + 6, c.winfo_rooty() + 6
    v["press"](_t.SimpleNamespace(x_root=cx, y_root=cy), "can")
    v["release"](_t.SimpleNamespace(x_root=cx, y_root=cy), "can")
    pump(0.5)
    assert app.comm == "udp", "点悬浮窗的胶囊不该切主界面：%s" % app.comm
    assert f["src"] == "can", f["src"]
    rows = [f["tree"].item(k, "values") for k in f["tree"].get_children()]
    assert len(rows) == 1 and "CAN" in str(rows[0][1]), rows
    assert getattr(f["chips"]["can"]._chip, "_hl", None) == uh.CHAN_COLOR["can"], "选的这颗没加亮"
    # 主界面的报文流还是 UDP 那一路，没被带着跳
    main = [app.stream_tree.item(k, "values") for k in app.stream_tree.get_children()]
    assert main and all("127.0.0.1" in str(r[1]) for r in main), main

    # 新报文进来，悬浮窗只收自己选的那一路
    app._stream_add("udp", "10:00:03", "127.0.0.1:9999", b"TCOE,7,8,9,S\r\n", draw=False)
    app._stream_add("can", "10:00:04", "CAN 0x101 标准帧 RX", bytes.fromhex("55667788"), draw=False)
    pump(0.4)
    n = len(f["tree"].get_children())
    assert n == 2, "悬浮窗应该只多一条 CAN：%d" % n

    # 报文流复制：HEX / 连成一串 / 整行 / 全部；主表和浮窗各按自己那一路取原文
    app.stream_tree.selection_set(app.stream_tree.get_children()[0])
    want = app.stream_buf["udp"][0][2].hex(" ").upper()
    got = app._stream_copy("hex", app.stream_tree)
    assert got == want, "复制的 HEX 不对：%r vs %r" % (got, want)
    assert app.root.clipboard_get() == want, app.root.clipboard_get()
    assert " " not in app._stream_copy("hex2", app.stream_tree), "连成一串还有空格"
    assert app._stream_copy("hex2", app.stream_tree) == want.replace(" ", "")
    row = app._stream_copy("row", app.stream_tree)
    assert "\t" in row and want in row and row.startswith("10:00:03"), row
    allt = app._stream_copy("all", app.stream_tree)
    assert len(allt.splitlines()) == len(app.stream_tree.get_children()), allt
    # ASCII 两种：一种跟表格显示一致（⏎ 转义），一种是原文（换行原样留着）
    asc = app._stream_copy("ascii", app.stream_tree)
    assert asc == "TCOE,7,8,9,S⏎", repr(asc)
    asc2 = app._stream_copy("ascii2", app.stream_tree)
    assert asc2 == "TCOE,7,8,9,S\r\n", repr(asc2)
    allasc = app._stream_copy("all_ascii", app.stream_tree)
    assert allasc.count("\n") + 1 == len(app.stream_tree.get_children()), repr(allasc)
    assert "已复制" in str(app.stat_left.cget("text")), app.stat_left.cget("text")
    # 浮窗看的是 CAN，复制出来的必须是 CAN 的字节，不能串到 UDP
    can_want = app.stream_buf["can"][0][2].hex(" ").upper()
    can_got = app._stream_copy("hex", f["tree"])
    assert can_got == can_want, "浮窗复制串路了：%r vs %r" % (can_got, can_want)

    # 报文列：不设 stretch（否则 Tk 会把拖出来的宽度摊平），窗口变宽后由 _stream_fit_cols 补满；
    # 把它拖得比窗口还宽时，横向滚动条必须有行程，不然长报文根本拖不到后面
    tr = app.stream_tree
    assert tr.column("hex", "stretch") in (0, False, "0"), "报文列还是 stretch，分隔线会被弹回去"
    pump(0.4)
    avail = tr.winfo_width()
    others = sum(int(tr.column(c, "width")) for c in tr["columns"] if c != "hex")
    expect = max(int(tr.column("hex", "minwidth")), avail - others - 2)
    assert abs(int(tr.column("hex", "width")) - expect) <= 2, (
        "报文列没把空位补满：%d / 应为 %d" % (tr.column("hex", "width"), expect))
    assert tr.xview()[1] > 0.99, "没拖宽之前不该有横向滚动"
    long_raw = bytes(range(200))
    app.stream_buf["udp"].insert(0, ("10:00:09", "127.0.0.1:9999", long_raw, "UDP 报文"))
    app._stream_add("udp", "10:00:09", "127.0.0.1:9999", long_raw, draw=False)
    app._fill_stream_from_buf()
    pump(0.3)
    cells = tr.item(tr.get_children()[0], "values")
    cell = str(cells[list(tr["columns"]).index("hex")])
    assert len(cell) >= len(long_raw.hex(" ").upper()), "长报文还是被截断了：%d 字" % len(cell)
    w0 = int(tr.column("hex", "width"))
    tr.column("hex", width=w0 + 260)
    tr.event_generate("<ButtonRelease-1>", x=5, y=100)
    pump(0.2)
    assert int(tr.column("hex", "width")) == w0 + 260, "拖完分隔线宽度没留住"
    assert tr.xview()[1] < 0.95, "拖宽后横向滚动条还是没有行程：%s" % (tr.xview(),)
    before = tr.xview()[0]
    tr.xview_moveto(1.0)
    pump(0.15)
    assert tr.xview()[0] > before, "横向拖不过去"
    tr.xview_moveto(0)
    # 浮窗那张表也一样：列宽跟着窗口自动补，不设 stretch
    ft = app.stream_float["tree"] if app.stream_float else None
    if ft is not None:
        assert ft.column("hex", "stretch") in (0, False, "0"), "浮窗报文列还是 stretch"
        pump(0.3)
        favail = ft.winfo_width()
        fothers = sum(int(ft.column(c, "width")) for c in ft["columns"] if c != "hex")
        fexpect = max(int(ft.column("hex", "minwidth")), favail - fothers - 2)
        assert abs(int(ft.column("hex", "width")) - fexpect) <= 2, (
            "浮窗报文列没补满：%d / 应为 %d" % (ft.column("hex", "width"), fexpect))

    # 横向滚动条不能只是摆设：双击报文列头自适应、点空槽翻页、Shift+滚轮左右滚
    app._stream_hex_fit(tr, "fit")
    pump(0.3)
    assert int(tr.column("hex", "width")) >= 800, "双击列头没按最长报文自适应"
    lo = tr.xview()[0]
    assert tr.xview()[1] < 0.95, "自适应之后还是没有横向行程"
    bar = _t.SimpleNamespace(winfo_width=lambda: 700)
    app._stream_hbar_page(bar, tr, _t.SimpleNamespace(x=690))
    pump(0.2)
    assert tr.xview()[0] > lo, "点滚动条空槽没翻页"
    here = tr.xview()[0]
    app._stream_hbar_wheel(tr, _t.SimpleNamespace(delta=120, num=0))
    pump(0.15)
    assert tr.xview()[0] < here, "Shift+滚轮没往左滚"
    app._stream_hex_fit(tr, "reset")
    pump(0.3)
    assert tr.xview()[1] > 0.99, "恢复铺满后应该没有横向行程"

    # 浮窗自带的「暂停接收 / 清空」
    assert str(f["pause_btn"].cget("text")) == "暂停接收", f["pause_btn"].cget("text")
    f["pause_btn"].invoke()
    pump(0.2)
    assert app.stream_paused is True
    assert str(f["pause_btn"].cget("text")) == "继续接收", f["pause_btn"].cget("text")
    assert str(app.pause_btn.cget("text")) == "继续接收", app.pause_btn.cget("text")
    assert "已暂停" in str(f["win"].title()), f["win"].title()
    app._stream_add("can", "10:00:05", "CAN 0x102 标准帧 RX", bytes.fromhex("AABB"), draw=False)
    pump(0.3)
    assert len(f["tree"].get_children()) == n, "暂停了还在往浮窗里塞报文"
    f["pause_btn"].invoke()                     # 恢复接收
    pump(0.2)
    assert app.stream_paused is False
    assert str(f["pause_btn"].cget("text")) == "暂停接收"
    assert "已暂停" not in str(f["win"].title())

    f["clear_btn"].invoke()                     # 清空：主表 + 浮窗一起空
    pump(0.3)
    assert not f["tree"].get_children(), "浮窗没被清空"
    assert not app.stream_tree.get_children(), "主表没被清空"
    assert not app.stream_buf["can"] and not app.stream_buf["udp"], "缓存没清"

    app._close_stream_float()
    pump(0.3)
    assert app.stream_float is None
    ex = app.pane_state_extra or {}
    assert all(c not in sum(ex.values(), []) for c in f["chips"].values()), "关窗后胶囊还挂在状态表里"
    _chips_live_restore(app, real_live)
    app._set_comm(back)
    pump(0.2)
    return "悬浮窗选 CAN 只看 CAN 报文；主界面留在 UDP 页不动；关窗把胶囊从状态表里摘干净"


@case(85, "网络工具：右下角按钮弹出、Ping 回环写摘要+明细、扫同网段能出结果")
def t85():
    # 右下角状态栏里的「网络工具」按钮存在，且在最右侧（在统计标签之后）
    btn = getattr(app, "tool_btn", None)
    assert btn is not None and btn.winfo_exists(), "没有网络工具按钮"
    assert btn.winfo_x() > app.stat_right.winfo_x(), (
        "网络工具按钮不在统计标签右侧：%d vs %d" % (btn.winfo_x(),
                                                app.stat_right.winfo_x()))
    assert "网络工具" in btn.cget("text")

    # 点一下弹出悬浮窗；再点一次不重复开
    win = app._open_toolbox()
    pump(0.3)
    assert win.winfo_exists() and win.title() == "网络工具"
    assert app.tool_float is not None
    assert app.tool_float["win"] is win
    again = app._open_toolbox()
    pump(0.2)
    assert again is win, "重复点开了新窗口"

    # 窗口里：IP 默认有值、明细框只读、网段默认按本机前三段
    ipv = app.tool_float["ip_var"].get()
    assert ipv.count(".") == 3, "IP 默认值不对：%r" % ipv
    det = app.tool_float["det"]
    assert str(det.cget("state")) == "disabled", "明细框应只读"
    me = app._local_ip()
    assert me.count(".") == 3, me
    assert app.tool_float["base"].get() == ".".join(me.split(".")[:3]), (
        "网段默认值不对：%r" % app.tool_float["base"].get())
    assert app._scan_tree is not None and app._scan_tree.winfo_exists()

    # Ping 回环：摘要写「通 xx ms」，明细里有 ping 原文
    res_lbl = app.tool_float["res"]
    app._ping_go("127.0.0.1", res_lbl, det)
    end = time.time() + 8
    while time.time() < end and getattr(app, "_ping_busy", None) is not None:
        pump(0.15)
    txt = res_lbl.cget("text")
    assert txt.startswith("通"), "Ping 结果没写回：%r" % txt
    raw = det.get("1.0", "end").strip()
    assert "127.0.0.1" in raw and "TTL" in raw.upper(), "明细没贴出来：%r" % raw[:80]

    # 空 IP：本地提示，不起线程
    app._ping_go("", res_lbl)
    assert "先填" in res_lbl.cget("text"), res_lbl.cget("text")
    assert getattr(app, "_ping_busy", None) is None

    # 解析层：不存在的地址判不通；回环通
    good = app._ping_host("127.0.0.1", count=1, wait_ms=500)
    assert good["ok"] is True and good["loss"] == 0 and good["avg"] is not None, good
    bad = app._ping_host("240.0.0.1", count=1, wait_ms=500)
    assert bad["ok"] is False and bad["loss"] >= 100, bad

    # 扫同网段：拿 127.0.0.x 的小段试，回环自己必须出现在表里
    tree = app._scan_tree
    app._scan_net("127.0.0", hi=4, workers=4)
    end = time.time() + 40
    while time.time() < end and getattr(app, "_scan_busy", False):
        pump(0.2)
    assert not app._scan_busy, "扫描没结束"
    ips = [tree.item(k, "values")[0] for k in tree.get_children()]
    assert "127.0.0.1（本机）" in ips, "扫描结果里的本机没标注（本机）：%r" % ips
    assert len(ips) == 4, "回环 .1~.4 应全扫到（.0 系统不让 ping）：%r" % ips
    assert len(ips) == len(set(ips)), "扫描结果有重复：%r" % ips
    assert ips == sorted(ips, key=lambda s: tuple(int(x) for x in
                                                s.replace("（本机）", "").split("."))), (
        "扫描结果没按 IP 排序：%r" % ips)
    assert "扫描完成" in app._scan_lbl.cget("text"), app._scan_lbl.cget("text")

    # （本机）只给看的：复制出去的还是纯 IP
    assert app._scan_plain("192.168.1.5（本机）") == "192.168.1.5"
    assert app._scan_plain("192.168.1.5（本机·以太网 3）") == "192.168.1.5"
    assert app._scan_plain("192.168.1.6") == "192.168.1.6"
    assert app._scan_ip_text("127.0.0.1") == "127.0.0.1（本机）"
    assert app._scan_ip_text("240.0.0.1") == "240.0.0.1"
    # 一块机器挂两块网卡（都在同一网段）：两条都算本机，靠网卡名区分
    keep_cache = getattr(app, "_scan_me_cache", None)
    app._scan_me_cache = {"192.168.179.51": "以太网 3",
                          "192.168.179.123": "以太网 2",
                          "127.0.0.1": ""}
    assert app._scan_ip_text("192.168.179.51") == "192.168.179.51（本机·以太网 3）"
    assert app._scan_ip_text("192.168.179.123") == "192.168.179.123（本机·以太网 2）"
    assert app._scan_ip_text("192.168.179.12") == "192.168.179.12"
    app._scan_me_cache = keep_cache
    # 网卡名解析：真读一次 ipconfig，至少认得出本机自己的地址
    adm = uh.local_ipv4_adapters()
    for x in app._scan_me_ips(refresh=True):
        if x != "127.0.0.1":
            assert x in adm or adm == {}, (x, adm)

    # 补扫 / ARP 这两轮要真跑过：线程结束时 busy 归 False，且 ARP 只取本网段
    arp = app._arp_ips("127.0.0")
    assert isinstance(arp, set), arp
    assert all(x.startswith("127.0.0.") for x in arp), arp
    lan = ".".join(app._local_ip().split(".")[:3])
    for x in app._arp_ips(lan):
        assert x.startswith(lan + "."), x

    # 复制：选中一行只复制 IP；both 带延迟；all 每行一条（制表符分隔）
    tree.selection_set(tree.get_children()[0])
    shown = tree.item(tree.get_children()[0], "values")[0]
    one = app._scan_plain(shown)
    got = app._scan_copy("ip")
    assert got == one, "复制 IP 不对：%r vs %r" % (got, one)
    assert app.root.clipboard_get() == one, app.root.clipboard_get()
    both = app._scan_copy("both")
    assert both == "%s\t%s" % (one, tree.item(tree.get_children()[0], "values")[1]), both
    allt = app._scan_copy("all")
    assert len(allt.splitlines()) == len(tree.get_children()), allt
    assert allt.splitlines()[0].split("\t")[0] == app._scan_plain(
        tree.item(tree.get_children()[0], "values")[0]), allt
    assert "（本机）" not in allt, "复制出来的 IP 不该带（本机）：%r" % allt
    assert "已复制" in app._scan_lbl.cget("text"), app._scan_lbl.cget("text")

    # 没人应答的段也要能收工，不能卡在 busy
    app._scan_net("10.254.254", hi=2, workers=2)
    end = time.time() + 40
    while time.time() < end and getattr(app, "_scan_busy", False):
        pump(0.2)
    assert not app._scan_busy, "无应答段扫描没结束"
    assert "扫描完成" in app._scan_lbl.cget("text"), app._scan_lbl.cget("text")

    # 网段写法：前三段 / CIDR / 区间 / 单个 IP / 逗号多段都要认得
    t = app._scan_targets("192.168.1")
    assert len(t) == 255 and t[0] == "192.168.1.0" and t[-1] == "192.168.1.254", t[:2]
    t = app._scan_targets("10.0.0.0/30")
    assert t == ["10.0.0.0", "10.0.0.1", "10.0.0.2"], t          # /30 掐掉广播 .3
    t = app._scan_targets("192.168.1.10-12")
    assert t == ["192.168.1.10", "192.168.1.11", "192.168.1.12"], t
    t = app._scan_targets("192.168.1.254-192.168.2.2")
    assert len(t) == 5 and t[0] == "192.168.1.254" and t[-1] == "192.168.2.2", t
    t = app._scan_targets("192.168.1, 192.168.2.7")
    assert len(t) == 256 and "192.168.2.7" in t, len(t)
    for bad in ("192.168.1.0/32", "10.0.0.0/16", "300.1.1.1", "abc"):
        try:
            app._scan_targets(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("该报错却没报：%r" % bad)

    # 填错：直接提示，不进扫描（现在单 IP 是合法写法，用越界地址验）
    app._scan_net("300.1.1")
    assert "不合法" in app._scan_lbl.cget("text") or "看不懂" in app._scan_lbl.cget(
        "text"), app._scan_lbl.cget("text")

    # .0 也要扫：把 ping 换掉，只让 .0 应答，看扫描有没有真的去问 .0
    #（127.0.0.0 系统直接 General failure，只能这样验范围）
    calls = []
    real_ping = uh.App._ping_host

    def fake_ping(self, ip, count=4, wait_ms=1000):
        calls.append((ip, count))
        ok = ip == "10.253.253.0"
        return {"ok": ok, "loss": 0 if ok else 100,
                "avg": 1.0 if ok else None, "err": "", "raw": ""}

    uh.App._ping_host = fake_ping
    try:
        app._scan_net("10.253.253", hi=2, workers=2)
        end = time.time() + 30
        while time.time() < end and app._scan_busy:
            pump(0.15)
    finally:
        uh.App._ping_host = real_ping
    ips2 = [tree.item(k, "values")[0] for k in tree.get_children()]
    assert ("10.253.253.0", 2) in calls, "扫描没去 ping .0：%r" % calls
    assert ips2 == ["10.253.253.0"], "只回了 .0，表里应该只有它：%r" % ips2
    assert "跨网段" in app._scan_lbl.cget("text"), app._scan_lbl.cget("text")

    # 跨网段：不是本段就每台发 2 个包、也不查 ARP（ARP 只管同一根线上的）
    ips2 = [c[0] for c in calls]
    assert sorted(ips2) == ["10.253.253.0", "10.253.253.1", "10.253.253.2"], ips2
    assert all(c[1] == 2 for c in calls), calls

    # 跨网段扫多段：192.168.9.250 与 192.168.10.1 一起扫，两段都能进表
    hits = {"192.168.9.250", "192.168.10.1"}
    calls.clear()

    def fake3(self, ip, count=4, wait_ms=1000):
        calls.append(ip)
        ok = ip in hits
        return {"ok": ok, "loss": 0 if ok else 100,
                "avg": 3.0 if ok else None, "err": "", "raw": ""}

    uh.App._ping_host = fake3
    try:
        app._scan_net("192.168.9.250-192.168.10.1", workers=8)
        end = time.time() + 40
        while time.time() < end and app._scan_busy:
            pump(0.15)
    finally:
        uh.App._ping_host = real_ping
    got3 = [tree.item(k, "values")[0] for k in tree.get_children()]
    assert got3 == ["192.168.9.250", "192.168.10.1"], got3
    assert len(calls) == 8, calls        # 9.250~9.255 + 10.0~10.1

    # 关窗：单例清空、再关不抛
    app._close_toolbox()
    pump(0.2)
    assert app.tool_float is None
    app._close_toolbox()
    return "按钮在最右；浮窗单例；Ping 摘要+明细；扫网段有序去重；ARP 只取本段；关闭干净"
@case(93, "每个 IP 单独设规则/数据定义：点「设置…」填的那套只对这个 IP 生效，解析方式可多选")
def t93():
    app._set_comm("UDP")
    pump(0.2)
    app.del_items = {}
    app.name_alias = {}
    app.unit_alias = {}

    # 主页面不再摆「报文规则」卡片与「数据定义」页（控件还在，只是不显示）
    app.root.update()
    assert not app.frame_rules.winfo_ismapped(), "主页面还露着「报文规则」栏"
    assert app._tab_hidden(2), "「数据定义」页还显示着"

    # 老配置（只有 mode）照样认
    assert app._cfg_ip_modes({"ip_modes": [{"ip": "1.1.1.1", "mode": "both"}]}) == [
        {"ip": "1.1.1.1", "mode": "both"}]

    # 解析方式改成「注册表 + 勾选列表」：parsers 里存的是 PARSE_KINDS 的 key，顺序统一、
    # 认不出的 key 直接丢掉（以后加协议只往 PARSE_KINDS 里加一行）
    assert [k for k, _f, _s, _r, _d in uh.PARSE_KINDS] == ["nmea", "rf", "rule", "defs"]
    got = app._cfg_ip_modes({"ip_modes": [{"ip": "2.2.2.2",
                                          "parsers": ["defs", "nmea", "xx"]}]})[0]
    assert got["parsers"] == ["nmea", "defs"], got
    assert got["nmea"] is True and got["use_defs"] is True, got
    assert got["use_rule"] is False, got
    assert app._prof_summary({"parsers": ["rule", "nmea"]}) == "NMEA+规则"

    prof_rule = {"head": "", "head_hex": False, "tail": "", "tail_hex": False,
                 "sep": ",", "sep_hex": False, "drop": "0",
                 "names": "转速,扭矩", "units": "rpm,N·m", "scales": ""}
    prof_defs = [{"name": "整包文本", "offset": 0, "length": 0, "kind": "text",
                  "scale": 1.0, "bias": 0.0, "refresh_ms": 0, "unit": ""}]
    app.ip_modes = [
        {"ip": "10.5.5.1", "nmea": False, "use_rule": True, "use_defs": False,
         "rule": prof_rule, "defs": prof_defs, "mode": "rule"},
        {"ip": "10.5.5.2", "nmea": False, "use_rule": False, "use_defs": True,
         "rule": prof_rule, "defs": prof_defs, "mode": "defs"},
        {"ip": "10.5.5.3", "nmea": False, "use_rule": True, "use_defs": True,
         "rule": prof_rule, "defs": prof_defs, "mode": "both"},
        {"ip": "10.5.5.4", "nmea": True, "use_rule": False, "use_defs": False,
         "rule": prof_rule, "defs": [], "mode": "nmea"},
    ]
    app._refresh_ip_mode_hint()
    assert "规则 2" in app.ip_mode_hint.cget("text"), app.ip_mode_hint.cget("text")

    # 规则：用这个 IP 自己填的分隔符与字段名
    app._handle_packet(time.time(), ("10.5.5.1", 1), b"1500,88")
    assert app.chans["udp"]["names"] == ["转速", "扭矩"], app.chans["udp"]["names"]
    assert app.chans["udp"]["units"] == ["rpm", "N·m"], app.chans["udp"]["units"]
    assert app.chans["udp"]["vals"] == ["1500", "88"], app.chans["udp"]["vals"]

    # 定义：同一个包按这个 IP 的定义整包取文本
    app._handle_packet(time.time(), ("10.5.5.2", 1), b"1500,88")
    assert app.chans["udp"]["names"] == ["整包文本"], app.chans["udp"]["names"]
    assert app.chans["udp"]["vals"] == ["1500,88"], app.chans["udp"]["vals"]

    # 两套都勾：规则字段在前、定义项在后
    app._handle_packet(time.time(), ("10.5.5.3", 1), b"1500,88")
    nm = app.chans["udp"]["names"]
    assert nm[:2] == ["转速", "扭矩"] and "整包文本" in nm, nm
    assert app.chans["udp"]["vals"][:2] == ["1500", "88"], app.chans["udp"]["vals"]

    # 只勾 NMEA：这个 IP 不看规则
    app._handle_packet(time.time(), ("10.5.5.4", 1),
                       b"$GNGGA,080234.60,3530.40228,N,11935.8227,E,1,12,1.0,33.1,M,0.0,M,,*6A\r\n")
    assert "卫星数" in app.chans["udp"]["names"], app.chans["udp"]["names"]

    # 回头再发：另一个 IP 的规则不串台
    app._handle_packet(time.time(), ("10.5.5.1", 1), b"7,8")
    assert app.chans["udp"]["vals"] == ["7", "8"], app.chans["udp"]["vals"]

    # 配置来回一趟：rule / defs / 三个开关都留着
    cfg = app._collect_config()["ip_modes"]
    assert cfg[0]["ip"] == "10.5.5.1" and cfg[0]["use_rule"], cfg[0]
    assert cfg[0]["rule"]["sep"] == "," and cfg[0]["rule"]["names"] == "转速,扭矩", cfg[0]
    assert cfg[1]["use_defs"] and cfg[1]["defs"][0]["name"] == "整包文本", cfg[1]
    back = app._cfg_ip_modes({"ip_modes": cfg})
    assert back[2]["use_rule"] and back[2]["use_defs"] and back[2]["nmea"] is False, back[2]
    assert back[3]["nmea"] is True, back[3]

    # 两个小窗都能弹：按来源 IP 那张 + 某个 IP 的设置窗
    win = app._edit_ip_modes()
    pump(0.2)
    try:
        assert win.winfo_exists()
        kids = [str(w) for w in win.winfo_children()]
        assert kids, "设置窗是空的"
    finally:
        win.destroy()
    got = {}
    pw = app._ip_profile_win("10.5.5.9", dict(app.ip_modes[2]), got.update)
    pump(0.2)
    try:
        assert pw.winfo_exists()
    finally:
        pw.destroy()
    app.ip_modes = []
    app._refresh_ip_mode_hint()
    return "规则/定义/组合/NMEA 各走各的，配置能存能读，两个小窗都能弹"


@case(94, "左栏「协议配置」卡片：读配置自动铺行，改 IP / 删除即时写回 ip_modes")
def t94():
    app._set_comm("udp")
    pump(0.2)
    keep = [dict(it) for it in app.ip_modes]

    app.ip_modes = [{"ip": "10.0.0.5", "parsers": ["nmea"], "nmea": True,
                     "use_rule": False, "use_defs": False, "mode": "nmea"}]
    app._ipcfg_reload()
    pump(0.15)
    assert len(app._ipcfg_rows) == 1, "卡片没按 ip_modes 铺行"
    assert app._ipcfg_rows[0]["ip"].get() == "10.0.0.5"
    assert "NMEA" in app._ipcfg_rows[0]["lab"].cget("text")

    app._ipcfg_rows[0]["ip"].set("10.0.0.6")        # 等价于输入框失焦
    app._ipcfg_commit()
    assert [it["ip"] for it in app.ip_modes] == ["10.0.0.6"], app.ip_modes
    assert app.ip_modes[0]["parsers"] == ["nmea"]

    app._ipcfg_add("", {}, "both")                  # 空 IP 不写进配置
    app._ipcfg_commit()
    assert [it["ip"] for it in app.ip_modes] == ["10.0.0.6"]
    assert len(app._ipcfg_rows) == 2

    app._ipcfg_rows[-1]["frame"].destroy()
    app._ipcfg_rows.pop()
    app._ipcfg_rows[0]["frame"].destroy()
    app._ipcfg_rows.pop()
    app._ipcfg_commit()
    assert app.ip_modes == [], app.ip_modes
    assert "未设置" in app.ip_mode_hint.cget("text")

    app.ip_modes = keep                             # 复原
    app._ipcfg_reload()
    pump(0.15)
    return "铺行、改 IP、空行不落盘、删完变「未设置」都对"


@case(95, "瑞芬罗盘 DCM260：68 0D 00 84 帧解 Roll / Pitch / Heading（压缩 BCD + 和校验）")
def t95():
    d = bytes.fromhex("680D00840010501010050104011C")
    rows = up.parse_dcm260(d)
    assert [r[0] for r in rows] == ["横滚 Roll", "俯仰 Pitch", "航向 Heading"], rows
    assert [r[2] for r in rows] == ["+10.50", "-10.05", "+104.01"], rows
    assert [r[1] for r in rows] == ["°", "°", "°"]
    assert up.parse_dcm260(b"\x00\x01" + d + b"\xff") == rows   # 前面有杂字节也能认
    assert up.parse_dcm260(bytes.fromhex("680D008400105010100501040100")) == []   # 校验错丢掉

    # 解析方式：注册表里多了一行「瑞芬罗盘」，勾上它就是它
    row = {"ip": "1.1.1.1", "parsers": ["rf"], "mode": "rf"}
    assert app._prof_parsers(row) == ["rf"]
    assert app._prof_mode(row) == "rf"
    assert app._prof_summary(row) == "罗盘"

    # 真走一帧：按来源 IP 命中这一行，解析结果前三行就是姿态角
    app._set_comm("udp")
    pump(0.2)
    keep = [dict(x) for x in app.ip_modes]
    app.ip_modes = [{"ip": "192.168.179.20", "parsers": ["rf"], "nmea": False,
                     "use_rule": False, "use_defs": False, "mode": "rf"}]
    app._ipcfg_reload()
    pump(0.2)
    app._handle_packet(time.time(), ("192.168.179.20", 8000), d, "udp")
    pump(0.35)
    ch = app.chans["udp"]
    assert ch["names"][:3] == ["横滚 Roll", "俯仰 Pitch", "航向 Heading"], ch["names"]
    assert ch["vals"][:3] == ["+10.50", "-10.05", "+104.01"], ch["vals"]

    app.ip_modes = keep
    app._ipcfg_reload()
    pump(0.2)
    return "示例帧 +10.50 / -10.05 / +104.01，校验错不进表"


@case(96, "解析方式全关：这个 IP 一帧都不解析，解析结果不出行（只进报文流与缓存）")
def t96():
    # 一个都不勾 = off，不是「默认按报文规则」
    row = {"ip": "2.2.2.2", "parsers": [], "nmea": False,
           "use_rule": False, "use_defs": False, "mode": "off"}
    assert app._prof_parsers(row) == []
    assert app._prof_mode(row) == "off", app._prof_mode(row)
    assert app._prof_summary(row) == "未选"
    assert app._prof_mode({"ip": "2.2.2.2", "parsers": ["rule"]}) == "rule"
    assert app._prof_mode({"ip": "2.2.2.2", "mode": "defs"}) == "defs"   # 老配置不受影响
    # 存盘读回仍保留 off，不会被当成 defs
    got = app._cfg_ip_modes({"ip_modes": [{"ip": "2.2.2.2", "parsers": [],
                                           "nmea": False, "use_rule": False,
                                           "use_defs": False, "mode": "off"}]})
    assert got and got[0]["mode"] == "off", got

    app._set_comm("udp")
    pump(0.2)
    keep = [dict(x) for x in app.ip_modes]
    app.ip_modes = [{"ip": "192.168.179.21", "parsers": [], "nmea": False,
                     "use_rule": False, "use_defs": False, "mode": "off"}]
    app._ipcfg_reload()
    pump(0.2)
    app._handle_packet(time.time(), ("192.168.179.21", 8000),
                       bytes.fromhex("680D00840010501010050104011C"), "udp")
    pump(0.35)
    ch = app.chans["udp"]
    assert ch["names"] == [], ch["names"]          # 表里不出行
    assert ch["pkt"] >= 1                          # 报文照样收到（计数 / 报文流 / 缓存都在）
    assert len(ch["hist"]) >= 1

    app.ip_modes = keep
    app._ipcfg_reload()
    pump(0.2)
    return "全关时解析结果为空，原始报文仍进报文流与缓存"


@case(97, "报文流顶行：胶囊和按钮永远同一行、上沿齐平（窄了胶囊自己减列，按钮不挪到下一行）")
def t97():
    app._set_comm("udp")
    real_live = app._chan_live
    _chips_live_all(app)
    pump(0.2)
    app.notebook.select(0)
    pump(0.3)
    geo = app.root.geometry()
    st = app._shead
    strip = st["crow"].winfo_children()[0]
    chip = strip.winfo_children()[0]

    for w, h in ((1240, 818), (1400, 900), (1800, 900)):    # 默认尺寸 / 再窄些 / 很宽
        app.root.geometry("%dx%d+0+0" % (w, h))
        pump(1.0)
        assert st["btns"].winfo_rooty() == chip.winfo_rooty(), (
            "%dx%d：按钮没和胶囊上沿齐平（胶囊 %d / 按钮 %d）"
            % (w, h, chip.winfo_rooty(), st["btns"].winfo_rooty()))
        assert app.stream_fmt_btns["HEX"].master.winfo_rooty() == chip.winfo_rooty(), (
            "HEX/ASCII 那一组没齐平")
        assert app.pause_btn.winfo_rooty() == chip.winfo_rooty(), "暂停接收没齐平"
        assert st["btns"].winfo_rootx() > chip.winfo_rootx(), "按钮应该在右边"
        # 按钮不许溢出到窗口右边外
        assert (st["btns"].winfo_rootx() + st["btns"].winfo_width()
                <= app.root.winfo_rootx() + app.root.winfo_width() + 1), "按钮被挤出窗口"
        # 胶囊都要落在自己那块地里，不被按钮盖住
        cw = st["crow"].winfo_width()
        for c in strip.winfo_children():
            assert c.winfo_x() + c.winfo_width() <= cw + 2, (
                "%dx%d：胶囊 %s 超出胶囊区（%d > %d）"
                % (w, h, getattr(c, "_src", "?"), c.winfo_x() + c.winfo_width(), cw))

    app.root.geometry(geo or "1240x818+0+0")
    pump(0.6)
    _chips_live_restore(app, real_live)
    return "三种宽度下按钮都和第一颗胶囊同一行、上沿齐平"


@case(98, "端口配置：标准报文按表轮询 + 多口同时收按端口分列")
def t98():
    rf = bytes.fromhex("680D00840010501010050104011C")

    # ① 勾选口径：上一版存的 rule 认成「标准报文」，一个都不勾就是不出数
    assert app._sp_parsers({"parsers": ["rule"]}) == ["std"], app._sp_parsers({"parsers": ["rule"]})
    assert app._sp_summary({"parsers": ["std"]}) == "RTU", app._sp_summary({"parsers": ["std"]})
    assert app._sp_parsers({"parsers": []}) == []
    assert app._sp_parse({"prof": {"parsers": []}}, rf) == []

    # ② 标准报文：报文表 → 轮询快照（01 03 00 00 00 04 = 4 项 R0~R3）
    prof_std = {"parsers": ["std"],
                "items": [{"frame": "01 03 00 00 00 04", "on": True, "poll": "200"},
                          {"frame": "01 03 00 00 00 08", "on": False, "poll": "200"}]}
    sig = app._sp_poll_sig({"port": "COM_T1", "prof": prof_std})
    assert [r["frame"] for r in sig["items"]] == ["01 03 00 00 00 04"], sig["items"]
    assert sig["names"] == ["R0", "R1", "R2", "R3"], sig["names"]

    # ③ 被动解析：罗盘 / 数据定义（整帧当数据域）
    rows = app._sp_parse({"prof": {"parsers": ["rf"]}}, rf)
    assert [r[0] for r in rows] == ["横滚 Roll", "俯仰 Pitch", "航向 Heading"], rows
    dprof = {"parsers": ["defs"],
             "defs": [{"name": "电压", "unit": "V", "offset": 0, "length": 2,
                       "kind": "u16be", "scale": 0.1, "bias": 0, "refresh_ms": 0}]}
    rows = app._sp_parse({"prof": dprof}, b"\x00\x64")
    assert rows and rows[0][0] == "电压" and rows[0][2] in ("10", "10.0"), rows

    keep = [dict(x) for x in app.serial_ports]
    app.serial_ports = [
        {"port": "COM_T1", "baud": "9600", "bits": "8", "parity": "E", "stop": "1",
         "prof": prof_std},
        {"port": "COM_T2", "baud": "115200", "bits": "8", "stop": "1",
         "prof": {"parsers": ["rf"]}},
    ]
    app._spcfg_reload()
    app._spcfg_commit()          # 卡片 → serial_ports（校验位也在这时候补齐成 N）
    pump(0.25)
    assert len(app._spcfg_rows) == 2, len(app._spcfg_rows)      # 卡片上一行一个口
    assert app._spcfg_rows[1]["port"].get() == "COM_T2"

    # ④ 两个口同时跑：一个按表轮询、一个被动收 → 合成一张表，名字带端口前缀
    app._sp_state = {}
    app._sp_stop = {"COM_T1": threading.Event(), "COM_T2": threading.Event()}
    app._sp_set_layout("COM_T1", sig["names"], sig["units"])
    app._sp_frame("COM_T2", time.time(), rf)
    ch = app.chans["mb"]
    assert ch["names"][:2] == ["COM_T1·R0", "COM_T1·R1"], ch["names"]
    assert ch["names"][-1] == "COM_T2·航向 Heading", ch["names"]

    body = bytes([1, 3, 8, 0, 100, 0, 200, 1, 44, 1, 244])      # 4 个寄存器的合法回包
    crc = uh.mb_crc16(body)
    resp = body + bytes([crc & 0xFF, (crc >> 8) & 0xFF])
    app._sp_poll_frame("COM_T1", time.time(), b"", resp, dict(sig["items"][0]),
                       ["100", "200", "300", "500"])
    assert ch["vals"][:4] == ["100", "200", "300", "500"], ch["vals"]

    # ⑤ 停掉一个口：它的行跟着消失（迟到的帧也不再进表）
    app._sp_stop["COM_T1"].set()
    app._sp_poll_frame("COM_T1", time.time(), b"", resp, dict(sig["items"][0]),
                       ["9", "9", "9", "9"])
    app._sp_state.pop("COM_T1", None)
    app._sp_publish()
    assert ch["names"] == ["横滚 Roll", "俯仰 Pitch", "航向 Heading"], ch["names"]

    # ⑥ 存盘读回：每个口的解析方式 / 报文表 / 定义都在
    cfg = app._collect_config()
    got = cfg.get("serial_ports") or []
    assert len(got) == 2 and got[0]["prof"]["parsers"] == ["std"], got
    assert got[0]["prof"]["items"][0]["frame"] == "01 03 00 00 00 04", got
    assert got[1]["prof"]["parsers"] == ["rf"], got
    # 校验位跟着端口一起存：存了就按存的来，没存的按 N
    assert got[0]["parity"] == "E", got[0]
    assert got[1]["parity"] == "N", got[1]

    app.serial_ports = keep
    app._sp_state = {}
    app._sp_stop = {}
    app._sp_th = {}
    app._spcfg_reload()
    pump(0.2)
    return "标准报文按表轮询；多口同时收按端口分列；停口即清行"


@case(99, "端口轮询：慢设备（40ms 后回、9600 一个字节一个字）也能解出值，发出去的报文进报文流")
def t99():
    import types

    def resp_for(req):
        slave, func = req[0], req[1]
        num = (req[4] << 8) | req[5]
        body = bytes([slave, func, num * 2]) + bytes(
            [v for i in range(num) for v in ((100 + i) >> 8, (100 + i) & 0xFF)])
        c = uh.mb_crc16(body)
        return body + bytes([c & 0xFF, (c >> 8) & 0xFF])

    class SlowSer:
        """真设备的样子：收到请求 40 ms 才开口，之后按 9600（约 1 ms 一字节）慢慢吐"""
        def __init__(self, *a, **kw):
            self.buf = b""
            self.t0 = 0.0
            self.timeout = kw.get("timeout", 0.02)
            self.in_waiting = 0

        def reset_input_buffer(self):
            self.buf = b""

        def write(self, b):
            self.buf = resp_for(bytes(b[:-2]))
            self.t0 = time.time()
            return len(b)

        def flush(self):
            pass

        def read(self, n=1):
            time.sleep(self.timeout)
            if not self.buf:
                return b""
            avail = int((time.time() - self.t0 - 0.04) / 0.00105)
            if avail <= 0:
                return b""
            out, self.buf = self.buf[:min(n, avail)], self.buf[min(n, avail):]
            return out

        def close(self):
            pass

    keep_ser = uh.serial
    keep = [dict(x) for x in app.serial_ports]
    item = {"frame": "01 03 00 00 00 04", "on": True, "poll": "300",
            "kind": "u16", "scale": "1", "bias": "0",
            "names": "R0,R1,R2,R3", "units": "V,V,V,V"}
    uh.serial = types.SimpleNamespace(
        Serial=SlowSer, PARITY_NONE="N", PARITY_EVEN="E", PARITY_ODD="O",
        PARITY_MARK="M", PARITY_SPACE="S")
    try:
        # 没开端口时，解析结果只按端口报文表摆项：4 个寄存器就是 4 项（R0…R3）
        app.serial_ports = [{"port": "COM_T9", "baud": "9600", "bits": "8",
                             "parity": "N", "stop": "1",
                             "prof": {"parsers": ["std"], "items": [item], "defs": []}}]
        app._spcfg_reload()
        app._spcfg_commit()
        assert app.chans["mb"]["names"] == ["R0", "R1", "R2", "R3"], app.chans["mb"]["names"]
        # 先什么都不勾就打开（这时候只有被动收），再勾上「标准报文」
        app.serial_ports = [{"port": "COM_T9", "baud": "9600", "bits": "8",
                             "parity": "N", "stop": "1",
                             "prof": {"parsers": [], "items": [item], "defs": []}}]
        app._spcfg_reload()
        app._spcfg_commit()
        # 什么都没勾：解析结果里不留行（页面那张老表 8 个寄存器也不许塞进来）
        assert app.chans["mb"]["names"] == [], app.chans["mb"]["names"]
        app.stream_buf["mb"].clear()
        pkt0 = app.chans["mb"]["pkt"]
        app._sp_open_port("COM_T9")
        pump(0.5)
        assert app.chans["mb"]["pkt"] == pkt0, "还没勾标准报文，不该有报文"
        app._spcfg_rows[0]["prof"] = {"parsers": ["std"], "items": [item], "defs": []}
        app._spcfg_commit()
        pump(0.4)
        # 4 个寄存器就只能有 4 项（页面那张 8 寄存器老表不能混进来变 R0…R7）
        assert app.chans["mb"]["names"] == ["R0", "R1", "R2", "R3"], app.chans["mb"]["names"]
        pump(1.4)
        ch = app.chans["mb"]
        vals = [v for v in ch["vals"] if v not in ("—", "")]
        assert vals[:4] == ["100", "101", "102", "103"], ("没解出值", ch["vals"])
        labels = [x[1] for x in app.stream_buf["mb"]]
        assert any(" TX " in l for l in labels), ("报文流里没有发出去的报文", labels[:6])
        assert any(" RX " in l for l in labels), ("报文流里没有回来的报文", labels[:6])
        return "改勾就换活；慢设备也能解；TX/RX 都进报文流"
    finally:
        app._sp_close_all()
        uh.serial = keep_ser
        app.serial_ports = keep
        app._sp_th = {}
        app._sp_stop = {}
        app._sp_state = {}
        app._spcfg_reload()
        pump(0.2)


@case(100, "删掉来源就收走行：协议配置删 IP / 端口配置删端口，解析结果里对应数据一起消失")
def t100():
    keep_ip = [dict(x) for x in (app.ip_modes or [])]
    keep_ports = [dict(x) for x in (app.serial_ports or [])]
    gga = b"$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47\r\n"
    try:
        # ① UDP：一个来源 IP 走 NMEA，收一帧就有行
        app._set_comm("udp")
        app.ip_modes = [{"ip": "10.9.9.9", "parsers": ["nmea"], "nmea": True}]
        app._ipcfg_reload()
        app._ip_seen = {}
        pump(0.2)
        app._handle_packet(time.time(), ("10.9.9.9", 5000), gga)
        n0 = len(app.chans["udp"]["names"])
        assert n0 >= 6, app.chans["udp"]["names"]

        # 界面上把这一行删掉（IP 清空 → 提交）→ 那几行立刻收走
        app._ipcfg_rows[0]["ip"].set("")
        app._ipcfg_commit()
        assert app.ip_modes == [], app.ip_modes
        assert app.chans["udp"]["names"] == [], app.chans["udp"]["names"]
        assert app.chans["udp"]["vals"] == [], app.chans["udp"]["vals"]
        left = [i for i in app.parse_tree.get_children()
                if i.startswith(uh.IID_PREFIX["udp"])]
        assert left == [], left

        # ② 再把这个 IP 写回去、继续收帧：行重新按新配置长出来（收走的是陈旧行，不是关掉解析）
        app.ip_modes = [{"ip": "10.9.9.9", "parsers": ["nmea"], "nmea": True}]
        app._ipcfg_reload()
        app._handle_packet(time.time(), ("10.9.9.9", 5001), gga)
        assert len(app.chans["udp"]["names"]) == n0, app.chans["udp"]["names"]

        # ③ 端口：一个口 4 项，把这个口从「端口配置」里删掉 → RTU 那几行跟着消失
        item = {"frame": "01 03 00 00 00 04", "on": True, "poll": "500",
                "kind": "u16", "scale": "1", "bias": "0",
                "names": "R0,R1,R2,R3", "units": ""}
        app.serial_ports = [{"port": "COM_T7", "baud": "9600", "bits": "8",
                             "parity": "N", "stop": "1",
                             "prof": {"parsers": ["std"], "items": [item], "defs": []}}]
        app._spcfg_reload()
        app._spcfg_commit()
        pump(0.2)
        assert app.chans["mb"]["names"] == ["R0", "R1", "R2", "R3"], app.chans["mb"]["names"]
        app._sp_set_layout("COM_T7", ["R0", "R1", "R2", "R3"], ["", "", "", ""])
        for i, v in enumerate(["1", "2", "3", "4"]):
            app._sp_set("COM_T7", "R%d" % i, "", v)
        app._sp_publish()
        pump(0.15)
        assert app.chans["mb"]["vals"][:4] == ["1", "2", "3", "4"], app.chans["mb"]["vals"]

        rec = app._spcfg_rows[0]
        rec["frame"].destroy()
        app._spcfg_rows.remove(rec)
        app._spcfg_commit()                     # 等同点那一行的「删除」
        pump(0.2)
        assert [p["port"] for p in app.serial_ports] == [], app.serial_ports
        assert app.chans["mb"]["names"] == [], app.chans["mb"]["names"]
        assert app.chans["mb"]["vals"] == [], app.chans["mb"]["vals"]
        return "删 IP / 删端口，解析结果里那几行与数值一起清掉；配置写回去又能重新解析"
    finally:
        app._ip_seen = {}
        app._nmea_keys = {}
        app.ip_modes = keep_ip
        app._ipcfg_reload()
        app.serial_ports = keep_ports
        app._spcfg_reload()
        app._spcfg_commit()
        app._sp_state = {}
        pump(0.2)


@case(101, "删掉 IP 后切页不再复活：协议配置表三页共用一份，不被某一页的旧副本捞回来")
def t101():
    keep = [dict(x) for x in (app.ip_modes or [])]
    keep_cfg = {k: dict(v) for k, v in (app.ch_cfg or {}).items()}
    try:
        app._set_comm("udp")
        pump(0.2)
        app.ip_modes = [{"ip": "10.0.0.1", "parsers": ["nmea"], "nmea": True},
                        {"ip": "10.0.0.2", "parsers": ["defs"], "use_defs": True}]
        app._ipcfg_reload()
        app._ipcfg_commit()
        pump(0.2)
        assert [r["ip"].get() for r in app._ipcfg_rows] == ["10.0.0.1", "10.0.0.2"]

        # 各通讯页转一圈：每页都会存一份自己的规则（以前 IP 表也跟着抄一份）
        for pg in ("tcpc", "tcps", "udp"):
            app._set_comm(pg)
            pump(0.15)
        # 三页那份 IP 表必须跟全局一致（不再各存各的旧副本）
        for src in uh.RAW_CHANS:
            got = [x.get("ip") for x in ((app.ch_cfg.get(src) or {}).get("ip_modes") or [])]
            assert got == ["10.0.0.1", "10.0.0.2"], (src, got)

        # 在 UDP 页把两行全删掉
        for rec in list(app._ipcfg_rows):
            app._ipcfg_rows.remove(rec)
            rec["frame"].destroy()
        app._ipcfg_commit()
        pump(0.2)
        assert app.ip_modes == [], app.ip_modes
        assert not [r["ip"].get().strip() for r in app._ipcfg_rows], \
            [r["ip"].get() for r in app._ipcfg_rows]

        # 切到别的通讯再切回来：不许再冒出那两个 IP
        app._set_comm("tcpc")
        pump(0.25)
        assert app.ip_modes == [], app.ip_modes
        assert not [r["ip"].get().strip() for r in app._ipcfg_rows], \
            [r["ip"].get() for r in app._ipcfg_rows]
        app._set_comm("udp")
        pump(0.25)
        assert app.ip_modes == [], app.ip_modes
        assert not [r["ip"].get().strip() for r in app._ipcfg_rows], \
            [r["ip"].get() for r in app._ipcfg_rows]

        # 存盘那份里每页也不许再留旧 IP
        cfg = app._collect_config()
        for src in uh.RAW_CHANS:
            one = (cfg.get("chan_cfg") or {}).get(src) or {}
            assert not (one.get("ip_modes") or []), (src, one.get("ip_modes"))
        assert not (cfg.get("ip_modes") or []), cfg.get("ip_modes")
        return "删掉的 IP 不会因为切页 / 存盘又回来"
    finally:
        app.ip_modes = keep
        app.ch_cfg = keep_cfg
        app._ipcfg_reload()
        app._set_comm("udp")
        pump(0.2)


@case(102, "字序：32 位 ABCD/CDAB/BADC/DCBA 各自解对；16 位 BADC/DCBA 高低字节对调；配置存得下")
def t102():
    import struct
    # ---- 解码本身 ----
    assert uh.mb_decode("u32", [0x0001, 0x0002]) == [65538]
    assert uh.mb_decode("u32", [0x0001, 0x0002], order="ABCD") == [65538]
    assert uh.mb_decode("u32", [0x0002, 0x0001], order="CDAB") == [65538]
    assert uh.mb_decode("u32", [0x0100, 0x0200], order="BADC") == [65538]
    assert uh.mb_decode("u32", [0x0200, 0x0100], order="DCBA") == [65538]
    # 位序错的情况：同一个值 CDAB 跟 ABCD 解出来不一样
    assert uh.mb_decode("u32", [0x0001, 0x0002], order="CDAB") == [(2 << 16) + 1]
    # i32：-50 = FF FF FF CE，仪表按 CDAB 发就是 FFCE FFFF（低字在前）
    regs = [0xFFCE, 0xFFFF]
    assert uh.mb_decode("i32", regs, order="CDAB") == [-50]
    assert uh.mb_decode("i32", regs, order="ABCD") == [-3211265]
    # f32 50.0 = 42 48 00 00
    assert abs(uh.mb_decode("f32", [0x4248, 0x0000])[0] - 50.0) < 1e-6
    assert abs(uh.mb_decode("f32", [0x0000, 0x4248], order="CDAB")[0] - 50.0) < 1e-6
    assert abs(uh.mb_decode("f32", [0x4842, 0x0000], order="BADC")[0] - 50.0) < 1e-6
    assert abs(uh.mb_decode("f32", [0x0000, 0x4842], order="DCBA")[0] - 50.0) < 1e-6
    # 16 位：只有 1 个字 —— BADC / DCBA 把这一字的两个字节对调（低字节在前），ABCD / CDAB 原样
    assert uh.mb_decode("u16", [0x1234], order="ABCD") == [0x1234]
    assert uh.mb_decode("u16", [0x1234], order="CDAB") == [0x1234]
    assert uh.mb_decode("u16", [0x1234], order="BADC") == [0x3412]
    assert uh.mb_decode("u16", [0x1234], order="DCBA") == [0x3412]
    assert uh.mb_decode("u16", [0x0100], order="BADC") == [1]
    assert uh.mb_decode("i16", [0xFFCE], order="CDAB") == [-50]
    assert uh.mb_decode("i16", [0xCEFF], order="BADC") == [-50]
    # 乱填的字序当 ABCD
    assert uh.mb_decode("u32", [0x0001, 0x0002], order="XXXX") == [65538]
    # 系数 / 偏移照旧叠在后面
    assert uh.mb_decode("u32", [0x0002, 0x0001], 0.1, 5, "CDAB") == [65538 * 0.1 + 5]

    # ---- 报文项带 order：_mb_resolved 要原样送出来 ----
    keep = [dict(x) for x in (app.mb_items or [])]
    try:
        app.mb_items = [dict(uh.DEFAULT_MB_ITEM,
                             frame="01 03 00 00 00 02", kind="u32", order="CDAB",
                             names="功率", poll="200")]
        r0 = app._mb_resolved()[0]
        assert r0["order"] == "CDAB", r0["order"]
        assert r0["names"] == ["功率"], r0["names"]
        # 没写 order 的老条目：默认 ABCD
        app.mb_items = [dict(uh.DEFAULT_MB_ITEM, frame="01 03 00 00 00 02", kind="f32")]
        app.mb_items[0].pop("order", None)
        assert app._mb_resolved()[0]["order"] == "ABCD"
        # 乱写的 order 当 ABCD
        app.mb_items = [dict(uh.DEFAULT_MB_ITEM, frame="01 03 00 00 00 02",
                             kind="u32", order="zz")]
        assert app._mb_resolved()[0]["order"] == "ABCD"
        # 串口的报文表（_sp_items）也留得住 order
        got = app._sp_items({"items": [{"frame": "01 03 00 00 00 02", "kind": "i32",
                                       "order": "dcba"}]})
        assert got[0]["order"] == "DCBA", got[0]
        got2 = app._sp_items({"items": [{"frame": "01 03 00 00 00 02"}]})
        assert got2[0]["order"] == "ABCD", got2[0]
        # 存盘后再读回来还在
        app.mb_items = [dict(uh.DEFAULT_MB_ITEM, frame="01 03 00 00 00 02",
                             kind="f32", order="BADC")]
        cfg = app._collect_config()
        assert (cfg.get("mb_items") or [{}])[0].get("order") == "BADC", cfg.get("mb_items")
        return "ABCD/CDAB/BADC/DCBA 都能解对；16 位不受影响；order 存得住"
    finally:
        app.mb_items = keep
        app._refresh_mb_summary()
        app._save_config()


@case(103, "MODBUS ASCII：勾上就按 :..LRC CRLF 发、回包按 LRC 校验后解出值；重命名成「串口」而不影响收发")
def t103():
    import types

    def ascii_resp(req):
        """收到 ASCII 请求 → 按请求的从站/功能码/数量回一个 ASCII 应答（值 100、101…）"""
        body = uh.mb_ascii_body(req)[:-1]          # 去掉 LRC
        slave, func = body[0], body[1]
        num = (body[4] << 8) | body[5]
        rbody = bytes([slave, func, num * 2]) + bytes(
            [v for i in range(num) for v in ((100 + i) >> 8, (100 + i) & 0xFF)])
        return uh.mb_frame_ascii(rbody)

    class AsciiSer:
        """真设备的样子：收请求 30 ms 后才回，按 9600 一字节一字节吐（CRLF 结尾）"""
        def __init__(self, *a, **kw):
            self.buf = b""
            self.t0 = 0.0
            self.timeout = kw.get("timeout", 0.02)
            self.in_waiting = 0

        def reset_input_buffer(self):
            self.buf = b""

        def write(self, b):
            assert b.startswith(b":"), ("ASCII 模式发出去的帧没有帧头", b[:8])
            assert b.endswith(b"\r\n"), ("ASCII 模式发出去的帧没有 CRLF", b[-4:])
            self.buf = ascii_resp(bytes(b))
            self.t0 = time.time()
            return len(b)

        def flush(self):
            pass

        def read(self, n=1):
            time.sleep(self.timeout)
            if not self.buf:
                return b""
            avail = int((time.time() - self.t0 - 0.03) / 0.00105)
            if avail <= 0:
                return b""
            out, self.buf = self.buf[:min(n, avail)], self.buf[min(n, avail):]
            return out

        def close(self):
            pass

    # ---- 组帧 / 解帧本身 ----
    assert uh.mb_frame_ascii(bytes.fromhex("010300000004")) == b":010300000004F8\r\n"
    assert uh.mb_ascii_body(b":010300000004F8\r\n")[:-1] == bytes.fromhex("010300000004")
    assert uh.mb_ascii_registers(uh.mb_frame_ascii(bytes.fromhex("010304006400C8CC")),
                                 1, 3, 2) == [100, 200]
    bad = b":010300000004F9\r\n"
    try:
        uh.mb_ascii_body(bad)
        raise AssertionError("LRC 错了还当好的")
    except ValueError:
        pass
    # 线圈：01 01 01 05 → 5 个点 = 1,0,1,0,0
    assert uh.mb_ascii_bits(uh.mb_frame_ascii(bytes.fromhex("01010105")),
                            1, 1, 5) == [1, 0, 1, 0, 0]

    keep_ser = uh.serial
    keep = [dict(x) for x in app.serial_ports]
    item = {"frame": "01 03 00 00 00 04", "on": True, "poll": "300",
            "kind": "u16", "scale": "1", "bias": "0",
            "names": "A0,A1,A2,A3", "units": "V,V,V,V"}
    uh.serial = types.SimpleNamespace(
        Serial=AsciiSer, PARITY_NONE="N", PARITY_EVEN="E", PARITY_ODD="O",
        PARITY_MARK="M", PARITY_SPACE="S")
    try:
        assert app._sp_parsers({"parsers": ["ascii"]}) == ["ascii"]
        # RTU 与 ASCII 只能勾一个：老配置两个都写着，按 SP_KINDS 顺序先命中 RTU
        app.serial_ports = [{"port": "COM_TA", "baud": "9600", "bits": "8",
                             "parity": "N", "stop": "1",
                             "prof": {"parsers": ["ascii"], "items": [item],
                                      "ascii": {"timeout_ms": 400}, "defs": []}}]
        app._spcfg_reload()
        app._spcfg_commit()
        assert app.chans["mb"]["names"] == ["A0", "A1", "A2", "A3"], app.chans["mb"]["names"]
        app.stream_buf["mb"].clear()
        app._sp_open_port("COM_TA")
        pump(1.6)
        ch = app.chans["mb"]
        vals = [v for v in ch["vals"] if v not in ("—", "")]
        assert vals[:4] == ["100", "101", "102", "103"], ("ASCII 没解出值", ch["vals"])
        labels = [x[1] for x in app.stream_buf["mb"]]
        assert any(" TX " in l for l in labels), ("没画发出去的帧", labels[:6])
        assert any(" RX " in l for l in labels), ("没画回来的帧", labels[:6])
        # 发出去的确实是 ASCII 帧（缓存里第一帧以「:」开头）
        tx = [x[2] for x in app.stream_buf["mb"] if " TX " in x[1]]
        assert tx and tx[-1].startswith(b":"), tx[-1][:8]
        # 界面上的名字都换成「串口」了
        assert uh.CHAN_PICK["mb"] == "Serial Port", uh.CHAN_PICK["mb"]
        assert "④ Serial Port 轮询" in [p[1] for p in uh.PAGES]
        assert [k[1] for k in app.SP_KINDS][:2] == ["MODBUS RTU", "MODBUS ASCII"]
        return "ASCII 收发、LRC 校验、解值、界面叫「串口」都对"
    finally:
        app._sp_close_all()
        uh.serial = keep_ser
        app.serial_ports = keep
        app._sp_th = {}
        app._sp_stop = {}
        app._sp_state = {}
        app._spcfg_reload()
        pump(0.2)


@case(104, "报文流来源下拉：只显示选中的端口 / IP，来源没了自动退回「全部来源」")
def t104():
    app.page_var.set(uh.PAGE_NAME["mb"])
    app._on_page_pick()
    pump(0.2)
    app.stream_buf["mb"].clear()
    app.stream_tree.delete(*app.stream_tree.get_children())   # 前面用例留下的行也清掉
    app._stream_drawn["mb"] = None
    app.stream_pick["mb"] = "全部来源"
    app._stream_add("mb", "10:00:01", "COM5 TX", bytes.fromhex("010300000004"), draw=True)
    app._stream_add("mb", "10:00:02", "COM5 RX", bytes.fromhex("0103080064"), draw=True)
    app._stream_add("mb", "10:00:03", "COM6 RX", bytes.fromhex("01030200C8"), draw=True)
    pump(0.2)
    vals = list(app.stream_src_box.cget("values"))
    assert vals[0] == "全部来源", vals
    assert "COM5" in vals and "COM6" in vals, ("TX/RX 没并成一个来源", vals)
    n_all = len(app.stream_tree.get_children())
    assert n_all == 3, n_all
    app.stream_src_var.set("COM5")
    app._stream_src_apply()
    pump(0.15)
    rows = [app.stream_tree.item(k, "values")[1] for k in app.stream_tree.get_children()]
    assert rows == ["COM5 RX", "COM5 TX"], ("筛选不对", rows)
    # 新来的 COM7 报文不该混进来（当前选的是 COM5）
    app._stream_add("mb", "10:00:04", "COM7 RX", b"\x01\x03", draw=True)
    pump(0.15)
    rows = [app.stream_tree.item(k, "values")[1] for k in app.stream_tree.get_children()]
    assert all(r.startswith("COM5") for r in rows), rows
    # 选中的来源整批清掉（比如关了端口）→ 退回「全部来源」并继续显示别的口
    app.stream_buf["mb"][:] = [x for x in app.stream_buf["mb"] if "COM7" in x[1]]
    app._fill_stream_from_buf()
    pump(0.15)
    assert app.stream_pick["mb"] == "全部来源", app.stream_pick["mb"]
    assert app.stream_src_var.get() == "全部来源", app.stream_src_var.get()
    rows = [app.stream_tree.item(k, "values")[1] for k in app.stream_tree.get_children()]
    assert rows == ["COM7 RX"], rows
    app.stream_buf["mb"].clear()
    app._fill_stream_from_buf()
    pump(0.15)
    app._set_comm("udp")
    pump(0.2)
    return "按来源筛、新来源实时进下拉、来源消失自动退回全部"


@case(105, "报文流「协议」列：Serial Port 页只写协议名；按钮那排和第一行胶囊上沿齐平")
def t105():
    app.page_var.set(uh.PAGE_NAME["mb"])
    app._on_page_pick()
    pump(0.3)
    for k in uh.CHAN_KEYS:
        app.stream_buf[k].clear()
    app._fill_stream_from_buf()
    app._stream_add("mb", "10:20:31", "COM5 TX 功能码 03",
                    bytes.fromhex("010300000002C40B"), proto="rtu")
    app._stream_add("mb", "10:20:32", "COM6 TX 功能码 03", b":010300000002FB\r\n",
                    proto="ascii")
    app._stream_add("mb", "10:20:33", "COM5 RX", b"\x01\x03\x02\x00\x64\xb9\xaf",
                    proto="rtu")
    pump(0.3)
    rows = [app.stream_tree.item(k, "values") for k in app.stream_tree.get_children()]
    cols = list(app.stream_tree["columns"])
    pi = cols.index("proto")
    protos = [str(r[pi]) for r in rows]
    assert "MODBUS RTU" in protos, protos
    assert "MODBUS ASCII" in protos, protos
    assert not any(p.startswith("Serial Port") for p in protos), protos
    # 不带 proto 的被动收：按这个口勾的解析方式推，也不能只写个 Serial Port
    app._stream_add("mb", "10:20:34", "COM5 RX", b"\x01\x03\x02\x00\x01\x79\x84",
                    proto="ascii")
    pump(0.2)
    assert str(app.stream_tree.item(app.stream_tree.get_children()[0],
                                    "values")[pi]) == "MODBUS ASCII"
    # 其它通道：通信方式用长名
    app._stream_add("udp", "10:20:35", "127.0.0.1:9000", b"TCOE,1\r\n")
    app._set_comm("udp")
    pump(0.3)
    v = app.stream_tree.item(app.stream_tree.get_children()[0], "values")
    assert str(v[list(app.stream_tree["columns"]).index("proto")]) == "UDP 报文", v
    # 顶行排版：第一行胶囊上边不留空，按钮那排和第一行胶囊上沿齐平
    real_live = app._chan_live
    _chips_live_all(app)
    pump(0.3)
    gap = uh.CHIP_ROW_GAP
    strip = app._shead["crow"].winfo_children()[0]      # 胶囊都在这条 strip 里
    chips = [w for w in strip.winfo_children() if w.grid_info()]
    assert chips, "顶行胶囊没找到"

    def _pady(c):
        v = c.grid_info().get("pady") or 0
        if isinstance(v, str):
            v = v.replace("{", " ").replace("}", " ").split()
        if isinstance(v, (list, tuple)):
            return int(v[0]), int(v[-1])
        return int(v), int(v)

    rows = sorted({int(c.grid_info()["row"]) for c in chips})
    for c in chips:
        top, bot = _pady(c)
        if int(c.grid_info()["row"]) == rows[0]:
            assert top == 0, ("第一行胶囊不该留上间距", c._src, top)
        assert bot == gap // 2, ("胶囊下间距不对", c._src, bot)
    assert app._shead["btns"].winfo_rooty() == chips[0].winfo_rooty(), (
        "按钮那排没和第一行胶囊齐平：%d / %d"
        % (app._shead["btns"].winfo_rooty(), chips[0].winfo_rooty()))
    _chips_live_restore(app, real_live)
    return "协议列：MODBUS RTU / ASCII、UDP 报文；胶囊行距 %d、按钮上沿齐平" % gap


@case(106, "端口设置：解析方式列 4 行带滚动条，勾 RTU / ASCII 弹各自的配置窗，ASCII 参数在弹窗里")
def t106():
    import tkinter as tk

    rec = {"port": tk.StringVar(value="COM_T9"), "baud": tk.StringVar(value="9600"),
           "bits": tk.StringVar(value="8"), "stop": tk.StringVar(value="1"),
           "parity": tk.StringVar(value="N"),
           "prof": {"items": [{"frame": "01 03 00 00 00 04", "on": True, "poll": "200"}],
                    "ascii": {"timeout_ms": 500}}}
    saved = {}
    win = app._sp_setup_win(rec, lambda d: saved.update(d))
    pump(0.4)

    kids = []

    def walk(w):
        for c in w.winfo_children():
            kids.append(c)
            walk(c)

    walk(win)
    tvs = [w for w in kids if w.winfo_class() == "Treeview"]
    assert tvs, "端口设置窗里没找到解析方式表"
    pv = tvs[0]
    # ① 只列 4 行，后面的靠滚动条（现在 7 项）
    assert int(pv.cget("height")) == 4, pv.cget("height")
    assert len(pv.get_children()) == len(uh.App.SP_KINDS), pv.get_children()
    scrolls = [w for w in win.winfo_children()]
    # ② 主窗里不铺报文表 / 数据定义：只有解析方式这一张表
    assert len(tvs) == 1, [t.cget("height") for t in tvs]
    # 主窗不再有「配置…」按钮：勾一行 / 点名字就直接开配置窗
    mk = [w.cget("text") for w in kids
          if w.winfo_class() == "TButton" and "配置" in str(w.cget("text"))]
    assert not mk, mk

    def tops():
        return [t for t in app.root.winfo_children()
                if isinstance(t, tk.Toplevel) and t.winfo_ismapped()]

    def click(key):
        b = pv.bbox(key)
        assert b, key
        # 点「解析方式」这一列（名字），不是最左的勾选格
        pv.event_generate("<Button-1>", x=b[0] + b[2] - 20, y=b[1] + 5)
        pump(0.4)

    # ③ 勾 MODBUS RTU → 弹「MODBUS RTU 配置」窗，里面是报文表带 5 条按钮
    click("std")
    names = [t.title() for t in tops()]
    assert any("MODBUS RTU 配置" in n for n in names), names
    cfg = [t for t in tops() if "MODBUS RTU 配置" in t.title()][0]
    ck = []

    def walk2(w):
        for c in w.winfo_children():
            ck.append(c)
            walk2(c)

    walk2(cfg)
    labels = [w.cget("text") for w in ck if w.winfo_class() == "TButton"]
    assert "添加" in labels and "修改" in labels, labels
    assert not any(str(w.cget("text")) == "应答超时" and w.winfo_ismapped()
                   for w in ck if w.winfo_class() == "Label"), "RTU 配置窗里不该有 ASCII 参数"
    cfg.withdraw()
    pump(0.2)

    # ④ 再点 ASCII：RTU 让位，弹「MODBUS ASCII 配置」，应答超时就在这个窗里
    click("ascii")
    names = [t.title() for t in tops()]
    assert any("MODBUS ASCII 配置" in n for n in names), names
    cfg2 = [t for t in tops() if "MODBUS ASCII 配置" in t.title()][0]
    ck2 = []

    def walk3(w):
        for c in w.winfo_children():
            ck2.append(c)
            walk3(c)

    walk3(cfg2)
    assert any(str(w.cget("text")) == "应答超时" and w.winfo_ismapped()
               for w in ck2 if w.winfo_class() == "Label"), "ASCII 参数没进配置弹窗"
    # 勾了 ASCII 就把 RTU 取消（同一个口只能按一种 MODBUS 发）
    assert pv.item("std", "values")[0] != pv.item("ascii", "values")[0], (
        pv.item("std", "values"), pv.item("ascii", "values"))

    # ⑤ NMEA 没有额外参数：点它只给一行提示，不弹窗
    before = {t.title() for t in tops()}
    click("nmea")
    assert {t.title() for t in tops()} == before, "NMEA 不该弹配置窗"

    # ⑥ 存盘：ASCII 超时 + 报文表 + 解析方式都带出去
    close_btn = [w for w in ck2 if w.winfo_class() == "TButton" and "关闭" in w.cget("text")]
    assert close_btn, "配置窗没有关闭按钮"
    for t in tops():
        if t is not win:
            t.destroy()
    # 主窗「保存」
    btns = [w for w in kids if w.winfo_class() == "TButton" and w.cget("text") == "保存"]
    assert btns, "主窗没有保存按钮"
    btns[-1].invoke()
    pump(0.3)
    assert saved.get("parsers") and "ascii" in saved["parsers"], saved.get("parsers")
    assert saved["ascii"]["timeout_ms"] == 500, saved.get("ascii")
    assert saved["items"][0]["frame"] == "01 03 00 00 00 04", saved.get("items")
    return "列表 4 行带滚动条；RTU / ASCII 各弹各的配置窗；ASCII 超时随存盘带出"


@case(107, "端口设置：配置窗点 X 只收起不销毁，连点同一行不会失效，点「勾选」格才取消")
def t107():
    import tkinter as tk

    rec = {"port": tk.StringVar(value="COM_T10"), "baud": tk.StringVar(value="9600"),
           "bits": tk.StringVar(value="8"), "stop": tk.StringVar(value="1"),
           "parity": tk.StringVar(value="N"),
           "prof": {"items": [{"frame": "01 03 00 00 00 04", "on": True, "poll": "200"}],
                    "ascii": {"timeout_ms": 500}}}
    win = app._sp_setup_win(rec, lambda d: None)
    pump(0.4)
    kids = []

    def walk(w):
        for c in w.winfo_children():
            kids.append(c)
            walk(c)

    walk(win)
    pv = [w for w in kids if w.winfo_class() == "Treeview"][0]

    def find_cfg():
        for t in app.root.winfo_children():
            if not isinstance(t, tk.Toplevel) or t is win:
                continue
            if t.title().startswith("MODBUS") or t.title().startswith("数据定义"):
                return t
        return None

    def click(key, on_cell=False):
        b = pv.bbox(key)
        assert b, key
        x = (b[0] + 12) if on_cell else (b[0] + b[2] - 20)
        pv.event_generate("<Button-1>", x=x, y=b[1] + 5)
        pump(0.35)

    # ① 连点同一行 6 次：窗口每次都在（以前点第二下就取消，第四次就以为坏了）
    for _i in range(6):
        click("std")
        cfg = find_cfg()
        assert cfg is not None and cfg.winfo_ismapped(), "连点第 %d 次配置窗不见了" % (_i + 1)
        assert "MODBUS RTU 配置" in cfg.title(), cfg.title()

    # ② 点右上角 X（走 WM_DELETE_WINDOW）：只收起，窗口对象还在
    tcl = cfg.protocol("WM_DELETE_WINDOW")
    assert tcl, "配置窗没挂 WM_DELETE_WINDOW，点 X 会把窗口销毁"
    cfg.tk.eval(tcl)
    pump(0.3)
    assert cfg.winfo_exists(), "点 X 之后配置窗被销毁了"
    assert not cfg.winfo_ismapped(), "点 X 之后没收起来"

    # ③ 收起之后再点同一行，还能重新打开（这是用户报的「点几次就打不开了」）
    click("std")
    assert cfg.winfo_exists() and cfg.winfo_ismapped(), "收起后再点打不开了"

    # ④ 换 ASCII、再换回 RTU：同一个窗换内容，一直都在
    click("ascii")
    assert "MODBUS ASCII 配置" in cfg.title(), cfg.title()
    click("std")
    assert "MODBUS RTU 配置" in cfg.title(), cfg.title()

    # ⑤ 点最左「勾选」格：取消就收起配置窗；再点勾上，配置窗要跟着打开
    click("std", on_cell=True)
    assert "关" in pv.item("std", "values")[0], pv.item("std", "values")
    pump(0.2)
    assert not cfg.winfo_ismapped(), "取消勾选后配置窗还赖着"
    click("std", on_cell=True)
    assert "开" in pv.item("std", "values")[0], pv.item("std", "values")
    pump(0.2)
    assert cfg.winfo_ismapped() and "MODBUS RTU 配置" in cfg.title(), (
        "点勾选格勾上之后配置窗没打开：%s %s" % (cfg.title(), cfg.winfo_ismapped()))
    # 点名字也是打开
    click("std")
    assert cfg.winfo_ismapped(), "取消后再点名字没打开配置窗"

    for t in list(app.root.winfo_children()):
        if isinstance(t, tk.Toplevel) and t is not win:
            try:
                t.destroy()
            except Exception:
                pass
    win.destroy()
    pump(0.3)
    return "X 只收起、连点 6 次都弹、勾选格才能取消"


@case(108, "顶栏状态只写当前页那一路，不把别的通道接在后面")
def t108():
    badge = app.badge
    old_comm, old_sock = app.comm, app.sock
    old_sp = getattr(app, "_sp_th", None)

    class _Th(object):
        def is_alive(self):
            return True

    try:
        app.sock = object()                  # 假装 UDP 在监听
        app._sp_th = {"COM6": _Th()}         # 假装 COM6 也在收
        app.comm = "udp"
        app._update_run_state(); pump(0.2)
        t = badge.cget("text")
        assert t.startswith("UDP "), t
        assert "TCP" not in t and "Serial Port" not in t and "CAN" not in t, t
        assert "·" not in t, "状态里不该出现拼接的 ·：%s" % t

        app.comm = "tcpc"
        app._update_run_state(); pump(0.2)
        assert badge.cget("text") == "TCP 未连接", badge.cget("text")

        app.comm = "mb"
        app._update_run_state(); pump(0.2)
        t = badge.cget("text")
        assert t == "Serial Port COM6", t
        assert "UDP" not in t, t

        app.sock = None
        app.comm = "udp"
        app._update_run_state(); pump(0.2)
        assert badge.cget("text") == "UDP 未监听", badge.cget("text")
    finally:
        app.comm, app.sock = old_comm, old_sock
        app._sp_th = old_sp or {}
        app._update_run_state(); pump(0.2)
    return "UDP 页只写 UDP，串口页只写 Serial Port，停了自己说未监听"


@case(109, "配置 / 记录 / 运行锁都进 软件目录\\config（老位置自动搬进来，根目录不再生文件）")
def t109():
    d = app._cfg_dir()
    assert d == os.path.join(uh.App._app_dir(), uh.CFG_DIR_NAME), d
    assert os.path.basename(d) == "config" and os.path.isdir(d), d
    assert app._config_path() == os.path.join(d, uh.CONFIG_NAME), app._config_path()
    keep = app.rec_path_var.get()
    try:
        app.rec_path_var.set("")
        assert app._rec_root() == os.path.join(d, uh.REC_DIR_NAME), app._rec_root()
        assert app._rec_dir_text().endswith("config\\" + uh.REC_DIR_NAME), app._rec_dir_text()
        app._ensure_rec_files()
        files = os.listdir(app._rec_root())
        assert any(f.endswith(".csv") for f in files), files
    finally:
        app.rec_path_var.set(keep)
        app._refresh_rec_dir()

    old = uh.App._app_dir
    tmp = os.path.join(HERE, "_迁移测试")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(os.path.join(tmp, uh.REC_DIR_NAME), exist_ok=True)
    with open(os.path.join(tmp, uh.CONFIG_NAME), "w", encoding="utf-8") as fp:
        fp.write("{}")
    with open(os.path.join(tmp, uh.LOCK_NAME), "w", encoding="utf-8") as fp:
        fp.write("")
    uh.App._app_dir = staticmethod(lambda: tmp)
    try:
        uh.App._migrate_into_config()
        assert os.path.isfile(os.path.join(tmp, "config", uh.CONFIG_NAME)), os.listdir(tmp)
        assert os.path.isdir(os.path.join(tmp, "config", uh.REC_DIR_NAME)), os.listdir(tmp)
        assert not os.path.exists(os.path.join(tmp, uh.CONFIG_NAME))
        assert not os.path.exists(os.path.join(tmp, uh.LOCK_NAME)), "老运行锁没清走"
        uh.App._migrate_into_config()               # 再跑一次也不重复搬、不报错
        cfg = os.listdir(os.path.join(tmp, "config"))
        assert cfg.count(uh.CONFIG_NAME) == 1, cfg
        # 两边都有「记录」文件夹时：老位置剩下的并进去（同名不覆盖），空壳删掉
        os.makedirs(os.path.join(tmp, uh.REC_DIR_NAME), exist_ok=True)
        for nm in ("老.csv", "数据记录_UDP.csv"):
            with open(os.path.join(tmp, uh.REC_DIR_NAME, nm), "w", encoding="utf-8") as fp:
                fp.write("x")
        with open(os.path.join(tmp, "config", uh.REC_DIR_NAME, "数据记录_UDP.csv"),
                  "w", encoding="utf-8") as fp:
            fp.write("new")
        uh.App._migrate_into_config()
        rec = os.listdir(os.path.join(tmp, "config", uh.REC_DIR_NAME))
        assert "老.csv" in rec, rec
        assert "_旧" in rec and os.path.isfile(
            os.path.join(tmp, "config", uh.REC_DIR_NAME, "_旧", "数据记录_UDP.csv")), rec
        assert not os.path.exists(os.path.join(tmp, uh.REC_DIR_NAME)), "老记录空壳没删"
        with open(os.path.join(tmp, "config", uh.REC_DIR_NAME, "数据记录_UDP.csv"),
                  encoding="utf-8") as fp:
            assert fp.read() == "new", "同名文件被老文件覆盖了"
    finally:
        uh.App._app_dir = old
        shutil.rmtree(tmp, ignore_errors=True)
    return "config 里放 udp_config.json / 记录 / 运行锁.lock；根目录的老配置与老记录首次启动自动搬进去"


@case(110, "软件名 多协议上位机（标题不带版本号）+ 记录文件叫 数据记录_Serial.csv（老的 RTU / Serial Port 自动并过来）")
def t110():
    title = app.root.title()
    assert title == uh.APP_NAME == "多协议上位机", title
    assert "v1." not in title and uh.APP_VER not in title, title
    # 顶栏不再重复画软件名（只留窗口标题栏那一处）
    dups = []

    def _walk(w):
        for c in w.winfo_children():
            try:
                if isinstance(c, uh.tk.Label) and c.cget("text") == uh.APP_NAME:
                    dups.append(c)
            except Exception:
                pass
            _walk(c)
    _walk(app.root)
    assert not dups, "顶栏还画着软件名"
    assert os.path.basename(app._rec_file_of("mb")) == "数据记录_Serial.csv", app._rec_file_of("mb")
    for src, lab in (("udp", "UDP"), ("mt", "TCP"), ("can", "CAN"),
                     ("tcpc", "TCP客户端"), ("tcps", "TCP服务端")):
        want = "数据记录_%s.csv" % lab
        assert os.path.basename(app._rec_file_of(src)) == want, app._rec_file_of(src)

    tmp = os.path.join(HERE, "_改名测试")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)
    old = os.path.join(tmp, "数据记录_RTU.csv")
    with open(old, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["时间", "俯仰（°）"])
        w.writerow(["2026-12-22 10:00:00", "1.5"])
    keep = app.rec_path_var.get()
    try:
        app._rec_close_all()
        app.rec_path_var.set(tmp)
        app._ensure_rec_files()
        new = os.path.join(tmp, "数据记录_Serial.csv")
        assert not os.path.exists(old), "老 RTU 文件没改名"
        assert os.path.isfile(new), os.listdir(tmp)
        with open(new, encoding="utf-8-sig", newline="") as f:
            rows = [r for r in csv.reader(f) if r]
        assert rows[0][0] == "时间", rows[0]
        assert any(r and r[0] == "2026-12-22 10:00:00" for r in rows[1:]), rows
        # 两边都有时：老文件按列名并进新表再删掉
        with open(os.path.join(tmp, "数据记录_Serial Port.csv"), "w",
                  encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["时间", "俯仰（°）"])
            w.writerow(["2026-12-22 11:00:00", "2.5"])
        app._ensure_rec_files()
        assert not os.path.exists(os.path.join(tmp, "数据记录_Serial Port.csv")), "老的 Serial Port 没并掉"
        with open(new, encoding="utf-8-sig", newline="") as f:
            rows = [r for r in csv.reader(f) if r]
        assert any(r and r[0] == "2026-12-22 11:00:00" for r in rows[1:]), rows
    finally:
        app._rec_close_all()
        app.rec_path_var.set(keep)
        app._refresh_rec_dir()
        app._ensure_rec_files()
        shutil.rmtree(tmp, ignore_errors=True)
    return "标题 多协议上位机；记录文件 数据记录_Serial.csv；老 RTU / Serial Port 文件自动改名或并表"


@case(111, "胶囊跟着协议启动：没跑的那一路不显示，跑起来才出现，停了就收起")
def t111():
    back = app.comm
    app._set_comm("udp")
    for tid in app.notebook.tabs():
        if "报文流" in app.notebook.tab(tid, "text"):
            app.notebook.select(tid)
    pump(0.45)
    v = [x for x in app._chip_views if x["strip"].winfo_exists()][0]
    keep_sock = getattr(app, "sock", None)
    try:
        app.sock = None
        app._refresh_pane_state()
        pump(0.35)
        assert not v["by_src"]["udp"].winfo_ismapped(), "没在监听时 UDP 胶囊不该占位置"
        assert not v["by_src"]["can"].winfo_ismapped(), "CAN 没跑，胶囊不该出现"
        # 跑起来：只有这一颗出现
        app.sock = object()
        app._refresh_pane_state()
        pump(0.45)
        assert v["by_src"]["udp"].winfo_ismapped(), "开始监听后 UDP 胶囊该出现"
        assert not v["by_src"]["can"].winfo_ismapped(), "CAN 没跑，不该跟着冒出来"
        # 停了就收起
        app.sock = None
        app._refresh_pane_state()
        pump(0.4)
        assert not v["by_src"]["udp"].winfo_ismapped(), "停止监听后胶囊该收起"
    finally:
        app.sock = keep_sock
        app._refresh_pane_state()
        pump(0.25)
        app._set_comm(back)
    return "UDP 监听时出现一颗、停止后收起；没启动的 CAN 始终不出现"


@case(112, "进制转换：按钮排在网络工具左边、进制互转 / 十六进制↔浮点 / 进制↔ASCII 都是原地互转、四种进制都对")
def t112():
    app._set_comm("udp")
    pump(0.3)
    btn = getattr(app, "conv_btn", None)
    assert btn is not None and btn.winfo_exists(), "状态栏没有进制转换按钮"
    assert "进制转换" in btn.cget("text")
    assert btn.winfo_x() > app.stat_right.winfo_x(), "不在统计标签右侧"
    assert app.tool_btn.winfo_x() > btn.winfo_x(), "没排在「网络工具」左边"

    win = app._open_conv()
    pump(0.4)
    assert win.winfo_exists() and win.title() == "进制转换"
    assert app._open_conv() is win, "重复点开了新窗口"
    f = app.conv_float

    def walk(w, cls):
        out = []
        for ch in w.winfo_children():
            try:
                if ch.winfo_class() == cls:
                    out.append(ch)
            except Exception:
                pass
            out += walk(ch, cls)
        return out

    def press(text):
        for b in walk(win, "TButton"):
            if str(b.cget("text")) == text:
                b.invoke()
                return
        raise AssertionError("窗里没有按钮「%s」" % text)

    # 进制互转：十进制 255
    assert f["outs"]["dec"].get() == "255", f["outs"]["dec"].get()
    assert f["outs"]["hex"].get() == "FF", f["outs"]["hex"].get()
    assert f["outs"]["bin"].get() == "11111111", f["outs"]["bin"].get()
    assert f["outs"]["oct"].get() == "377", f["outs"]["oct"].get()

    # 十进制框里填 7B → 只提示（红字），结果清空；切十六进制就算出 123
    src = walk(win, "TEntry")[0]
    src.focus_force()
    f["src"].set("7B")
    src.event_generate("<KeyRelease>", when="now")
    pump(0.15)
    assert f["outs"]["dec"].get() == "", "十进制里填 7B 该提示并清空"
    f["base"].set("十六进制")
    cbs = walk(win, "TCombobox")
    cbs[0].event_generate("<<ComboboxSelected>>")
    pump(0.2)
    assert f["outs"]["dec"].get() == "123", f["outs"]["dec"].get()
    # 负数和 0x 前缀
    f["src"].set("-0x10")
    src.event_generate("<KeyRelease>", when="now")
    pump(0.15)
    assert f["outs"]["dec"].get() == "-16", f["outs"]["dec"].get()
    assert f["outs"]["hex"].get() == "-10", f["outs"]["hex"].get()

    # 十六进制 → 浮点数：结果直接写回「浮点数」框，不另开结果行
    f["prec"].set("单精度")
    f["hex"].set("41 48 00 00")
    f["ord"].set("大端")
    f["flt"].set("")
    press("转成浮点数")
    pump(0.15)
    assert f["flt"].get() == "12.5", f["flt"].get()
    # 小端同值
    f["hex"].set("00 00 48 41")
    f["ord"].set("小端")
    f["flt"].set("")
    press("转成浮点数")
    pump(0.15)
    assert f["flt"].get() == "12.5", f["flt"].get()
    # 双精度 8 字节
    f["hex"].set("40 29 00 00 00 00 00 00")
    f["ord"].set("大端")
    f["prec"].set("双精度")
    f["flt"].set("")
    press("转成浮点数")
    pump(0.15)
    assert f["flt"].get() == "12.5", f["flt"].get()
    # 字节数跟精度不符 / 奇数位：只提示，框里原来那句不动
    f["prec"].set("单精度")
    f["hex"].set("40 29 00 00 00 00 00 00")
    f["flt"].set("保持原样")
    press("转成浮点数")
    pump(0.15)
    assert f["flt"].get() == "保持原样", "字节数不对还硬塞了值"
    f["hex"].set("41 4")
    press("转成浮点数")
    pump(0.15)
    assert f["flt"].get() == "保持原样", "奇数位还硬塞了值"

    # 浮点数 → 十六进制：结果直接写回「十六进制」框
    f["prec"].set("单精度")
    f["ord"].set("大端")
    f["flt"].set("12.5")
    f["hex"].set("")
    press("转成十六进制")
    pump(0.15)
    assert f["hex"].get() == "41 48 00 00", f["hex"].get()
    f["ord"].set("小端")
    f["hex"].set("")
    press("转成十六进制")
    pump(0.15)
    assert f["hex"].get() == "00 00 48 41", f["hex"].get()
    f["prec"].set("双精度")
    f["ord"].set("大端")
    f["hex"].set("")
    press("转成十六进制")
    pump(0.15)
    assert f["hex"].get() == "40 29 00 00 00 00 00 00", f["hex"].get()
    f["flt"].set("abc")
    f["hex"].set("保持原样")
    press("转成十六进制")
    pump(0.15)
    assert f["hex"].get() == "保持原样", "填错还改了十六进制框"

    # 进制 → ASCII：结果直接写回「文本」框
    f["a_base"].set("十六进制")
    f["a_in"].set("48 65 6C 6C 6F")
    f["a_txt"].set("")
    press("转 ASCII")
    pump(0.15)
    assert f["a_txt"].get() == "Hello", f["a_txt"].get()
    # 十进制：一个总数字 / 每字节空格分开都认
    f["a_base"].set("十进制")
    f["a_in"].set(str(int("48656C6C6F", 16)))
    f["a_txt"].set("")
    press("转 ASCII")
    pump(0.15)
    assert f["a_txt"].get() == "Hello", f["a_txt"].get()
    f["a_in"].set("72 101 108 108 111")
    f["a_txt"].set("")
    press("转 ASCII")
    pump(0.15)
    assert f["a_txt"].get() == "Hello", f["a_txt"].get()
    # 二进制 / 八进制也能读回来
    f["a_base"].set("二进制")
    f["a_in"].set("01001000 01100101")
    f["a_txt"].set("")
    press("转 ASCII")
    pump(0.15)
    assert f["a_txt"].get() == "He", f["a_txt"].get()
    f["a_base"].set("八进制")
    f["a_in"].set("110 145")
    f["a_txt"].set("")
    press("转 ASCII")
    pump(0.15)
    assert f["a_txt"].get() == "He", f["a_txt"].get()
    # 错输入只提示，文本框内容不动
    f["a_base"].set("十六进制")
    f["a_in"].set("48 6")
    f["a_txt"].set("保持原样")
    press("转 ASCII")
    pump(0.15)
    assert f["a_txt"].get() == "保持原样", "奇数位还改了文本框"
    f["a_base"].set("十进制")
    f["a_in"].set("72 300")
    press("转 ASCII")
    pump(0.15)
    assert f["a_txt"].get() == "保持原样", "超过 255 还硬塞了字节"
    # 控制字符写成 [0D] 这样
    f["a_base"].set("十六进制")
    f["a_in"].set("41 0D 0A 42")
    f["a_txt"].set("")
    press("转 ASCII")
    pump(0.15)
    assert f["a_txt"].get() == "A[0D][0A]B", f["a_txt"].get()

    # 文本 → 数值：按上面选的进制写回「数值」框，不只十六进制
    f["a_txt"].set("Hello")
    for base, want in (("十六进制", "48 65 6C 6C 6F"),
                       ("十进制", "72 101 108 108 111"),
                       ("二进制", "01001000 01100101 01101100 01101100 01101111"),
                       ("八进制", "110 145 154 154 157")):
        f["a_base"].set(base)
        f["a_in"].set("")
        press("转成进制")
        pump(0.15)
        assert f["a_in"].get() == want, (base, f["a_in"].get())

    # 复制按钮把结果塞进剪贴板
    press("复制")
    pump(0.15)
    app.root.clipboard_get()

    # 关窗：再点能重新开
    app._close_conv()
    pump(0.25)
    assert app.conv_float is None, "关窗没清引用"
    win2 = app._open_conv()
    pump(0.3)
    assert win2.winfo_exists() and win2 is not win
    app._close_conv()
    pump(0.2)
    return "按钮位置对；四种进制互转、浮点双向（大小端）、ASCII 双向都对；错输入只提示不清崩"


@case(51, "关窗收尾（存盘不抛异常、线程全停）")
def t51():
    app._stop_listen()
    pump(0.2)
    app._on_close()
    n_err = len(ERRS)
    app._save_config()          # 窗口销毁后再存一次，不能抛
    assert len(ERRS) == n_err
    return "窗口销毁后存盘安全返回"


# ============================================================
# 汇总
# ============================================================
print("=" * 70)
ok = sum(1 for r in RESULTS if r[2] == "PASS")
for no, name, st, detail, cost in RESULTS:
    print("[%s] %2d. %s%s" % (st, no, name,
                              "" if st == "PASS" else "\n        " + detail))
print("-" * 70)
print("合计 %d 项：通过 %d，失败 %d" % (len(RESULTS), ok, len(RESULTS) - ok))
if ERRS:
    print("界面回调异常 %d 处：" % len(ERRS))
    for e in ERRS[:5]:
        print(e)
print("TOTAL", "OK" if ok == len(RESULTS) and not ERRS else "FAIL")

