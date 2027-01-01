"""Checks that need no Docker and no hardware: python -m unittest discover tests"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import tty
import types
import unittest
from importlib import import_module
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from suite import board, catalog, runner, setup  # noqa: E402
from suite.core import Blocked  # noqa: E402
from suite.external import ExternalDevice  # noqa: E402


class Rec:
    def __init__(self):
        self.logs, self.state, self.scope, self.secrets = [], {}, {}, []

    def log(self, msg, **kw):
        self.logs.append(msg)

    def serial(self, *a, **kw): pass
    def push(self, *a): pass
    def _write(self, *a): pass


CFG = {"lan_ip": "127.0.0.1", "ports": {"firmware": 0}}


class Basics(unittest.TestCase):
    def test_catalog(self):
        ids = [t["id"] for t in catalog.TESTS]
        self.assertEqual(len(ids), 52)
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_target_loads(self):
        for name in json.loads((ROOT / "config.json").read_text())["targets"]:
            self.assertTrue(import_module(f"suite.targets.{name}").Target, name)

    def test_licences_are_not_accepted_for_you(self):
        self.assertFalse(json.loads((ROOT / "config.json").read_text())["accept_vernemq_eula"])

    def test_local_config_wins(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(runner, "ROOT", Path(d)), mock.patch.dict(os.environ):
            os.environ.pop("E2E_CONFIG", None)
            Path(d, "config.json").write_text('{"a": 1, "ports": {"x": 1, "y": 2}}')
            Path(d, "config.local.json").write_text('{"a": 2, "ports": {"y": 3}}')
            self.assertEqual(runner.load_cfg(), {"a": 2, "ports": {"x": 1, "y": 3}})

    def test_chips(self):
        for name, want in (("ESP32-D0WD-V3", "ESP32"), ("ESP32-PICO-D4", "ESP32"), ("ESP32-S3 (QFN56)", "ESP32-S3"),
                           ("ESP32-C3", "ESP32-C3"), ("ESP32-S2FNR2", "ESP32-S2"), ("ESP32-C6", "ESP32-C6")):
            self.assertEqual(board.family(name), want)
        with self.assertRaises(Blocked):
            board.toolchain("ESP32-C6")

    def test_esptool_output(self):
        out = "Chip is ESP32-D0WD-V3 (revision v3.1)\nMAC: ec:e3:34:00:00:01\nDetected flash size: 4MB\n"
        self.assertEqual(setup.parse_chip(out), ("ESP32-D0WD-V3", "ec:e3:34:00:00:01", "4MB"))


class Replug(unittest.TestCase):
    def test_reader_survives_junk_after_a_replug(self):
        """After a real power cut the port came back with junk or nothing; the reader must insist on a readable event."""
        with tempfile.TemporaryDirectory() as d, mock.patch.object(board, "read_secrets", lambda: {"WIFI_SSID": "test"}):
            link = os.path.join(d, "port")

            def plug():
                m, s = os.openpty()
                tty.setraw(s)
                if os.path.lexists(link):
                    os.unlink(link)
                os.symlink(os.ttyname(s), link)
                return m, s
            say = lambda fd, **e: os.write(fd, json.dumps(e, separators=(",", ":")).encode() + b"\n")
            m, s = plug()
            b = board.Board(Rec(), CFG, {"by_id": link})
            b._open()
            threading.Thread(target=b._reader, daemon=True).start()
            say(m, ev="hello", i=1)
            b.wait("hello", 0, 3)
            os.unlink(link), os.close(s), os.close(m)
            b.wait("unplugged", 0, 3)
            m, s = plug()
            time.sleep(1.8)
            os.write(m, b"\xff\x00\x80" * 9)
            stop = threading.Event()

            def talk():
                while not stop.wait(0.5):
                    say(m, ev="stats", i=0)
            time.sleep(1)
            self.assertFalse(b.since(0, "plugged"))
            threading.Thread(target=talk, daemon=True).start()
            b.wait("plugged", 0, 12)
            mark = b.mark()
            say(m, ev="hello", i=1)
            b.wait("hello", mark, 3)
            stop.set()
            b.closed = True
            time.sleep(0.6)


class OwnDevice(unittest.TestCase):
    def test_reference_device_follows_the_protocol(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(board, "read_secrets", lambda: {"WIFI_SSID": "test"}):
            link = os.path.join(d, "port")
            p = subprocess.Popen([sys.executable, ROOT / "examples/reference_device.py", "--link", link, "--store", f"{d}/s.json"],
                                 stdout=subprocess.PIPE, text=True)
            try:
                p.stdout.readline()
                dev = ExternalDevice(Rec(), CFG, {"by_id": link, "chip": "Reference", "mac": ""})
                got = dev.prepare()
                self.assertEqual(got["wifi"]["ip"], "127.0.0.1")
                self.assertEqual(dev.caps, {"stage", "heat", "raw", "info"})
                dev.wait("time_set", 0, 5)
                for call in (dev.halt, lambda: dev.images, lambda: dev.need("load")):
                    self.assertRaises(Blocked, call)
                before = dev.hello["boots"]
                mark = dev.mark()
                dev.reset()
                self.assertEqual(dev.wait("hello", mark, 5)["boots"], before + 1)
                dev.close()
                self.assertTrue(dev.since(mark, "forgotten"))
            finally:
                p.terminate()
                p.wait()
                p.stdout.close()


if __name__ == "__main__":
    unittest.main()
