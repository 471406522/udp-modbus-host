# -*- coding: utf-8 -*-
"""udp_parser 自检（不依赖 tkinter，可直接跑）"""

import udp_parser as up

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("[PASS] %s   %s" % (name, detail))
    else:
        FAIL += 1
        print("[FAIL] %s   %s" % (name, detail))


# ---------- 1. 符号转换 ----------
check("十六进制符号 0D0A", up.symbol_from_text("0D 0A", True) == b"\r\n")
check("十六进制符号带 0x", up.symbol_from_text("0xAA 0x55", True) == b"\xaa\x55")
check("十六进制单字节", up.symbol_from_text("68", True) == b"\x68")
check("文本符号 逗号", up.symbol_from_text(",", False) == b",")
check("文本符号 转义换行", up.symbol_from_text("\\r\\n", False) == b"\r\n")
check("文本符号 美元符", up.symbol_from_text("$", False) == b"$")
check("空符号", up.symbol_from_text("", True) == b"")

# ---------- 2. 帧头 + 帧尾 ----------
spec = up.FrameSpec(head=b"\x68", tail=b"\x0d\x0a", sep=b",")
pkt = b"\x68" + b"12.34,56.78,101.5" + b"\r\n"
frames = up.parse_datagram(spec, pkt)
check("帧头帧尾切帧", len(frames) == 1 and frames[0].fields == ["12.34", "56.78", "101.5"],
      frames[0].fields if frames else "无")
check("整帧含帧头帧尾", frames[0].raw == pkt and frames[0].payload == b"12.34,56.78,101.5")

# 一包里塞多帧
pkt2 = b"\x68" + b"1,2,3" + b"\r\n" + b"\x68" + b"4,5,6" + b"\r\n"
frames2 = up.parse_datagram(spec, pkt2)
check("一包多帧", len(frames2) == 2 and frames2[1].fields == ["4", "5", "6"])

# 残帧（有头没尾）应丢弃
frames3 = up.parse_datagram(spec, b"\x68 1,2,3".replace(b" ", b"") * 1)
check("残帧丢弃", len(frames3) == 0)

# ---------- 3. 只有帧头 ----------
spec4 = up.FrameSpec(head=b"\xaa\x55", tail=b"", sep=b"|")
frames4 = up.parse_datagram(spec4, b"\xaa\x55" + b"7|8|9")
check("只有帧头", len(frames4) == 1 and frames4[0].fields == ["7", "8", "9"])

# ---------- 4. 只有帧尾 ----------
spec5 = up.FrameSpec(head=b"", tail=b";", sep=b",")
frames5 = up.parse_datagram(spec5, b"1,2;3,4;")
check("只有帧尾", len(frames5) == 2 and frames5[0].fields == ["1", "2"]
      and frames5[1].fields == ["3", "4"])

# ---------- 5. 头尾都没有 ----------
spec6 = up.FrameSpec(head=b"", tail=b"", sep=b",")
frames6 = up.parse_datagram(spec6, b"1,2,3")
check("无头无尾整包一帧", len(frames6) == 1 and frames6[0].fields == ["1", "2", "3"])

# ---------- 6. 结尾符号导致的空字段 ----------
spec7 = up.FrameSpec(sep=b",", trim_blank=True)
check("末尾分隔符不产生空字段",
      up.split_fields(spec7, b"10,20,30,") == ["10", "20", "30"])
spec8 = up.FrameSpec(sep=b"\r\n", trim_blank=True)
check("换行为字段结尾", up.split_fields(spec8, b"202.5\r\n331.7\r\n") == ["202.5", "331.7"])

# ---------- 7. 帧头后丢弃字符（地址/命令字） ----------
spec9 = up.FrameSpec(head=b"\x68", tail=b"\r\n", sep=b",", drop_head_chars=4)
frames9 = up.parse_datagram(spec9, b"\x68\x01\x84\x00\x0020,30,40\r\n")
check("丢弃帧头后 4 字节", len(frames9) == 1 and frames9[0].fields == ["20", "30", "40"],
      frames9[0].fields if frames9 else "无")

# ---------- 8. 数值识别 ----------
check("整数识别", up.to_value("42") == 42)
check("浮点识别", up.to_value("-1.75") == -1.75)
check("科学计数", up.to_value("1.2e3") == 1200.0)
check("文本保留", up.to_value("ABC") == "ABC")
check("空串保留", up.to_value("  ") == "")

# ---------- 9. NMEA 风格（文本帧头 + CRLF 帧尾） ----------
spec10 = up.FrameSpec(head=b"$", tail=b"\r\n", sep=b",")
pkt10 = b"$PTNTHPR,12.5,-3.2,45.0,0,0,A*3F\r\n"
frames10 = up.parse_datagram(spec10, pkt10)
check("NMEA 风格切分", len(frames10) == 1 and len(frames10[0].fields) == 7,
      str(frames10[0].fields if frames10 else "无"))

