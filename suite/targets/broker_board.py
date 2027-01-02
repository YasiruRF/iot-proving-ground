"""Board versions of the broker tests. Used when the ESP32 is connected."""
import json
import statistics
import time

from ..board import VERSIONS
from ..core import Blocked, Missing

STAGES = [  # plan stage number, label, settings sent to the board
    (1, "1 msg/s baseline", dict(rate=1)),
    (2, "20 msg/s", dict(rate=20)),
    (3, "CPU 100%, networking first", dict(rate=5, cpu=1)),
    (4, "CPU 90%, other work first", dict(rate=5, cpu=2)),
    (5, "30 KB heap left", dict(rate=5, heap=30720)),
    (6, "12 KB heap left", dict(rate=5, heap=12288)),
    (7, "CPU 100% and 12 KB heap", dict(rate=5, cpu=1, heap=12288)),
    (8, "1 KB payloads", dict(rate=10, pad=1024)),
    (9, "as fast as possible", dict(rate=0)),
    (10, "under 8 KB heap, allocations fail", dict(rate=2, heap=4096)),
    (11, "Wi-Fi drop, buffer and flush", dict(rate=10, drop=5)),
    (12, "cooldown at 1 msg/s", dict(rate=1)),
]


def body(m):
    try:
        v = json.loads(m["payload"])
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


