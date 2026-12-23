# -*- coding: utf-8 -*-
"""Modbus TCP 验收：组帧 / 解帧 / 真连本机假从站跑通轮询"""
import socket
import struct
import threading
import time

import udp_host as uh

# ---- 1. 组帧 ----
req = uh.mb_tcp_request(0x1234, 1, 3, 0x0000, 4)
print("请求帧:", req.hex(" ").upper())
assert req[:2] == b"\x12\x34" and req[2:4] == b"\x00\x00"
assert struct.unpack(">H", req[4:6])[0] == 6          # unit + 5 字节 PDU
assert req[6] == 1 and req[7] == 3

# ---- 2. 解帧 ----
pdu = bytes([3, 8]) + struct.pack(">HHHH", 100, 200, 300, 400)
resp = struct.pack(">HHHB", 0x1234, 0, len(pdu) + 1, 1) + pdu
regs = uh.mb_tcp_registers(resp, 0x1234, 1, 3, 4)
print("解出寄存器:", regs)
assert regs == [100, 200, 300, 400]

# 异常码
bad = struct.pack(">HHHB", 0x1234, 0, 3, 1) + bytes([0x83, 0x02])
try:
    uh.mb_tcp_registers(bad, 0x1234, 1, 3, 4)
    raise AssertionError("异常码没被识别")
except ValueError as e:
    print("异常码识别:", e)
# 事务号不符
try:
    uh.mb_tcp_registers(resp, 0x9999, 1, 3, 4)
    raise AssertionError("事务号没校验")
except ValueError as e:
    print("事务号识别:", e)


# ---- 3. 本机假从站 ----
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
                    body = conn.recv(n)          # Length 字段 = 单元号(1) + PDU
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


slave = Slave()
slave.start()
print("假从站端口:", slave.port)

app = uh.App()
app.root.update()
app.tcp_ip_var.set("127.0.0.1")
app.tcp_port_var.set(str(slave.port))
app.slave_var.set("1")
app.mb_items = [{"frame": "01 03 00 00 00 08", "kind": "u16", "scale": "1", "bias": "0",
                 "names": "流量,压力,温度", "units": "L/min,bar,℃", "poll": "100", "on": True}]
app._refresh_mb_summary()
app._set_comm("Modbus TCP")
app._start_mt()

end = time.time() + 2.0
while time.time() < end:
    app.root.update()
    time.sleep(0.03)

vals = list(app.chans["mt"]["vals"])
names = list(app.chans["mt"]["names"])
print("轮询次数:", app.chans["mt"]["pkt"], " 成功:", app.chans["mt"]["frame"])
print("数据项:", names)
print("当前值:", vals)
print("报文流(当前标签)前 2 行:")
for row in app.stream_buf["mt"][:2]:
    print("  ", row)
print("状态栏:", app.stat_left.cget("text"))

app._stop_mt()
app.root.quit()
app._on_close()
print("ok-modbus-tcp")
