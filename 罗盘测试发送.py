#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""瑞芬 DCM260 罗盘报文测试发送器（配套「报文解析上位机」用）

按 DCM260 姿态应答帧不停发 UDP：
    68 | 0D | 00 | 84 | Roll(3) Pitch(3) Heading(3) | 校验
- 9 字节数据 = 三个角，各 3 字节压缩 BCD（首半字节符号，5 个半字节 = 3 位整数 + 2 位小数）
- 校验 = 帧头之后所有字节求和取低 8 位

三个角做「随机游走」：慢慢漂 + 隔几秒跳一下，曲线和仪表看得出在动。

用法（也可以直接双击同目录的「罗盘测试发送.bat」）：
    python 罗盘测试发送.py                      默认 127.0.0.1:16005，每 200ms 一帧
    python 罗盘测试发送.py 192.168.1.5 16005 100   IP / 端口 / 间隔(ms)
按 Ctrl+C 停。
"""
import math
import random
import socket
import sys
import time


def bcd3(v):
    """角度值 → 3 字节压缩 BCD；超出 ±999.99 按边界截断"""
    neg = v < 0
    a = abs(v)
    whole = int(math.floor(a))
    frac = int(round((a - whole) * 100))
    if frac >= 100:
        whole += 1
        frac = 0
    if whole > 999:
        whole, frac = 999, 99
    d1, d2, d3 = whole // 100, (whole // 10) % 10, whole % 10
    d4, d5 = frac // 10, frac % 10
    return bytes([((1 if neg else 0) << 4) | d1, (d2 << 4) | d3, (d4 << 4) | d5])


def build(roll, pitch, heading):
    """三个角 → 一整帧（14 字节）"""
    body = bytes([0x0D, 0x00, 0x84]) + bcd3(roll) + bcd3(pitch) + bcd3(heading)
    return bytes([0x68]) + body + bytes([sum(body) & 0xFF])


def main():
    ip = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 16005
    gap = int(sys.argv[3]) if len(sys.argv) > 3 else 200
    gap = max(10, gap) / 1000.0

    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    roll = random.uniform(-30, 30)
    pitch = random.uniform(-20, 20)
    heading = random.uniform(0, 360)
    drift = 0.0
    n = 0
    t_last = time.time()
    print("罗盘测试发送 → %s:%d，每 %d ms 一帧（Ctrl+C 停）" % (ip, port, int(gap * 1000)))
    try:
        while True:
            now = time.time()
            dt = max(0.001, min(0.5, now - t_last))
            t_last = now
            n += 1
            # 随机游走：小步漂 + 偶尔大跳，航向 0~360 回绕
            roll += random.gauss(0, 6.0) * dt
            pitch += random.gauss(0, 4.0) * dt
            drift = drift * 0.9 + random.gauss(0, 20.0) * dt
            heading += drift * dt + random.gauss(0, 3.0) * dt
            if n % 90 == 0:                       # 大约每 18 秒甩一次
                roll += random.uniform(-40, 40)
                pitch += random.uniform(-20, 20)
                heading += random.uniform(-120, 120)
            roll = max(-180.0, min(180.0, roll))
            pitch = max(-90.0, min(90.0, pitch))
            heading %= 360.0

            fr = build(roll, pitch, heading)
            udp.sendto(fr, (ip, port))
            print("Roll %+7.2f  Pitch %+7.2f  Heading %7.2f  |  %s"
                  % (roll, pitch, heading, fr.hex(" ").upper()))
            time.sleep(gap)
    except KeyboardInterrupt:
        print("\n已停止，共发 %d 帧" % n)
    finally:
        udp.close()


if __name__ == "__main__":
    main()