# ---------- 10. 流式半帧 ----------
spec11 = up.FrameSpec(head=b"\x68", tail=b"\r\n", sep=b",")
out, rest = up.parse_stream(spec11, b"\x68" + b"1,2,3")
check("半帧留待后续", out == [] and rest.startswith(b"\x68"))
out2, rest2 = up.parse_stream(spec11, rest + b"\r\n")
check("补齐后成帧", len(out2) == 1 and out2[0].fields == ["1", "2", "3"] and rest2 == b"")

# ---------- 11. 字段名 ----------
check("字段名补 D", up.field_names(4, ["航向", "俯仰"]) == ["航向", "俯仰", "D3", "D4"])
check("字段名解析", up.parse_names("航向, 俯仰；横滚|温度") == ["航向", "俯仰", "横滚", "温度"])

# ---------- 12. 一帧多项数据：按定义逐项取值 ----------
defs = [up.DataDef("航向", 0, 5, "float"), up.DataDef("俯仰", 6, 5, "float"),
        up.DataDef("横滚", 12, 5, "float")]
spec12 = up.FrameSpec(head=b"\x68", tail=b"\x0d\x0a", sep=b",", defs=defs)
f12 = up.parse_datagram(spec12, b"\x68" + b"12.34,56.78,101.5" + b"\r\n")[0]
check("定义表定长取数", f12.fields == ["12.34", "56.78", "101.5"], str(f12.fields))

# 长度 0 = 一直取到下一项 / 报文末尾（自动剥掉结尾符号）
defs0 = [up.DataDef("A", 0, 0, "float"), up.DataDef("B", 6, 0, "float")]
f13 = up.parse_datagram(up.FrameSpec(sep=b",", defs=defs0), b"12.34,56.78")[0]
check("长度0到下一项", f13.fields == ["12.34", "56.78"], str(f13.fields))

# 二进制定长 + 大端/小端
defs16 = [up.DataDef("u16be", 0, 2, "u16be"), up.DataDef("u16le", 2, 2, "u16le"),
          up.DataDef("i16be", 4, 2, "i16be"), up.DataDef("u8", 6, 1, "u8")]
f14 = up.parse_datagram(up.FrameSpec(defs=defs16),
                        b"\x01\x02" + b"\x01\x02" + b"\xff\xfe" + b"\x7f")[0]
check("二进制类型解码", f14.fields == ["258", "513", "-2", "127"], str(f14.fields))

# 系数 / 偏移换算
defsScale = [up.DataDef("角度", 0, 2, "u16be", 0.1, -10.0)]
f15 = up.parse_datagram(up.FrameSpec(defs=defsScale), b"\x00\x64")[0]
check("系数与偏移换算", f15.fields == ["0"], str(f15.fields))

# HEX 与定长文本
defsHex = [up.DataDef("flag", 0, 2, "hex"), up.DataDef("id", 2, 4, "text")]
f16 = up.parse_datagram(up.FrameSpec(defs=defsHex), b"\xaa\x55ABCD")[0]
check("HEX 与定长文本", f16.fields == ["AA 55", "ABCD"], str(f16.fields))

# 帧头丢弃字符数 + 定义表
defsDrop = [up.DataDef("值", 0, 4, "float")]
spec17 = up.FrameSpec(head=b"\x68", sep=b",", drop_head_chars=4, defs=defsDrop)
f17 = up.parse_datagram(spec17, b"\x68" + b"\x01\x02\x03\x04" + b"12.5\x0d\x0a")[0]
check("定义表+丢字符", f17.fields == ["12.5"], str(f17.fields))

# 定义为空时回退到结尾符号切分
f18 = up.parse_datagram(up.FrameSpec(sep=b","), b"1,2,3")[0]
check("无定义回退分隔符", f18.fields == ["1", "2", "3"], str(f18.fields))

# 数据定义（含刷新间隔、单位）序列化往返
d19 = up.DataDef("温度", 18, 4, "auto", 0.1, -5.0, 1000, "℃")
d19b = up.DataDef.from_dict(d19.to_dict())
check("数据定义序列化往返",
      (d19b.name, d19b.offset, d19b.length, d19b.kind, d19b.scale, d19b.bias, d19b.refresh_ms, d19b.unit)
      == ("温度", 18, 4, "auto", 0.1, -5.0, 1000, "℃"))

print("-" * 60)
print("解析自检：%d / %d 通过" % (PASS, PASS + FAIL))
raise SystemExit(1 if FAIL else 0)
