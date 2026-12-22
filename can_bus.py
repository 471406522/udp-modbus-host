# -*- coding: utf-8 -*-
"""CAN 总线后端：一套接口，多种硬件

统一对外的东西只有三样：
  · `FRAME` = dict(id, ext, rtr, dlc, data, ts, dir, ch)   —— 上层只认这个
  · `Backend.open(bitrate, channel, mode)` / `.close()` / `.send(...)` / `.poll(n)`
  · `create(name, **kw)` + `detect()`  —— 按名字拿后端、自动找在线硬件

已实现的后端：
  virtual  虚拟回环（没硬件也能跑通界面和用例，发送即收）
  slcan    串口 SLCAN 文本协议（CANable / candleLight / 刷了 slcan 固件的板子）
  zlg      ControlCAN.dll（周立功 USBCAN-I/II、CANalyst-II 及兼容盒）
  pcan     PCANBasic.dll（PEAK PCAN-USB / PCAN-USB Pro）
  kvaser   canlib32.dll（Kvaser Leaf / U100 等）

依赖：只用标准库；SLCAN 需要 pyserial，DLL 后端需要装好对应驱动。
"""
import ctypes
import os
import sys
import threading
import time
from collections import deque

try:
    import serial
    from serial.tools import list_ports
except Exception:                       # 没装 pyserial：SLCAN 后端就用不了，其它照常
    serial = None
    list_ports = None

BITRATES = (1000000, 800000, 500000, 250000, 125000, 100000, 50000, 20000, 10000)


class CanError(Exception):
    """后端里的错误：界面直接把这句显示给用户"""


def new_frame(fid=0, ext=False, data=b"", rtr=False, ts=None, ch=0, direction="RX"):
    return {"id": int(fid) & (0x1FFFFFFF if ext else 0x7FF), "ext": bool(ext),
            "rtr": bool(rtr), "dlc": len(data or b""), "data": bytes(data or b""),
            "ts": time.time() if ts is None else float(ts), "dir": direction,
            "ch": int(ch)}


def id_text(f):
    return ("0x%08X" % f["id"]) if f.get("ext") else ("0x%03X" % f["id"])


def data_text(f):
    return "RTR" if f.get("rtr") else " ".join("%02X" % b for b in f.get("data") or b"")


def frame_label(f):
    """报文流「来源」列用：协议 + ID + 帧型 + 方向"""
    kind = "扩展帧" if f.get("ext") else "标准帧"
    if f.get("rtr"):
        kind += "/远程帧"
    return "CAN %s %s %s" % (id_text(f), kind, f.get("dir", "RX"))


# ============================================================
# 基类
# ============================================================
class Backend:
    name = "base"
    title = "通用"
    # 这台后端能做到什么：界面按这个把用不了的选项灰掉
    caps = {"ext": True, "rtr": True, "fd": False, "filter": False,
            "listen_only": False, "multi_ch": False}

    def __init__(self):
        self.rxq = deque(maxlen=20000)
        self.thread = None
        self.opened = False
        self.channel = 0
        self.bitrate = 500000
        self.last_err = ""
        self._stop = threading.Event()

    # ---- 子类实现这四个 ----
    def _do_open(self, bitrate, mode):
        raise CanError("%s 后端没有实现打开" % self.title)

    def _do_close(self):
        pass

    def _do_send(self, fid, ext, data, rtr=False):
        raise CanError("%s 后端不支持发送" % self.title)

    def _read_one(self):
        return None

    @classmethod
    def probe(cls):
        """自动识别用：找到设备返回一句说明，找不到返回空串"""
        return ""

    # ---- 对外 ----
    def open(self, bitrate=500000, channel=0, mode="normal"):
        if self.opened:
            return self
        self.bitrate = int(bitrate)
        self.channel = int(channel)
        self.last_err = ""
        self._stop.clear()
        self._do_open(self.bitrate, mode)
        self.opened = True
        self.thread = threading.Thread(target=self._loop, name="can-rx-%s" % self.name,
                                       daemon=True)
        self.thread.start()
        return self

    def close(self):
        self._stop.set()
        try:
            self._do_close()
        except Exception:
            pass
        self.opened = False
        t, self.thread = self.thread, None
        if t is not None and t.is_alive():
            t.join(0.6)

    def send(self, fid, ext, data, rtr=False, direction="TX"):
        if not self.opened:
            raise CanError("还没打开 %s" % self.title)
        ok = self._do_send(int(fid), bool(ext), bytes(data or b""), bool(rtr))
        if ok is False:
            raise CanError("发送失败：%s" % (self.last_err or "设备没应答"))
        return True

    def poll(self, n=200):
        out = []
        while self.rxq and len(out) < n:
            out.append(self.rxq.popleft())
        return out

    def state_text(self):
        if not self.opened:
            return "未打开"
        if self.last_err:
            return "异常：%s" % self.last_err
        return "已打开 · %s · %d kbps · 通道 %d" % (self.title, self.bitrate // 1000,
                                                  self.channel)

    def _loop(self):
        while not self._stop.is_set():
            try:
                f = self._read_one()
            except Exception as e:            # 设备拔掉之类：记下来，别让线程炸掉
                self.last_err = str(e)[:120]
                time.sleep(0.3)
                continue
            if f:
                self.rxq.append(f)
            else:
                time.sleep(0.002)


