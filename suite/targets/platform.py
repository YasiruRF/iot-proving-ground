"""Full IoT platforms. The broker tests are reused: a Portal stands in for the observer client and
answers from the platform's own storage and API, and a Device translates the plain
devices/<name>/<kind> topics into whatever the platform expects."""
import json
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path

from ..core import Missing, Review
from ..mqttc import Client, Raw
from .broker import Broker, reading


def split(topic):
    _, name, kind = topic.split("/", 2)
    return name, kind


class Portal:
    """Looks like an observer, but every answer is read back from the platform."""
    connects = [(0, "Success", False)] * 2

    def __init__(self, target, topic=None):
        self.p, self.topic, self.t0 = target, topic, time.time()
        self._status = {}

    def got(self, topic=None):
        topic = topic or self.topic
        name, kind = split(topic)
        if kind == "telemetry":
            return [{"t": r.pop("_t", 0), "topic": topic, "payload": json.dumps(r).encode(), "retain": False}
                    for r in self.p.history(name, self.t0 - 5)]
        if kind == "status":
            seen, on = self._status.setdefault(name, []), self.p.online(name)
            word = {True: "online", False: "offline"}.get(on)
            if word and (not seen or seen[-1]["payload"].decode() != word):
                seen.append({"t": time.time(), "topic": topic, "payload": word.encode(), "retain": False})
            return list(seen)
        if kind == "attributes":
            return [{"t": 0, "topic": topic, "payload": json.dumps(self.p.attributes(name)).encode(), "retain": False}]
        if kind == "ack":
            return [{"t": t, "topic": topic, "payload": json.dumps(a).encode(), "retain": False}
                    for t, a in self.p.get_acks(name)]
        return []

    @property
    def msgs(self):
        kinds = ("telemetry", "ack") if self.topic.endswith("#") else (split(self.topic)[1],)
        names = list(self.p.devs) if self.topic.endswith("#") else [split(self.topic)[0]]
        return [m for n in names[-8:] for k in kinds for m in self.got(f"devices/{n}/{k}")]

    def wait(self, pred, timeout=10):
        end = time.time() + timeout
        while True:
            try:
                ok = pred()
            except (IndexError, OSError, RuntimeError):  # nothing there yet, or the server is restarting
                ok = False
            if ok or time.time() > end:
                return ok
            time.sleep(0.3)

    def pub(self, topic, body, **kw):
        name, kind = split(topic)
        (self.p.configure if kind == "config" else self.p.command)(name, body)


class Feed:
    """Live readings pushed by the platform; an adapter fills .msgs through add()."""
    def __init__(self, topic):
        self.topic, self.msgs, self.cv = topic, [], threading.Condition()

    def add(self, body):
        with self.cv:
            self.msgs.append({"t": time.time(), "topic": self.topic, "payload": json.dumps(body).encode(), "retain": False})
            self.cv.notify_all()

    def got(self, topic=None):
        with self.cv:
            return list(self.msgs)

    def wait(self, pred, timeout=10):
        with self.cv:
            return self.cv.wait_for(pred, timeout)


class Device(Client):
    """A simulated device that speaks the platform's own topics."""
    def __init__(self, ctx, target, name, login=None, **kw):
        self.p, self.name, self.rid = target, name, None
        cid, user, pw = login or target.login(name)
        super().__init__(ctx, cid, user, pw, kw.pop("port", target.port), v5=kw.pop("v5", target.v5), **kw)

    def pub(self, topic, payload, **kw):
        kw.pop("retain", None)
        if not topic.startswith("devices/"):
            return super().pub(topic, payload, **kw)
        kind = split(topic)[1]
        if isinstance(payload, str) and kind == "telemetry" or isinstance(payload, bytes):
            return super().pub(self.p.topic(self.name, kind), payload, **kw)  # deliberately bad payloads
        out = self.p.encode(self.name, kind, payload, self.rid)
        return super().pub(*out, **kw) if out else "Success"

    def sub(self, topic, qos=1, must=True):
        if not topic.startswith("devices/"):
            return super().sub(topic, qos, must)
        r = None
        for t in self.p.inbound(self.name, split(topic)[1]):
            r = super().sub(t, qos, must)
        self.p.after_sub(self, split(topic)[1])
        return r

    def _msg(self, c, u, m):
        flat = self.p.decode(self.name, m.topic, m.payload)
        if flat is not None:
            rid, body = flat
            if not body:
                return  # e.g. "no setting stored yet"
            if rid is not None:
                self.rid = rid
            m.payload = json.dumps(body).encode()
        super()._msg(c, u, m)


