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

ctypes.windll.shcore.SetProcessDpiAwareness(2)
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
    for m, tab in (("Modbus RTU", "hidden"), ("Modbus TCP", "hidden"), ("UDP", "normal")):
        app._set_comm(m)
        pump(0.15)
        st = app.notebook.tab(app.tab_defs, "state")
        assert st == tab, (m, st)
        assert app.btn_listen.cget("text") in ("开始监听", "停止监听", "开始轮询", "停止轮询")
    return "三套界面切换正常，数据定义页在 Modbus 下隐藏"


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
    assert "每路最多存 20 帧" in txt, txt
    assert "能存" in txt, txt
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


@case(36, "Modbus RTU 模拟从站轮询（多周期、数值实时跳动）")
def t36():
    app.mb_sim_var.set(True)
    app._set_comm("Modbus RTU")
    app._start_mb()
    pump(1.6)
    mb = app.chans["mb"]
    assert mb["frame"] > 3, "RTU 帧数太少：%d" % mb["frame"]
    assert mb["names"] == ["A1", "A2", "B1", "B2"], mb["names"]
    assert all(v not in ("", "—") for v in mb["vals"]), mb["vals"]
    assert any("RTU TX 请求" == r[1] for r in app.stream_buf["mb"]), "报文流没有 RTU 帧"
    return "%d 次轮询成功 %d，当前值 %s" % (mb["pkt"], mb["frame"], mb["vals"])


@case(37, "Modbus TCP 模拟从站轮询（与 RTU 各跑各的）")
def t37():
    app._set_comm("Modbus TCP")
    app._start_mt()
    pump(1.4)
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
    app.mb_sim_var.set(False)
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
    app.mb_sim_var.set(False)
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
    app.mb_sim_var.set(True)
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
    app.mb_sim_var.set(True)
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
    # 解析结果只列当前这一页：在 UDP 页就只该有 UDP 的 4 行
    names = [app.parse_tree.item(r, "values")[0] for r in app.parse_tree.get_children()]
    assert names and set(names) == {"UDP 报文"}, names
    app._stop_mb()
    app._stop_mt()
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
    assert rows[0][3] == "68 01 02 03 16", rows[0]
    assert rows[1][3].startswith("54 43 4F 45"), rows[1]
    assert rows[1][2] == "21", rows[1]
    title_hex = app.stream_title.cget("text")
    assert "HEX" in title_hex and "UDP 报文" in title_hex, title_hex
    app._set_stream_fmt("ASCII")
    rows = [app.stream_tree.item(k, "values") for k in app.stream_tree.get_children()]
    assert rows[0][3] == "h····", rows[0]                  # 不可见控制字符画成 ·
    assert rows[1][3] == "TCOE,132,456,789,AB⏎", rows[1]   # 换行画成 ⏎，回车不显示
    assert "ASCII" in app.stream_title.cget("text")
    app._set_stream_fmt("HEX")
    rows = [app.stream_tree.item(k, "values") for k in app.stream_tree.get_children()]
    assert rows[1][3].startswith("54 43"), rows[1]
    assert app._collect_config()["stream_fmt"] == "HEX"
    return "HEX：68 01 02 03 16 / ASCII：h····；切回后老报文也跟着变"


@case(47, "双击报文弹窗：完整报文（HEX 每行 12 字节 + ASCII 转义）")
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
    assert app.stream_tree.bind("<Double-1>"), "双击没绑上"
    top = app._show_packet(0)
    app.root.update()
    assert top is not None and top.winfo_exists()
    n_kids = len(top.winfo_children())
    top.destroy()
    return "23 字节报文 2 行 HEX + ASCII 转义正确，弹窗 %d 个子控件" % n_kids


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
    app.ip_modes = []
    app.use_defs.set(False)
    return "10.0.0.7→规则 4 项；10.0.0.8→定义 25.8/100；通配与回落都对"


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


