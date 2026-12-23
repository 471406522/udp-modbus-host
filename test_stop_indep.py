# -*- coding: utf-8 -*-
"""验证：停 UDP 不影响 RTU / TCP 轮询（各用各的停止信号）"""
import time

import udp_host as uh

app = uh.App()
app.root.update()
app.mb_items = [{"frame": "01 03 00 00 00 04", "kind": "u16", "scale": "1", "bias": "0",
                 "names": "A,B", "units": "", "poll": "100", "on": True}]
app._refresh_mb_summary()
app.tcp_port_var.set("502")
app._set_comm("Modbus TCP")
app._start_mb()
app._start_mt()
app._set_comm("UDP")
app._start_listen()


def run(sec):
    end = time.time() + sec
    while time.time() < end:
        app.root.update()
        time.sleep(0.03)


run(1.2)
before = (app.chans["mb"]["pkt"], app.chans["mt"]["pkt"])
app._stop_listen()                 # 只停 UDP
run(1.2)
after = (app.chans["mb"]["pkt"], app.chans["mt"]["pkt"])
print("停 UDP 前 RTU/TCP:", before, " 停之后:", after)
print("RTU 仍在轮询:", after[0] > before[0], " TCP 仍在轮询:", after[1] > before[1])

app._stop_mb()
run(0.5)
mb2 = app.chans["mb"]["pkt"]
mt2 = app.chans["mt"]["pkt"]
run(1.0)
print("停 RTU 后 TCP 继续:", app.chans["mt"]["pkt"] > mt2,
      " RTU 已停:", app.chans["mb"]["pkt"] == mb2)

app._stop_mt()
app.root.quit()
app._on_close()
print("ok-independent-stop")
