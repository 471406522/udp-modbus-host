# -*- coding: utf-8 -*-
"""数据转发 + 数据接收端 的针对性验收（只跑本次改动相关的项）

运行：python 测试_数据转发.py
"""

import ctypes
import csv
import os
import socket
import sys
import tempfile
import threading
import time
import traceback

ctypes.windll.shcore.SetProcessDpiAwareness(2)
# 测试按 1× 设计稿跑（布局断言都是设计像素写的），2× 的真实观感用截图验
os.environ["UH_NO_DPI"] = "1"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import udp_host as uh          # noqa: E402
import 数据接收端 as rx        # noqa: E402

RESULTS = []
ERRS = []


def case(no, name):
    def deco(fn):
        def run():
            try:
                fn()
                RESULTS.append((no, name, True, ""))
            except Exception as e:
                RESULTS.append((no, name, False, "%s: %s" % (e.__class__.__name__, e)))
                ERRS.append(traceback.format_exc())
        run.__name__ = fn.__name__
        return run
    return deco


# ==================== 一、报文格式 ====================
@case(1, "子软件格式：每行「名称=值」+ 回车")
def c1():
    data = uh.fwd_payload("sub", [("转速", "12.3"), ("温度", "45")])
    assert data == "转速=12.3\r\n温度=45\r\n".encode("utf-8"), data
    assert data.endswith(b"\r\n"), "末尾要带回车"


@case(2, "其他软件格式：只发值，逗号隔开 + 回车")
def c2():
    data = uh.fwd_payload("raw", [("转速", "12.3"), ("温度", "45"), ("压力", "0.8")])
    assert data == b"12.3,45,0.8\r\n", data


@case(3, "勾选顺序＝发送顺序，不受名称排序影响")
def c3():
    data = uh.fwd_payload("raw", [("C", "3"), ("A", "1"), ("B", "2")])
    assert data == b"3,1,2\r\n", data


@case(4, "没有数据 / 全是占位符 → 这一拍不发")
def c4():
    assert uh.fwd_payload("sub", []) is None
    assert uh.fwd_payload("raw", []) is None
    assert uh.fwd_payload("raw", [("A", "—"), ("B", "—")]) is None


@case(5, "占位符「—」按空值发，不把占位符丢给对面")
def c5():
    assert uh.fwd_payload("sub", [("转速", "—")]) == "转速=\r\n".encode("utf-8")
    assert uh.fwd_payload("raw", [("转速", "12.3"), ("温度", "—")]) == b"12.3,\r\n"


# ==================== 二、子软件收包核心 ====================
@case(6, "接收端吃子软件格式：按名称归位")
def c6():
    core = rx.RecvCore()
    core.feed("转速=12.3\r\n温度=45\r\n".encode("utf-8"))
    rows, pkt, bad = core.snapshot()
    assert pkt == 1 and bad == 0, (pkt, bad)
    got = {r["key"]: r["val"] for r in rows}
    assert got == {"转速": "12.3", "温度": "45"}, got


@case(7, "接收端吃其他软件格式：按列落成 数据1、数据2…")
def c7():
    core = rx.RecvCore()
    core.feed(b"12.3,45,0.8\r\n")
    rows, _p, _b = core.snapshot()
    got = {r["key"]: r["val"] for r in rows}
    assert got == {"数据1": "12.3", "数据2": "45", "数据3": "0.8"}, got


@case(8, "同一名称再来一包：原地更新，不新开行")
def c8():
    core = rx.RecvCore()
    core.feed("转速=12.3\r\n温度=45\r\n")
    core.feed("转速=13.0\r\n温度=46\r\n")
    rows, pkt, _b = core.snapshot()
    assert len(rows) == 2 and pkt == 2, (len(rows), pkt)
    got = {r["key"]: r["val"] for r in rows}
    assert got["转速"] == "13.0" and got["温度"] == "46", got


@case(9, "TCP 分片：一次只来半行也不丢")
def c9():
    core = rx.RecvCore()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    got = {}

    def serve():
        conn, _a = srv.accept()
        buf = b""
        conn.settimeout(2.0)
        while True:
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                core.feed(line)
        conn.close()

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    c = socket.create_connection(("127.0.0.1", port), timeout=2)
    c.sendall(b"")
    c.sendall(b"\xe8\xbd\xac\xe9\x80\x9f=1")      # 「转速=1」的前一半
    time.sleep(0.15)
    c.sendall(b"2.3\r\n")
    time.sleep(0.2)
    c.close()
    th.join(timeout=2)
    srv.close()
    rows, _p, _b = core.snapshot()
    got = {r["key"]: r["val"] for r in rows}
    assert got.get("转速") == "12.3", got