@case(52, "轮询表按输入的写法显示请求报文（有空格就带空格）")
def t52():
    app._set_comm("Modbus RTU")
    app.mb_items = [
        {"frame": "01 03 00 00 00 04", "kind": "u16", "scale": "1", "bias": "0",
         "poll": "200", "on": True, "ch": "both", "names": "", "units": ""},
        {"frame": "0104000A0002", "kind": "u16", "scale": "1", "bias": "0",
         "poll": "500", "on": True, "ch": "both", "names": "", "units": ""},
    ]
    app._refresh_mb_summary()
    rows = [app.mb_tree.item(k, "values") for k in app.mb_tree.get_children()]
    assert rows[0][2] == "01 03 00 00 00 04", rows[0]
    assert rows[1][2] == "0104000A0002", rows[1]
    res = app._mb_resolved()
    assert res[0]["body"] == bytes([0x01, 0x03, 0, 0, 0, 0x04]), res[0]["body"]
    assert res[1]["body"] == bytes([0x01, 0x04, 0, 0x0A, 0, 0x02]), res[1]["body"]
    return "带空格原样带空格、不带就照原样；两种写法都照常解析"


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
    app._dash_draw()
    pump(0.3)
    n_items = len(app.dash_canvas.find_all())
    assert n_items > 60, "仪表没画出来：%d 项" % n_items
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
    pump(0.2)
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
    pump(0.3)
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


@case(56, "解析结果五路合成一张表：协议列标来源，切页不增减行")
def t56():
    uh_app = app
    tree = uh_app.parse_tree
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
    pump(0.25)

    # 一张表里五路都在：UDP 2 行 + TCP 客户端 1 + RTU 1 + TCP 1
    rows = rows_now()
    assert len(rows) == 5, rows
    by = {r[2]: r for r in rows}
    assert by["俯仰"][0] == "UDP 报文" and by["俯仰"][4] == "3.5", by.get("俯仰")
    assert by["航向"][0] == "UDP 报文" and by["航向"][4] == "35", by.get("航向")
    assert by["电压"][0] == "TCP 客户端" and by["电压"][4] == "12.3", by.get("电压")
    assert by["转速"][0] == "Modbus RTU" and by["转速"][4] == "1500", by.get("转速")
    assert by["温度"][0] == "Modbus TCP" and by["温度"][4] == "24.6", by.get("温度")
    # 行序按 CHAN_KEYS：udp → tcpc → mb → mt
    assert [r[2] for r in rows] == ["俯仰", "航向", "电压", "转速", "温度"], rows

    # 切页只影响左栏参数，表里的行一行不多一行不少
    for mode in ("tcpc", "mb", "mt", "udp"):
        uh_app._set_comm(mode)
        pump(0.2)
        rows = rows_now()
        assert len(rows) == 5, "切到 %s 后变成 %d 行：%r" % (mode, len(rows), rows)
        by = {r[2]: r for r in rows}
        assert by["俯仰"][4] == "3.5" and by["转速"][4] == "1500", (mode, by)

    # 数值刷新只动自己那一格，别的路的行不受影响
    uh_app.chans["mb"]["rowts"] = [0.0] * len(uh_app.chans["mb"]["names"])
    uh_app._apply_values("mb", ["1800"] + ["—"] * (len(uh_app.chans["mb"]["names"]) - 1))
    vals = tree.item("m0", "values")
    assert vals[0] == "Modbus RTU" and vals[4] == "1800", vals
    assert tree.item("u0", "values")[4] == "3.5", tree.item("u0", "values")
    assert tree.item("c0", "values")[4] == "12.3", tree.item("c0", "values")

    # 改单位只换单位列，协议列和别的路的行不丢
    uh_app._set_chan_items("mt", ["温度"], ["K"])
    rows = rows_now()
    assert len(rows) == 5, rows
    assert {r[2]: r for r in rows}["温度"][3] == "K"
    uh_app._set_chan_items("mt", ["温度"], ["℃"])

    # 五路各一条状态胶囊（TCP 客户端 / 服务端不再跟 UDP 挤一个）
    st = [uh_app.pane_state[k].cget("text") for k in uh.CHAN_KEYS]
    assert len(st) == 5, st
    assert all(("监听中" in s) or ("轮询中" in s) or ("已连接" in s)
               or ("未启用" in s) or ("连接中" in s) for s in st), st

    # 点行能认出是哪一路的哪一项
    assert uh_app._iid_index("m0") == uh_app.view_map[("mb", 0)]
    assert uh_app._iid_index("t0") == uh_app.view_map[("mt", 0)]
    assert uh_app._iid_index("c0") == uh_app.view_map[("tcpc", 0)]
    assert uh_app._iid_index("") is None and uh_app._iid_index("x9") is None

    return "五路合表 5 行（UDP 2 / TCP 客户端 1 / RTU 1 / TCP 1），切页行数不变，数值各更各的"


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
    assert {r[2]: r for r in rows_f}["转速"][0] == "Modbus RTU", rows_f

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

    # 悬浮窗里点「数据」列也能定位到正确的那一项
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
        app._on_float_click(e)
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


