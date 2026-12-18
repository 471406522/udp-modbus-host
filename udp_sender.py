# -*- coding: utf-8 -*-
"""UDP 演示数据源：没有真实设备时，用它给上位机灌数据

默认按上位机出厂规则发送：
    帧头 68 | 数据 "航向,俯仰,横滚,温度" | 帧尾 0D 0A

用法：
    python udp_sender.py                       # 发到 127.0.0.1:8000，每秒 20 帧
    python udp_sender.py --port 8000 --hz 10   # 改频率
    python udp_sender.py --mode nmea           # 改发 NMEA 文本帧 $PTNTHPR,...*hh
    python udp_sender.py --mode plain          # 改发无帧头、逗号结尾的裸数据
"""

import argparse
import math
import socket
import time


def nmea_checksum(body: str) -> str:
    cs = 0
    for ch in body:
        cs ^= ord(ch)
    return "%02X" % cs


def main():
    ap = argparse.ArgumentParser(description="UDP 演示数据源")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--hz", type=float, default=20.0, help="每秒发送帧数")
    ap.add_argument("--mode", choices=["68", "nmea", "plain"], default="68")
    ap.add_argument("--count", type=int, default=0, help="发多少帧后停止，0=一直发")
    args = ap.parse_args()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    interval = 1.0 / max(1.0, args.hz)
    n = 0
    print("发送到 %s:%d，模式 %s，%.1f 帧/秒（Ctrl+C 停止）"
          % (args.host, args.port, args.mode, args.hz))
    try:
        while True:
            t = n * interval
            heading = (t * 6.0) % 360.0
            pitch = 8.0 * math.sin(t * 0.8)
            roll = 12.0 * math.sin(t * 0.5 + 1.0)
            temp = 25.0 + 0.5 * math.sin(t * 0.2)

            if args.mode == "68":
                body = "%.2f,%.2f,%.2f,%.2f" % (heading, pitch, roll, temp)
                payload = b"\x68" + body.encode("utf-8") + b"\r\n"
            elif args.mode == "nmea":
                body = "PTNTHPR,%.1f,%.1f,%.1f,A" % (heading, pitch, roll)
                payload = ("$%s*%s\r\n" % (body, nmea_checksum(body))).encode("utf-8")
            else:
                payload = ("%.2f,%.2f,%.2f,%.2f" % (heading, pitch, roll, temp)).encode("utf-8")

            sock.sendto(payload, (args.host, args.port))
            n += 1
            if args.count and n >= args.count:
                print("已发送 %d 帧，结束" % n)
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n已发送 %d 帧，停止" % n)


if __name__ == "__main__":
    main()