class BoardTests:
    # ---------- helpers ----------
    def topics(self, name):
        return {f"t_{k}": f"devices/{name}/{v}" for k, v in (
            ("tele", "telemetry"), ("attr", "attributes"), ("status", "status"), ("cmd", "cmd"), ("ack", "ack"),
            ("conf", "config"))}

    def join(self, ctx, wait=True, login=None, wrong=False, **kw):
        """Create a device, give its login to the board. Returns (name, observer, event mark)."""
        ctx.actor = self.board.label
        name, pw = login or self.device(ctx, "esp32")
        obs = self.observer(ctx)
        kw = {"port": self.port, "cid": name, "user": name, "mqtt_password": pw, "keepalive": 10, "health_s": 30,
              **self.topics(name), **kw}
        mark = self.board.configure(wait=wait, **kw)
        return name, obs, mark

    def got(self, obs, name, lo, hi, boot=None):
        """seq numbers of this device's readings in a range, with repeats."""
        boot = boot or self.board.hello["boots"]
        out = []
        for m in obs.got(f"devices/{name}/telemetry"):
            b = body(m)
            if b.get("boot") == boot and lo <= b.get("seq", 0) <= hi:
                out.append(b["seq"])
        return out

    def delivered(self, ctx, obs, name, end, label):
        """Check that every reading the board made in a stage arrived."""
        lo, hi, made = end["first_seq"], end["last_seq"], end["made"]
        obs.wait(lambda: len(set(self.got(obs, name, lo, hi))) >= made, 10)
        seq = self.got(obs, name, lo, hi)
        ctx.check(f"{label}: all readings confirmed and delivered", made > 0 and end["unacked"] == 0 and len(set(seq)) == made,
                  made, {"made": made, "unconfirmed": end["unacked"], "delivered": len(set(seq))})
        return {"made": made, "delivered": len(set(seq)), "repeats": len(seq) - len(set(seq))}

    def flowing(self, ctx, obs, name, what):
        """A reading made after this moment arrives."""
        t = time.time() * 1000
        ok = obs.wait(lambda: any(body(m).get("ts_ms", 0) > t for m in obs.got(f"devices/{name}/telemetry")), 15)
        ctx.check(f"telemetry flows {what}", ok, "a new reading", bool(ok))

    # ---------- connection ----------
    def b_A1(self, ctx):
        self.no_login(ctx)
        name, pw = self.device(ctx, "esp32")
        n = len(self.lines)
        _, _, mark = self.join(ctx, wait=False, login=(name, pw + "wrong"), wrong=True)
        e = self.board.wait("mqtt_refused", mark, 30)
        ctx.check("board is told the login is wrong", e["code"] in (4, 5), "code 4 or 5", e["code"])
        ctx.sleep(0.5)
        hit = self.refusal_logged(name, n)
        ctx.check("refusal is in the server log", hit, "log line naming the client", hit[:2])
        self.join(ctx, login=(name, pw))
        ctx.check("board connects with the right password", True, True, True)

    def b_H1(self, ctx):
        name, obs, mark = self.join(ctx)
        ok = obs.wait(lambda: self._status(obs, name) == "online", 5)
        ctx.check("shows online within 5 s", ok, "online", self._status(obs, name))
        up = self.board.since(mark, "mqtt_up")[0]
        ctx.metric("boot_to_wifi_ms", self.board.since(mark, "wifi_up")[0]["at_ms"])
        ctx.metric("boot_to_mqtt_ready_ms", up["at_ms"])
        self.presence_check(ctx, name, True)

    def b_H3(self, ctx):
        name, obs, _ = self.join(ctx, keepalive=6)
        obs.wait(lambda: self._status(obs, name) == "online", 5)
        self.board.need("halt")
        ctx.log("holding the board in reset over USB")
        mark, t0 = self.board.mark(), time.time()
        self.board.halt()
        ok = obs.wait(lambda: self._status(obs, name) == "offline", 60)
        dt = round(time.time() - t0, 2)
        ctx.check("shows offline after keepalive expiry", ok, "offline", self._status(obs, name))
        ctx.check("within 1.5x keepalive plus 5 s", dt <= 14, "<= 14s", f"{dt}s")
        ctx.metric("keepalive_s", 6)
        ctx.metric("offline_after_s", dt)
        self.presence_check(ctx, name, False)
        self.board.release()
        self.board.wait_mqtt(mark)
        ok = obs.wait(lambda: self._status(obs, name) == "online", 5)
        ctx.check("online again after release", ok, "online", self._status(obs, name))

    def b_H3_PWR(self, ctx):
        name, obs, _ = self.join(ctx, keepalive=6)
        iv_mark = self.board.mark()
        obs.pub(f"devices/{name}/config", {"interval_ms": 700})
        self.board.wait("interval", iv_mark, 10, lambda e: e["ms"] == 700)
        before = self.board.hello
        # a platform without online status says so here, before anyone is asked to pull the plug
        obs.wait(lambda: self._status(obs, name) == "online", 5)
        mark, wait = self.board.mark(), self.cfg["power_cut_wait_s"]
        try:
            ctx.prompt(f"{self.label}: pull the USB cable out of the board or the computer.", 1, wait)
            try:
                cut = self.board.wait("unplugged", mark, wait)
            except TimeoutError:
                raise Blocked(f"nobody unplugged the board within {wait} s")
            ctx.prompt("The board is off. Keep it unplugged until this changes.", 2, 30)
            ok = obs.wait(lambda: self._status(obs, name) == "offline", 30)
            ctx.check("shows offline after the power cut", ok, "offline", self._status(obs, name))
            ctx.metric("offline_after_s", round(time.time() - cut["t"], 2))
            ctx.prompt("Use the same cable and USB port as before.", 3, 300)
            try:
                self.board.wait("plugged", mark, 300)
            except TimeoutError:
                raise Blocked("the board was not plugged back in")
        finally:
            ctx.prompt(None)
        up = self.board.wait_mqtt(mark, 60)
        h = self.board.wait("hello", mark, 15)
        ctx.metric("cold_boot_to_mqtt_ready_ms", up["at_ms"])
        ctx.check("it was a real cold boot", h["reset"] == "POWERON", "POWERON", h["reset"])
        ctx.check("saved settings survived", h["nvs_ok"] and h["cfg"] and h["cid"] == name and h["interval_ms"] == 700,
                  [True, name, 700], [h["nvs_ok"], h["cid"], h["interval_ms"]])
        # plugging in and opening the USB port both restart the chip a few times, so the count alone does not show a boot loop
        ctx.metric("boots_during_power_cut", h["boots"] - before["boots"])
        ctx.check("boot counter moved on", h["boots"] > before["boots"], f"above {before['boots']}", h["boots"])
        settled = self.board.mark()
        ctx.sleep(10)
        again = len(self.board.since(settled, "hello"))
        ctx.check("no boot loop: no restart in the 10 s after it reconnected", again == 0, 0, again)
        self.flowing(ctx, obs, name, "after the power cut")

    def b_H5(self, ctx):
        name, obs, _ = self.join(ctx, keepalive=6)
        for _ in range(3):
            mark = self.board.mark()
            self.board.reset()
            self.board.wait("wifi_up", mark, 30)
        self.board.wait_mqtt(mark)
        mark = self.board.mark()
        ctx.sleep(11)  # past the old sessions' keepalive
        ctx.check("status is online after 3 rapid resets", self._status(obs, name) == "online", "online",
                  self._status(obs, name))
        ctx.check("last connection stayed up", not self.board.since(mark, "mqtt_down"), 0,
                  len(self.board.since(mark, "mqtt_down")))
        ctx.evid("status history", [m["payload"].decode() for m in obs.got(f"devices/{name}/status")])

    def b_H2(self, ctx):
        name, obs, _ = self.join(ctx)
        mark = self.board.mark()
        down, ready = self.restart(ctx)
        up = self.board.wait_mqtt(mark, 60)
        ctx.check("board reconnects by itself", True, True, True)
        ctx.check("without restarting", not self.board.since(mark, "hello"), 0, len(self.board.since(mark, "hello")))
        obs.wait(lambda: len(obs.connects) > 1, 30)
        self.flowing(ctx, obs, name, "after the server restart")
        ctx.metric("server_back_after_s", round(ready - down, 2))
        ctx.metric("board_back_after_s", round(up["t"] - down, 2))

    # ---------- data ----------
    def b_M1(self, ctx):
        name, obs, _ = self.join(ctx)
        end, _ = self.board.stage(n=99, rate=20, count=200, secs=30)
        if not end:
            raise RuntimeError("the board restarted during a plain telemetry run")
        ctx.metric("result", self.delivered(ctx, obs, name, end, "200 readings"))
        ctx.check("made exactly 200", end["made"] == 200, 200, end["made"])
        one = next(m for m in obs.got(f"devices/{name}/telemetry") if body(m).get("seq") == end["last_seq"])
        want = {"seq", "ts_ms", "temp", "hum", "vib", "batt", "heap_free"}
        ctx.check("payload has every required field", want <= set(body(one)), sorted(want), sorted(body(one)))
        ctx.note("Delivery only: a broker stores no history (see V3)")

    def b_A2(self, ctx):
        name, _, _ = self.join(ctx)
        late = self.observer(ctx, f"devices/{name}/attributes")
        late.wait(lambda: late.msgs and body(late.msgs[0]).get("fw_version"), 8)
        got = body(late.msgs[0]) if late.msgs else {}
        ctx.check("firmware version readable later", got.get("fw_version") == self.board.hello["fw"],
                  self.board.hello["fw"], got.get("fw_version"))
        ctx.check("MAC matches the board", str(got.get("mac")).lower() == self.board.info["mac"].lower(),
                  self.board.info["mac"], got.get("mac"))
        if not self.stores:
            ctx.note("Kept as a retained message; a broker has no device page")

    def b_V1(self, ctx):
        name, obs, _ = self.join(ctx)
        ws = self.observer(ctx, f"devices/{name}/telemetry", port=self.ws_port, ws=True)
        end, _ = self.board.stage(n=99, rate=10, count=50, secs=15)
        if not end:
            raise RuntimeError("the board restarted during a plain telemetry run")
        self.delivered(ctx, ws, name, end, "50 readings over WebSocket")
        lag = sorted(m["t"] * 1000 - body(m)["ts_ms"] for m in ws.got() if body(m).get("stage") == 99)
        ctx.metric("lag_ms_median_max", [round(statistics.median(lag), 1), round(lag[-1], 1)] if lag else None)
        ctx.check("live: median lag under 1 s", lag and statistics.median(lag) < 1000, "< 1000 ms",
                  round(statistics.median(lag), 1) if lag else None)
        ctx.note("Board clock is set over USB, so lag is accurate to some tens of milliseconds")

    def b_VAL1(self, ctx):
        name, obs, _ = self.join(ctx)
        mark, topic = self.board.mark(), f"devices/{name}/telemetry"
        bad = ['{"seq": 1, "temp": ', "not json", '{"seq":-1,"temp":99999,"hum":-500}', '{"seq":"abc","temp":null}', "x" * 1000]
        for p in bad:
            self.board.send(cmd="raw", text=p)
        want = {p.encode() for p in bad}
        obs.wait(lambda: want <= {m["payload"] for m in obs.got(topic)}, 10)
        ctx.evid("bad payloads passed on unchanged", len(want & {m["payload"] for m in obs.got(topic)}))
        self.flowing(ctx, obs, name, "after 5 bad payloads")
        down = len(self.board.since(mark, "mqtt_down"))
        if self.stores:
            ctx.metric("disconnects_caused", down)  # a platform may hang up on rubbish; recovery is what counts
        else:
            ctx.check("board connection survived", not down, 0, down)
        n = self.sh("docker", "inspect", "-f", "{{.RestartCount}} {{.State.Running}}", self.cid)
        ctx.check("broker did not crash", n == "0 true", "0 true", n)
        if not self.stores:
            ctx.note("A broker does not inspect payloads; it forwards malformed data to consumers")

    def b_M2(self, ctx):
        name, _, _ = self.join(ctx)
        late = self.observer(ctx, f"devices/{name}/status")
        late.wait(lambda: late.msgs, 5)
        ctx.sleep(0.5)
        got = [(m["payload"].decode(), bool(m["retain"])) for m in late.got()]
        ctx.check("late subscriber gets the board's last saved value once", got == [("online", True)],
                  [("online", True)], got)

    # ---------- commands ----------
    def _led(self, ctx, obs, name):
        for state, gpio in (("on", 1), ("off", 0)):
            cid, t0, ack = f"{ctx.uid}-{state}", time.time(), f"devices/{name}/ack"
            obs.pub(f"devices/{name}/cmd", {"id": cid, "led": state})
            hits = lambda: [body(m) for m in obs.got(ack) if body(m).get("id") == cid]
            obs.wait(hits, 10)
            ctx.metric(f"led_{state}_round_trip_ms", round((time.time() - t0) * 1000, 1))
            ctx.check(f"LED {state}: pin switched and acknowledged", hits() == [{"id": cid, "led": state, "gpio": gpio}],
                      f"1 ack, pin {gpio}", hits())

    def b_C1(self, ctx):
        name, obs, _ = self.join(ctx)
        self._led(ctx, obs, name)

    def b_C0(self, ctx):
        name, obs, _ = self.join(ctx, login=self.device(ctx, "esp32", runtime=self.has_login))
        self._led(ctx, obs, name)
        ctx.note("Device was created seconds before the command; no reload or sync step")

    def b_C2(self, ctx):
        name, obs, _ = self.join(ctx)
        mark = self.board.mark()
        obs.pub(f"devices/{name}/config", {"interval_ms": 250})
        try:
            self.board.wait("interval", mark, 10, lambda e: e["ms"] == 250)
        except TimeoutError:
            ctx.check("config command delivered to board", False, "interval_ms=250", "no interval change within 10s")
            return
        t0 = time.time() * 1000
        ctx.sleep(4)
        ts = [body(m)["ts_ms"] for m in obs.got(f"devices/{name}/telemetry") if body(m).get("ts_ms", 0) > t0]
        gap = round(statistics.median(b - a for a, b in zip(ts, ts[1:]))) if len(ts) > 2 else None
        ctx.check("reporting interval really changed", gap and 230 <= gap <= 270, "about 250 ms", gap)
        mark = self.board.mark()
        self.board.reset()
        h = self.board.wait("hello", mark, 10)
        ctx.check("setting survives a restart", h["interval_ms"] == 250, 250, h["interval_ms"])
        self.board.wait_mqtt(mark)

    def b_C3(self, ctx):
        name, obs, _ = self.join(ctx)
        mark = self.board.mark()
        for i in range(5):
            self.device(ctx, f"new{i}", runtime=self.has_login)
        self.sync_new_devices()
        ctx.sleep(2)
        ctx.check("board stayed connected while 5 devices were added", not self.board.since(mark, "mqtt_down"),
                  "0 disconnects", len(self.board.since(mark, "mqtt_down")))
        self.flowing(ctx, obs, name, "afterwards")

    # ---------- firmware updates ----------
    def _ota(self, ctx, image, obs, name, url=None, wait=150, full_url=None, auth=None):
        img = self.board.images[image]
        mark, t0 = self.board.mark(), time.time()
        url = url or f"http://{self.board.ip}:{self.cfg['ports']['firmware']}"
        cmd = {"id": ctx.uid, "ota": full_url or f"{url}/{image}.bin", "sha256": img["sha256"]}
        if auth:
            cmd["auth"] = auth
        obs.pub(f"devices/{name}/cmd", cmd)
        e = self.board.wait(("ota_written", "ota_fail"), mark, wait)
        ok = ctx.check("image downloaded, hash verified, written", e["ev"] == "ota_written", "ota_written",
                       e.get("why", e["ev"]))
        ctx.metric("ota_download_s", round(e["t"] - t0, 1))
        if "ota_method" not in ctx.metrics:
            ctx.metric("ota_method", "Command-URL workaround (no native OTA)")
        return mark if ok else None

    def _good(self, ctx, obs, name, url=None):
        prev = self.board.hello["fw"]
        image = "base" if prev == VERSIONS["good"] else "good"
        mark = self._ota(ctx, image, obs, name, url, 600 if url else 150)  # a proxy url means a bad network
        if mark is None:
            return
        h = self.board.wait("hello", mark, 20)
        ctx.check("boots the new version", h["fw"] == VERSIONS[image], VERSIONS[image], h["fw"])
        c = self.board.wait("confirmed", mark, 60)
        ctx.metric("confirmed_after_boot_ms", c["at_ms"])
        attr = f"devices/{name}/attributes"
        obs.wait(lambda: body(obs.got(attr)[-1]).get("fw_version") == VERSIONS[image], 10)
        v = body(obs.got(attr)[-1]).get("fw_version")
        ctx.check("reports the new version over MQTT", v == VERSIONS[image], VERSIONS[image], v)
        self.flowing(ctx, obs, name, "on the new firmware")
        mark = self.board.mark()
        self.board.reset()
        h = self.board.wait("hello", mark, 10)
        ctx.check("still the new version after a restart", h["fw"] == VERSIONS[image], VERSIONS[image], h["fw"])

    def _rollback(self, ctx, image, health=30):
        name, obs, _ = self.join(ctx, health_s=health)
        prev, bad = self.board.hello["fw"], VERSIONS[image]
        mark = self._ota(ctx, image, obs, name)
        if mark is None:
            return None
        b = self.board.wait("hello", mark, 20)
        ctx.check("the bad image really booted", b["fw"] == bad, bad, b["fw"])
        h = self.board.wait("hello", mark, health + 30, lambda e: e["fw"] != bad)
        ctx.check("rolled back to the previous version", h["fw"] == prev, prev, h["fw"])
        ctx.metric("rollback_after_s", round(h["t"] - b["t"], 1))
        bad_boot = [m for m in obs.got(f"devices/{name}/telemetry") if body(m).get("boot") == b["boots"]]
        ctx.check("the bad image sent no readings", not bad_boot, 0, len(bad_boot))
        seen = [m["payload"].decode() for m in obs.got(f"devices/{name}/status")]
        ctx.evid("server-side status while this happened", seen)
        again = self.board.wait_mqtt(self.board.events.index(h), 60)
        ctx.metric("back_online_after_s", round(again["t"] - b["t"], 1))
        self.flowing(ctx, obs, name, "after the rollback")
        return mark

    def b_F1(self, ctx):
        name, obs, _ = self.join(ctx)
        self._good(ctx, obs, name)

    def b_F2(self, ctx):
        self._rollback(ctx, "crash")

    def b_F3(self, ctx):
        self._rollback(ctx, "hang")
        if not self.stores:
            ctx.note("The broker only publishes the last will; it has no silent-device alarm of its own")

    def b_F3b(self, ctx):
        self.no_login(ctx)
        mark = self._rollback(ctx, "badcred")
        if mark is None:
            return
        no = self.board.since(mark, "mqtt_refused")
        ctx.check("the bad image was refused by the server", no, "at least 1 refusal", len(no))
        lock = self.rec.state["results"].get(self.name, {}).get("H4", {}).get("metrics", {}).get("relogin_lockout_s")
        if lock is None:
            ctx.note("H4 was not run, so the rollback timeout was not compared with the re-login delay")
        else:
            ok = isinstance(lock, (int, float)) and 30 > lock
            ctx.check("rollback timeout exceeds the re-login delay (H4)", ok, f"> {lock}s", "30s")

    # ---------- stress ----------
    def _b1(self, ctx, **kw):
        self.board.need("load")
        secs = self.cfg["b1_stage_s"]
        name, obs, mark = self.join(ctx, **kw)
        self.board.send(cmd="info")
        ctx.metric("baseline", {k: v for k, v in self.board.wait("info", mark, 5).items() if k not in ("ev", "t")})
        rows, unapplied, heap1 = [], [], None
        for n, label, p in STAGES:
            ctx.stage(f"Stage {n} of 12: {label}")
            boot = self.board.hello["boots"]
            end, m = self.board.stage(n=n, secs=secs, **p)
            row = {"stage": n, "load": label, "restarted": end is None}
            tag = f"stage {n}"
            if end is None:
                h = self.board.since(m, "hello")[0]
                row["reset_reason"] = h["reset"]
                if n == 10:
                    ctx.note(f"The board restarted in stage 10 ({h['reset']}); allowed there, recovery is what counts")
                else:
                    ctx.check(f"{tag}: board stays up", False, "no restart", h["reset"])
                self.board.wait_mqtt(m, 60)
                self.flowing(ctx, obs, name, f"after the restart in {tag}")
                row["delivered_before_restart"] = len(set(self.got(obs, name, 1, 1 << 31, boot)))
            else:
                row.update({k: v for k, v in end.items() if k not in ("ev", "t", "n")})
                row["readings_per_s"] = round(end["made"] / (end["ms"] / 1000), 1)
                row.update(self.delivered(ctx, obs, name, end, tag))
                cpu = min(end[k] for k in ("cpu0", "cpu1") if k in end)
                if p.get("cpu") and cpu < (97 if p["cpu"] == 1 else 80):
                    unapplied.append(f"{tag}: CPU only {cpu}%")
                if p.get("heap") and end["heap_min"] > p["heap"] + 2048:
                    unapplied.append(f"{tag}: heap never went below {end['heap_min']}")
                if p.get("drop") and not end["disconnects"]:
                    unapplied.append(f"{tag}: the connection never dropped")
                if n == 1:
                    heap1 = end["heap_after"]
                if n == 12 and heap1:
                    ctx.metric("heap_stage1_vs_stage12", [heap1, end["heap_after"]])
                    ctx.check("no memory leak (within 8 KB of stage 1)", end["heap_after"] > heap1 - 8192,
                              f"> {heap1 - 8192}", end["heap_after"])
            rows.append(row)
        ctx.metric("stages", rows)
        ctx.metric("repeated_deliveries", sum(r.get("repeats", 0) for r in rows))
        if unapplied:
            raise RuntimeError(f"load was not reached, result invalid: {unapplied}")
        ctx.note("QoS 1 may legally repeat a reading after a reconnect; repeats are counted, not failed")

    def b_B1(self, ctx):
        self._b1(ctx)

    def b_B1_TLS(self, ctx):
        if not self.mqtt_tls:
            raise Missing(f"{self.label} has no encrypted MQTT port as it is delivered")
        self._b1(ctx, port=self.tls_port, ca=(self.runtime / "ca.crt").read_text())

    def b_NET1(self, ctx):
        self.board.need("load")
        self.board.need("ota")
        p, loss = self.cfg["ports"]["netem"], self.cfg["net1_loss_pct"]
        ctx.log(f"starting a proxy that drops {loss}% of packets")
        self.env.update(E2E_LOSS=loss, E2E_NM=p["mqtt"], E2E_NH=p["http"], E2E_FW=f"{self.board.ip}:{self.cfg['ports']['firmware']}")
        self.compose("--profile", "netem", "up", "-d", "--build", "netem")
        ctx.sleep(2)
        name, obs, _ = self.join(ctx, port=p["mqtt"])
        end, _ = self.board.stage(n=99, rate=10, secs=30, drop=5)
        if not end:
            ctx.check("board stays up on a bad network", False, "no restart", "restarted")
        else:
            ctx.metric("telemetry", {**self.delivered(ctx, obs, name, end, "with packet loss and a Wi-Fi drop"),
                                     "disconnects": end["disconnects"], "resent": end["resent"]})
        mark = self.board.mark()
        self._good(ctx, obs, name, f"http://{self.board.ip}:{p['http']}")
        ctx.metric("ota_resumes", len(self.board.since(mark, "ota_resume")))
        out = self.compose("--profile", "netem", "exec", "-T", "netem", "tc", "-s", "qdisc", "show", "dev", "eth0")
        ctx.evid("packet loss counters", out)
        dropped = int(out.split("dropped ")[1].split(",")[0])
        ctx.metric("packets_dropped", dropped)
        if not dropped:
            raise RuntimeError("no packets were dropped, result invalid")
        ctx.note("Loss applies to everything sent to the board, and to MQTT from the proxy to the broker")

    def board_load(self, ctx, secs):
        """For L1: run the board at 20 msg/s next to the simulated fleet. Returns a finisher."""
        if "stage" not in self.board.caps:
            ctx.note(f"{self.board.label} does not offer 'stage'; L1 ran without a device alongside")
            return None
        name, obs, _ = self.join(ctx)
        mark = self.board.mark()
        self.board.send(cmd="stage", n=99, rate=20, secs=secs)

        def finish():
            e = self.board.wait(("stage_end", "hello"), mark, secs + 75)
            if e["ev"] == "hello":
                ctx.check("ESP32 stays up next to the load", False, "no restart", e["reset"])
            else:
                ctx.metric("esp32_alongside", self.delivered(ctx, obs, name, e, "ESP32 next to the load"))
        return finish