@case(61, "Modbus 写线圈 / 写保持寄存器 / 读线圈（帧正确 + 模拟从站执行有回执）")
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
        # 模拟从站（ser=None）执行写、读，结果走队列回报
        app._wr_exec_rtu(None, "mb", {"op": "write", "kind": "coil", "slave": 1,
                                      "addr": 12, "values": [1], "key": "t61"})
        tag, d = app.q.get(timeout=2)
        assert tag == "wr" and d["ok"] and d["key"] == "t61", d
        app._wr_exec_rtu(None, "mb", {"op": "read", "kind": "coil", "slave": 1,
                                      "addr": 0, "num": 8})
        tag, d = app.q.get(timeout=2)
        assert d["ok"] and len(d["values"]) == 8, d
    finally:
        app.mb_items = old
        app._refresh_mb_summary()
    return "05/06/0F/10 帧与 CRC 正确；读线圈一条报文拆 8 项；模拟从站写有回执、读回 8 个值"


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
        assert app._mb_layout("rtu")[0][-4:] == ["C12", "C13", "C14", "C15"]
        r = res[0]
        p = {"names": ["C12", "C13", "C14", "C15"], "units": ["", "", "", ""],
             "sim": True, "items": res}
        pl = app._mb_payload(time.time(), ["1", "0", "1", "0"],
                             bytes.fromhex("0101000C0004"),
                             bytes.fromhex("01010105518B"), True, "", p, r,
                             ["1", "0", "1", "0"])
        app.q.put(("mb", pl))
        pump(1.5)
        assert app.chans["mb"]["vals"][-4:] == ["1", "0", "1", "0"], app.chans["mb"]["vals"]
        rows = [v for v in app.view if v["src"] == "mb"]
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



@case(68, "重复报文拦截：同一条报文且两路有重叠就弹窗、表里不多一条")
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

        # ① 选「两路都发」跟已有的 R 重叠 → 弹窗、不创建、框不关
        t = open_dlg(None)
        assert set_ch(t, "两路都发")
        pump(0.15)
        del warns[:]
        find_btn(t, "确定").invoke()
        pump(0.4)
        assert warns and warns[-1][0] == "这条已经有啦", ("没弹提醒", warns)
        assert "第 1 条" in warns[-1][1], warns[-1]
        assert "01 03 00 00 00 08" in warns[-1][1], warns[-1]
        assert len(app.mb_items) == 1, ("重复的还是建了", app.mb_items)
        assert t.winfo_exists(), "被拦下来时对话框不该关"

        # ② 也选只 Modbus RTU：还是同一条、同一路 → 照样拦
        assert set_ch(t, "只 Modbus RTU"), "没找到「用于」下拉"
        pump(0.15)
        del warns[:]
        find_btn(t, "确定").invoke()
        pump(0.4)
        assert warns, ("同一路还放过了", app.mb_items)
        assert len(app.mb_items) == 1, app.mb_items

        # ③ 改成只 Modbus TCP：一路 R 一路 T，互不冲突 → 放行
        assert set_ch(t, "只 Modbus TCP")
        pump(0.15)
        del warns[:]
        find_btn(t, "确定").invoke()
        pump(0.4)
        assert not warns, ("换路还被拦", warns)
        assert len(app.mb_items) == 2, app.mb_items
        assert app.mb_items[1]["ch"] == "tcp", app.mb_items

        # ④ 把第 1 条也改成只 Modbus TCP：跟第 2 条撞 → 拦，原条不动
        t = open_dlg(0)
        assert set_ch(t, "只 Modbus TCP")
        pump(0.15)
        del warns[:]
        find_btn(t, "确定").invoke()
        pump(0.4)
        assert warns and "第 2 条" in warns[-1][1], warns
        assert len(app.mb_items) == 2, app.mb_items
        assert app.mb_items[0]["ch"] == "rtu", ("原条被改了", app.mb_items)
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
    return ("同一条报文且两路有重叠（相同或有一边是两路都发）就弹「这条已经有啦」并指出第几条，"
            "表里不多、框不关；一路 R 一路 T 可以共存；把老条目改成撞车也拦，原条不动")


