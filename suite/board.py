"""A real ESP32 (classic, S2, S3 or C3): build, flash, drive over USB serial, and serve OTA images."""
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import serial

from .core import Blocked

ROOT = Path(__file__).resolve().parent.parent
FW = ROOT / "firmware"
VERSIONS = {"base": "1.0.0", "good": "1.1.0", "crash": "1.2.0-crash", "hang": "1.3.0-hang", "badcred": "1.4.0-badcred"}

# chip family -> PlatformIO board, default LED pin, flags for a board whose USB socket goes straight to the chip
CHIPS = {"ESP32": ("esp32dev", 2, None),
         "ESP32-S2": ("esp32-s2-saola-1", 2, None),
         "ESP32-S3": ("esp32-s3-devkitc-1", 2, "-DARDUINO_USB_CDC_ON_BOOT=1"),
         "ESP32-C3": ("esp32-c3-devkitm-1", 3, "-DARDUINO_USB_MODE=1 -DARDUINO_USB_CDC_ON_BOOT=1")}


def family(chip):
    """'ESP32-D0WD-V3' -> 'ESP32', 'ESP32-S3 (QFN56)' -> 'ESP32-S3'."""
    m = re.match(r"ESP32-?([SCHP]\d+)", chip.upper())
    return f"ESP32-{m[1]}" if m else "ESP32"


def find_pio():
    here = Path(sys.executable).parent / "pio"
    return shutil.which("pio") or next((str(p) for p in (here, Path.home() / ".local/bin/pio") if p.exists()), None)


def toolchain(chip, native_usb=False, led_pin=None):
    """Returns (build id, output folder, environment for PlatformIO)."""
    fam = family(chip)
    if fam not in CHIPS:
        raise Blocked(f"no test firmware for {fam}; supported: {', '.join(CHIPS)}. "
                      "Any other device can join with its own firmware, see docs/device-protocol.md")
    board, led, native = CHIPS[fam]
    if native_usb and not native:
        raise Blocked(f"{fam} is only supported through a USB-to-serial chip")
    flags = f"-DLED_PIN={led if led_pin is None else int(led_pin)}" + (f" {native}" if native_usb else "")
    src = b"".join((FW / f).read_bytes() for f in ("platformio.ini", "src/main.cpp")) + f"{board} {flags}".encode()
    build = hashlib.sha256(src).hexdigest()[:10]
    # outside the project: PlatformIO is slow on NTFS
    out = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "iot-proving-ground" / fam.lower()
    out.mkdir(parents=True, exist_ok=True)
    return build, out, {**os.environ, "E2E_BUILD_DIR": str(out), "E2E_BUILD": build, "E2E_PIO_BOARD": board, "E2E_FLAGS": flags}


def read_secrets():
    out, f = {}, Path(os.environ.get("E2E_SECRETS", ROOT / "secrets.env"))
    if f.exists():
        for line in f.read_text().splitlines():
            k, eq, v = line.strip().partition("=")
            if eq and not k.startswith("#"):
                v = v.strip()
                out[k.strip()] = v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'" else v
    return out


def lan_ip(cfg):
    if cfg != "auto":
        return cfg
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))  # sends nothing; only picks the outgoing interface
        return s.getsockname()[0]


