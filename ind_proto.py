# -*- coding: utf-8 -*-
"""工业协议帧：西门子 S7、三菱 MC 3E/4E、三菱 MC 1E、汇川 / 信捷（Modbus TCP）、OPC UA

每个协议只做两件事：
    建读请求帧   build(...) -> bytes
    拆响应       parse(响应, ...) -> [int/float...]
地址表由界面维护，这里只管字节。
"""
import struct

# ---------------- 通用 ----------------
def _u16(v):
    return struct.pack(">H", v & 0xFFFF)


def _u24(v):
    return bytes(((v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF))


def _le16(v):
    """MC / Modbus 数据段都是小端，不能用上面那两个大端助手"""
    return struct.pack("<H", v & 0xFFFF)


def _le24(v):
    v &= 0xFFFFFF
    return bytes((v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF))


def words_le(data, n):
    """按小端切 16 位字：D0 = 0x002A 在报文里是 2A 00"""
    out = []
    for i in range(n):
        if 2 * i + 1 < len(data):
            out.append(data[2 * i] | (data[2 * i + 1] << 8))
    return out


def hexs(b):
    return " ".join("%02X" % x for x in bytes(b or b""))


def words_from(data, n, order="ABCD"):
    """寄存器串 → n 个 16 位字（按字序拼 32 位在界面层做，这里只切 16 位）"""
    out = []
    for i in range(n):
        if 2 * i + 1 < len(data):
            out.append((data[2 * i] << 8) | data[2 * i + 1])
    return out


# ---------------- 西门子 S7（ISO-on-TCP + S7comm 读变量） ----------------
S7_AREA = {"DB": 0x84, "M": 0x83, "I": 0x81, "Q": 0x82, "PE": 0x81, "PA": 0x82}
S7_TYPES = {"BYTE": (0x02, 1), "WORD": (0x04, 2), "DWORD": (0x06, 4),
            "INT": (0x05, 2), "DINT": (0x07, 4), "REAL": (0x08, 4), "BIT": (0x01, 1)}
S7_RET = {0x01: "硬件错误", 0x03: "不允许访问", 0x05: "地址越界（这个软元件/地址不存在）",
          0x06: "不支持该数据类型", 0x07: "数据类型不一致",
          0x0A: "对象不存在（DB 号不对、DB 没下载，或地址没定义）"}


def s7_connect(rack=0, slot=1):
    """COTP 连接请求：机架 / 槽位就填在这两字节里"""
    dst = 0x0100 | ((int(rack) & 0x07) << 5) | (int(slot) & 0x1F)
    cotp = bytes((0x11, 0xE0, 0x00, 0x00, 0x00, 0x01, 0x00,
                  0xC1, 0x02, 0x01, (dst & 0xFF),
                  0xC2, 0x02, 0x01, 0x02, 0xC0, 0x01, 0x0A))
    return bytes((0x03, 0x00)) + _u16(len(cotp) + 4) + cotp


def s7_setup(pdu=960):
    """S7 通信建立（0xF0）：真机在读变量之前必须先走这一步协商 PDU 长度，
    跳过它 PLC 不会理后面的读请求（Snap7 也是连上就发这一帧）"""
    param = bytes((0xF0, 0x00)) + _u16(1) + _u16(1) + _u16(pdu)
    s7 = bytes((0x32, 0x01, 0x00, 0x00)) + _u16(1) + _u16(len(param)) + _u16(0) + param
    cotp = bytes((0x02, 0xF0, 0x80))
    return bytes((0x03, 0x00)) + _u16(len(s7) + len(cotp) + 4) + cotp + s7


def s7_setup_parse(resp):
    """拆 0xF0 的应答 → 协商后的 PDU 长度（240 / 480 / 960…）；被拒就抛异常"""
    b = bytes(resp or b"")
    i = b.find(b"\x32")
    if i < 0 or len(b) < i + 12:
        raise ValueError("PLC 没回 S7 通信建立（%s）" % hexs(b[:16]))
    if b[i + 1] not in (2, 3):
        raise ValueError("S7 通信建立应答类型不对（ROSCTR=%d）" % b[i + 1])
    if b[i + 10] or b[i + 11]:
        raise ValueError("S7 通信建立被拒：错误 0x%02X%02X" % (b[i + 10], b[i + 11]))
    j = b.find(b"\xf0", i + 12)
    if j < 0 or len(b) < j + 8:
        raise ValueError("不认识 S7 通信建立应答（%s）" % hexs(b[:24]))
    return ((b[j + 6] << 8) | b[j + 7]) or 240


def recv_tpkt(sock):
    """收一整帧 TPKT（03 00 长度2 + COTP + S7）：真机一帧常被拆成几个 TCP 包，
    直接 recv 一次只会拿到半截；对端断开返回 b"" """
    head = b""
    while len(head) < 4:
        c = sock.recv(4 - len(head))
        if not c:
            return head
        head += c
    if head[0] != 0x03:
        return head
    need = (head[2] << 8) | head[3]
    buf = bytearray(head)
    while len(buf) < need:
        c = sock.recv(need - len(buf))
        if not c:
            break
        buf += c
    return bytes(buf)


def s7_read(area="DB", db=1, start=0, count=1, dtype="WORD", pdu=1):
    """读一个变量：start 是字节地址（BIT 类型按位地址）

    非位类型按 BYTE 传输、长度给字节数（跟 Snap7 一样，S7-200 SMART / 1200 / 1500 / 300 / 400 都认），
    值在本地按 dtype 解；位类型按 BIT 传输、长度给位数。"""
    a = S7_AREA.get(str(area).upper(), 0x84)
    tp = str(dtype).upper()
    if tp == "BIT":
        ts, ln, addr = 0x01, int(count), int(start)
    else:
        ts = 0x02
        ln = int(count) * S7_TYPES.get(tp, (0x04, 2))[1]
        addr = int(start) * 8
    item = (bytes((0x12, 0x0A, 0x10, ts)) + _u16(ln) + _u16(0 if a != 0x84 else int(db))
            + bytes((a,)) + _u24(addr))
    param = bytes((0x04, 0x01)) + item
    s7 = bytes((0x32, 0x01, 0x00, 0x00)) + _u16(pdu) + _u16(len(param)) + _u16(0) + param
    cotp = bytes((0x02, 0xF0, 0x80))
    return bytes((0x03, 0x00)) + _u16(len(s7) + len(cotp) + 4) + cotp + s7


def s7_item(resp):
    """拆 S7 读应答 → (传输类型 ts, 长度 n, 数据字节)

    S7 头 10 字节 + 错误类/错误码 2 字节 + 参数(04 01) + 数据项[FF 返回码, ts, 长度2, 数据]。
    返回码不是 FF 就带上人话原因抛异常（地址越界 / DB 不存在…），别让界面只剩一个「—」。"""
    b = bytes(resp or b"")
    i = b.find(b"\x32")                 # S7 协议头
    if i < 0 or len(b) < i + 12:
        raise ValueError("不是 S7 响应（%s）" % hexs(b[:16]))
    if b[i + 1] not in (2, 3):
        raise ValueError("S7 响应类型不对（ROSCTR=%d，%s）" % (b[i + 1], hexs(b[:20])))
    ec, ec2 = b[i + 10], b[i + 11]
    if ec or ec2:
        raise ValueError("S7 返回错误 0x%02X%02X（%s）" % (ec, ec2, hexs(b[:24])))
    plen = (b[i + 6] << 8) | b[i + 7]
    k = i + 12 + plen                   # 数据项起点：返回码那一位
    if k + 4 > len(b):
        raise ValueError("S7 没有数据项（%s）" % hexs(b[:24]))
    rc = b[k]
    if rc != 0xFF:
        raise ValueError("S7 读被拒：%s（返回码 0x%02X）" % (S7_RET.get(rc, "未知原因"), rc))
    ts = b[k + 1]
    n = (b[k + 2] << 8) | b[k + 3]
    raw = b[k + 4:]
    nb = n if ts in (0x02, 0x09) else (n + 7) // 8   # 0x02 / 0x09 长度就是字节数，其余按位给
    return ts, n, raw[:max(nb, 0)]


def s7_parse(resp, count=1, dtype="WORD"):
    """S7 读应答 → 原始数值（位 → 0/1，BYTE → 字节，其余 → 16 位字）"""
    ts, _n, raw = s7_item(resp)
    tp = str(dtype).upper()
    if ts in (0x01, 0x03) or tp == "BIT":
        return [(raw[k // 8] >> (k % 8)) & 1 for k in range(int(count))
                if k // 8 < len(raw)]
    if tp == "BYTE":
        return [int(x) for x in raw[:int(count)]]
    return words_from(raw, int(count))


def s7_values(resp, count=1, dtype="WORD"):
    """按类型把 S7 应答解成「能直接显示的数」：
    BYTE→0–255、WORD→无符号 16 位、INT→有符号 16 位、
    DWORD→无符号 32 位、DINT→有符号 32 位、REAL→浮点、BIT→0 / 1"""
    tp = str(dtype or "WORD").upper()
    if tp == "BIT":
        return [int(x) for x in s7_parse(resp, count, "BIT")[:count]]
    if tp == "BYTE":
        return [int(x) for x in s7_parse(resp, count, "BYTE")[:count]]
    wide = tp in ("DWORD", "DINT", "REAL")            # 一个元素占两个字
    words = s7_parse(resp, count * 2 if wide else count, "WORD")
    if tp == "WORD":
        return [int(x) & 0xFFFF for x in words[:count]]
    if tp == "INT":
        return [((int(x) & 0xFFFF) - 0x10000 if int(x) & 0x8000 else int(x) & 0xFFFF)
                for x in words[:count]]
    # 一个元素占两个字：按高字在前拼
    out = []
    for k in range(count):
        hi, lo = words[2 * k:2 * k + 2] if 2 * k + 1 < len(words) else (0, 0)
        v = ((int(hi) & 0xFFFF) << 16) | (int(lo) & 0xFFFF)
        if tp == "REAL":
            out.append(struct.unpack(">f", struct.pack(">I", v))[0])
        elif tp == "DINT":
            out.append(v - 0x100000000 if v & 0x80000000 else v)
        else:                                  # DWORD
            out.append(v)
    return out


# ---------------- 三菱 MC 3E / 4E（二进制，批量读） ----------------
MC_DEV = {"D": 0xA8, "W": 0xB4, "R": 0xAF, "ZR": 0xB0, "M": 0x90, "X": 0x9C,
          "Y": 0x9D, "B": 0xA0, "F": 0x93, "SM": 0x91, "SD": 0xA9, "TN": 0xC2, "CN": 0xC5}
MC_BIT_DEV = ("M", "X", "Y", "B", "F", "SM")


def _mc_dev(dev):
    d = str(dev or "D").upper()
    if d not in MC_DEV:
        raise ValueError("不认识的软元件 %s" % dev)
    return MC_DEV[d], d in MC_BIT_DEV


def _mc_head(dev, sub=0x0401):
    code, is_bit = _mc_dev(dev)
    return code, is_bit, (0x0401 if is_bit else sub)


def mc3e_read(dev="D", addr=0, count=1, station=0, net=0, pc=0xFF, io=0x03FF,
              frame="3E", serial=1, timer=0x0010):
    """MC 3E / 4E 二进制批量读（指令 0401）

    副头部(2) 网络号 PC号 目标模块IO(2) 站号 请求数据长度(2)
    ｜ 监视定时器(2) 指令(2) 子指令(2) 起始软元件(4) 点数(2)
    整帧小端；起始软元件是「地址 3 字节小端 + 软元件代码 1 字节」（以前把代码放前面、
    字节序也按大端发，真机 / 仿真器一律回错误码，所以一条都读不到）
    """
    code, _is_bit, cmd = _mc_head(dev)
    body = _le16(timer) + _le16(cmd) + _le16(0x0000) + _le24(int(addr)) \
        + bytes((code,)) + _le16(count)
    if str(frame).upper() == "4E":
        head = bytes((0x54, 0x00)) + _le16(serial) + _le16(0x0000) \
            + bytes((net & 0xFF, pc & 0xFF, io & 0xFF, (io >> 8) & 0xFF, station & 0xFF))
    else:
        head = bytes((0x50, 0x00)) \
            + bytes((net & 0xFF, pc & 0xFF, io & 0xFF, (io >> 8) & 0xFF, station & 0xFF))
    return head + _le16(len(body)) + body


MC_ERR = {0xC050: "指令不对", 0xC051: "子指令不对", 0xC052: "软元件代码不对",
          0xC053: "点数不对", 0xC056: "点数超了", 0xC058: "地址不对",
          0xC059: "指令 / 子指令组合不支持", 0xC05B: "软元件代码不对（起始软元件 4 字节写错）",
          0xC05C: "请求内容有问题", 0xC05F: "请求报文长度不对", 0xC061: "请求数据长度和实际不符",
          0xC0B5: "站号不对", 0xC201: "远程口令错"}


def mc_parse(resp, count=1, is_bit=False):
    """3E / 4E 响应（D0 00 …）：结束代码 2 字节小端，数据段按小端切字

    is_bit=True 时返回 0 / 1：真机是「4 位一个点」（先高后低）的位串，
    但不少仿真器一个点直接回一个字，两种都认。
    """
    b = bytes(resp or b"")
    if len(b) < 11 or b[0] not in (0xD0, 0xD4):
        raise ValueError("不是 MC 响应（%s）" % hexs(b[:12]))
    if b[0] == 0xD4:                    # 4E：多 4 字节（序列号 + 保留）
        if len(b) < 15:
            raise ValueError("MC 4E 响应太短（%d 字节）" % len(b))
        err = b[13] | (b[14] << 8)
        data = b[15:]
    else:
        err = b[9] | (b[10] << 8)
        data = b[11:]
    if err:
        raise ValueError("MC 返回错误 0x%04X（%s）" % (err, MC_ERR.get(err, "看 PLC 手册的错误码表")))
    if not is_bit:
        return words_le(data, count)
    if len(data) >= 2 * count:          # 一个点一个字（仿真器常见）
        return [1 if (data[2 * i] or data[2 * i + 1]) else 0 for i in range(count)]
    out = []
    for i in range(count):              # 真机：一字节两个点，高位在前
        byte = data[i // 2] if i // 2 < len(data) else 0
        nib = (byte >> 4) if i % 2 == 0 else (byte & 0x0F)
        out.append(1 if nib else 0)
    return out


MC1E_LABEL = {0: "A 系列 1 字节指令 + 地址在前", 1: "A 系列 1 字节指令 + 代码在前",
              2: "3E 风格（0401 + 子指令）"}


def mc1e_read(dev="D", addr=0, count=1, station=0, net=0, pc=0xFF, io=0x03FF,
              variant=0, ascii_frame=False, timer=0x0010):
    """MC 1E 帧（A 兼容 1E）二进制批量读

    1E 不是「3E 少两个字段」：A 系列 1E 的指令只有 1 字节（01=字批量读、
    00=位批量读），也没有子指令；可有的设备 / 仿真器其实是拿 3E 的 0401
    在应答，所以这里按 variant 出三种帧，连上时自适应探一次。
    帧头：副头部(2)｜网络号｜PC号｜目标模块IO(2)｜站号｜请求数据长度(2)
    位软元件由调用方按「字单位」读（16 点 1 个字），读回来再拆位。
    """
    code, _is_bit, _cmd = _mc_head(dev)
    if variant == 2:                        # 3E 风格
        body = _le16(timer) + _le16(0x0401) + _le16(0x0000) + _le24(int(addr)) \
            + bytes((code,)) + _le16(count)
    else:
        head_dev = (_le24(int(addr)) + bytes((code,))) if variant == 0 \
            else (bytes((code,)) + _le24(int(addr)))
        body = _le16(timer) + bytes((0x01,)) + head_dev + _le16(count)
    head = bytes((0x50, 0x00, net & 0xFF, pc & 0xFF, io & 0xFF,
                  (io >> 8) & 0xFF, station & 0xFF))
    return head + _le16(len(body)) + body


def mc1e_parse(resp, count=1, is_bit=False):
    """1E 响应：D0 00｜网络号｜PC号｜IO(2)｜站号｜结束代码(2)｜数据

    1E 本来没有「响应数据长度」，可有的设备（和不少仿真器）直接回 3E 格式：
    多两字节长度、结束代码后才是数据。这里用「长度字段 == 实际剩余字节」认，
    两种都吃。is_bit=True 表示按字单位读回来的位软元件，拆成 0/1（低位在前）。
    """
    b = bytes(resp or b"")
    if len(b) < 9 or b[0] != 0xD0:
        raise ValueError("不是 MC 1E 响应（%s）" % hexs(b[:12]))
    if len(b) >= 11 and (b[7] | (b[8] << 8)) == len(b) - 9:
        err = b[9] | (b[10] << 8)
        data = b[11:]
    else:
        err = b[7] | (b[8] << 8)
        data = b[9:]
    if err:
        raise ValueError("MC 1E 返回错误 0x%04X（%s）"
                         % (err, MC_ERR.get(err, "看 PLC 手册的错误码表")))
    words = words_le(data, count)
    if not is_bit:
        return words
    out = []
    for w in words:
        for k in range(16):
            out.append((int(w) >> k) & 1)
    return out


# ---------------- 汇川 Easy / 信捷 XD（Modbus TCP 帧） ----------------
def mb_tcp_read(unit=1, addr=0, count=1, func=3, tid=1):
    body = bytes((func,)) + _u16(addr) + _u16(count)
    return _u16(tid) + _u16(0) + _u16(len(body) + 1) + bytes((unit & 0xFF,)) + body


def mb_tcp_parse(resp, count=1, func=3):
    b = bytes(resp or b"")
    if len(b) < 9 or b[7] != func:
        raise ValueError("不是 Modbus TCP 响应（%s）" % hexs(b[:12]))
    n = b[8]
    data = b[9:9 + n]
    if func in (1, 2, 3, 4):
        if n < min(2 * count, 2):
            raise ValueError("Modbus 数据长度不够（%d）" % n)
    if func in (1, 2):
        out = []
        for k in range(count):
            out.append((data[k // 8] >> (k % 8)) & 1)
        return out
    return words_from(data, count)


# ---------------- OPC UA（走 asyncua，无安全策略 / 匿名） ----------------
def _ua_client():
    from asyncua.sync import Client          # 惰性导入：没装 asyncua 只影响 OPC UA
    return Client


def ua_parse_node(s):
    """ns=2;s=Demo.Tag / ns=2;i=1040 → (ns, 标识类型, 值)"""
    s = str(s or "").strip()
    ns = 0
    if s.lower().startswith("ns="):
        head, _, s = s.partition(";")
        try:
            ns = int(head[3:])
        except Exception:
            ns = 0
    if s.lower().startswith("s="):
        return ns, "s", s[2:]
    if s.lower().startswith("i="):
        return ns, "i", int(s[2:])
    return ns, "s", s


def _ua_nodeid(text):
    """字符串 NodeId → asyncua 的 NodeId 对象

    asyncua 3.x 起 get_node() 只认 NodeId，直接给 "ns=2;s=Tag" 这种字符串会抛
    「nodeid must be of type NodeId」，以前就是这样一条都读不出、还显示成连接失败。
    """
    try:
        from asyncua import ua as _ua_id
        return _ua_id.NodeId.from_string(str(text))
    except Exception:
        return text


class UaSession(object):
    """一条 OPC UA 连接：connect 一次，read 多次。线程内用，不跨线程共享。"""

    def __init__(self, url, user="", pwd="", timeout=4.0):
        self.url = url
        self.user = user
        self.pwd = pwd
        self.timeout = timeout
        self.cli = None

    def connect(self):
        Client = _ua_client()
        self.cli = Client(self.url, timeout=self.timeout)
        if self.user:
            # 用户名密码必须在 connect 之前给：会话是在 connect 里建的，连上再设没用
            try:
                self.cli.set_user(self.user)
                self.cli.set_password(self.pwd)
            except Exception:
                pass
        self.cli.connect()
        return self

    def read(self, nodes):
        """nodes: ["ns=2;s=Tag", ...] → [值...]（数组节点会原样给 list）"""
        out = []
        for n in nodes:
            ns, kind, val = ua_parse_node(n)
            node = self.cli.get_node(_ua_nodeid("ns=%d;%s=%s" % (ns, kind, val)))
            v = node.read_value()
            if isinstance(v, bool):
                v = 1 if v else 0
            out.append(v)
        return out

    def close(self):
        try:
            if self.cli is not None:
                self.cli.disconnect()
        except Exception:
            pass
        self.cli = None


# ---------------- 串口：三菱 FX（编程口 format 1）/ 三菱 Q-L（MC 3C ASCII） ----------------
# FX 编程口帧（ASCII，典型 9600 / 7 数据位 / 偶校验）：
#   请求  STX CMD ADDRESS(4 位 HEX) BYTES(2 位 HEX) ETX SUM(2 位 HEX)
#   应答  STX 数据 ETX SUM
#   SUM = CMD 之后到 ETX（含）逐字节累加取低字节 —— 校验码在 ETX 后面，不是前面。
#   ADDRESS 是「元件映像区地址」，不是元件号：
#       D      1000H + 元件号*2          （D8000 起：0E00H + (元件号-8000)*2）
#       TN/CN  0800H / 0A00H + 元件号*2  （定时器 / 计数器当前值）
#       触点   X=0080H Y=00A0H M=0100H S=0000H T=00C0H C=01C0H，
#              地址 = 基址 + 元件号//8（X/Y 元件号按八进制，M8000 起在 0F00H 段）
#   字读：BYTES = 字数*2（上限 64 字节 = 32 个字）；应答每字 4 位 HEX
#   位读：BYTES = 首点位号 + 位数 折成字节（上限 64 字节）；应答按字节给，每字节 8 点、低位在前
FX_BIT_DEV = ("X", "Y", "M", "S", "T", "C")
FX_WORD_DEV = ("D", "TN", "CN")
FX_DEVS = ("D", "X", "Y", "M", "S", "T", "C", "TN", "CN")
_FX_BIT_BASE = {"X": 0x0080, "Y": 0x00A0, "M": 0x0100, "S": 0x0000,
                "T": 0x00C0, "C": 0x01C0}


def fx_bit_addr(dev, no):
    """触点 → （起始字节地址，首点在该字节里的位号 0–7）；X/Y 的元件号按八进制"""
    d = str(dev or "M").upper()
    if d not in _FX_BIT_BASE:
        raise ValueError("FX 触点只支持 X/Y/M/S/T/C，%s 是字软元件" % d)
    if d in ("X", "Y"):
        try:
            v = int(str(no).strip() or "0", 8)
        except ValueError:
            v = int(no)
    else:
        v = int(no)
    if v < 0:
        raise ValueError("起始地址不能是负数")
    if d == "M" and v >= 8000:                 # 特殊 M8000 起
        return 0x0F00 + (v - 8000) // 8, (v - 8000) % 8
    return _FX_BIT_BASE[d] + v // 8, v % 8


def fx_word_addr(dev, no):
    """字软元件 → 起始字节地址"""
    d = str(dev or "D").upper()
    v = int(no)
    if v < 0:
        raise ValueError("起始地址不能是负数")
    if d == "D":
        return (0x0E00 + (v - 8000) * 2) if v >= 8000 else (0x1000 + v * 2)
    if d == "TN":
        return 0x0800 + v * 2
    if d == "CN":
        return 0x0A00 + v * 2
    if d in _FX_BIT_BASE:
        raise ValueError("%s 是触点（开关量），请把数据类型选成 bit" % d)
    raise ValueError("FX 不认识的软元件 %s" % dev)


def _fx_frame(body):
    """拼一帧：STX + body + ETX + 两位 HEX 累加和（含 ETX）"""
    s = (sum(body.encode("ascii")) + 0x03) & 0xFF
    return ("\x02" + body + "\x03" + "%02X" % s).encode("ascii")


def fx_read(dev="D", addr=0, count=1, station=0):
    """读字：一帧最多 32 个字（64 字节）"""
    n = max(1, min(32, int(count)))
    return _fx_frame("0%04X%02X" % (fx_word_addr(dev, addr), n * 2))


def fx_read_bit(dev="M", addr=0, count=1, station=0):
    """读触点：一帧最多 64 字节"""
    n = max(1, min(512, int(count)))
    a, off = fx_bit_addr(dev, addr)
    return _fx_frame("0%04X%02X" % (a, min(64, (off + n + 7) // 8)))


def _fx_body(resp):
    """校验一条 FX 应答，返回中间那段数据 ASCII"""
    b = bytes(resp or b"")
    if not b:
        raise ValueError("PLC 没回应答（查串口参数：FX 编程口常见 9600-7-E-1 / 线序 / PLC 是否上电）")
    if b"\x15" in b:
        raise ValueError("PLC 回 NAK：这个地址或点数 PLC 不接受")
    i = b.find(b"\x02")
    j = b.find(b"\x03", i + 1) if i >= 0 else -1
    if i < 0 or j < 0:
        raise ValueError("不是 FX 应答（%s）" % hexs(b[:20]))
    if len(b) < j + 3:
        raise ValueError("FX 应答缺校验和（%s）" % hexs(b))
    try:
        ck = int(b[j + 1:j + 3].decode("ascii", "ignore"), 16)
    except ValueError:
        raise ValueError("FX 应答校验位不是十六进制（%s）" % hexs(b[j:j + 4]))
    real = sum(b[i + 1:j + 1]) & 0xFF          # CMD…ETX
    if ck != real:
        raise ValueError("FX 应答校验和不对（算 %02X 收 %02X）" % (real, ck))
    return b[i + 1:j].decode("ascii", "ignore")


def fx_parse(resp, count=1):
    """FX 字应答 → count 个 16 位值"""
    body = _fx_body(resp)
    out = []
    for k in range(int(count)):
        seg = body[4 * k:4 * k + 4]
        if len(seg) < 4:
            raise ValueError("FX 只回了 %d 个字（要 %d 个）" % (len(body) // 4, count))
        try:
            out.append(int(seg, 16))
        except ValueError:
            raise ValueError("FX 应答数据不是 HEX（%r）" % body)
    return out


def fx_parse_bit(resp, count=1, offset=0):
    """FX 触点应答 → count 个 0/1（每字节 8 点，低位在前；offset = 首点位号）"""
    body = _fx_body(resp)
    try:
        raw = bytes.fromhex(body)
    except ValueError:
        raise ValueError("FX 触点应答不是 HEX（%r）" % body)
    out = []
    for k in range(int(count)):
        idx = int(offset) + k
        if idx // 8 >= len(raw):
            raise ValueError("FX 触点应答不够 %d 位（收到 %d 字节）" % (count, len(raw)))
        out.append((raw[idx // 8] >> (idx % 8)) & 1)
    return out


def fx_read_plan(dev, addr, count):
    """一条地址要发几帧：[(起始元件号, 这一帧的点数), ...]（字 32 / 触点 512 一帧）"""
    n = max(1, int(count))
    if str(dev).upper() in FX_BIT_DEV:
        per = 512
    else:
        per = 32
    out, a = [], int(addr)
    while n > 0:
        k = min(per, n)
        out.append((a, k))
        a += k
        n -= k
    return out


# ---------------- 三菱 Q/L 串口：MC 3C 帧（ASCII，带 STX/ETX/累加和）----------------
#   请求  STX "5000" 网络号 2 PC号 2 目标IO 4 站号 2 数据长 4 监视定时器 4
#             指令 4 子指令 4 软元件名 2 首地址 6 点数 4 ETX SUM 2
#   应答  STX "D000" 网络号 2 PC号 2 目标IO 4 站号 2 应答数据长 4 结束代码 4 数据 ETX SUM 2
#   数据长 = 它后面到「点数」为止的字符个数（0018h = 24）；子指令 0000 读字 / 0001 读位
QL_DEV = {"D": "D*", "W": "W*", "R": "R*", "ZR": "ZR", "M": "M*", "X": "X*",
          "Y": "Y*", "B": "B*", "F": "F*", "S": "S*", "L": "L*",
          "T": "TN", "TN": "TN", "C": "CN", "CN": "CN", "TS": "TS", "CS": "CS"}
QL_BIT_DEV = ("M", "X", "Y", "B", "F", "S", "L", "TS", "CS")
QL_WORD_DEV = ("D", "W", "R", "ZR", "T", "TN", "C", "CN")
QL_DEVS = ("D", "W", "R", "M", "X", "Y", "B", "F", "S", "L", "T", "C")
QL_ERR = {"C051": "点数超出范围（一帧次数太多）",
          "C056": "软元件号 / 点数指定错误",
          "C058": "请求数据的软元件号超出范围",
          "C059": "指令 / 子指令不对",
          "C05B": "软元件类型不对（这个元件不能按位 / 按字读）",
          "C05C": "请求内容有错（地址格式不对）",
          "C05F": "请求报文长度不对",
          "C061": "数据长度和实际字符数不一致",
          "C06F": "PLC 侧 MC 协议 / 串口参数没开"}


def ql_read(dev="D", addr=0, count=1, station=0, net=0, pc=0xFF, io=0x03FF,
            bit=None, timer=0x10):
    """MC 3C 帧读请求。bit=None 时按软元件自己判断（M/X/Y/B/F/S/L 是位）"""
    d = str(dev or "D").upper()
    name = QL_DEV.get(d)
    if name is None:
        raise ValueError("Q/L 不认识的软元件 %s" % dev)
    is_bit = (d in QL_BIT_DEV) if bit is None else bool(bit)
    if is_bit and d not in QL_BIT_DEV:
        raise ValueError("%s 是字软元件，不能按开关量读" % d)
    n = max(1, min(960, int(count)))
    # 软元件号按元件自己的进制写 6 位：X/Y/B/W 是十六进制编号，其余（D/M/S/L/T/C）是十进制
    astr = ("%06X" if d in ("X", "Y", "B", "W") else "%06d") % (int(addr) & 0xFFFFFF)
    tail = "%04X%04X%s%s%s%04d" % (int(timer) & 0xFFFF, 0x0401,
                                   "0001" if is_bit else "0000", name, astr, n)
    body = "5000%02X%02X%04X%02X%04X" % (
        int(net) & 0xFF, int(pc) & 0xFF, int(io) & 0xFFFF,
        int(station) & 0xFF, len(tail)) + tail
    s = (sum(body.encode("ascii")) + 0x03) & 0xFF
    return ("\x02" + body + "\x03" + "%02X" % s).encode("ascii")


def _ql_body(resp):
    """校验一条 Q/L 应答，返回数据段 ASCII（已去掉结束代码）"""
    b = bytes(resp or b"")
    if not b:
        raise ValueError("PLC 没回应答（查串口参数 / 站号 / PLC 的 MC 协议设置）")
    i = b.find(b"\x02")
    j = b.find(b"\x03", i + 1) if i >= 0 else -1
    if i < 0 or j < 0:
        raise ValueError("不是 Q/L 应答（%s）" % hexs(b[:20]))
    if len(b) < j + 3:
        raise ValueError("Q/L 应答缺校验和（%s）" % hexs(b))
    try:
        ck = int(b[j + 1:j + 3].decode("ascii", "ignore"), 16)
    except ValueError:
        raise ValueError("Q/L 应答校验位不是十六进制（%s）" % hexs(b[j:j + 4]))
    real = sum(b[i + 1:j + 1]) & 0xFF
    if ck != real:
        raise ValueError("Q/L 应答校验和不对（算 %02X 收 %02X）" % (real, ck))
    body = b[i + 1:j].decode("ascii", "ignore")
    if not body.startswith("D000"):
        raise ValueError("PLC 回的不是正常应答帧（%r）" % body[:16])
    if len(body) < 22:
        raise ValueError("Q/L 应答太短（%r）" % body)
    code = body[18:22]
    if code != "0000":
        raise ValueError("PLC 结束代码 %s（%s）" % (code, QL_ERR.get(code, "查 MC 协议错误码")))
    return body[22:]


def ql_parse(resp, count=1):
    """Q/L 字应答 → count 个 16 位值（每字 4 位 HEX）"""
    data = _ql_body(resp)
    out = []
    for k in range(int(count)):
        seg = data[4 * k:4 * k + 4]
        if len(seg) < 4:
            raise ValueError("Q/L 只回了 %d 个字（要 %d 个）" % (len(data) // 4, count))
        out.append(int(seg, 16))
    return out


def ql_parse_bit(resp, count=1):
    """Q/L 位应答 → count 个 0/1（每位 1 个字符）"""
    data = _ql_body(resp)
    out = []
    for k in range(int(count)):
        if k >= len(data):
            raise ValueError("Q/L 位应答不够 %d 位" % count)
        out.append(1 if data[k] in "1" else 0)
    return out


def fx_parse_auto(resp):
    """FX 被动收到的帧 → 值列表（数据段按 4 位 HEX 切，切不整就按字节转点位）"""
    try:
        body = _fx_body(resp)
    except ValueError:
        t = bytes(resp or b"").decode("ascii", "ignore").replace("\x02", "").replace(
            "\x03", "").strip()
        if len(t) < 3:
            raise ValueError("FX 应答太短")
        body = t[:-2]
    body = body.strip()
    if not body:
        raise ValueError("FX 应答没有数据")
    if len(body) % 4 == 0:
        return [int(body[4 * i:4 * i + 4], 16) for i in range(len(body) // 4)]
    if len(body) % 2 == 0:
        raw = bytes.fromhex(body)
        return [b for b in raw]
    raise ValueError("FX 应答数据不是 4 位 HEX（%r）" % body)


def ql_parse_auto(resp):
    """Q/L 被动收到的帧 → 值列表（数据段按 4 位 HEX 切，切不整就按位字符解 0/1）"""
    try:
        data = _ql_body(resp)
    except ValueError:
        t = bytes(resp or b"").decode("ascii", "ignore").replace("\x02", "").replace(
            "\x03", "").strip()
        if len(t) < 24:
            raise ValueError("Q/L 应答太短")
        data = t[22:-2] if len(t) > 24 else ""
    if not data:
        raise ValueError("Q/L 应答没有数据")
    if len(data) % 4 == 0:
        return [int(data[4 * i:4 * i + 4], 16) for i in range(len(data) // 4)]
    return [1 if ch in "1" else 0 for ch in data]