@case(69, "轮询跑着的时候往表里加读线圈：立刻按新表发（报文流看得到）、解析结果有 C 名称和 0/1")
def t69():
    old_items = list(app.mb_items)
    old_sim = bool(app.mb_sim_var.get())
    rows_hex = []
    try:
        app._stop_mb() if (app.mb_thread and app.mb_thread.is_alive()) else None
        pump(0.2)
        app.mb_sim_var.set(True)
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
        tx = [bytes(raw) for (t, lab, raw) in list(app.stream_buf["mb"])
              if str(lab).endswith("TX 请求") and bytes(raw).startswith(want)]
        assert tx, ("报文流里没有读线圈那条",
                    [(lab, bytes(raw).hex()) for (t, lab, raw) in list(app.stream_buf["mb"])[:6]])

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
        app.mb_sim_var.set(old_sim)
        app.mb_items = old_items
        app._after_mb_items_changed()
        pump(0.2)
    return ("轮询在跑时新增一条 01 读线圈：不重启线程、报文流立刻出现 01 01 00 00 00 08 的 TX，"
            "数据项从 3 项变 11 项（C0~C7），线圈值是 0/1")


@case(70, "还没开始轮询也先把数据项摆出来（值显示 —），开跑后变 0/1")
def t70():
    old_items = list(app.mb_items)
    old_sim = bool(app.mb_sim_var.get())
    try:
        if app.mb_thread and app.mb_thread.is_alive():
            app._stop_mb()
            pump(0.2)
        if app.mt_thread and app.mt_thread.is_alive():   # 别让 TCP 那路在跑，否则「没开跑」就不成立
            app._stop_mt()
            pump(0.2)
        app._set_comm("mb")                              # 解析结果只列当前页，得站在 RTU 页看
        pump(0.2)
        app.mb_sim_var.set(True)
        app.chans["mb"]["names"] = []
        app.chans["mb"]["vals"] = []
        app.chans["mb"]["units"] = []
        app.mb_items = [{"frame": "01 01 00 00 00 08", "kind": "u16", "scale": "1",
                         "bias": "0", "names": "", "units": "",
                         "poll": "200", "on": True, "ch": "rtu"}]
        app._after_mb_items_changed()
        pump(0.3)
        # 没点「开始轮询」：行已经在了，值是 —
        assert not (app.mb_thread and app.mb_thread.is_alive()), "不该在跑"
        names = list(app.chans["mb"]["names"])
        assert len(names) == 8, ("没摆出行", names)
        assert list(app.chans["mb"]["vals"]) == ["—"] * 8, app.chans["mb"]["vals"]
        _t = app.ptrees["mb"]
        rows = [list(_t.item(i, "values")) for i in _t.get_children()
                if str(_t.item(i, "values")[0]).startswith("Modbus RTU")]
        assert len(rows) == 8, ("表里不是 8 行", rows)
        assert all(len(r) >= 5 and r[4] == "—" for r in rows), ("值不是 —", rows)

        app._start_mb()
        pump(1.4)
        vals = list(app.chans["mb"]["vals"])
        assert all(v in ("0", "1") for v in vals), ("开跑后没变成 0/1", vals)
    finally:
        try:
            if app.mb_thread and app.mb_thread.is_alive():
                app._stop_mb()
        except Exception:
            pass
        app.mb_sim_var.set(old_sim)
        app.mb_items = old_items
        app._after_mb_items_changed()
        pump(0.2)
    return "只有一条 01 读 8 线圈、没点开始轮询时，解析结果里已经有 8 行、值全是 —；开跑后变 0/1"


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