class Board:
    label = "ESP32 board"
    caps = {"stage", "load", "heat", "raw", "info", "halt", "ota"}  # what the device can do beyond the basics

    def __init__(self, rec, cfg, info):
        self.rec, self.cfg, self.info, self.port = rec, cfg, info, info["by_id"]
        self.baud = info.get("baud") or 115200
        self.clock_ok = True  # until a greeting says it restarted
        self.ip = lan_ip(cfg["lan_ip"])
        sec = read_secrets()
        self.ssid, self.wpass = sec.get("WIFI_SSID", ""), sec.get("WIFI_PASSWORD", "")
        self.wifi_list = [(self.ssid, self.wpass)] if self.ssid else []
        if sec.get("WIFI_SSID_2"):
            self.wifi_list.append((sec["WIFI_SSID_2"], sec.get("WIFI_PASSWORD_2", "")))
        if not self.wifi_list:
            raise Blocked("no Wi-Fi details: fill in secrets.env")
        rec.secrets = [x for pair in self.wifi_list for x in pair if len(x) > 3]
        self.cv = threading.Condition()
        self.events, self.hello, self.stats = [], None, None
        self.s, self.paused, self.closed, self.halted = None, False, False, False
        self.lock = threading.Lock()
        self.images = {}
        self.server = None
        self.seen, self.top = set(), 0  # event numbers since the last boot
        self.pings, self.ping_proc, self.lost_lines = [], None, 0

    # ---------- build & flash ----------
    def prepare(self):
        pio = find_pio()
        if not pio:
            raise Blocked("PlatformIO is missing: run ./run.sh --setup")
        build, out, env = toolchain(self.info["chip"], self.info.get("native_usb"), self.info.get("led_pin"))
        stamp = out / "built"

        def run(*args):
            r = subprocess.run([pio, "run", "-d", str(FW), *args], env=env, capture_output=True, text=True, timeout=1200)
            self.rec.log(f"pio {' '.join(args) or 'build'}: exit {r.returncode}", output=r.stdout[-3000:])
            if r.returncode:
                raise RuntimeError(f"firmware step failed: {(r.stderr or r.stdout)[-1200:]}")
        if not stamp.exists() or stamp.read_text() != build:
            self.rec.log("building the five firmware images")
            run()
            stamp.write_text(build)
        for v in VERSIONS:
            data = (out / "build" / v / "firmware.bin").read_bytes()
            self.images[v] = {"data": data, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
        self._open()
        threading.Thread(target=self._reader, daemon=True).start()
        mark = self.mark()
        self.reset()
        try:
            h = self.wait("hello", mark, 6)
        except TimeoutError:
            h = {}
        if (h.get("fw"), h.get("build")) != (VERSIONS["base"], build):
            self.rec.log("flashing the base firmware over USB")
            self._pause()
            run("-e", "base", "-t", "upload", "--upload-port", self.port)
            mark = self.mark()
            self._resume()
            self.reset()
            h = self.wait("hello", mark, 10)
        self._serve()
        # prove the whole path early, with a clear message, rather than failing 20 tests
        up, last_why = None, []
        for idx, (ssid, wpass) in enumerate(self.wifi_list):
            self.ssid, self.wpass = ssid, wpass
            mark = self.mark()
            self._configure({"host": self.ip, "port": 9, "user": "x", "mqtt_password": "x", "cid": "wifi-check"})
            try:
                up = self.wait("wifi_up", mark, 30)
                if idx > 0:
                    self.rec.log(f"connected using backup Wi-Fi ({idx + 1}/{len(self.wifi_list)})", source="board")
                break
            except TimeoutError:
                last_why = [e.get("reason") for e in self.since(mark) if e["ev"] == "wifi_down"]
                if idx + 1 < len(self.wifi_list):
                    self.rec.log(f"primary Wi-Fi failed (reason codes {last_why}); trying backup Wi-Fi", level="warn", source="board")
        if not up:
            raise Blocked(f"board could not join the Wi-Fi in secrets.env (reason codes {last_why}; "
                          "15, 2 or 202 usually mean a wrong password, 201 that the network was not found)")
        threading.Thread(target=self._ping, args=(up["ip"],), daemon=True).start()
        self.send(cmd="info")
        base = self.wait("info", mark, 5)
        return {"build": build, "hello": h, "wifi": up, "baseline": base, "lan_ip": self.ip,
                "images": {v: {k: i[k] for k in ("sha256", "bytes")} for v, i in self.images.items()}}

    def _serve(self):
        board = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                board.rec.log(f"firmware server: {self.client_address[0]} {fmt % a}", source="ota")

            def do_GET(self):
                img = board.images.get(self.path.strip("/").removesuffix(".bin"))
                data, start = img["data"] if img else b"", 0
                rng = self.headers.get("Range", "")
                if img and rng.startswith("bytes=") and rng.endswith("-"):
                    start = min(int(rng[6:-1]), len(data))
                self.send_response(404 if not img else 206 if start else 200)
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                self.send_header("Content-Length", str(len(data) - start))
                self.end_headers()
                try:
                    self.wfile.write(data[start:])
                except OSError as e:
                    board.rec.log(f"firmware download broke off: {e}", level="warn", source="ota")
        self.server = ThreadingHTTPServer((self.ip, self.cfg["ports"]["firmware"]), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    # ---------- serial ----------
    def _open(self):
        s = serial.Serial()
        s.port, s.baudrate, s.timeout, s.write_timeout, s.exclusive = self.port, self.baud, 0.2, 5, True
        s.dtr, s.rts = False, self.halted
        s.open()
        time.sleep(0.3)  # the CP2102 can repeat junk right after opening
        s.reset_input_buffer()
        self.s = s

    def _pause(self):
        self.paused = True
        with self.lock:
            self.s.close()
        time.sleep(0.5)

    def _resume(self):
        self._open()
        self.paused = False

    def _reader(self):
        buf, last, repeats = b"", None, 0
        while not self.closed:
            if self.paused:
                time.sleep(0.05)
                continue
            try:
                buf += self.s.read(self.s.in_waiting or 1)
            except (OSError, TypeError, termios.error):
                if self.closed or self.paused:
                    continue
                self.rec.log("serial port gone (board unplugged?)", level="warn", source="board")
                self._add({"ev": "unplugged"})
                buf = self._replugged() or b""
                continue
            *lines, buf = buf.split(b"\n")
            buf = buf[-4096:]
            for raw in lines:
                text = raw.decode("utf-8", "replace").strip()
                i = text.find('{"ev"')
                try:
                    ev = json.loads(text[i:]) if i >= 0 else None
                except ValueError:
                    ev = None
                if ev:
                    self.rec.serial("RECV", ev, show=ev["ev"] != "stats")
                    self._event(ev)
                elif text:
                    if text == last:  # collapse repeated junk
                        repeats += 1
                        continue
                    if repeats:
                        self.rec.serial("RECV", {"raw": f"(previous line repeated {repeats} times)"})
                    last, repeats = text, 0
                    self.rec.serial("RECV", {"raw": text[:500]})

    def _replugged(self):
        """Wait for the board to come back. A port opened right after it appears can give junk or nothing, so insist on a readable event."""
        while not self.closed:
            time.sleep(0.2)
            got = b""
            try:
                with self.lock:
                    self.s.close()
                if not os.path.exists(self.port):
                    continue
                time.sleep(1)
                with self.lock:
                    self._open()
                    self.s.baudrate = 9600  # changing the speed makes the driver really set it
                    self.s.baudrate = self.baud
                end = time.time() + 6  # the board reports once a second
                while not self.halted and not (b'{"ev"' in got and got.endswith(b"\n")):
                    if self.closed or time.time() > end:
                        raise OSError(f"no readable event, {len(got)} bytes, starting {got[:16].hex() or 'empty'}")
                    got = (got + self.s.read(self.s.in_waiting or 1))[-65536:]
            except (OSError, termios.error, TypeError) as e:
                self.rec.log(f"USB not ready yet ({e}); trying again", level="warn", source="board")
                continue
            # it counts its lines from 1 again; forgetting the old ones makes us ask for any we missed, such as its greeting
            self.seen, self.top = set(), 0
            self.rec.log("board is back on USB", source="board")
            self._add({"ev": "plugged"})
            return got

    def _event(self, ev):
        i = ev.get("i", 0)
        if ev["ev"] == "hello":
            self.seen, self.top = {i}, i
        elif ev["ev"] == "stats":
            self._gaps(i)
        elif i in self.seen:
            return  # answer to a resend we no longer need
        else:
            self._gaps(i - 1)
            self.seen.add(i)
            self.top = max(self.top, i)
        if ev["ev"] == "stats":
            self.stats = ev
            self.rec.state["board"] = ev
            self.rec.push("board", ev)
        if ev["ev"] == "hello":
            self.hello, self.clock_ok = ev, False
        elif ev["ev"] == "time_set":
            self.clock_ok = True
        # the board sends no readings until it knows the time, so repeat this until it confirms
        if ev["ev"] in ("hello", "bad_line", "stats") and not self.clock_ok:
            try:
                self.send(cmd="time", ms=int(time.time() * 1000))
            except Exception as e:
                self.rec.log(f"could not send the time: {e!r}", level="warn")
        self._add(ev)

    def _gaps(self, upto):
        lost = [n for n in range(max(1, self.top - 10), upto + 1) if n not in self.seen]
        if lost:
            self.lost_lines += len(lost)
            self.rec.log(f"USB lost {len(lost)} event line(s) from the board; asking again", level="warn", source="board")
            try:
                self.send(cmd="resend", **{"from": lost[0], "to": lost[-1]})
            except Exception as e:
                self.rec.log(f"resend failed: {e!r}", level="warn", source="board")

    def _ping(self, ip):
        """Ping the board all the time, so a Wi-Fi hiccup is not blamed on a platform."""
        flags = ["-D", "-O"] if sys.platform == "linux" else []
        self.ping_proc = subprocess.Popen(["ping", "-n", *flags, "-i", "0.5", ip], stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL, text=True)
        for line in self.ping_proc.stdout:
            if "time=" in line:
                ms = float(line.split("time=")[1].split()[0])
            elif "no answer" in line or "nreachable" in line or "timeout" in line:
                ms = None
            else:
                continue
            self.pings.append((time.time(), ms))
            self.rec._write("wifi_ping", {**self.rec.scope, "t": time.time(), "ms": ms})

    def wifi_quality(self, t0, t1):
        rows = [ms for t, ms in list(self.pings) if t0 <= t <= t1]
        ok = sorted(ms for ms in rows if ms is not None)
        return {"pings": len(rows), "lost": len(rows) - len(ok),
                "median_ms": ok[len(ok) // 2] if ok else None, "max_ms": ok[-1] if ok else None}

    def _add(self, ev):
        with self.cv:
            self.events.append({**ev, "t": time.time()})
            self.cv.notify_all()

    def send(self, **cmd):
        self.rec.serial("SEND", cmd)
        with self.lock:
            try:
                self.s.write(("\n" + json.dumps(cmd) + "\n").encode())  # first end any junk left on the line
            except serial.PortNotOpenError:
                raise Blocked("the device is not connected over USB") from None

    def need(self, cap):
        if cap not in self.caps:
            raise Blocked(f"this device does not offer '{cap}' (see docs/device-protocol.md)")

    def mark(self):
        with self.cv:
            return len(self.events)

    def since(self, mark, ev=None):
        with self.cv:
            return [e for e in self.events[mark:] if ev is None or e["ev"] == ev]

    def wait(self, ev, mark, timeout, pred=lambda e: True):
        """First event of this kind since the mark; raises TimeoutError."""
        evs = (ev,) if isinstance(ev, str) else ev
        find = lambda: next((e for e in self.events[mark:] if e["ev"] in evs and pred(e)), None)
        with self.cv:
            e = self.cv.wait_for(find, timeout)
        if not e:
            raise TimeoutError(f"board sent no '{'/'.join(evs)}' within {timeout}s")
        return e

    # ---------- control ----------
    def halt(self):
        """Hold the chip in reset: it goes silent without closing anything."""
        self.halted = True
        with self.lock:
            self.s.rts = True

    def release(self):
        self.halted = False
        with self.lock:
            self.s.rts = False

    def reset(self):
        self.halt()
        time.sleep(0.15)
        self.release()

    def _configure(self, c):
        mark = self.mark()
        self.send(cmd="cfg", wifi_ssid=self.ssid, wifi_password=self.wpass, **c)
        ok = self.wait("cfg_saved", mark, 5)["ok"]
        if not ok:
            raise RuntimeError("board could not save its settings")
        self.wait("hello", mark, 10, lambda e: e["cfg"])

    def configure(self, wait=True, **c):
        """Give the board a login and topics; it restarts and connects."""
        if self.halted:
            self.release()
            time.sleep(1.5)
        mark = self.mark()
        self._configure({"host": self.ip, **c})
        if wait:
            self.wait_mqtt(mark)
        return mark

    def wait_mqtt(self, mark, timeout=40):
        try:
            return self.wait("mqtt_up", mark, timeout)
        except TimeoutError:
            evs = self.since(mark)
            back = max((i for i, e in enumerate(evs) if e["ev"] == "plugged"), default=-1)
            if not evs[back + 1:]:
                raise RuntimeError(f"heard nothing from the board over USB for {timeout} s")
            if not self.since(mark, "wifi_up"):
                raise Blocked("board lost the Wi-Fi and could not rejoin")
            errs = [e for e in self.since(mark) if e["ev"] in ("mqtt_error", "mqtt_refused")]
            raise RuntimeError(f"board is on Wi-Fi but could not log in over MQTT: {errs[-2:] or 'no answer'}")

    def stage(self, mark=None, **p):
        """Run one load stage. Returns (stage_end or None if the board restarted, mark)."""
        mark = self.mark() if mark is None else mark
        self.send(cmd="stage", **p)
        e = self.wait(("stage_end", "hello"), mark, p.get("secs", 20) + 75)
        return (e if e["ev"] == "stage_end" else None), mark

    def close(self):
        """Wipe the Wi-Fi and MQTT login from the board, then let go of it."""
        try:
            if self.s and self.s.is_open:
                if self.halted:
                    self.release()
                    time.sleep(1.5)
                mark = self.mark()
                self.send(cmd="forget")
                self.wait("forgotten", mark, 5)
                self.rec.log("Wi-Fi details wiped from the board", source="board")
        except Exception as e:
            self.rec.log(f"could NOT wipe the Wi-Fi details from the board: {e!r}", level="warn", source="board")
        self.closed = True
        if self.ping_proc:
            self.ping_proc.terminate()
        if self.server:
            self.server.shutdown()
        if self.s:
            self.s.close()


if __name__ == "__main__":  # build the firmware without a board: python -m suite.board ESP32-C3 [native]
    _, _, _env = toolchain(sys.argv[1], "native" in sys.argv[2:])
    sys.exit(subprocess.run([find_pio() or "pio", "run", "-d", str(FW)], env=_env).returncode)