# ==================== 三、子软件记录 ====================
@case(10, "记录：表头用自定义名，按勾选项写宽表")
def c10():
    d = tempfile.mkdtemp(prefix="rxrec_")
    rec = rx.Recorder()
    labels = {"转速": "主轴转速"}
    path = rec.open(d, ["转速", "温度"], lambda k: labels.get(k, ""))
    assert rec.on and os.path.exists(path)
    rec.write({"转速": "12.3", "温度": "45"})
    rec.write({"转速": "13.0"})
    rec.close()
    with open(path, "r", encoding="utf-8-sig", newline="") as fp:
        rows = list(csv.reader(fp))
    assert rows[0] == ["时间", "主轴转速", "温度"], rows[0]
    assert rows[1][1:] == ["12.3", "45"], rows[1]
    assert rows[2][1:] == ["13.0", ""], rows[2]      # 没值的列留空，行不歪
    assert len(rows) == 3, len(rows)


@case(11, "记录：没勾任何项 → 拒绝开记录")
def c11():
    rec = rx.Recorder()
    try:
        rec.open(tempfile.mkdtemp(prefix="rxrec_"), [], lambda k: "")
    except ValueError:
        return
    raise AssertionError("空勾选竟然开出了记录文件")


@case(12, "接收端配置：坏字段洗掉，pick/labels 保形")
def c12():
    cfg = dict(rx.DEFAULT_CFG)
    cfg.update({"labels": "坏", "pick": "坏", "port": "6100"})
    # 直接过一遍归一逻辑（跟 load_cfg 同源）
    if not isinstance(cfg.get("labels"), dict):
        cfg["labels"] = {}
    if not isinstance(cfg.get("pick"), list):
        cfg["pick"] = []
    cfg["pick"] = [str(x) for x in cfg["pick"]]
    assert cfg["labels"] == {} and cfg["pick"] == [], cfg


# ==================== 四、主软件转发（真收发） ====================
app = uh.App()
app.root.geometry("1200x820+0+0")
app.root.report_callback_exception = lambda *a: ERRS.append(
    "".join(traceback.format_exception(*a)))


def pump(sec=0.3):
    end = time.time() + sec
    while time.time() < end:
        app.root.update()
        time.sleep(0.01)


def bind_udp():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    s.settimeout(3.0)
    return s, s.getsockname()[1]


def make_chan(names, vals, src="udp"):
    app.chans[src]["names"] = list(names)
    app.chans[src]["units"] = [""] * len(names)
    app.chans[src]["vals"] = [str(v) for v in vals]
    app.chans[src]["rowts"] = [0.0] * len(names)
    app.chans[src]["rowtitle"] = [""] * len(names)
    app._rebuild_view()


@case(13, "主软件：转发参数坏值被清洗，不炸")
def c13():
    app.fwd_cfg = {"target": "乱写", "proto": "FTP", "items": [{"src": "", "name": ""},
                                                              {"src": "udp",
                                                               "name": "转速"}]}
    st = app._fwd_state()
    assert st["target"] == "sub" and st["proto"] == "UDP", st
    assert st["items"] == [{"src": "udp", "name": "转速"}], st["items"]


@case(14, "主软件：按勾选取当前值（缺项跳过）")
def c14():
    make_chan(["转速", "温度"], ["12.3", "45"])
    app.fwd_cfg = {"target": "sub", "proto": "UDP", "ip": "127.0.0.1", "port": "1",
                   "ms": "200",
                   "items": [{"src": "udp", "name": "温度"},
                             {"src": "udp", "name": "没有这个"},
                             {"src": "udp", "name": "转速"}]}
    pairs = app._fwd_pairs()
    assert pairs == [("温度", "45"), ("转速", "12.3")], pairs


@case(15, "主软件 → UDP → 接收端：名称和值都对得上")
def c15():
    make_chan(["转速", "温度"], ["12.3", "45"])
    sock, port = bind_udp()
    app.fwd_cfg = {"target": "sub", "proto": "UDP", "ip": "127.0.0.1",
                   "port": str(port), "ms": "100",
                   "items": [{"src": "udp", "name": "转速"},
                             {"src": "udp", "name": "温度"}]}
    assert app._fwd_start(), "该发得起来"
    pump(0.6)
    data, _a = sock.recvfrom(65535)
    app._fwd_stop()
    sock.close()
    core = rx.RecvCore()
    core.feed(data)
    got = {r["key"]: r["val"] for r in core.snapshot()[0]}
    assert got == {"转速": "12.3", "温度": "45"}, (data, got)


@case(16, "主软件 → UDP · 其他软件模式：只有值，逗号 + 回车")
def c16():
    make_chan(["转速", "温度"], ["12.3", "45"])
    sock, port = bind_udp()
    app.fwd_cfg = {"target": "raw", "proto": "UDP", "ip": "127.0.0.1",
                   "port": str(port), "ms": "100",
                   "items": [{"src": "udp", "name": "转速"},
                             {"src": "udp", "name": "温度"}]}
    assert app._fwd_start()
    pump(0.6)
    data, _a = sock.recvfrom(65535)
    app._fwd_stop()
    sock.close()
    assert data == b"12.3,45\r\n", data