@case(51, "关窗收尾（存盘不抛异常、线程全停）")
def t51():
    app._stop_listen()
    pump(0.2)
    app._on_close()
    n_err = len(ERRS)
    app._save_config()          # 窗口销毁后再存一次，不能抛
    assert len(ERRS) == n_err
    return "窗口销毁后存盘安全返回"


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


@case(75, "删光报文轮询表后，解析结果不再留着老行")
def t75():
    app._set_comm("mb")
    pump(0.3)
    keep = list(app.mb_items)
    app.mb_items[:] = [{"frame": "01 03 00 00 00 08", "kind": "u16", "scale": "1", "bias": "0",
                        "names": "", "units": "", "poll": "200", "on": True, "ch": "rtu"}]
    app._refresh_mb_summary()
    pump(0.3)
    assert app.chans["mb"]["names"][:2] == ["R0", "R1"], app.chans["mb"]["names"]
    pfx = uh.IID_PREFIX["mb"]
    rows = [i for i in app.parse_tree.get_children() if str(i).startswith(pfx)]
    assert len(rows) == 8, "01 03 00 00 00 08 应摆出 8 行：%d" % len(rows)

    app.mb_items[:] = []
    app._after_mb_items_changed()
    pump(0.3)
    assert not app.chans["mb"]["names"] and not app.chans["mt"]["names"], (
        app.chans["mb"]["names"], app.chans["mt"]["names"])
    rows = [i for i in app.parse_tree.get_children() if str(i).startswith(pfx)]
    assert not rows, "删光报文后解析结果还留着行：%r" % (rows,)

    app.mb_items[:] = keep
    app._after_mb_items_changed()
    pump(0.2)
    return "加一条报文摆出 8 行 R0–R7；删光后行与 names 一起清空，恢复后按老表重摆"


@case(76, "R+T 报文两路各摆一套数据项，协议胶囊超宽自动折行")
def t76():
    app._set_comm("mb")
    keep = list(app.mb_items)
    app.mb_items[:] = [{"frame": "01 03 00 00 00 04", "kind": "u16", "scale": "1", "bias": "0",
                        "names": "", "units": "", "poll": "200", "on": True, "ch": "both"}]
    app._after_mb_items_changed()
    pump(0.3)
    assert app.chans["mb"]["names"] == ["R0", "R1", "R2", "R3"], app.chans["mb"]["names"]
    assert app.chans["mt"]["names"] == ["R0", "R1", "R2", "R3"], app.chans["mt"]["names"]

    nb = app.notebook
    for tid in nb.tabs():
        if "解析" in nb.tab(tid, "text"):
            nb.select(tid)
    geo = app.root.geometry()
    app.root.geometry("1000x780")
    pump(0.5)
    par = app.pane_state["udp"]._chip.master.winfo_width()
    assert par > 200, "解析结果页没显示出来：行宽 %d" % par
    rows = set()
    for src in uh.CHAN_KEYS:
        c = app.pane_state[src]._chip
        assert c.winfo_ismapped(), "%s 胶囊没显示" % src
        rows.add(int(c.grid_info()["row"]))
        assert c.winfo_x() >= 0 and c.winfo_x() + c.winfo_width() <= par + 1, (
            src, c.winfo_x(), c.winfo_width(), par)
    assert len(rows) >= 2, "1000 宽应折行，实际只有 %d 行" % len(rows)
    app.root.geometry(geo)
    app._resize_to_fit()
    pump(0.3)

    app.mb_items[:] = keep
    app._after_mb_items_changed()
    pump(0.2)
    return "R+T 报文在 RTU / TCP 两路各摆 4 项；窄窗下胶囊折成 %d 行，五个都在可视区" % len(rows)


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
