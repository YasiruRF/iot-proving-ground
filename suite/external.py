"""Any other device that speaks the small serial protocol in docs/device-protocol.md. It brings its own firmware."""
import threading

from .board import Board
from .core import Blocked

OPTIONAL = ("stage", "heat", "raw", "info")  # commands that need the capability of the same name


class ExternalDevice(Board):
    def __init__(self, rec, cfg, info):
        super().__init__(rec, cfg, info)
        self.label, self.caps = info["chip"], set()

    @property
    def images(self):
        raise Blocked("firmware update tests need the suite's own ESP32 firmware; this device brings its own")

    @images.setter
    def images(self, _):
        pass

    def prepare(self):
        self._open()
        threading.Thread(target=self._reader, daemon=True).start()
        mark = self.mark()
        self.reset()
        try:
            h = self.wait("hello", mark, 20)
        except TimeoutError:
            raise Blocked("the device did not say hello after the reboot command (see docs/device-protocol.md)") from None
        if missing := [k for k in ("fw", "reset", "boots", "nvs_ok", "cfg", "cid", "interval_ms", "mac") if k not in h]:
            raise Blocked(f"the device's hello lacks: {', '.join(missing)}")
        self.caps = set(h.get("caps", [])) - {"halt", "ota"}
        self.info["mac"] = h["mac"]
        mark = self.mark()
        self._configure({"host": self.ip, "port": 9, "user": "x", "mqtt_password": "x", "cid": "wifi-check"})
        try:
            up = self.wait("wifi_up", mark, 40)
        except TimeoutError:
            raise Blocked("the device did not report a network connection (wifi_up)") from None
        threading.Thread(target=self._ping, args=(up["ip"],), daemon=True).start()
        return {"hello": h, "wifi": up, "lan_ip": self.ip, "caps": sorted(self.caps)}

    def send(self, **cmd):
        if cmd["cmd"] in OPTIONAL:
            self.need(cmd["cmd"])
        super().send(**cmd)

    def halt(self):
        self.need("halt")

    def release(self):
        self.halted = False

    def reset(self):
        self.send(cmd="reboot")