class Platform(Broker):
    tier = "A (platform)"
    account_api = True
    v5 = False
    start_timeout = 300
    keeps_conn = False      # a platform may hang up on a device that sends rubbish
    stores = True
    services = ()           # other containers to watch for memory and CPU
    wrap = ""               # envelope the real board puts around a reading

    # ---------- what an adapter provides ----------
    def login(self, name):
        """(client id, user, password) of a device"""
        raise NotImplementedError

    def new_device(self, ctx, name):
        """Create it through the API; return a dict with at least what login() needs."""
        raise NotImplementedError

    def topic(self, name, kind):
        raise NotImplementedError

    def encode(self, name, kind, body, rid):
        return self.topic(name, kind), body

    def inbound(self, name, kind):
        return [self.topic(name, kind)]

    def after_sub(self, dev, kind):
        pass

    def decode(self, name, topic, payload):
        return None

    def history(self, name, since=0):
        raise Missing(f"{self.label} has no stored history")

    def online(self, name):
        return None

    def attributes(self, name):
        return {}

    def command(self, name, body):
        raise Missing(f"{self.label} cannot send commands to a device")

    def get_acks(self, name):
        """[(time, answer)] the device gave to commands"""
        return self.acks.get(name, [])

    def configure(self, name, body):
        self.command(name, body)

    # ---------- plumbing ----------
    def up(self):
        self.devs, self.acks = {}, {}
        info = super().up()
        info["tier"] = self.tier
        for s in self.services:
            self.track(s)
        return info

    restart_with = ()  # other services that make up "the server", e.g. a separate MQTT broker

    def restart(self, ctx):
        for s in self.restart_with:
            self.sh("docker", "restart", self.compose("ps", "-q", s), timeout=60)
        return super().restart(ctx)

    def track(self, service):
        cid = self.compose("ps", "-q", service)
        if cid:
            self.tel.containers[service] = self.sh("docker", "inspect", "-f", "{{.Id}}", cid)

    def _wait_ready(self, timeout=None):
        super()._wait_ready(timeout or self.start_timeout)
        self.api_ready(self.start_timeout)

    def api_ready(self, timeout):
        """Wait until the HTTP API answers as well."""

    def work_copy(self, src):
        """A fresh copy of an installer, outside the project: its secrets need real file permissions."""
        cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "e2e-suite"
        self.root = cache / f"{self.name}-{self.cfg['ports']['broker']['mqtt']}"
        self.wipe()
        shutil.copytree(src, self.root)

    def wipe(self):
        root = getattr(self, "root", None)
        if not root or not root.exists():
            return
        shutil.rmtree(root, ignore_errors=True)
        if root.exists():  # containers wrote files as other users; only a container may remove those
            self.sh("docker", "run", "--rm", "-v", f"{root}:/w", "alpine:3.20", "find", "/w", "-mindepth", "1", "-delete")
            shutil.rmtree(root)

    def until(self, fn, timeout, what):
        end, last = time.time() + timeout, None
        while time.time() < end:
            try:
                last = fn()
                if last:
                    return last
            except Exception as e:
                last = e
            time.sleep(0.5)
        raise RuntimeError(f"{what} not there after {timeout}s: {str(last)[:300]}")

    def device(self, ctx, suffix="dev", runtime=False):
        name = f"{ctx.uid}-{suffix}"
        self.devs[name] = self.new_device(ctx, name)
        return name, self.login(name)[2]

    def observer(self, ctx, topic="devices/#", ws=False, **kw):
        if ws:
            return self.live(ctx, split(topic)[0], topic)
        return Portal(self, topic or "devices/#")

    def live(self, ctx, name, topic):
        raise Missing(f"{self.label} has no live stream")

    def sim(self, ctx, name, pw=None, online=True, **kw):
        ctx.simulated = True
        d = Device(ctx, self, name, **kw)
        d.connect()
        return d

    def topics(self, name):
        return {f"t_{k}": self.topic(name, v) or "" for k, v in (
            ("tele", "telemetry"), ("attr", "attributes"), ("status", "status"), ("cmd", "cmd"), ("ack", "ack"),
            ("conf", "config"))}

    def join(self, ctx, wait=True, login=None, **kw):
        name, pw = login or self.device(ctx, "esp32")
        cid, user, right = self.login(name)
        kw = {"cid": cid, "user": user, "mqtt_password": right, "wrap": self.wrap, "attr_retain": 0, **self.board_extra(name), **kw}
        if login and pw != right:
            kw.update(self.wrong_login(name))
        return super().join(ctx, wait, (name, pw), **kw)

    def board_extra(self, name):
        return {}

    def reading_keys(self, name):
        """Fields to read back; the real board's readings are recognised by all of theirs."""
        return ("seq", "temp", "ts_ms") + (("hum", "vib", "batt", "heap_free", "boot", "stage") if name.endswith("-esp32") else ())

    def wrong_login(self, name):
        return {"mqtt_password": "wrong"}

    def _refusals(self, name, since):
        return [x for x in self.lines[since:] if self.REFUSED.search(x)]

    def _command_wait(self, name, n, timeout=10):
        end = time.time() + timeout
        while len(self.acks.get(name, [])) <= n and time.time() < end:
            time.sleep(0.05)

    # ---------- connection & security ----------
    def _bad(self, ctx, name):
        cid, user, pw = self.login(name)
        w = self.wrong_login(name)
        return Client(ctx, cid, w.get("user", user), w.get("mqtt_password", pw), self.port, v5=self.v5)

    def t_D1(self, ctx):
        a, b = self.device(ctx, runtime=True)[0], self.device(ctx, "two", runtime=True)[0]
        ctx.check("credentials are unique", self.login(a) != self.login(b), True, True)
        ok, why = Device(ctx, self, a).connect(must=False)
        ctx.check("new credentials are accepted", ok, "Success", why)
        ok, why = self._bad(ctx, b).connect(must=False)
        ctx.check("wrong credentials are refused", not ok and "timeout" not in why, "refused", why)

    def t_A1(self, ctx):
        ctx.simulated = True
        name, n = self.device(ctx)[0], len(self.lines)
        ok, why = self._bad(ctx, name).connect(must=False)
        ctx.check("wrong login is refused", not ok and "timeout" not in why, "refused", why)
        hit = self.refusal_logged(name, n)
        ctx.check("refusal is in the server log", bool(hit), "log line about it", hit[:2])
        ok, why = Device(ctx, self, name).connect(must=False)
        ctx.check("right login still works afterwards", ok, "Success", why)

    anonymous_connect = False  # True: it must let strangers connect, e.g. to register
    private = ()  # API addresses that must need a login

    def t_T1a(self, ctx):
        for url in self.private:
            code, _ = self.http("GET", self.base + url, must=False)
            ctx.check(f"{url.split('?')[0]} needs a login", code in (401, 403), "401 or 403", code)
        anon = Client(ctx, ctx.uid, port=self.port, v5=self.v5)
        ok, why = anon.connect(must=False)
        if ok and self.anonymous_connect:
            name = self.device(ctx)[0]
            anon.pub(self.topic(name, "telemetry"), reading(666), timeout=3)
            ctx.sleep(2)
            ctx.evid("connecting without login is allowed for self-registration only", why)
            ctx.check("without login nothing can be stored", not self.history(name), 0, len(self.history(name)))
        else:
            ctx.check("MQTT without login is refused", not ok and "timeout" not in why, "refused", why)

    def as_other_tenant(self, ctx, name):
        """{what was tried: HTTP status} for a second tenant acting on this device"""
        raise Missing(f"{self.label} has no separate tenants")

    def t_T1b(self, ctx):
        name = self.device(ctx)[0]
        d = self.sim(ctx, name)
        ctx.simulated = False
        d.sub(f"devices/{name}/cmd")
        d.pub(f"devices/{name}/telemetry", reading(1))
        for what, (code, leaked) in self.as_other_tenant(ctx, name).items():
            ctx.check(f"tenant B cannot {what}", code >= 400 or not leaked, "refused", [code, leaked])
        ctx.sleep(1)
        ctx.check("nothing of B's reached A's device", not d.got(), 0, len(d.got()))
        get = lambda: [r.get("seq") for r in self.history(name)]
        self.observer(ctx).wait(get, 8)  # storing A's own reading can take a moment
        rows = get()
        ctx.check("A's data is unchanged", rows == [1], [1], rows)

    def t_H3(self, ctx):
        ctx.simulated = True
        name, ka = self.device(ctx)[0], 4
        obs = self.observer(ctx)
        cid, user, pw = self.login(name)
        raw = Raw(ctx, self.port, cid)
        ctx.check("device connects", raw.connect(user=user, pw=pw, keepalive=ka) == 0, 0, 0)
        t0 = time.time()
        ok = obs.wait(lambda: self._status(obs, name) == "online", 8)
        ctx.check("shows online first", ok, "online", self._status(obs, name))
        ctx.log("device frozen: socket open, no more packets")
        ok = obs.wait(lambda: self._status(obs, name) == "offline", 60)
        dt = round(time.time() - t0, 2)
        ctx.check("shows offline after keepalive expiry", ok, "offline", self._status(obs, name))
        ctx.check("within 1.5x keepalive plus 5 s", dt <= ka * 1.5 + 5, f"<= {ka * 1.5 + 5}s", f"{dt}s")
        ctx.check("not before the keepalive ran out", dt >= ka, f">= {ka}s", f"{dt}s")
        ctx.metric("offline_after_s", dt)

    def t_H4(self, ctx):
        name = self.device(ctx)[0]
        cid, user, pw = self.login(name)
        old = Raw(ctx, self.port, cid)
        ctx.check("first login works", old.connect(user=user, pw=pw, keepalive=60) == 0, 0, 0)
        ctx.log("old socket left open, as after a crash")
        t0 = time.time()
        new = Device(ctx, self, name)
        ok, why = new.connect(timeout=90, must=False)
        ctx.check("second login of the same device is accepted", ok, "Success", why)
        while not ok and time.time() - t0 < 100:  # refused: how long does a crashed device stay locked out?
            new.close()
            ctx.sleep(3)
            new = Device(ctx, self, name)
            ok, why = new.connect(timeout=10, must=False)
        ctx.metric("relogin_lockout_s", round(time.time() - t0, 3) if ok else "over 100")
        t, why = old.read(5)
        ctx.evid("what happened to the old session", str(why) if t is None else f"packet type {t}")
        ctx.sleep(2)
        ctx.check("new session stays up", not new.disconnects, 0, len(new.disconnects))

    # ---------- data ----------
    def t_M1(self, ctx):
        name, n = self.device(ctx)[0], 100
        obs, d = self.observer(ctx), self.sim(ctx, name)
        topic, t = f"devices/{name}/telemetry", int(time.time() * 1000)
        acks = [d.pub(topic, reading(i, temp=20 + i / 10, ts_ms=t + i)) for i in range(1, n + 1)]
        obs.wait(lambda: len(obs.got(topic)) >= n, 15)
        got = [json.loads(m["payload"]).get("seq") for m in obs.got(topic)]
        ctx.check("every message confirmed", acks.count("Success") == n, n, acks.count("Success"))
        ctx.check("every seq stored once, in order", got == list(range(1, n + 1)), f"1..{n}", f"{len(got)} stored")

    def b_M1(self, ctx):
        super().b_M1(ctx)
        ctx.notes[:] = ["Read back from the platform's own storage"]

    def t_V3(self, ctx):
        name = self.device(ctx)[0]
        d, t = self.sim(ctx, name), int(time.time() * 1000) - 3_600_000
        ctx.simulated = False
        for i in range(1, 301):
            d.pub(f"devices/{name}/telemetry", reading(i, ts_ms=t + i * 1000), wait=i == 300)
        obs = Portal(self, f"devices/{name}/telemetry")
        obs.t0 = t / 1000
        obs.wait(lambda: len(obs.got()) >= 300, 20)
        got = [json.loads(m["payload"]).get("seq") for m in obs.got()]
        ctx.check("history holds exactly the 300 readings sent", got == list(range(1, 301)), "1..300", f"{len(got)} rows")
        ctx.note("Readings carried times from the past hour, so late (buffered) data is covered too")

    def t_VAL1(self, ctx):
        name = self.device(ctx)[0]
        obs, d, topic = self.observer(ctx), self.sim(ctx, name), f"devices/{name}/telemetry"
        hung_up = 0
        for p in ('{"seq": 1, "temp": ', "not json", b"\xff\xfe\x00\x01", "x" * 20_000):
            ctx.log(f"bad payload of {len(p)} bytes: {d.pub(topic, p, timeout=2)}")
            hung_up += bool(d.disconnects)
            d.close()  # a fresh client each time: the old one would keep resending the bad message
            d = self.sim(ctx, name)
        ctx.metric("disconnects_caused", hung_up)
        d.pub(topic, reading(42))
        seq = lambda: [json.loads(m["payload"]).get("seq") for m in obs.got(topic)]
        obs.wait(lambda: 42 in seq(), 10)
        ctx.check("a good reading still gets stored", 42 in seq(), "seq 42", seq()[-3:])
        d.pub(topic, reading(43, temp=99999))
        obs.wait(lambda: 43 in seq(), 3)
        ctx.evid("impossible value (99999 °C) was stored", 43 in seq())
        n = self.sh("docker", "inspect", "-f", "{{.RestartCount}} {{.State.Running}}", self.cid)
        ctx.check("server did not crash", n == "0 true", "0 true", n)

    def http_ingest(self, name, body):
        raise Missing(f"{self.label} has no HTTP ingestion")

    def coap_ingest(self, name, body):
        raise Missing(f"{self.label} has no CoAP ingestion")

    def _ingest_one(self, ctx, how, send):
        name = self.device(ctx)[0]
        ctx.evid(f"{how} answer", send(name, reading(1)))
        obs = Portal(self, f"devices/{name}/telemetry")
        seq = lambda: [json.loads(m["payload"]).get("seq") for m in obs.got()]
        obs.wait(lambda: seq() == [1], 10)
        ctx.check(f"reading sent over {how} is stored like an MQTT one", seq() == [1], [1], seq())

    def t_P1(self, ctx):
        self._ingest_one(ctx, "HTTP", self.http_ingest)

    def t_P2(self, ctx):
        self._ingest_one(ctx, "CoAP", self.coap_ingest)

    def t_V1(self, ctx):
        name = self.device(ctx)[0]
        topic = f"devices/{name}/telemetry"
        ws, d = self.observer(ctx, topic, ws=True), self.sim(ctx, name)
        for i in range(1, 21):
            d.pub(topic, reading(i))
            ctx.sleep(0.05)
        ws.wait(lambda: len(ws.msgs) >= 20, 8)
        got = [json.loads(m["payload"]).get("seq") for m in ws.got()]
        ctx.check("all 20 arrive live with matching seq", got == list(range(1, 21)), "1..20", got)
        lag = [m["t"] * 1000 - json.loads(m["payload"])["ts_ms"] for m in ws.got()]
        ctx.check("live: worst lag under 1 s", lag and max(lag) < 1000, "< 1000 ms", round(max(lag), 1) if lag else None)

    def t_A2(self, ctx):
        name = self.device(ctx)[0]
        d, attrs = self.sim(ctx, name), {"fw_version": "1.0.0-sim", "chip": "simulated", "mac": "00:00:00:00:00:00"}
        d.pub(f"devices/{name}/attributes", attrs)
        obs, get = self.observer(ctx), lambda: {k: self.attributes(name).get(k) for k in attrs}
        obs.wait(lambda: get() == attrs, 8)
        ctx.check("reported metadata is readable on the device", get() == attrs, attrs, get())

    # ---------- broker features: platforms are usually closed brokers ----------
    def _free_topic(self, ctx):
        """Can one client publish to a topic of its own choice and another receive it?"""
        a, b = (self.sim(ctx, self.device(ctx, s)[0]) for s in ("pub", "sub"))
        ctx.simulated = False
        topic, out = f"t/{ctx.uid}", {}
        for what, fn in (("subscribe", lambda: b.sub(topic, must=False)), ("publish", lambda: a.pub(topic, "x", timeout=3))):
            try:
                out[what] = str(fn())
            except RuntimeError as e:
                out[what] = str(e)
        ctx.sleep(1)
        out["received"] = len(b.got())
        ctx.evid("custom topic between two devices", out)
        if out["received"]:
            raise Review("custom topics are passed on; this broker feature can be tested")
        raise Missing(f"{self.label} is not an open broker: devices can only use its fixed topics")

    t_M2 = t_M3 = t_M4 = t_M6 = t_M7 = _free_topic

    def b_M2(self, ctx):
        self.t_M2(ctx)

    queue_command = None  # queue_command(name, body): keep it until the device is back

    def t_M5(self, ctx):
        name = self.device(ctx)[0]
        if not self.queue_command:  # then an MQTT session that outlives the connection has to do it
            d = self.sim(ctx, name, clean=False)
            d.sub(f"devices/{name}/cmd")
            d.close()
            ctx.sleep(1)
        for i in range(1, 21):
            (self.queue_command or self.command)(name, {"id": f"q{i}", "led": "on"})
        d = self.sim(ctx, name, clean=bool(self.queue_command))
        ctx.simulated = False
        d.on_msg = lambda m: d.pub(f"devices/{name}/ack", {"id": json.loads(m["payload"]).get("id")}, wait=False)
        if self.queue_command:
            d.sub(f"devices/{name}/cmd")
        ids = lambda: [json.loads(m["payload"]).get("id") for m in d.got()]
        d.wait(lambda: len(d.msgs) >= 20, 20)
        want = [f"q{i}" for i in range(1, 21)]
        ctx.check("all 20 commands sent while offline arrive", sorted(set(ids())) == sorted(want), 20, len(set(ids())))
        ctx.evid("order of arrival", ids())
        ctx.note("Platform version of this test: queued commands instead of queued messages")

    # ---------- rules & alarms ----------
    LIMIT = 40

    def rule_device(self, ctx, suffix="dev", bad=False):
        """A device whose temperature is watched by a rule (> LIMIT). bad: add a broken rule next to it."""
        raise Missing(f"{self.label} has no rule engine")

    def alarms(self, name):
        """[True if active, False if cleared], one per alarm"""
        raise Missing(f"{self.label} has no alarms")

    def _alarm(self, ctx, name, send, what=""):
        obs = self.observer(ctx)
        send(20)
        ctx.sleep(1.5)
        ctx.check(f"no alarm at 20 °C{what}", self.alarms(name) == [], [], self.alarms(name))
        t0 = time.time()
        send(99)
        ok = obs.wait(lambda: self.alarms(name) == [True], 10)
        ctx.check(f"one alarm at 99 °C{what}", ok, [True], self.alarms(name))
        ctx.metric("alarm_after_s", round(time.time() - t0, 2))
        return obs

    def _sender(self, ctx, name):
        d = self.sim(ctx, name)
        return lambda t: d.pub(f"devices/{name}/telemetry", reading(1, temp=t))

    def t_R1(self, ctx):
        name = self.rule_device(ctx)
        self._alarm(ctx, name, self._sender(ctx, name))

    def t_R2a(self, ctx):
        name = self.rule_device(ctx)
        send = self._sender(ctx, name)
        ctx.simulated = False
        obs = self._alarm(ctx, name, send)
        send(20)
        ok = obs.wait(lambda: self.alarms(name) == [False], 10)
        ctx.check("alarm clears on recovery", ok, [False], self.alarms(name))

    def b_R1(self, ctx):
        name = self.rule_device(ctx, "esp32")
        self.join(ctx, login=(name, self.login(name)[2]))
        ctx.sleep(3)
        ctx.check("no alarm at room temperature", self.alarms(name) == [], [], self.alarms(name))
        self.board.send(cmd="heat", add=60)
        ok = self.observer(ctx).wait(lambda: self.alarms(name) == [True], 12)
        ctx.check("the board's own 80+ °C reading raises the alarm", ok, [True], self.alarms(name))
        self.board.send(cmd="heat", add=0)

    def t_R3(self, ctx):
        name = self.rule_device(ctx, bad=True)
        send = self._sender(ctx, name)
        ctx.simulated = False
        self._alarm(ctx, name, send, " next to a broken rule")

    def t_H2_R(self, ctx):
        name = self.rule_device(ctx)
        self.restart(ctx)
        send = self._sender(ctx, name)
        ctx.simulated = False
        self._alarm(ctx, name, send, " after a restart")

    def average(self, name):
        """Latest 5-second average of temp worked out by the platform"""
        raise Missing(f"{self.label} has no windowed aggregation")

    def t_R2b(self, ctx):
        name = self.rule_device(ctx)
        self.average(name)
        send, vals = self._sender(ctx, name), [10, 20, 30, 20, 10, 30, 14, 26]
        ctx.simulated = False
        t = []
        for v in vals:
            t.append(time.time())
            send(v)
            ctx.sleep(1)
        # the window may or may not still hold the reading sent about 5 s before the last one
        ok = [round(sum(vals[-n:]) / n, 2) for n in (5, 6)]
        self.observer(ctx).wait(lambda: round(self.average(name) or -1, 2) in ok, 5)
        got = self.average(name)
        ctx.check("rolling 5 s average is right", got is not None and round(got, 2) in ok, f"one of {ok}", got)

    def t_X1(self, ctx):
        raise Missing(f"{self.label} has no import API")

    def set_desired(self, name, body):
        raise Missing(f"{self.label} has no desired / reported state")

    def desired_reported(self, name, key):
        raise Missing(f"{self.label} has no desired / reported state")

    def t_T2(self, ctx):
        name = self.device(ctx)[0]
        self.set_desired(name, {"interval_ms": 500})
        ctx.check("pending while the device is offline", self.desired_reported(name, "interval_ms") == (500, None),
                  [500, None], self.desired_reported(name, "interval_ms"))
        d = self.sim(ctx, name)
        ctx.simulated = False
        d.sub(f"devices/{name}/config")
        ok = d.wait(lambda: any(json.loads(m["payload"]).get("interval_ms") == 500 for m in d.msgs), 8)
        ctx.check("device gets the desired value when it connects", ok, 500, [m["payload"].decode()[:80] for m in d.got()])
        d.pub(f"devices/{name}/attributes", {"interval_ms": 500})
        ok = self.observer(ctx).wait(lambda: self.desired_reported(name, "interval_ms") == (500, 500), 8)
        ctx.check("desired and reported agree afterwards", ok, [500, 500], self.desired_reported(name, "interval_ms"))

    def find_by_value(self, key, below):
        """Names of devices whose latest value is below a limit"""
        raise Missing(f"{self.label} cannot search devices by latest value")

    def t_S1(self, ctx):
        names = [self.device(ctx, f"q{i}")[0] for i in range(3)]
        for n, v in zip(names, (-41, 20, -45)):
            self.sim(ctx, n).pub(f"devices/{n}/telemetry", reading(1, temp=v))
        ctx.simulated = False
        want = {names[0], names[2]}
        get = lambda: {n for n in self.find_by_value("temp", -40) if n in names}
        self.observer(ctx).wait(lambda: get() == want, 8)
        ctx.check("search for temp < -40 returns exactly the 2 cold devices", get() == want, sorted(want), sorted(get()))

    def t_V2(self, ctx):
        raise Missing(f"{self.label} has no dashboard API")

    def t_G1(self, ctx):
        raise Missing(f"{self.label} has no gateway support")

    def t_D2(self, ctx):
        raise Missing(f"{self.label} has no self-registration")

    def t_F0(self, ctx):
        raise Missing(f"{self.label} has no OTA service")

    def _no_rollout(self, ctx):
        raise Missing(f"{self.label} has no staged rollout: no waves, no stop on errors")

    t_F4 = t_F5 = t_F6 = _no_rollout

    # ---------- load ----------
    def _burst(self, ctx, ts):
        name = self.device(ctx)[0]
        obs, d, topic = self.observer(ctx), self.sim(ctx, name), f"devices/{name}/telemetry"
        ctx.simulated = False
        t0, t = time.time(), int(time.time() * 1000)
        infos = [d.pub(topic, reading(i, ts, **({"ts_ms": t + i} if ts else {})), wait=False) for i in range(1, 501)]
        d.wait(lambda: all(i.mid in d.pubacks for i in infos), 30)
        ctx.metric("burst_msg_per_s", round(500 / (time.time() - t0)))
        obs.wait(lambda: len(obs.got(topic)) >= 500, 15)
        seq = {json.loads(m["payload"]).get("seq") for m in obs.got(topic)}
        ctx.check("500 confirmed", sum(i.mid in d.pubacks for i in infos) == 500, 500, sum(i.mid in d.pubacks for i in infos))
        ctx.metric("stored", len(seq))
        ctx.check("all 500 stored", len(seq) == 500, 500, len(seq))
        if len(seq) < 500 and not ts:
            ctx.note("Readings without their own time that arrive in the same millisecond overwrite each other")

    def fleet(self, ctx, n):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(8) as ex:
            return list(ex.map(lambda i: self.device(ctx, f"{i:03}"), range(n)))

    def load_devices(self, ctx, fleet):
        out = []
        for name, _ in fleet:
            cid, user, pw = self.login(name)
            out.append({"cid": cid, "user": user, "password": pw, "topic": self.topic(name, "telemetry"), "wrap": self.wrap})
        return out

    def seq_count(self, name, since):
        return len({r.get("seq") for r in self.history(name, since)})

    def load_stored(self, ctx, fleet, want, secs, sent_done_t=None):
        """Returns (distinct readings in storage, seconds until they were all there)."""
        from concurrent.futures import ThreadPoolExecutor
        ref_t = sent_done_t or time.time()
        since = ref_t - secs - 60
        n_devs = len(fleet)
        per_dev = want // n_devs if n_devs else 0
        indices = sorted({0, n_devs // 4, n_devs // 2, (3 * n_devs) // 4, n_devs - 1}) if n_devs else []
        canaries = [fleet[i] for i in indices]

        while time.time() - ref_t < 30:
            if not canaries or all(self.seq_count(f[0], since) >= per_dev for f in canaries):
                break
            time.sleep(0.2)
        canary_lag = max(0.0, time.time() - ref_t)

        first = True
        while True:
            sweep_start = time.time()
            with ThreadPoolExecutor(8) as ex:
                total = sum(ex.map(lambda f: self.seq_count(f[0], since), fleet))
            if total >= want:
                lag = canary_lag if first else max(canary_lag, sweep_start - ref_t)
                return total, round(lag, 2)
            first = False
            if time.time() - ref_t >= 30:
                return total, round(max(canary_lag, time.time() - ref_t), 2)
            time.sleep(0.5)
