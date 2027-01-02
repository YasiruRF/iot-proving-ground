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
from suite import board, catalog, mqttc, runner, setup, telemetry  # noqa: E402
from suite.core import Blocked, Ctx  # noqa: E402
from suite.external import ExternalDevice  # noqa: E402
from suite.targets import broker_board, platform, thingspanel  # noqa: E402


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
            Path(d, "config.json").write_text('{"a": 1, "ports": {"x": 1, "y": 2, "broker": {"mqtt": 1883, "ws": 9001}}}')
            Path(d, "config.local.json").write_text('{"a": 2, "ports": {"y": 3, "broker": {"mqtt": 2883}}}')
            self.assertEqual(runner.load_cfg(), {"a": 2, "ports": {"x": 1, "y": 3, "broker": {"mqtt": 2883, "ws": 9001}}})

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


class AuditFixes(unittest.TestCase):
    def test_b_F3b_handles_string_lockout(self):
        class FakeTarget(broker_board.BoardTests):
            name = "fake"
            def __init__(self):
                self.rec = Rec()
                self.rec.state["results"] = {"fake": {"H4": {"metrics": {"relogin_lockout_s": "over 100"}}}}
                self.board = types.SimpleNamespace(since=lambda mark, ev: [{"code": 4}])
            def no_login(self, ctx): pass
            def _rollback(self, ctx, image, health=30): return 0
        t = FakeTarget()
        ctx = Ctx(t.rec, {"id": "F3b"}, t)
        t.b_F3b(ctx)
        checks = {c["name"]: c["ok"] for c in ctx.checks}
        self.assertFalse(checks["rollback timeout exceeds the re-login delay (H4)"])

    def test_b_H3_PWR_uses_fresh_interval_mark_and_waits_for_post_replug_hello(self):
        events = [
            {"ev": "interval", "ms": 700, "t": 1.0},  # stale from earlier test
            {"ev": "hello", "fw": "1.0.0", "reset": "SOFTWARE", "boots": 5, "nvs_ok": True, "cfg": True, "cid": "d1", "interval_ms": 700, "t": 2.0},
        ]
        waits = []
        class FakeBoard:
            hello = events[1]
            def mark(self): return len(events)
            def wait(self, ev, mark, timeout, pred=lambda e: True):
                waits.append((ev, mark))
                if ev == "interval":
                    self.assert_mark = mark
                    return {"ev": "interval", "ms": 700, "t": 10.0}
                if ev == "unplugged":
                    return {"ev": "unplugged", "t": 11.0}
                if ev == "plugged":
                    return {"ev": "plugged", "t": 12.0}
                if ev == "hello":
                    return {"ev": "hello", "fw": "1.0.0", "reset": "POWERON", "boots": 6, "nvs_ok": True, "cfg": True, "cid": "d1", "interval_ms": 700, "t": 13.0}
                raise AssertionError(ev)
            def wait_mqtt(self, mark, timeout=40):
                waits.append(("mqtt_up", mark))
                # simulate mqtt_up arriving before self.hello updated from resent hello
                return {"ev": "mqtt_up", "at_ms": 2500, "t": 13.1}
            def since(self, mark, ev=None):
                return []
        class FakeObs:
            def pub(self, *a, **kw): pass
            def wait(self, pred, timeout): return True
            def got(self, topic): return [{"payload": json.dumps({"ts_ms": time.time() * 1000 + 1000}).encode()}]
        class FakeTarget(broker_board.BoardTests):
            label = "Fake"
            cfg = {"power_cut_wait_s": 5}
            def __init__(self):
                self.board = FakeBoard()
            def join(self, ctx, **kw): return "d1", FakeObs(), 0
            def _status(self, obs, name): return "online"
        t = FakeTarget()
        ctx = Ctx(Rec(), {"id": "H3-PWR"}, t)
        with mock.patch.object(ctx, "sleep", lambda s: None):
            t.b_H3_PWR(ctx)
        iv_wait = [m for ev, m in waits if ev == "interval"][0]
        hello_wait = [m for ev, m in waits if ev == "hello"][0]
        self.assertGreater(iv_wait, 0)
        self.assertGreater(hello_wait, 0)
        self.assertTrue(all(c["ok"] for c in ctx.checks), ctx.checks)

    def test_thingspanel_runtime_device_bypasses_spare(self):
        tp = thingspanel.Target.__new__(thingspanel.Target)
        tp.spare = [{"id": "s1", "num": "n1", "user": "u1", "pw": "p1"}]
        tp.devs = {}
        tp._register = lambda name: {"id": "new1", "num": "n2", "user": "u2", "pw": "p2"}
        tp.api = lambda *a, **kw: None
        ctx = Ctx(Rec(), {"id": "C0"}, tp)
        name, pw = tp.device(ctx, "dev", runtime=True)
        self.assertEqual(pw, "p2")
        self.assertEqual(len(tp.spare), 1)
        self.assertEqual(tp.devs[name]["id"], "new1")

    def test_load_stored_canary_lag_excludes_sweep_time(self):
        class FakePlatform(platform.Platform):
            def __init__(self):
                self.calls = 0
            def seq_count(self, name, since):
                self.calls += 1
                if self.calls > 5:
                    time.sleep(0.05)  # simulate slow 200-device REST sweep
                return 10
        p = FakePlatform()
        fleet = [(f"d{i}", "pw") for i in range(20)]
        sent_done_t = time.time() - 0.5  # simulate 0.5s ACK drain inside loadgen
        n, lag_s = p.load_stored(None, fleet, want=200, secs=1, sent_done_t=sent_done_t)
        self.assertEqual(n, 200)
        self.assertGreaterEqual(lag_s, 0.45)
        self.assertLess(lag_s, 0.7)  # sweep slept >0.1s+ across 20 devices, must NOT inflate lag past canary

    def test_external_device_net1_and_board_load(self):
        dev = types.SimpleNamespace(label="My Pico W", caps=set())
        def need(cap):
            if cap not in dev.caps:
                raise Blocked(f"missing {cap}")
        dev.need = need
        class FakeTarget(broker_board.BoardTests):
            board = dev
        t = FakeTarget()
        ctx = Ctx(Rec(), {"id": "NET1"}, t)
        with self.assertRaises(Blocked):
            t.b_NET1(ctx)
        self.assertIsNone(t.board_load(ctx, 5))

    def test_docker_stats_parses_binary_and_decimal_units(self):
        sample = "\n".join([
            "111111111111aaaa 12.5% 256MiB / 4GiB",
            "222222222222bbbb 1.0% 2GiB / 4GiB",
            "333333333333cccc 0.5% 500MB / 1GB",
            "444444444444dddd 0.1% 1024kB / 1GB",
        ])
        got = telemetry.Telemetry.parse_docker_stats(sample)
        self.assertAlmostEqual(got["111111111111"]["mem_mb"], 256.0, places=1)
        self.assertAlmostEqual(got["222222222222"]["mem_mb"], 2048.0, places=1)
        self.assertAlmostEqual(got["333333333333"]["mem_mb"], 476.8, places=1)
        self.assertAlmostEqual(got["444444444444"]["mem_mb"], 1.0, places=1)

    def test_mqttc_records_invalid_max_packet_size(self):
        from paho.mqtt.packettypes import PacketTypes
        from paho.mqtt.properties import Properties
        props = Properties(PacketTypes.CONNACK)
        props.MaximumPacketSize = 268435456
        self.assertEqual(props.MaximumPacketSize, 268435455)
        self.assertEqual(props._bad_max_packet_size, 268435456)
        ctx = Ctx(Rec(), {"id": "M3"}, types.SimpleNamespace(port=1883, port5=1883))
        cli = mqttc.Client(ctx, "cid", port=1883, v5=True)
        rc = types.SimpleNamespace(is_failure=False)
        cli._conn(cli.c, None, None, rc, props)
        self.assertTrue(cli.spec_violations)
        self.assertIn("268435456", cli.spec_violations[0])

    def test_cleanup_leftovers_only_removes_suite_resources(self):
        with tempfile.TemporaryDirectory() as d:
            run_dir = Path(d) / "run"
            runtime = run_dir / "runtime"
            results = run_dir / "results"
            cache = Path(d) / "cache"
            (runtime / "mosquitto").mkdir(parents=True)
            results.mkdir(parents=True)
            (results / "M1.json").write_text("{}")
            (cache / "iot-proving-ground").mkdir(parents=True)
            (cache / "e2e-suite").mkdir(parents=True)
            calls = []
            def fake_run(cmd, **kw):
                calls.append(cmd)
                if cmd[:3] == ["docker", "images", "--format"]:
                    return types.SimpleNamespace(returncode=0, stdout="e2e-mosquitto-netem:latest\nunrelated/app:1.0\n")
                if cmd[:4] == ["docker", "ps", "-aq", "--filter"]:
                    return types.SimpleNamespace(returncode=0, stdout="abc123\n")
                if cmd[:3] == ["docker", "inspect", "-f"]:
                    return types.SimpleNamespace(returncode=0, stdout="eclipse-mosquitto:2\n")
                return types.SimpleNamespace(returncode=0, stdout="")
            with mock.patch.object(runner.subprocess, "run", side_effect=fake_run), \
                 mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache)}):
                runner.cleanup_leftovers(Rec(), run_dir, {"thingsboard": {"image": "thingsboard/tb-node:4.3.1.9 sha256:abc"}})
            self.assertFalse(runtime.exists())
            self.assertFalse((cache / "iot-proving-ground").exists())
            self.assertFalse((cache / "e2e-suite").exists())
            self.assertTrue((results / "M1.json").exists())
            rmis = [c[-1] for c in calls if c[:2] == ["docker", "rmi"]]
            self.assertEqual(sorted(rmis), ["e2e-mosquitto-netem:latest", "eclipse-mosquitto:2", "thingsboard/tb-node:4.3.1.9"])
            self.assertNotIn("unrelated/app:1.0", rmis)

    def test_platform_join_uses_explicit_wrong_flag(self):
        sent = []
        class DynamicPlatform(platform.Platform):
            port = 1883
            wrap = "%BODY%"
            def __init__(self):
                self.n = 0
                self.board = types.SimpleNamespace(label="ESP32", configure=lambda **kw: sent.append(kw) or 1)
            def login(self, name):
                self.n += 1
                return name, f"{name}|{self.n}", f"pw-{self.n}"
            def topics(self, name):
                return {}
            def observer(self, ctx):
                return None
        p = DynamicPlatform()
        ctx = Ctx(Rec(), {"id": "A1"}, p)
        p.join(ctx, wait=False, login=("dev1", "stale-pw"))
        p.join(ctx, wait=False, login=("dev1", "stale-pw"), wrong=True)
        self.assertEqual(sent[0]["mqtt_password"], "pw-1")
        self.assertEqual(sent[1]["mqtt_password"], "wrong")

    def test_b_C2_timeout_records_fail_check(self):
        class FakeBoard:
            def mark(self): return 0
            def wait(self, *a, **kw): raise TimeoutError("no interval")
        class FakeObs:
            def pub(self, *a, **kw): pass
        class FakeTarget(broker_board.BoardTests):
            def __init__(self): self.board = FakeBoard()
            def join(self, ctx, **kw): return "d1", FakeObs(), 0
        t = FakeTarget()
        ctx = Ctx(Rec(), {"id": "C2"}, t)
        t.b_C2(ctx)
        self.assertEqual(len(ctx.checks), 1)
        self.assertFalse(ctx.checks[0]["ok"])

    def test_t_L1_reports_fail_when_target_drops_under_load(self):
        from suite.targets import broker
        class FakeBroker(broker.Broker):
            name = "fake"
            stores = False
            board = None
            no_board = "no board"
            port = 1883
            cfg = {"l1": {"devices": 200, "msg_per_s": 1000, "seconds": 10}}
            def __init__(self):
                self.runtime = Path(tempfile.gettempdir()) / "fake_l1" / "runtime" / "fake"
            def fleet(self, ctx, n): return [(f"d{i}", "p") for i in range(n)]
            def observer(self, ctx, topic=None):
                return types.SimpleNamespace(wait=lambda pred, t: False, got=lambda: [])
        fake_out = json.dumps({"connected": 128, "sent": 19200, "acked": 19200, "unacked": 0,
                               "connect_errors": ["CONNACK 0005"], "send_errors": [], "rate_achieved": 641.4})
        t = FakeBroker()
        ctx = Ctx(Rec(), {"id": "L1"}, t)
        with mock.patch.object(broker.subprocess, "run", return_value=types.SimpleNamespace(returncode=0, stdout=fake_out, stderr="")), \
             mock.patch.object(Path, "mkdir", lambda *a, **kw: None):
            t.t_L1(ctx)
        checks = {c["name"]: c["ok"] for c in ctx.checks}
        self.assertFalse(checks["all devices connected"])
        self.assertFalse(checks["zero drops"])

    def test_board_reads_backup_wifi_and_redacts_secrets(self):
        rec = Rec()
        sec = {"WIFI_SSID": "home-net", "WIFI_PASSWORD": "home-password",
               "WIFI_SSID_2": "backup-net", "WIFI_PASSWORD_2": "backup-password"}
        with mock.patch.object(board, "read_secrets", lambda: sec):
            b = board.Board(rec, CFG, {"by_id": "/dev/null"})
        self.assertEqual(b.wifi_list, [("home-net", "home-password"), ("backup-net", "backup-password")])
        for s in ("home-net", "home-password", "backup-net", "backup-password"):
            self.assertIn(s, rec.secrets)


if __name__ == "__main__":
    unittest.main()