# ============================================================
# 1) 虚拟回环
# ============================================================
class VirtualBackend(Backend):
    name = "virtual"
    title = "虚拟回环"
    caps = {"ext": True, "rtr": True, "fd": True, "filter": True,
            "listen_only": True, "multi_ch": False}

    def _do_open(self, bitrate, mode):
        return True

    def _do_close(self):
        pass

    def _do_send(self, fid, ext, data, rtr=False):
        self.rxq.append(new_frame(fid, ext, data, rtr, ch=self.channel, direction="TX"))
        return True

    def inject(self, fid, ext=False, data=b"", rtr=False):
        """用例 / 演示用：往接收队列里塞一帧，等同外部设备发过来"""
        self.rxq.append(new_frame(fid, ext, data, rtr, ch=self.channel, direction="RX"))
        return True


# ============================================================
# 2) 串口 SLCAN
# ============================================================
class SlcanBackend(Backend):
    name = "slcan"
    title = "SLCAN 串口"
    caps = {"ext": True, "rtr": True, "fd": False, "filter": False,
            "listen_only": True, "multi_ch": False}
    SPEED_CODE = {1000000: 8, 800000: 7, 500000: 6, 250000: 5,
                  125000: 4, 100000: 3, 50000: 2, 20000: 1, 10000: 0}

    def __init__(self, port="", serial_baud=115200, ports=None):
        super().__init__()
        self.port = port or ""
        self.serial_baud = int(serial_baud)
        self.sp = None
        self._buf = b""
        self._ports = ports

    def _do_open(self, bitrate, mode):
        if serial is None:
            raise CanError("没装 pyserial（pip install pyserial），SLCAN 用不了")
        port = self.port
        if not port:
            found = self.detect_ports()
            if not found:
                raise CanError("没找到 SLCAN 设备：串口列表为空")
            port = found[0]
            self.port = port
        code = self.SPEED_CODE.get(int(bitrate))
        if code is None:
            raise CanError("SLCAN 不支持 %d kbps" % (int(bitrate) // 1000))
        try:
            self.sp = serial.Serial(port, self.serial_baud, timeout=0.05,
                                    write_timeout=0.4)
        except Exception as e:
            raise CanError("打开 %s 失败：%s" % (port, e))
        time.sleep(0.08)
        self.sp.reset_input_buffer()
        self._cmd("C\r")                      # 关掉再配，避免上一次的设置残留
        self._cmd("S%d\r" % code)
        if mode == "listen_only":
            self._cmd("L\r")
        self._cmd("O\r")                      # 打开总线
        self._buf = b""

    def _cmd(self, s):
        try:
            self.sp.write(s.encode("ascii"))
            self.sp.flush()
        except Exception as e:
            raise CanError("串口写失败：%s" % e)
        time.sleep(0.05)

    def _do_close(self):
        sp, self.sp = self.sp, None
        if sp is not None:
            try:
                sp.write(b"C\r")
                sp.flush()
            except Exception:
                pass
            try:
                sp.close()
            except Exception:
                pass

    def _do_send(self, fid, ext, data, rtr=False):
        if self.sp is None:
            return False
        d = bytes(data or b"")[:8]
        if rtr:
            s = ("r%03X0\r" % fid) if not ext else ("R%08X0\r" % fid)
        elif ext:
            s = "T%08X%d%s\r" % (fid, len(d), "".join("%02X" % b for b in d))
        else:
            s = "t%03X%d%s\r" % (fid, len(d), "".join("%02X" % b for b in d))
        try:
            self.sp.write(s.encode("ascii"))
            self.sp.flush()
        except Exception as e:
            self.last_err = str(e)[:120]
            return False
        return True

    def _read_one(self):
        sp = self.sp
        if sp is None:
            return None
        chunk = sp.read(max(1, sp.in_waiting or 1))
        if not chunk:
            return None
        self._buf += chunk
        if b"\r" not in self._buf:
            if len(self._buf) > 4096:
                self._buf = b""
            return None
        line, self._buf = self._buf.split(b"\r", 1)
        return self._parse(line.decode("ascii", "replace").strip())

    def _parse(self, s):
        if not s:
            return None
        t = s[0]
        try:
            if t == "t":
                fid = int(s[1:4], 16)
                dlc = int(s[4], 16)
                data = bytes.fromhex(s[5:5 + dlc * 2] or "")
                return new_frame(fid, False, data, ch=self.channel)
            if t == "T":
                fid = int(s[1:9], 16)
                dlc = int(s[9], 16)
                data = bytes.fromhex(s[10:10 + dlc * 2] or "")
                return new_frame(fid, True, data, ch=self.channel)
            if t == "r":
                return new_frame(int(s[1:4], 16), False, b"", True, ch=self.channel)
            if t == "R":
                return new_frame(int(s[1:9], 16), True, b"", True, ch=self.channel)
            if t in ("z", "Z", "b", "e", "f"):
                self.last_err = "总线状态：%s" % s
        except Exception:
            return None
        return None

    # ---- 端口探测 ----
    @staticmethod
    def detect_ports():
        """扫一遍串口，能对上 SLCAN 握手（V 回 Vxxxx）的挑出来"""
        if serial is None or list_ports is None:
            return []
        out = []
        for p in list_ports.comports():
            port = getattr(p, "device", "")
            if not port:
                continue
            try:
                sp = serial.Serial(port, 115200, timeout=0.25, write_timeout=0.25)
                sp.reset_input_buffer()
                sp.write(b"V\r")
                sp.flush()
                time.sleep(0.12)
                ans = sp.read(32).decode("ascii", "replace")
                sp.close()
            except Exception:
                continue
            if ans.strip().upper().startswith("V") and len(ans.strip()) <= 8:
                out.append(port)
        return out

    @classmethod
    def probe(cls):
        ports = cls.detect_ports()
        return ("找到 SLCAN：%s" % "、".join(ports)) if ports else ""


# ============================================================
# 3) 周立功 / CANalyst-II（ControlCAN.dll）
# ============================================================
class _VCI_INIT_CONFIG(ctypes.Structure):
    _fields_ = [("AccCode", ctypes.c_uint32), ("AccMask", ctypes.c_uint32),
                ("Reserved", ctypes.c_uint32), ("Filter", ctypes.c_ubyte),
                ("Timing0", ctypes.c_ubyte), ("Timing1", ctypes.c_ubyte),
                ("Mode", ctypes.c_ubyte)]


class _VCI_CAN_OBJ(ctypes.Structure):
    _fields_ = [("ID", ctypes.c_uint32), ("TimeStamp", ctypes.c_uint32),
                ("TimeFlag", ctypes.c_ubyte), ("SendType", ctypes.c_ubyte),
                ("RemoteFlag", ctypes.c_ubyte), ("ExternFlag", ctypes.c_ubyte),
                ("DataLen", ctypes.c_ubyte), ("Data", ctypes.c_ubyte * 8),
                ("Reserved", ctypes.c_ubyte * 3)]


class ControlCanBackend(Backend):
    name = "zlg"
    title = "ControlCAN（周立功 / CANalyst-II）"
    caps = {"ext": True, "rtr": True, "fd": False, "filter": True,
            "listen_only": True, "multi_ch": True}
    DEV_TYPE = 4                 # 4 = USBCAN-2 / CANalyst-II；3 = USBCAN-1
    TIMING = {1000000: (0x00, 0x14), 800000: (0x00, 0x16), 500000: (0x00, 0x1C),
              250000: (0x01, 0x1C), 125000: (0x03, 0x1C), 100000: (0x04, 0x1C),
              50000: (0x09, 0x1C), 20000: (0x18, 0x1C), 10000: (0x31, 0x1C)}
    ERR = {0: "正常", 1: "打开设备失败", 2: "设备已被打开", 3: "设备未打开",
           4: "加载库失败", 5: "不支持的设备类型"}

    def __init__(self, dev_type=4, dev_index=0, dll=None):
        super().__init__()
        self.dev_type = int(dev_type)
        self.dev_index = int(dev_index)
        self.dll = None
        self.dll_path = dll or ""
        self._inited = set()

    # ---- DLL ----
    def _load(self):
        if self.dll is not None:
            return self.dll
        names = [self.dll_path] if self.dll_path else []
        names += ["ControlCAN.dll"]
        base = os.path.dirname(os.path.abspath(sys.argv[0]))
        names = [n for n in names if n]
        last = ""
        for n in names:
            for cand in (n, os.path.join(base, n), os.path.join(base, "dll", n)):
                try:
                    self.dll = ctypes.WinDLL(cand)
                    return self.dll
                except Exception as e:
                    last = str(e)
        raise CanError("找不到 ControlCAN.dll（放在程序目录或系统 PATH 里）%s" % last)

    def _call(self, fn, *args):
        d = self._load()
        return getattr(d, fn)(*args)

    def _do_open(self, bitrate, mode):
        t0, t1 = self.TIMING.get(int(bitrate), (None, None))
        if t0 is None:
            raise CanError("不支持 %d kbps（ControlCAN）" % (int(bitrate) // 1000))
        try:
            self._load()
        except CanError:
            raise
        r = self._call("VCI_OpenDevice", ctypes.c_uint32(self.dev_type),
                       ctypes.c_uint32(self.dev_index), 0)
        if r != 1:
            raise CanError("打开设备失败：%s（设备号 %d）" % (self.ERR.get(r, "错误码 %s" % r),
                                                        self.dev_index))
        hw = b"\x00" * 64
        try:
            self._call("VCI_ReadBoardInfo", ctypes.c_uint32(self.dev_type),
                       ctypes.c_uint32(self.dev_index), ctypes.byref(ctypes.c_char_p(hw)))
        except Exception:
            pass
        cfg = _VCI_INIT_CONFIG(0, 0xFFFFFFFF, 0, 0, t0, t1, 1 if mode == "listen_only" else 0)
        r = self._call("VCI_InitCAN", ctypes.c_uint32(self.dev_type),
                       ctypes.c_uint32(self.dev_index), ctypes.c_uint32(self.channel),
                       ctypes.byref(cfg))
        if r != 1:
            self._call("VCI_CloseDevice", ctypes.c_uint32(self.dev_type),
                       ctypes.c_uint32(self.dev_index))
            raise CanError("初始化通道 %d 失败（错误码 %s）" % (self.channel, r))
        r = self._call("VCI_StartCAN", ctypes.c_uint32(self.dev_type),
                       ctypes.c_uint32(self.dev_index), ctypes.c_uint32(self.channel))
        if r != 1:
            raise CanError("启动通道 %d 失败（错误码 %s）" % (self.channel, r))
        self._inited.add(self.channel)

    def _do_close(self):
        try:
            self._call("VCI_ResetCAN", ctypes.c_uint32(self.dev_type),
                       ctypes.c_uint32(self.dev_index), ctypes.c_uint32(self.channel))
        except Exception:
            pass
        try:
            self._call("VCI_CloseDevice", ctypes.c_uint32(self.dev_type),
                       ctypes.c_uint32(self.dev_index))
        except Exception:
            pass
        self._inited.clear()

    def _do_send(self, fid, ext, data, rtr=False):
        d = bytes(data or b"")[:8]
        obj = _VCI_CAN_OBJ()
        obj.ID = fid
        obj.SendType = 0
        obj.RemoteFlag = 1 if rtr else 0
        obj.ExternFlag = 1 if ext else 0
        obj.DataLen = len(d)
        for i, b in enumerate(d):
            obj.Data[i] = b
        ctypes.memmove(ctypes.byref(obj.Data), d, len(d))
        n = self._call("VCI_Transmit", ctypes.c_uint32(self.dev_type),
                       ctypes.c_uint32(self.dev_index), ctypes.c_uint32(self.channel),
                       ctypes.byref(obj), ctypes.c_uint32(1))
        if n != 1:
            self.last_err = "VCI_Transmit 返回 %s" % n
            return False
        return True

    def _read_one(self):
        buf = (_VCI_CAN_OBJ * 64)()
        n = self._call("VCI_Receive", ctypes.c_uint32(self.dev_type),
                       ctypes.c_uint32(self.dev_index), ctypes.c_uint32(self.channel),
                       ctypes.byref(buf), ctypes.c_uint32(64), ctypes.c_int(10))
        if not n or n < 0:
            return None
        f = buf[0]
        data = bytes(bytearray(f.Data)[:max(0, min(8, f.DataLen))]) if not f.RemoteFlag else b""
        return new_frame(f.ID, bool(f.ExternFlag), data, bool(f.RemoteFlag),
                         ch=self.channel)

    @classmethod
    def probe(cls):
        b = cls()
        try:
            b._load()
        except Exception:
            return ""
        for dt in (4, 3, 20, 21):
            try:
                r = b._call("VCI_OpenDevice", ctypes.c_uint32(dt), ctypes.c_uint32(0), 0)
            except Exception:
                continue
            if r == 1:
                try:
                    b._call("VCI_CloseDevice", ctypes.c_uint32(dt), ctypes.c_uint32(0))
                except Exception:
                    pass
                return "找到 ControlCAN 设备（设备类型 %d，设备号 0）" % dt
        return ""


# ============================================================
# 4) PEAK PCAN（PCANBasic.dll）
# ============================================================
class _TPCANMsg(ctypes.Structure):
    _fields_ = [("ID", ctypes.c_uint32), ("MSGTYPE", ctypes.c_ubyte),
                ("LEN", ctypes.c_ubyte), ("DATA", ctypes.c_ubyte * 8)]


class _TPCANTimestamp(ctypes.Structure):
    _fields_ = [("millis", ctypes.c_uint32), ("millis_overflow", ctypes.c_uint16),
                ("micros", ctypes.c_uint16)]


class PcanBackend(Backend):
    name = "pcan"
    title = "PEAK PCAN-USB"
    caps = {"ext": True, "rtr": True, "fd": False, "filter": True,
            "listen_only": True, "multi_ch": False}
    BAUD = {1000000: 0x0014, 800000: 0x0016, 500000: 0x001C, 250000: 0x011C,
            125000: 0x031C, 100000: 0x432F, 95000: 0xC34E, 50000: 0x472F,
            20000: 0x532F, 10000: 0x672F}
    MSG_EXT = 0x02
    MSG_RTR = 0x01
    HANDLES = {"PCAN_USBBUS1": 0x51, "PCAN_USBBUS2": 0x52,
               "PCAN_USBBUS3": 0x53, "PCAN_USBBUS4": 0x54}
    ERR = {0: "正常", 1: "初始化失败", 2: "未初始化", 3: "发送队列满",
           4: "硬件出错", 5: "设备不存在", 6: "设备被占用"}

    def __init__(self, handle=0x51, dll=None):
        super().__init__()
        self.handle = int(handle)
        self.dll = None
        self.dll_path = dll or ""

    def _load(self):
        if self.dll is not None:
            return self.dll
        base = os.path.dirname(os.path.abspath(sys.argv[0]))
        for n in ([self.dll_path] if self.dll_path else []) + ["PCANBasic.dll"]:
            for cand in (n, os.path.join(base, n)):
                try:
                    self.dll = ctypes.WinDLL(cand)
                    return self.dll
                except Exception:
                    last = sys.exc_info()[1]
        raise CanError("找不到 PCANBasic.dll（装 PCAN-Basic 驱动包）")

    def _do_open(self, bitrate, mode):
        d = self._load()
        baud = self.BAUD.get(int(bitrate))
        if baud is None:
            raise CanError("不支持 %d kbps（PCAN）" % (int(bitrate) // 1000))
        r = d.CAN_Initialize(ctypes.c_uint16(self.handle), ctypes.c_uint16(baud),
                             ctypes.c_uint32(0), ctypes.c_uint32(0), ctypes.c_uint32(0))
        if r != 0:
            raise CanError("CAN_Initialize 失败：%s（句柄 0x%X）" % (self.ERR.get(r, r),
                                                              self.handle))
        if mode == "listen_only":
            try:                              # PCAN 的只听模式：参数 0x03 落到 CAN_ListenOnly
                d.CAN_SetValue(ctypes.c_uint16(self.handle), ctypes.c_uint8(0x03),
                               ctypes.c_void_p(), ctypes.c_uint32(0))
            except Exception:
                pass

    def _do_close(self):
        d = self.dll
        if d is None:
            return
        try:
            d.CAN_Uninitialize(ctypes.c_uint16(self.handle))
        except Exception:
            pass

    def _do_send(self, fid, ext, data, rtr=False):
        d = self._load()
        msg = _TPCANMsg()
        msg.ID = fid
        msg.MSGTYPE = (self.MSG_EXT if ext else 0) | (self.MSG_RTR if rtr else 0)
        payload = bytes(data or b"")[:8]
        msg.LEN = len(payload)
        ctypes.memmove(ctypes.byref(msg.DATA), payload, len(payload))
        r = d.CAN_Write(ctypes.c_uint16(self.handle), ctypes.byref(msg))
        if r != 0:
            self.last_err = "CAN_Write：%s" % self.ERR.get(r, r)
            return False
        return True

    def _read_one(self):
        d = self.dll
        if d is None:
            return None
        msg = _TPCANMsg()
        ts = _TPCANTimestamp()
        while True:
            r = d.CAN_Read(ctypes.c_uint16(self.handle), ctypes.byref(msg),
                           ctypes.byref(ts))
            if r != 0:
                return None
            if msg.MSGTYPE & 0x04:            # 状态帧，不当数据
                continue
            data = bytes(bytearray(msg.DATA)[:min(8, msg.LEN)])
            t = ts.millis / 1000.0 + ts.micros / 1e6
            return new_frame(msg.ID, bool(msg.MSGTYPE & self.MSG_EXT), data,
                             bool(msg.MSGTYPE & self.MSG_RTR), ts=t, ch=self.channel)

    @classmethod
    def probe(cls):
        b = cls()
        try:
            b._load()
        except Exception:
            return ""
        for name, h in cls.HANDLES.items():
            try:
                r = b._load().CAN_Initialize(ctypes.c_uint16(h), ctypes.c_uint16(0x001C),
                                             ctypes.c_uint32(0), ctypes.c_uint32(0),
                                             ctypes.c_uint32(0))
            except Exception:
                continue
            if r == 0:
                try:
                    b.dll.CAN_Uninitialize(ctypes.c_uint16(h))
                except Exception:
                    pass
                return "找到 PCAN 设备：%s" % name
        return ""


# ============================================================
# 5) Kvaser（canlib32.dll）
# ============================================================
class KvaserBackend(Backend):
    name = "kvaser"
    title = "Kvaser（canlib）"
    caps = {"ext": True, "rtr": True, "fd": False, "filter": True,
            "listen_only": True, "multi_ch": True}
    BAUD = {1000000: -1, 500000: -2, 250000: -3, 125000: -4, 100000: -5,
            62000: -6, 50000: -7, 10000: -8, 800000: -9, 83000: -10}
    FLAG_RTR = 0x0001
    FLAG_STD = 0x0002
    FLAG_EXT = 0x0004
    FLAG_ERR = 0x0020

    def __init__(self, channel=0, dll=None):
        super().__init__()
        self.channel = int(channel)
        self.dll = None
        self.dll_path = dll or ""
        self.handle = None

    def _load(self):
        if self.dll is not None:
            return self.dll
        base = os.path.dirname(os.path.abspath(sys.argv[0]))
        for n in ([self.dll_path] if self.dll_path else []) + ["canlib32.dll"]:
            for cand in (n, os.path.join(base, n)):
                try:
                    self.dll = ctypes.WinDLL(cand)
                    return self.dll
                except Exception:
                    last = sys.exc_info()[1]
        raise CanError("找不到 canlib32.dll（装 Kvaser 驱动）")

    def _do_open(self, bitrate, mode):
        d = self._load()
        freq = self.BAUD.get(int(bitrate))
        if freq is None:
            raise CanError("不支持 %d kbps（Kvaser）" % (int(bitrate) // 1000))
        flags = 1 if mode == "listen_only" else 0     # canOPEN_SILENT
        h = d.canOpenChannel(ctypes.c_int(self.channel), ctypes.c_int(flags))
        if h < 0:
            raise CanError("canOpenChannel 失败（%d）：通道 %d 打不开" % (h, self.channel))
        self.handle = h
        r = d.canSetBusParams(ctypes.c_int(h), ctypes.c_long(freq), ctypes.c_uint(0),
                              ctypes.c_uint(0), ctypes.c_uint(0), ctypes.c_uint(0),
                              ctypes.c_uint(0))
        if r < 0:
            raise CanError("canSetBusParams 失败（%d）：不支持 %d kbps" % (r, int(bitrate) // 1000))
        r = d.canBusOn(ctypes.c_int(h))
        if r < 0:
            raise CanError("canBusOn 失败（%d）" % r)

    def _do_close(self):
        d, h = self.dll, self.handle
        self.handle = None
        if d is None or h is None:
            return
        try:
            d.canBusOff(ctypes.c_int(h))
        except Exception:
            pass
        try:
            d.canClose(ctypes.c_int(h))
        except Exception:
            pass

    def _do_send(self, fid, ext, data, rtr=False):
        d = self._load()
        payload = bytes(data or b"")[:8]
        flags = (self.FLAG_EXT if ext else self.FLAG_STD) | (self.FLAG_RTR if rtr else 0)
        buf = ctypes.create_string_buffer(payload, max(8, len(payload)))
        r = d.canWrite(ctypes.c_int(self.handle), ctypes.c_long(fid), buf,
                       ctypes.c_uint(len(payload)), ctypes.c_uint(flags))
        if r < 0:
            self.last_err = "canWrite 失败（%d）" % r
            return False
        return True

    def _read_one(self):
        d = self.dll
        if d is None or self.handle is None:
            return None
        fid = ctypes.c_long(0)
        buf = ctypes.create_string_buffer(8)
        dlc = ctypes.c_uint(0)
        flags = ctypes.c_uint(0)
        t = ctypes.c_ulong(0)
        r = d.canRead(ctypes.c_int(self.handle), ctypes.byref(fid), buf,
                      ctypes.byref(dlc), ctypes.byref(flags), ctypes.byref(t))
        if r < 0:
            return None
        if flags.value & self.FLAG_ERR:
            return None
        data = bytes(buf.raw[:min(8, dlc.value)])
        return new_frame(fid.value, bool(flags.value & self.FLAG_EXT), data,
                         bool(flags.value & self.FLAG_RTR),
                         ts=t.value / 1000.0 if t.value else None, ch=self.channel)

    @classmethod
    def probe(cls):
        b = cls()
        try:
            h = b._load().canOpenChannel(ctypes.c_int(0), ctypes.c_int(0))
        except Exception:
            return ""
        if h < 0:
            return ""
        try:
            b.dll.canClose(ctypes.c_int(h))
        except Exception:
            pass
        return "找到 Kvaser 设备（通道 0）"


# ============================================================
# 工厂 / 自动识别
# ============================================================
BACKENDS = {
    "virtual": (VirtualBackend, "虚拟回环（无硬件也能演示）"),
    "slcan": (SlcanBackend, "SLCAN 串口（CANable / candleLight）"),
    "zlg": (ControlCanBackend, "周立功 / CANalyst-II（ControlCAN.dll）"),
    "pcan": (PcanBackend, "PEAK PCAN-USB（PCANBasic.dll）"),
    "kvaser": (KvaserBackend, "Kvaser（canlib32.dll）"),
}
ORDER = ("zlg", "pcan", "kvaser", "slcan")


def create(name, **kw):
    name = (name or "virtual").lower()
    ent = BACKENDS.get(name)
    if not ent:
        raise CanError("没有这个后端：%s" % name)
    cls = ent[0]
    return cls(**kw) if kw else cls()


def detect():
    """按 ControlCAN → PCAN → Kvaser → SLCAN 的顺序找在线硬件；都没有就返回虚拟回环"""
    for name in ORDER:
        cls = BACKENDS[name][0]
        try:
            info = cls.probe()
        except Exception:
            continue
        if info:
            return name, info
    return "virtual", "没找到 CAN 硬件，先用虚拟回环"