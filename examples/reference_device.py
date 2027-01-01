#!/usr/bin/env python3
"""A complete device in plain Python that follows docs/device-protocol.md. Copy it as the start for your own.

  python examples/reference_device.py --link /tmp/refdev     a software device on a virtual serial port (Linux, macOS)
  python examples/reference_device.py --serial /dev/ttyGS0   on a Raspberry Pi that is a USB serial gadget

Then put it in boards.json: {"devices": [{"type": "external", "name": "Reference device", "port": "/tmp/refdev"}]}
"""
import argparse
import json
import os
import random
import socket
import ssl
import threading
import time
import tty
import uuid
from pathlib import Path

import paho.mqtt.client as mqtt

CAPS = ["stage", "heat", "raw", "info"]
MAC = ":".join(f"{uuid.getnode() >> s & 255:02X}" for s in range(40, -1, -8))


class Device:
    def __init__(self, fd, store):
        self.fd, self.store, self.lock = fd, Path(store), threading.Lock()
        self.saved = json.loads(self.store.read_text()) if self.store.exists() else {"boots": 0, "interval_ms": 1000, "cfg": None}
        self.client, self.reset = None, "POWERON"
        self.boot()

    # ---------- serial ----------
    def emit(self, ev, **kw):
        """Events are numbered so the host can ask again for a lost one; stats carry the latest number."""
        with self.lock:
            if ev != "stats":
                self.count += 1
            line = json.dumps({"ev": ev, **kw, "i": self.count}, separators=(",", ":"))
            if ev != "stats":
                self.kept = {**dict(list(self.kept.items())[-11:]), self.count: line}
            os.write(self.fd, line.encode() + b"\n")

    def save(self):
        self.store.write_text(json.dumps(self.saved))

    def boot(self):
        self.count, self.kept = 0, {}
        self.started, self.seq, self.acked, self.pending, self.early, self.last_ts = time.monotonic(), 0, 0, {}, set(), 0
        self.clock, self.up, self.hot, self.stage, self.downs = None, False, 0, None, 0
        self.saved["boots"] += 1
        self.save()
        cfg = self.saved["cfg"] or {}
        self.emit("hello", fw="ref-1.0", reset=self.reset, boots=self.saved["boots"], nvs_ok=True, cfg=bool(cfg),
                  cid=cfg.get("cid", ""), interval_ms=self.saved["interval_ms"], mac=MAC, caps=CAPS)
        if cfg:
            self.connect(cfg)

    def reboot(self):
        if self.client:
            self.client.on_disconnect = None
            self.client.loop_stop()
            if s := self.client.socket():
                s.close()  # like a real reset: no goodbye, so the server sends the last will
        self.client, self.reset = None, "SOFTWARE"
        self.boot()

    def ms(self):
        return int((time.monotonic() - self.started) * 1000)

    def on_line(self, line):
        try:
            c = json.loads(line)
            cmd = c.pop("cmd")
        except (ValueError, KeyError, AttributeError):
            return self.emit("bad_line", len=len(line))
        if cmd == "cfg":
            self.saved["cfg"], self.saved["interval_ms"] = c, c.get("interval_ms", 1000)
            self.save()
            self.emit("cfg_saved", ok=True)
            self.reboot()
        elif cmd == "forget":
            self.saved["cfg"] = None
            self.save()
            self.emit("forgotten")
            self.reboot()
        elif cmd == "reboot":
            self.reboot()
        elif cmd == "time":
            self.clock = c["ms"] - time.monotonic() * 1000
            self.emit("time_set")
        elif cmd == "resend":
            with self.lock:
                for i in range(c["from"], c["to"] + 1):
                    if i in self.kept:
                        os.write(self.fd, self.kept[i].encode() + b"\n")
        elif cmd == "heat":
            self.hot = c.get("add", 0)
        elif cmd == "raw" and self.client:
            self.client.publish(self.saved["cfg"]["t_tele"], c["text"], qos=1)
        elif cmd == "info":
            self.emit("info", python=True)
        elif cmd == "stage":
            self.stage = {"n": c.get("n", 99), "rate": c.get("rate", 1), "pad": c.get("pad", 0), "count": c.get("count", 0),
                          "until": time.monotonic() + c.get("secs", 20), "t0": time.monotonic(), "first": 0, "last": 0,
                          "acked0": self.acked, "downs0": self.downs, "drain": None}
            self.emit("stage_start", n=self.stage["n"])

    # ---------- MQTT ----------
    def connect(self, cfg):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((cfg["host"], 9))  # sends nothing; shows which address this device has
            self.emit("wifi_up", ip=s.getsockname()[0], rssi=0, at_ms=self.ms())
        m = self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cfg["cid"])
        m.username_pw_set(cfg.get("user", ""), cfg.get("mqtt_password", ""))
        if cfg.get("ca"):
            m.tls_set_context(ssl.create_default_context(cadata=cfg["ca"]))
        if cfg.get("t_status"):
            m.will_set(cfg["t_status"], "offline", qos=1, retain=True)
        m.reconnect_delay_set(1, 2)
        m.on_connect, m.on_disconnect, m.on_message, m.on_publish = self.on_connect, self.on_down, self.on_message, self.on_ack
        m.on_subscribe = self.on_ready
        m.on_connect_fail = lambda *_: self.emit("mqtt_error", errno=0)
        m.connect_async(cfg["host"], cfg.get("port", 1883), cfg.get("keepalive", 15))
        m.loop_start()

    def on_connect(self, m, _, flags, code, props):
        cfg = self.saved["cfg"]
        if code.is_failure:
            return self.emit("mqtt_refused", code=5 if "authorized" in str(code).lower() else 4)
        topics = [(cfg[k], 1) for k in ("t_cmd", "t_conf") if cfg.get(k)]
        if topics:
            m.subscribe(topics)
        else:
            self.on_ready()
        if cfg.get("t_status"):
            m.publish(cfg["t_status"], "online", qos=1, retain=True)
        if cfg.get("t_attr"):
            a = json.dumps({"fw_version": "ref-1.0", "chip": "python", "mac": MAC, "boot": self.saved["boots"], "reset": self.reset})
            m.publish(cfg["t_attr"], (cfg.get("w_attr") or "%BODY%").replace("%BODY%", a), qos=1, retain=bool(cfg.get("attr_retain", 1)))

    def on_ready(self, *_):
        self.up = True
        self.emit("mqtt_up", at_ms=self.ms())

    def on_down(self, *_):
        if self.up:
            self.up, self.downs = False, self.downs + 1
            self.emit("mqtt_down", at_ms=self.ms())

    def on_ack(self, m, _, mid, *__):
        with self.lock:
            if self.pending.pop(mid, None):
                self.acked += 1
            else:
                self.early.add(mid)

    def on_message(self, m, _, msg):
        try:
            d = json.loads(msg.payload)
        except ValueError:
            return self.emit("bad_command")
        cfg = self.saved["cfg"]
        if (iv := find(d, "interval_ms")) is not None and 20 <= int(iv) <= 3600000:
            self.saved["interval_ms"] = int(iv)
            self.save()
            self.emit("interval", ms=int(iv))
        if led := find(d, "led"):
            cid = str(find(d, "id") or "")
            # switch a real pin here and read it back for "gpio"
            a = json.dumps({"id": cid, "led": led, "gpio": int(led == "on")}, separators=(",", ":"))
            if cfg.get("t_ack"):
                m.publish(cfg["t_ack"].replace("%RID%", msg.topic.rsplit("/", 1)[-1]),
                          (cfg.get("w_ack") or "%BODY%").replace("%BODY%", a), qos=1)
            self.emit("command", id=cid, led=led)

    # ---------- readings ----------
    def reading(self):
        cfg, st = self.saved["cfg"], self.stage
        self.seq += 1
        ts = int(time.monotonic() * 1000 + self.clock)
        if ts <= self.last_ts:
            ts = self.last_ts + 1
        self.last_ts = ts
        r = {"seq": self.seq, "ts_ms": ts, "temp": round(27 + random.random() + self.hot, 2), "hum": 61.5, "vib": 0.4, "batt": 3.9,
             "heap_free": 200000, "boot": self.saved["boots"], "stage": st["n"] if st else 0}
        if st:
            st["first"], st["last"] = st["first"] or self.seq, self.seq
            if st["pad"]:
                r["pad"] = "x" * max(0, st["pad"] - len(json.dumps(r)) - 10)
        b = json.dumps(r, separators=(",", ":"))
        info = self.client.publish(cfg["t_tele"], (cfg.get("wrap") or "%BODY%").replace("%TS%", str(ts)).replace("%BODY%", b), qos=1)
        with self.lock:
            if info.mid in self.early:  # the answer beat us to it
                self.early.discard(info.mid)
                self.acked += 1
            else:
                self.pending[info.mid] = self.seq

    def run_stage(self):
        st, now = self.stage, time.monotonic()
        made = st["last"] - st["first"] + 1 if st["first"] else 0
        if not st["drain"]:
            if now < st["until"] and not (st["count"] and made >= st["count"]):
                return True
            st["drain"], st["ms"] = now, int((now - st["t0"]) * 1000)
        with self.lock:
            pending_n = len(self.pending)
            acked_now = self.acked
        if not pending_n or now - st["drain"] > 30:
            self.emit("stage_end", n=st["n"], ms=st["ms"], first_seq=st["first"], last_seq=st["last"], made=made,
                      acked=acked_now - st["acked0"], unacked=pending_n, resent=0, disconnects=self.downs - st["downs0"],
                      drain_ms=int((now - st["drain"]) * 1000))
            self.stage = None
        return False

    def loop(self):
        buf, due, stats = b"", 0, 0
        lines = []

        def read():
            nonlocal buf
            while True:
                buf += os.read(self.fd, 4096)
                *got, buf = buf.split(b"\n")
                lines.extend(x for x in got if x.strip())

        threading.Thread(target=read, daemon=True).start()
        while True:
            while lines:
                self.on_line(lines.pop(0))
            now = time.monotonic()
            sampling = self.run_stage() if self.stage else True
            # no readings before the clock is set; they are queued while the server is away
            if self.client and self.saved["cfg"].get("t_tele") and self.clock is not None and sampling and (self.up or self.seq):
                rate = self.stage["rate"] if self.stage else 1000 / self.saved["interval_ms"]
                with self.lock:
                    pend = len(self.pending)
                if now >= due and (rate > 0 or pend < 32):
                    self.reading()
                    due = max(due + (1 / rate if rate > 0 else 0), now - 0.2)
            else:
                due = now
            if now - stats >= 1:
                stats = now
                with self.lock:
                    pend, acked_now = len(self.pending), self.acked
                self.emit("stats", up_ms=self.ms(), mqtt=self.up, seq=self.seq, acked=acked_now, waiting=pend)
            time.sleep(0.002)


def find(d, key):
    """Platforms nest the same command differently, so look for a key at any depth."""
    if isinstance(d, dict):
        if key in d:
            return d[key]
        d = list(d.values())
    for x in d if isinstance(d, list) else ():
        if (v := find(x, key)) is not None:
            return v
    return None


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--link", help="make a virtual serial port with this name")
    p.add_argument("--serial", help="use this serial device instead")
    p.add_argument("--store", default="reference_device.json", help="where settings are kept")
    a = p.parse_args()
    if a.serial:
        port = os.open(a.serial, os.O_RDWR | os.O_NOCTTY)
        tty.setraw(port)
    else:
        port, keep_open = os.openpty()
        tty.setraw(keep_open)
        name = os.ttyname(keep_open)
        if a.link:
            if os.path.islink(a.link):
                os.unlink(a.link)
            os.symlink(name, a.link)
        print("Serial port:", a.link or name, flush=True)
    Device(port, a.store).loop()
