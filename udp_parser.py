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
    def _num(v, default, cast=float):
        """配置里的数字：0 是真值，不能当成空值回落到默认（scale=0 会被 `or 1.0` 悄悄改掉）"""
        if v is None or v == "":
            return default
        try:
            return cast(v)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def from_dict(d):
        return DataDef(name=str(d.get("name", "")),
                       offset=DataDef._num(d.get("offset", 0), 0, int),
                       length=DataDef._num(d.get("length", 0), 0, int),
                       kind=str(d.get("kind", "auto")),
                       scale=DataDef._num(d.get("scale", 1.0), 1.0, float),
                       bias=DataDef._num(d.get("bias", 0.0), 0.0, float),
                       refresh_ms=max(0, DataDef._num(d.get("refresh_ms", 0), 0, int)),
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


# ------------------------------ NMEA 0183 ------------------------------
# 每条语句一张表：字段按逗号位置排，(名称, 单位, 类型)；类型见下面 _nmea_cell
#   t 文本 / n 数值原样 / lat 纬度 / lon 经度 / ns N-S / ew E-W / q 定位质量
#   sat 卫星数 / satlist 3~14 号字段里的 PRN 合起来 / skip 不要这一格
NMEA_QUALITY = {
    "0": "无效", "1": "单点定位", "2": "差分定位", "3": "PPS 定位",
    "4": "RTK 固定解", "5": "RTK 浮动解", "6": "航位推算",
    "7": "手动输入", "8": "模拟定位",
}
NMEA_STATUS = {"A": "有效", "V": "无效"}

_NMEA_TABLE = {
    "GGA": [("UTC 时间", "", "utc"), ("纬度", "°", "lat"), ("", "", "ns"),
            ("经度", "°", "lon"), ("", "", "ew"), ("定位质量", "", "q"),
            ("卫星数", "颗", "sat"), ("HDOP", "", "n"), ("海拔", "m", "n"),
            ("", "", "skip"), ("大地水准面差距", "m", "n"), ("", "", "skip"),
            ("差分龄期", "s", "n"), ("差分站", "", "t")],
    "RMC": [("UTC 时间", "", "utc"), ("定位状态", "", "st"),
            ("纬度", "°", "lat"), ("", "", "ns"), ("经度", "°", "lon"),
            ("", "", "ew"), ("对地速度", "kn", "n"), ("对地航向", "°", "n"),
            ("日期", "", "date"), ("磁偏角", "°", "n"), ("磁偏角方向", "", "t"),
            ("定位模式", "", "t")],
    "VTG": [("真航向", "°", "n"), ("", "", "skip"), ("磁航向", "°", "n"),
            ("", "", "skip"), ("速度", "kn", "n"), ("", "", "skip"),
            ("速度", "km/h", "n"), ("", "", "skip")],
    "GLL": [("纬度", "°", "lat"), ("", "", "ns"), ("经度", "°", "lon"),
            ("", "", "ew"), ("UTC 时间", "", "utc"), ("定位状态", "", "st"),
            ("定位模式", "", "t")],
    # GSA 的 2~13 是 12 个卫星 PRN 槽（空槽跳过），14/15/16 才是 PDOP/HDOP/VDOP
    "GSA": [("定位模式", "", "t"), ("定位类型", "", "t"),
            ("", "", "skip"), ("", "", "skip"), ("", "", "skip"), ("", "", "skip"),
            ("", "", "skip"), ("", "", "skip"), ("", "", "skip"), ("", "", "skip"),
            ("", "", "skip"), ("", "", "skip"), ("", "", "skip"), ("", "", "skip"),
            ("PDOP", "", "n"), ("HDOP", "", "n"), ("VDOP", "", "n"),
            ("参与定位卫星", "", "satlist")],
    "GSV": [("语句总数", "", "n"), ("本句序号", "", "n"), ("可视卫星数", "颗", "n")],
    "ZDA": [("UTC 时间", "", "utc"), ("日", "日", "n"), ("月", "月", "n"),
            ("年", "年", "n"), ("", "", "skip"), ("", "", "skip")],
    "HDT": [("真航向", "°", "n"), ("", "", "skip")],
    "THS": [("真航向", "°", "n"), ("", "", "skip")],
    "HDG": [("航向", "°", "n"), ("磁偏差", "°", "n"), ("偏角方向", "", "t"),
            ("磁航向", "°", "n")],
    "HPR": [("航向", "°", "n"), ("俯仰", "°", "n"), ("横滚", "°", "n"),
            ("姿态状态", "", "t")],
    "MWV": [("风向角", "°", "n"), ("参考基准", "", "t"), ("风速", "", "n"),
            ("风速单位", "", "t"), ("状态", "", "t")],
    "DBT": [("水深", "ft", "n"), ("", "", "skip"), ("水深", "m", "n"),
            ("", "", "skip"), ("水深", "fathom", "n")],
    "DPT": [("水深", "m", "n"), ("换能器偏移", "m", "n"), ("最大量程", "m", "n")],
    "VHW": [("航向", "°T", "n"), ("", "", "skip"), ("航向", "°M", "n"),
            ("", "", "skip"), ("速度", "kn", "n"), ("", "", "skip"),
            ("速度", "km/h", "n")],
    "GNS": [("UTC 时间", "", "utc"), ("纬度", "°", "lat"), ("", "", "ns"),
            ("经度", "°", "lon"), ("", "", "ew"), ("定位模式", "", "t"),
            ("卫星数", "颗", "sat"), ("HDOP", "", "n"), ("海拔", "m", "n")],
}


def _nmea_deg(v: str, hemi: str) -> str:
    """ddmm.mmmm / dddmm.mmmm → 十进制度（半球加在名称里，这里只出数字）"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return v
    deg = int(f // 100)
    minutes = f - deg * 100
    return "%.7f" % (deg + minutes / 60.0)


def _nmea_time(v: str) -> str:
    """UTC 的 hhmmss.ss（如 080234.60）→ 08:02:34.60；认不出来就原样返回"""
    s = str(v or "").strip()
    head, _dot, frac = s.partition(".")
    if len(head) not in (4, 6) or not head.isdigit():
        return v
    out = "%s:%s:%s" % (head[0:2], head[2:4], head[4:6] if len(head) == 6 else "00")
    return out + ("." + frac if frac else "")


def _nmea_date(v: str) -> str:
    """RMC 的 ddmmyy（如 191226）→ 2026-12-19；认不出来就原样返回

    yy 小于 80 按 20xx 算、否则 19xx（卫星惯用两位年）。
    """
    s = str(v or "").strip()
    if not s.isdigit() or len(s) not in (6, 8):
        return v
    if len(s) == 6:
        dd, mm, yy = s[0:2], s[2:4], s[4:6]
        year = 2000 + int(yy) if int(yy) < 80 else 1900 + int(yy)
    else:
        dd, mm, yy = s[0:2], s[2:4], s[4:8]
        year = int(yy)
    day, mon = int(dd), int(mm)
    if not (1 <= day <= 31 and 1 <= mon <= 12):
        return v
    return "%04d-%02d-%02d" % (year, mon, day)


def _nmea_hms(v: str):
    """hhmmss.ss → (时, 分, 秒带小数)；认不出来返回 None"""
    s = str(v or "").strip()
    head, _dot, frac = s.partition(".")
    if len(head) not in (4, 6) or not head.isdigit():
        return None
    try:
        h, mi = int(head[0:2]), int(head[2:4])
        sec = float(head[4:6] if len(head) == 6 else "0")
        if frac and frac.isdigit():
            sec += float("0." + frac)
    except (TypeError, ValueError):
        return None
    if not (0 <= h <= 23 and 0 <= mi <= 59 and 0 <= sec < 61):
        return None
    return (h, mi, sec)


def _nmea_dmy(v: str):
    """ddmmyy / ddmmyyyy → (年, 月, 日)；认不出来返回 None"""
    s = str(v or "").strip()
    if not s.isdigit() or len(s) not in (6, 8):
        return None
    if len(s) == 6:
        dd, mm, yy = int(s[0:2]), int(s[2:4]), int(s[4:6])
        year = 2000 + yy if yy < 80 else 1900 + yy
    else:
        dd, mm, year = int(s[0:2]), int(s[2:4]), int(s[4:8])
    if not (1 <= dd <= 31 and 1 <= mm <= 12 and 1990 <= year <= 2200):
        return None
    return (year, mm, dd)


def nmea_utc(data: bytes):
    """从一帧 NMEA 里取 UTC 日期和时间（给「GPS 校时」用，不参与界面数据项）

    返回 ``{"date": (年, 月, 日), "time": (时, 分, 秒[小数])}``，缺的给 None。
    - RMC：时间 + 日期，定位状态 V（无效）时整条不认
    - ZDA：时间 + 完整日期（有 ZDA 就以它为准，它自带年份）
    - GGA / GNS / GLL：只有时间，日期要等 RMC / ZDA
    一帧里多条语句时，日期取 ZDA > RMC，时间取第一条认得的。
    """
    date = None
    hms = None
    zda_date = False
    for _talker, tp, parts in _nmea_sentences(data):
        def get(i):
            return parts[i].strip() if i < len(parts) else ""

        if tp == "RMC":
            if get(1).upper() == "V":        # 定位无效：时间和日期都不可信
                continue
            if hms is None:
                hms = _nmea_hms(get(0))
            d = _nmea_dmy(get(8))
            if d and not zda_date:
                date = d
        elif tp == "ZDA":
            if hms is None:
                hms = _nmea_hms(get(0))
            try:
                y, mo, d = int(get(3)), int(get(2)), int(get(1))
                if 1990 <= y <= 2200 and 1 <= mo <= 12 and 1 <= d <= 31:
                    date, zda_date = (y, mo, d), True
            except (TypeError, ValueError):
                pass
        elif tp in ("GGA", "GNS"):
            if hms is None:
                hms = _nmea_hms(get(0))
        elif tp == "GLL":
            if hms is None:
                hms = _nmea_hms(get(4))
    return {"date": date, "time": hms}


def _nmea_sentences(data: bytes):
    """一帧里可能有好几条语句：按 $ 切开，去掉校验和，返回 [(talker, 类型, [字段...])]"""
    try:
        text = bytes(data).decode("utf-8", errors="replace")
    except Exception:
        return []
    out = []
    for chunk in text.replace("\r", "\n").split("$")[1:]:
        body = chunk.split("*")[0].strip()
        body = body.split("\n")[0].strip()
        if not body or "," not in body:
            continue
        parts = body.split(",")
        head = parts[0].replace(" ", "").upper()
        if len(head) < 4:
            continue
        talker, tp = head[:2], head[-3:]
        out.append((talker, tp, parts[1:]))
    return out


def parse_nmea(data: bytes) -> List[Tuple[str, str, str]]:
    """把一帧 NMEA 0183 报文解析成 [(名称, 单位, 值), ...]

    - 一帧里多条语句时按出现顺序合并，同名项后来的覆盖前面的（GGA / RMC 都带经纬度）
    - 认得的语句（GGA / RMC / VTG / GLL / GSA / GSV / ZDA / HDT / HDG / HPR / MWV /
      DBT / DPT / VHW / GNS / THS）给真名称和单位，纬度经度换成十进制度
    - 不认得的语句按「类型 字段N」原样列出来，值照样看得到
    """
    rows: List[Tuple[str, str, str]] = []
    seen = {}

    def put(name, unit, val):
        name = (name or "").strip()
        val = str(val if val is not None else "").strip()
        if not name or val == "":
            return
        if name in seen:
            rows[seen[name]] = (name, unit, val)
        else:
            seen[name] = len(rows)
            rows.append((name, unit, val))

    for talker, tp, parts in _nmea_sentences(data):
        table = _NMEA_TABLE.get(tp)
        if not table:
            for i, val in enumerate(parts, 1):
                put("%s %s 字段%d" % (talker, tp, i), "", val)
            continue
        for idx, spec in enumerate(table):
            name, unit, kind = spec
            if kind == "skip":
                continue
            if kind == "satlist":
                # 只取 GSA 第 2~13 字段（PRN 槽），别把定位模式 / DOP 混进卫星列表
                prns = [p.strip() for p in parts[2:14] if p.strip()]
                if prns:
                    put(name or "参与定位卫星", "", " ".join(prns))
                continue
            val = parts[idx].strip() if idx < len(parts) else ""
            if val == "":
                continue
            if kind in ("lat", "lon"):
                hemi = ""
                if idx + 1 < len(parts):
                    hemi = parts[idx + 1].strip().upper()
                label = "%s (%s)" % (name, hemi) if hemi else name
                put(label, unit, _nmea_deg(val, hemi))
            elif kind == "q":
                put(name, unit, "%s（%s）" % (val, NMEA_QUALITY[val])
                    if val in NMEA_QUALITY else val)
            elif kind == "st":
                put(name, unit, "%s（%s）" % (val, NMEA_STATUS[val])
                    if val in NMEA_STATUS else val)
            elif kind == "date":
                put(name, unit, _nmea_date(val))
            elif kind == "utc":
                put(name, unit, _nmea_time(val))
            elif kind == "sat":
                put(name, unit, val)
            else:
                put(name, unit, val)
    return rows



# ---------- 瑞芬 DCM260 罗盘（姿态传感器） ----------
RF_CMD_POSE = 0x84          # 传感器应答「数据域 9byte」那个命令字
RF_AXES = (("横滚 Roll", "°"), ("俯仰 Pitch", "°"), ("航向 Heading", "°"))


def _rf_bcd(b1: int, b2: int, b3: int) -> float:
    """3 字节压缩 BCD → 角度值

    b1 高半字节是符号位（0 正 / 1 负），剩下 5 个半字节是「3 位整数 + 2 位小数」：
    00 10 50 → +10.50°；10 10 05 → -10.05°；01 04 01 → +104.01°
    """
    sign = -1.0 if (b1 >> 4) & 0x0F else 1.0
    d1, d2 = b1 & 0x0F, (b2 >> 4) & 0x0F
    d3, d4, d5 = b2 & 0x0F, (b3 >> 4) & 0x0F, b3 & 0x0F
    for d in (d1, d2, d3, d4, d5):
        if d > 9:                    # 不是 BCD：当垃圾帧
            raise ValueError("not bcd")
    return sign * ((d1 * 100 + d2 * 10 + d3) + (d4 * 10 + d5) / 100.0)


def parse_dcm260(data: bytes) -> List[Tuple[str, str, str]]:
    """瑞芬 DCM260 罗盘应答帧 → [(名称, 单位, 值), ...]，认不出返回 []

    帧（例）：68 0D 00 84 | 00 10 50 10 10 05 01 04 01 | 1C
    - 68 帧头；0D 长度（含长度字节本身、含校验）；00 地址；84 命令字（姿态数据应答）
    - 9 字节数据 = Roll / Pitch / Heading 各 3 字节压缩 BCD
    - 最后 1 字节校验 = 帧头之后所有字节求和取低 8 位
    """
    buf = bytes(data or b"")
    rows: List[Tuple[str, str, str]] = []
    i = 0
    n = len(buf)
    while i < n:
        if buf[i] != 0x68:
            i += 1
            continue
        if i + 2 > n:
            break
        length = buf[i + 1]
        total = length + 1                 # 长度字节把 0x68 之外的都算进去了
        if total < 14 or i + total > n:    # 0D 时正好 14 字节：1 头 + 13
            i += 1
            continue
        fr = buf[i:i + total]
        if (sum(fr[1:-1]) & 0xFF) != fr[-1]:
            i += 1
            continue
        if fr[3] != RF_CMD_POSE:
            i += 1
            continue
        dat = fr[4:13]
        got = []
        try:
            for k in range(3):
                got.append(_rf_bcd(dat[k * 3], dat[k * 3 + 1], dat[k * 3 + 2]))
        except ValueError:
            i += total
            continue
        rows = [("%s" % RF_AXES[k][0], RF_AXES[k][1], "%+.2f" % got[k])
                for k in range(3)]
        i += total
    return rows