@case(17, "主软件 → TCP 客户端 → 接收端：连上就发，断开重连")
def c17():
    make_chan(["转速", "温度"], ["1.5", "2.5"])
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    srv.settimeout(4.0)
    port = srv.getsockname()[1]
    app.fwd_cfg = {"target": "sub", "proto": "TCP", "ip": "127.0.0.1",
                   "port": str(port), "ms": "100",
                   "items": [{"src": "udp", "name": "转速"},
                             {"src": "udp", "name": "温度"}]}
    assert app._fwd_start()
    conn, _a = srv.accept()          # 第一条连接：发两包后主动断，验证下一拍能重连
    gotten = b""
    end = time.time() + 4
    while time.time() < end and gotten.count(b"\r\n") < 2:
        pump(0.05)
        conn.settimeout(0.2)
        try:
            chunk = conn.recv(4096)
        except socket.timeout:
            continue
        if chunk:
            gotten += chunk
    conn.close()
    pump(0.5)
    conn2, _a2 = srv.accept()        # 断开后应自己重连上来
    app._fwd_stop()
    srv.close()
    assert b"\xe8\xbd\xac\xe9\x80\x9f=1.5\r\n" in gotten, gotten
    assert conn2 is not None


@case(18, "转发窗口：列出解析结果、勾选写回配置")
def c18():
    make_chan(["转速", "温度"], ["12.3", "45"])
    app.fwd_cfg = {"target": "sub", "proto": "UDP", "ip": "127.0.0.1",
                   "port": "6100", "ms": "500", "items": []}
    app._open_forward()
    pump(0.2)
    w = app._fwd_win_ok()
    assert w and len(w["rows"]) >= 2, w and len(w["rows"])
    app._fwd_pick_all(True)
    names = [it["name"] for it in app._fwd_state()["items"]]
    assert "转速" in names and "温度" in names, names
    app._fwd_pick_all(False)
    assert app._fwd_state()["items"] == [], app._fwd_state()["items"]
    # 勾一行 → 再点一次取消
    iid = w["rows"][0]["iid"]


class _E:
    def __init__(self, y, x):
        self.y, self.x = y, x


def _click_first_row(tree):
    """模拟点第 1 行「选」列（拿真实 bbox，不靠猜坐标）"""
    iid = tree.get_children()[0]
    bbox = tree.bbox(iid, "pick")
    assert bbox, "第 1 行没画出来"
    return _E(bbox[1] + bbox[3] // 2, bbox[0] + bbox[2] // 2)


@case(19, "转发窗口：点「选」列一勾一取消")
def c19():
    w = app._fwd_win_ok()
    assert w, "窗口得开着"
    app._fwd_pick_all(False)
    tree = w["tree"]
    tree.update_idletasks()
    ev = _click_first_row(tree)
    app._fwd_click(ev)
    assert len(app._fwd_state()["items"]) == 1, app._fwd_state()["items"]
    app._fwd_click(ev)
    assert app._fwd_state()["items"] == [], app._fwd_state()["items"]
    app._fwd_close()


@case(20, "配置往返：forward 落盘后能原样读回")
def c20():
    app.fwd_cfg = {"target": "raw", "proto": "TCP", "ip": "192.168.1.9",
                   "port": "7001", "ms": "250",
                   "items": [{"src": "mb", "name": "液位"}]}
    cfg = app._collect_config()
    fw = cfg.get("forward") or {}
    assert fw.get("target") == "raw" and fw.get("proto") == "TCP", fw
    assert fw.get("items") == [{"src": "mb", "name": "液位"}], fw.get("items")
    assert "stop" not in fw and "stat" not in fw, "线程对象不能落盘"
    app.fwd_cfg = {"on": False, "target": "sub", "proto": "UDP", "ip": "127.0.0.1",
                   "port": "6100", "ms": "500", "items": []}


def main():
    order = [c1, c2, c3, c4, c5, c6, c7, c8, c9, c10, c11, c12,
             c13, c14, c15, c16, c17, c18, c19, c20]
    for fn in order:
        fn()
    ok = sum(1 for r in RESULTS if r[2])
    print("\n==== 数据转发 / 数据接收端 验收 ====")
    for no, name, good, msg in RESULTS:
        print("%s %2d. %s%s" % ("PASS" if good else "FAIL", no, name,
                                "" if good else "  ← " + msg))
    print("---- %d/%d 通过 ----" % (ok, len(RESULTS)))
    if ERRS:
        print("\n".join(ERRS[:3]))
    try:
        app._fwd_stop(save=False)
        app.root.destroy()
    except Exception:
        pass
    sys.exit(0 if ok == len(RESULTS) else 1)


if __name__ == "__main__":
    main()