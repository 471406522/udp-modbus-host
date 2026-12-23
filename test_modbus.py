# -*- coding: utf-8 -*-
"""Modbus RTU 协议自检（不起界面，纯算，任何 Python 3 都能跑）

跑法：python test_modbus.py
"""
import struct

import udp_host as uh

PASS = []


def ok(name, cond, extra=""):
    PASS.append(bool(cond))
    print("%s %s %s" % ("[OK]  " if cond else "[FAIL]", name, extra))


def make_resp(slave, func, regs):
    body = bytes([slave, func, len(regs) * 2])
    body += b"".join(bytes([r >> 8 & 0xFF, r & 0xFF]) for r in regs)
    crc = uh.mb_crc16(body)
    return body + bytes([crc & 0xFF, (crc >> 8) & 0xFF])


# ---- 1. CRC16 已知值 ----
req = uh.mb_request(1, 3, 0, 8)
ok("请求帧 01 03 0000 0008", req == bytes([1, 3, 0, 0, 0, 8, 0x44, 0x0C]),
   req.hex(" ").upper())
req10 = uh.mb_request(1, 3, 0, 10)
ok("请求帧 01 03 0000 000A", req10 == bytes([1, 3, 0, 0, 0, 0x0A, 0xC5, 0xCD]),
   req10.hex(" ").upper())

# ---- 2. 正常响应解析 ----
regs = [100, 200, 300, 400, 500, 600, 700, 800]
resp = make_resp(1, 3, regs)
ok("响应帧 CRC 正确", uh.mb_registers(resp, 1, 3, 8) == regs)

# ---- 3. 各种坏帧都要报错 ----
try:
    uh.mb_registers(resp[:-1] + bytes([resp[-1] ^ 0xFF]), 1, 3, 8)
    ok("CRC 错能报错", False)
except ValueError as e:
    ok("CRC 错能报错", "CRC" in str(e), str(e))

try:
    uh.mb_registers(b"", 1, 3, 8)
    ok("空响能报错", False)
except ValueError as e:
    ok("空响能报错", "超时" in str(e), str(e))

try:
    uh.mb_registers(make_resp(2, 3, regs), 1, 3, 8)
    ok("地址不匹配能报错", False)
except ValueError as e:
    ok("地址不匹配能报错", "地址" in str(e), str(e))

exc = bytes([1, 0x83, 0x02])
crc = uh.mb_crc16(exc)
exc_full = exc + bytes([crc & 0xFF, crc >> 8])
try:
    uh.mb_registers(exc_full, 1, 3, 8)
    ok("异常码 02 能报错", False)
except ValueError as e:
    ok("异常码 02 能报错", "异常码 2" in str(e), str(e))

try:
    uh.mb_registers(make_resp(1, 3, regs[:4]), 1, 3, 8)
    ok("数量不足能报错", False)
except ValueError as e:
    ok("数量不足能报错", "数量不足" in str(e), str(e))

# ---- 4. 数据类型换算 ----
ok("u16 原值", uh.mb_decode("u16", [100, 65535]) == [100, 65535])
ok("i16 负数", uh.mb_decode("i16", [0xFFFF, 0x8000]) == [-1, -32768])
ok("u32 高低字", uh.mb_decode("u32", [0x0001, 0x0002]) == [(1 << 16) + 2])
ok("i32 负数", uh.mb_decode("i32", [0xFFFF, 0xFFFF]) == [-1])
f32 = uh.mb_decode("f32", [0x4248, 0x0000])[0]
ok("f32 = 50.0", abs(f32 - 50.0) < 1e-4, "%.4f" % f32)
ok("系数/偏移", uh.mb_decode("u16", [1000], 0.1, -5) == [95.0])
ok("u32 每点占 2 寄存器", len(uh.mb_decode("u32", [1, 2, 3, 4])) == 2)
ok("f32 长度不够时跳过", len(uh.mb_decode("f32", [0x4248])) == 0)

# ---- 5. Modbus TCP ----


def make_tcp_resp(tid, unit, func, regs):
    pdu = bytes([func, len(regs) * 2]) + b"".join(
        bytes([r >> 8 & 0xFF, r & 0xFF]) for r in regs)
    return struct.pack(">HHHB", tid, 0, len(pdu) + 1, unit) + pdu


tcp_req = uh.mb_tcp_request(0x1234, 1, 3, 0x0010, 4)
ok("TCP 请求帧（MBAP+PDU，无 CRC）",
   tcp_req == bytes([0x12, 0x34, 0, 0, 0, 6, 1, 3, 0, 0x10, 0, 4]),
   tcp_req.hex(" ").upper())

tcp_resp = make_tcp_resp(0x1234, 1, 3, regs)
ok("TCP 响应能解出寄存器", uh.mb_tcp_registers(tcp_resp, 0x1234, 1, 3, 8) == regs)
ok("TCP 帧长 = 6 + Length", len(tcp_resp) == 6 + struct.unpack(">H", tcp_resp[4:6])[0])

try:
    uh.mb_tcp_registers(tcp_resp, 0x9999, 1, 3, 8)
    ok("TCP 事务号不符能报错", False)
except ValueError as e:
    ok("TCP 事务号不符能报错", "事务号" in str(e), str(e))

try:
    uh.mb_tcp_registers(make_tcp_resp(0x1234, 1, 3, regs[:2]), 0x1234, 1, 3, 8)
    ok("TCP 数量不足能报错", False)
except ValueError as e:
    ok("TCP 数量不足能报错", "数量不足" in str(e), str(e))

tcp_exc = struct.pack(">HHHB", 0x1234, 0, 3, 1) + bytes([0x83, 0x02])
try:
    uh.mb_tcp_registers(tcp_exc, 0x1234, 1, 3, 8)
    ok("TCP 异常码能报错", False)
except ValueError as e:
    ok("TCP 异常码能报错", "异常码 2" in str(e), str(e))

print("-" * 60)
print("Modbus 自检：%d / %d 通过" % (sum(1 for x in PASS if x), len(PASS)))
