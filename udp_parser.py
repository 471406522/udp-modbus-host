# -*- coding: utf-8 -*-
"""UDP 报文解析核心（与界面解耦，可单独复用）

三个可自定义的"符号"：
  · 帧头字节  —— 报文开始（如 68 / AA55 / $）
  · 帧尾字节  —— 报文结束（如 0D0A / * 或空）
  · 字段结尾符号 sep —— 一个数据写完后跟的符号（如逗号、分号、竖线、空格、换行）

典型用法：
    spec = FrameSpec(head=b"\x68", tail=b"\x0d\x0a", sep=b",")
    for f in parse_datagram(spec, packet_bytes):
        print(f.fields)
"""

from dataclasses import dataclass, field as dc_field
import re
from typing import List, Sequence, Tuple

_ESCAPES = {"r": "\r", "n": "\n", "t": "\t", "0": "\0", "\\": "\\", "s": " "}


def symbol_from_text(text: str, hex_mode: bool) -> bytes:
    """把界面里输入的"符号"转成字节。

    hex_mode=True ：按十六进制解析，允许空格/0x 前缀，如 "0D 0A"、"AA55"
    hex_mode=False：按可见字符解析，支持 \\r \\n \\t \\0 \\\\ 转义，如 "\\r\\n"、","
    """
    t = text or ""
    if hex_mode:
        cleaned = re.sub(r"(?i)0x", "", t)
        cleaned = re.sub(r"[^0-9a-fA-F]", "", cleaned)
        if not cleaned:
            return b""
        if len(cleaned) % 2:
            cleaned = "0" + cleaned
        return bytes.fromhex(cleaned)

    out = []
    i = 0
    while i < len(t):
        ch = t[i]
        if ch == "\\" and i + 1 < len(t):
            nxt = t[i + 1]
            out.append(_ESCAPES.get(nxt, nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out).encode("utf-8")


def describe_symbol(b: bytes) -> str:
    """把字节转成便于阅读的显示文本"""
    if not b:
        return "（无）"
    if all(32 <= x < 127 for x in b):
        return "“%s”  %s" % (b.decode("ascii"), b.hex(" ").upper())
    return b.hex(" ").upper()


@dataclass
class FrameSpec:
    """报文规则"""
    head: bytes = b""            # 帧头字节
    tail: bytes = b""            # 帧尾字节
    sep: bytes = b","            # 单个数据的结尾符号
    drop_head_chars: int = 0     # 数据域起始再丢弃 N 个字符（兼容地址/命令字等）
    trim_blank: bool = True      # 去掉字段尾部空串（如以换行结尾时产生的空字段）
    max_fields: int = 0          # 最多取多少字段，0 = 不限
    defs: List["DataDef"] = dc_field(default_factory=list)   # 非空则按定义逐项取值

    def clone(self):
        return FrameSpec(self.head, self.tail, self.sep, self.drop_head_chars,
                         self.trim_blank, self.max_fields,
                         [DataDef(**d.to_dict()) for d in self.defs])


@dataclass
class ParsedFrame:
    """一帧解析结果"""
    raw: bytes
    payload: bytes
    fields: List[str] = dc_field(default_factory=list)

    @property
    def numbers(self):
        return [to_value(x) for x in self.fields]

    @property
    def hex_text(self) -> str:
        return self.raw.hex(" ").upper()

    @property
    def ascii_text(self) -> str:
        return "".join(chr(b) if 32 <= b < 127 else "." for b in self.raw)


_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")

# 数据定义里的取值类型
KINDS = {
    "auto": "自动",
    "float": "浮点文本",
    "int": "整数文本",
    "text": "定长文本",
    "hex": "HEX",
    "u8": "U8",
    "u16be": "U16 大端",
    "u16le": "U16 小端",
    "i16be": "I16 大端",
    "i16le": "I16 小端",
    "u32be": "U32 大端",
    "u32le": "U32 小端",
}
KIND_KEYS = {v: k for k, v in KINDS.items()}


@dataclass
class DataDef:
    """一帧里的一项数据：起始字节、长度、类型、换算

    offset ：相对"数据域起点"的字节偏移（帧头被去掉后从 0 开始）
    length ：长度（字节）；0 = 一直到下一项定义的起点或数据域末尾
    kind   ：KINDS 里的键，auto 表示自动识别数字/文本
    scale/bias：数值换算，值 = 原始 × scale + bias（默认 1 / 0，不换算）
    """
    name: str = ""
    offset: int = 0
    length: int = 0
    kind: str = "auto"
    scale: float = 1.0
    bias: float = 0.0
    refresh_ms: int = 0     # 该项数值的界面刷新间隔（毫秒）；0 = 跟随界面全局刷新
    unit: str = ""          # 单位，如 ℃、m/s、%；只用于显示与导出表头

    def to_dict(self):
        return {"name": self.name, "offset": self.offset, "length": self.length,
                "kind": self.kind, "scale": self.scale, "bias": self.bias,
                "refresh_ms": self.refresh_ms, "unit": self.unit}

    @staticmethod
    def from_dict(d):
        return DataDef(name=str(d.get("name", "")),
                       offset=int(d.get("offset", 0) or 0),
                       length=int(d.get("length", 0) or 0),
                       kind=str(d.get("kind", "auto")),
                       scale=float(d.get("scale", 1.0) or 1.0),
                       bias=float(d.get("bias", 0.0) or 0.0),
                       refresh_ms=max(0, int(d.get("refresh_ms", 0) or 0)),
                       unit=str(d.get("unit", "") or ""))


def to_value(text: str):
    """字段文本 → 数值/字符串（数值优先，便于后续计算与绘图）"""
    t = (text or "").strip()
    if not t:
        return ""
    if _INT_RE.match(t):
        return int(t)
    if _FLOAT_RE.match(t):
        return float(t)
    return t


def split_frames(spec: FrameSpec, data: bytes) -> List[Tuple[bytes, bytes]]:
    """从一个 UDP 包里切出所有帧，返回 [(整帧字节, 数据域字节)]

    规则：
      · 有帧头：从每个帧头往后找帧尾；没帧尾则取到包尾；找不到帧尾的残帧丢弃
      · 只有帧尾：按帧尾切分（帧尾前的都是数据域）
      · 都没有：整个包当作一帧
    """
    frames: List[Tuple[bytes, bytes]] = []
    if not data:
        return frames

    if spec.head:
        pos = 0
        while True:
            i = data.find(spec.head, pos)
            if i < 0:
                break
            body_start = i + len(spec.head)
            if spec.tail:
                j = data.find(spec.tail, body_start)
                if j < 0:
                    break                       # 残帧，丢弃
                frames.append((data[i:j + len(spec.tail)], data[body_start:j]))
                pos = j + len(spec.tail)
            else:
                frames.append((data[i:], data[body_start:]))
                break
    elif spec.tail:
        pos = 0
        while True:
            j = data.find(spec.tail, pos)
            if j < 0:
                break
            frames.append((data[pos:j + len(spec.tail)], data[pos:j]))
            pos = j + len(spec.tail)
    else:
        frames.append((data, data))
    return frames


def split_fields(spec: FrameSpec, payload: bytes) -> List[str]:
    """数据域按"单个数据的结尾符号"切成若干字段"""
    if spec.drop_head_chars:
        payload = payload[spec.drop_head_chars:]
    if spec.sep:
        parts = payload.split(spec.sep)
    else:
        parts = [payload]

    fields = [p.decode("utf-8", "replace").strip("\x00") for p in parts]
    if spec.trim_blank:
        while fields and fields[-1].strip() == "":
            fields.pop()
    if spec.max_fields:
        fields = fields[:spec.max_fields]
    return fields


def parse_datagram(spec: FrameSpec, data: bytes) -> List[ParsedFrame]:
    """解析一个 UDP 数据报，返回其中所有帧"""
    return [_make_frame(spec, raw, payload)
            for raw, payload in split_frames(spec, data)]


def _make_frame(spec: FrameSpec, raw: bytes, payload: bytes) -> ParsedFrame:
    if spec.defs:
        body = payload[spec.drop_head_chars:] if spec.drop_head_chars > 0 else payload
        fields = extract_defs(spec.defs, body, spec.sep)
    else:
        fields = split_fields(spec, payload)
    return ParsedFrame(raw=raw, payload=payload, fields=fields)


def _bytes_by_def(defs: List[DataDef], i: int, body: bytes) -> bytes:
    """按第 i 项定义切出字节"""
    d = defs[i]
    start = max(0, d.offset)
    if d.length > 0:
        return body[start:start + d.length]
    end = len(body)
    for nxt in defs[i + 1:]:
        if nxt.offset > start:
            end = min(end, nxt.offset)
            break
    return body[start:end]


def _format_number(v):
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return str(v)
        return ("%.6f" % v).rstrip("0").rstrip(".") if v != int(v) else str(int(v))
    return str(v)


def decode_def(d: DataDef, raw: bytes, sep: bytes = b""):
    """按一项定义把字节解成值（数值或文本）

    sep 给出"单个数据的结尾符号"时，文本类取值会先把它去掉，
    这样"长度填 0 一直取到下一项"时不会把分隔符吃进数值里。
    """
    kind = d.kind or "auto"
    if kind == "hex":
        return raw.hex(" ").upper()
    if kind in ("u8", "u16be", "u16le", "i16be", "i16le", "u32be", "u32le"):
        if not raw:
            return ""
        big = kind.endswith("be") or kind == "u8"
        signed = kind.startswith("i")
        return int.from_bytes(raw, "big" if big else "little", signed=signed)

    if sep and kind in ("auto", "float", "int", "text") and raw.endswith(sep):
        raw = raw[:-len(sep)]
    text = raw.decode("utf-8", "replace").strip().strip("\x00")
    if kind == "text":
        return text
    if kind == "int":
        try:
            return int(float(text))
        except Exception:
            return text
    if kind == "float":
        try:
            return float(text)
        except Exception:
            return text
    return to_value(text)


def extract_defs(defs: List[DataDef], body: bytes, sep: bytes = b"") -> List[str]:
    """按"数据定义表"逐项取数，返回各字段的显示文本"""
    out = []
    for i, d in enumerate(defs):
        if d.offset < 0:
            out.append("")
            continue
        raw = _bytes_by_def(defs, i, body)
        v = decode_def(d, raw, sep)
        if isinstance(v, (int, float)) and (d.scale != 1.0 or d.bias != 0.0):
            v = v * d.scale + d.bias
        out.append(_format_number(v) if isinstance(v, (int, float)) else str(v))
    return out


def parse_stream(spec: FrameSpec, buffer: bytes) -> Tuple[List[ParsedFrame], bytes]:
    """流式解析（TCP/串口复用）：返回 (已解析帧, 未成帧残留)

    UDP 每个包天然独立，一般用 parse_datagram 即可；这个接口留给"半帧被切开"的场合。
    """
    if not spec.head or not spec.tail:
        return parse_datagram(spec, buffer), b""

    out: List[ParsedFrame] = []
    pos = 0
    while True:
        i = buffer.find(spec.head, pos)
        if i < 0:
            return out, buffer[len(buffer):] if pos >= len(buffer) else buffer[pos:]
        j = buffer.find(spec.tail, i + len(spec.head))
        if j < 0:
            return out, buffer[i:]              # 半帧留给下一批数据
        payload = buffer[i + len(spec.head):j]
        out.append(_make_frame(spec, buffer[i:j + len(spec.tail)], payload))
        pos = j + len(spec.tail)


def field_names(count: int, user_names: Sequence[str] | None = None) -> List[str]:
    """生成字段名：用户填了就按用户填的，不够的部分用 D1..Dn 补"""
    names = [n.strip() for n in (user_names or []) if n and n.strip()]
    out = []
    for i in range(count):
        out.append(names[i] if i < len(names) else "D%d" % (i + 1))
    return out


def parse_names(text: str) -> List[str]:
    """把用户输入的字段名拆开：支持中英文逗号、分号、空格、竖线分隔"""
    return [x for x in re.split(r"[,，;；|\s]+", text or "") if x]
