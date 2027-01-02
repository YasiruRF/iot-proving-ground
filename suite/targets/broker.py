"""Tests shared by every MQTT broker. A broker file only says how to start it and how logins work."""
import json
import re
import secrets
import socket
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request

from ..core import Missing, Review
from ..mqttc import Client, Raw, connect_packet, publish_packet
from .base import ROOT, BaseTarget
from .broker_board import BoardTests


def reading(seq, ts=True, **kw):
    r = {"seq": seq, "ts_ms": int(time.time() * 1000), "temp": 26.4, "hum": 58.1, "vib": 0.42, "batt": 3.91,
         "heap_free": 41200, **kw}
    if not ts:
        del r["ts_ms"]
    return r


def seqs(msgs):
    return [json.loads(m["payload"])["seq"] for m in msgs]


class Broker(BoardTests, BaseTarget):
    label = ""            # name used in sentences
    licence = ""
    has_login = True      # False: the broker itself accepts anybody
    runtime_accounts = True  # accounts can be added while it runs
    account_api = True    # ... and through an API rather than a file
    stores = False        # True: readings end up in a database we can read back
    tuned = None          # what differs from the default configuration
    service = "broker"
    mqtt_tls = True
    lan_file = "../netem/compose.lan.yml"

    # ---------- lifecycle ----------
    def render(self):
        """Write configuration into self.runtime and add to self.env."""

    def ready(self):
        """After the port answers: set up logins. Raise to fail the start."""

    def version(self):
        return ""

    def up(self):
        p = self.cfg["ports"]["broker"]
        self.port, self.tls_port, self.ws_port = p["mqtt"], p["mqtts"], p["ws"]
        self.port5, self.ui_port, self.api_port = self.port, p["ui"], p["api"]
        self.admin_pw = secrets.token_urlsafe(18)
        self.env = {"E2E_RUNTIME": str(self.runtime), "E2E_MQTT": self.port, "E2E_MQTTS": self.tls_port,
                    "E2E_WS": self.ws_port, "E2E_UI": self.ui_port, "E2E_API": self.api_port, "E2E_V5": p["mqtt5"],
                    "E2E_ADMIN_PW": self.admin_pw}
        if self.board:
            self.env["E2E_LAN"] = self.board.ip
            self.files.append(self.lan_file)
        self.compose("down", "-v", "--remove-orphans", check=False)  # leftovers of a crashed run
        for port in p.values():
            self.need_port(port)
        self._certs()
        self._pool = {}
        self.rec.log("pulling image (first run only)")
        self.compose("pull", "--policy", "missing", self.service)
        self.render()
        t0 = time.time()
        self.compose("up", "-d", self.service)
        self.cid = self.watch(self.service)
        self._wait_ready()
        ready = round(time.time() - t0, 2)
        self.ready()
        image = self.sh("docker", "inspect", "-f", "{{.Config.Image}} {{.Image}}", self.cid)
        info = {"image": image, "version": self.version(), "ready_s": ready, "tier": "C (broker)", "licence": self.licence,
                "configuration": self.tuned or "default, plus listeners, logins and TLS"}
        self.rec.log(f"broker ready in {ready}s: {info['version']}", info=info)
        self._surface = None
        return info

    def _certs(self):
        d = self.runtime
        run = lambda *c: self.sh("openssl", *c)
        run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30", "-subj", "/CN=e2e-test-ca",
            "-keyout", str(d / "ca.key"), "-out", str(d / "ca.crt"))
        run("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
            "-keyout", str(d / "server.key"), "-out", str(d / "server.csr"))
        (d / "san.ext").write_text("subjectAltName=DNS:localhost,IP:127.0.0.1" +
                                    (f",DNS:{self.board.ip},IP:{self.board.ip}" if self.board else "") + "\n")
        # the DNS copy of the address is for the ESP32's mbedTLS 2.x, which ignores IP entries
        run("x509", "-req", "-in", str(d / "server.csr"), "-CA", str(d / "ca.crt"), "-CAkey", str(d / "ca.key"),
            "-CAcreateserial", "-days", "30", "-extfile", str(d / "san.ext"), "-out", str(d / "server.crt"))
        (d / "server.key").chmod(0o644)  # throwaway test key; the container's own user must read it

    def _wait_ready(self, timeout=120):
        """Until the broker answers a CONNECT. Uses a valid login if there is one: some brokers
        just hang up on a wrong one, which looks the same as not being up yet."""
        user, pw = self._pool["o"][-1] if self._pool else ("probe", "probe")
        end, last = time.time() + timeout, None
        while time.time() < end:
            try:
                with socket.create_connection(("127.0.0.1", self.port), 2) as s:
                    s.sendall(connect_packet("ready-probe", user, pw))
                    s.settimeout(2)
                    last = s.recv(4)
                    if last[:1] == b"\x20":
                        return
            except OSError as e:
                last = e
            if self.sh("docker", "inspect", "-f", "{{.State.Status}}", self.cid) == "exited":
                time.sleep(0.5)
                raise RuntimeError(f"broker exited at startup: {self.lines[-6:]}")
            time.sleep(0.1)
        raise RuntimeError(f"broker not ready after {timeout}s: {last!r}")

    def restart(self, ctx):
        ctx.log("restarting the broker container")
        t0 = time.time()
        self.sh("docker", "restart", self.cid, timeout=60)
        self._wait_ready()
        # `docker logs -f` ends when the container stops; follow again from here on
        self._log_proc.wait(5)
        self.follow("broker", self.cid, "0")
        return t0, time.time()

    # ---------- logins ----------
    # Brokers that keep logins in files get a pool of accounts before they start: "dNNN" may use
    # devices/<own name>/# and load/<any>/<own name>, "oNN" may use everything.
    POOL = 420

    def make_pool(self):
        self._pool = {"d": [(f"d{i:03}", secrets.token_hex(8)) for i in range(self.POOL)],
                      "o": [(f"o{i:03}", secrets.token_hex(8)) for i in range(140)]}
        self._free = {k: list(v) for k, v in self._pool.items()}
        return self._pool

    def create(self, ctx, accounts):
        """accounts: [(name, password, topic filter)]. For brokers with an account API."""
        raise NotImplementedError

    def add_to_file(self, ctx, name, pw):
        """Add a device login while the broker runs. For brokers with account files."""
        raise Missing(f"{self.label} cannot add a login while running: it needs a restart")

    def device(self, ctx, suffix="dev", runtime=False):
        """A login that may only use devices/<name>/#. runtime: must be added to the running broker."""
        if self._pool and not runtime:
            return self._free["d"].pop(0)
        name, pw = f"{ctx.uid}-{suffix}", secrets.token_urlsafe(12)
        if self._pool:
            self.add_to_file(ctx, name, pw)
        else:
            self.create(ctx, [(name, pw, f"devices/{name}/#")])
        return name, pw

    def fleet(self, ctx, n):
        """n logins for the load test, each limited to its own load topic."""
        if self._pool:
            return [(*self._free["d"].pop(0),) for _ in range(n)]
        acc = [(f"{ctx.uid}-{i:03}", secrets.token_urlsafe(12)) for i in range(n)]
        self.create(ctx, [(a, p, f"load/{ctx.uid}/{a}") for a, p in acc])
        return acc

    # ---------- helpers ----------
    def observer(self, ctx, topic="devices/#", **kw):
        """A backend-style client that may read and write everything."""
        if self._pool:
            name, pw = self._free["o"].pop(0)
        else:
            name, pw = f"{ctx.uid}-obs{secrets.token_hex(2)}", secrets.token_urlsafe(12)
            self.create(ctx, [(name, pw, "#")])
        c = Client(ctx, name, name, pw, kw.pop("port", self.port), **kw)
        c.connect()
        if topic:
            c.sub(topic)
        return c

    def sim(self, ctx, name, pw, online=True, **kw):
        """Simulated device: birth message and last will on devices/<name>/status."""
        ctx.simulated = True
        st = f"devices/{name}/status"
        c = Client(ctx, name, name, pw, kw.pop("port", self.port), will=(st, "offline"), **kw)
        c.connect()
        if online:
            c.pub(st, "online", retain=True)
        return c

    def surface(self, ctx):
        """What the broker really exposes; evidence for MISSING results."""
        if self._surface is None:
            sh = lambda c: self.sh("docker", "exec", self.cid, "sh", "-c", c, check=False)
            tcp, udp = set(), set()
            for proto, out in (("tcp", tcp), ("udp", udp)):
                for line in sh(f"cat /proc/net/{proto} /proc/net/{proto}6 2>/dev/null").splitlines():
                    f = line.split()
                    if len(f) > 3 and ":" in f[1] and (proto == "udp" or f[3] == "0A"):
                        addr, port = f[1].rsplit(":", 1)
                        if addr not in ("0B00007F",):  # Docker's internal DNS
                            out.add(int(port, 16))
            self._surface = {"listening_tcp": sorted(tcp), "listening_udp": sorted(udp),
                             "plugins": sh("find /usr/lib -name 'mosquitto*.so'").split(),
                             "processes": sh("ps -o comm").split()[1:]}
        ctx.evid("broker surface (open ports, plugins, processes)", self._surface)
        return self._surface

    def missing(self, ctx, why):
        self.surface(ctx)
        raise Missing(why)

    # ---------- connection & security ----------
    def no_login(self, ctx):
        if not self.has_login:
            ok, why = Client(ctx, ctx.uid, port=self.port).connect(must=False)
            ctx.evid("connecting without any login", why)
            raise Missing(f"{self.label} has no login of its own; it accepts everybody unless an external "
                          f"service checks logins" if ok else "no login support found")

    def t_D1(self, ctx):
        self.no_login(ctx)
        name, pw = self.device(ctx, runtime=True)
        other, other_pw = self.device(ctx, "two", runtime=True)
        ctx.check("credentials are unique", pw != other_pw and name != other, True, True)
        ok, why = Client(ctx, name, name, pw, self.port).connect(must=False)
        ctx.check("new credentials are accepted", ok, "Success", why)
        ok, why = Client(ctx, name + "x", name, other_pw, self.port).connect(must=False)
        ctx.check("another device's password is refused", not ok and "timeout" not in why, "refused", why)
        if not self.account_api and all(c["ok"] for c in ctx.checks):
            raise Missing(f"{self.label} has no API for creating devices. Adding a line to its login file does work "
                          "without a restart (tested)")

    def t_D2(self, ctx):
        self.no_login(ctx)
        ok, why = Client(ctx, ctx.uid, "never-registered", "x", self.port).connect(must=False)
        ctx.evid("connection of an unregistered device", why)
        if ok:
            raise Review("an unregistered device was let in")
        self.missing(ctx, "No self-registration: an unknown device is refused and must be created by an admin")

    REFUSED = re.compile(r"authori[sz]|authenti|denied|refus|bad.?user|not_allowed|invalid|password", re.I)

    def refusal_logged(self, name, since):
        end = time.time() + 15  # HiveMQ writes its log in batches, seconds later
        while not (hits := self._refusals(name, since)) and time.time() < end:
            time.sleep(0.5)
        return hits

    def _refusals(self, name, since):
        return [x for x in self.lines[since:] if name in x and self.REFUSED.search(x)]

    def t_A1(self, ctx):
        self.no_login(ctx)
        ctx.simulated = True
        name, pw = self.device(ctx)
        n = len(self.lines)
        ok, why = Client(ctx, name, name, pw + "wrong", self.port).connect(must=False)
        ctx.check("wrong password is refused", not ok and "timeout" not in why, "refused", why)
        ctx.sleep(0.5)
        hit = self.refusal_logged(name, n)
        ctx.check("refusal is in the server log", bool(hit), "log line naming the client", hit[:2])
        ok, why = Client(ctx, name, name, pw, self.port).connect(must=False)
        ctx.check("right password still works afterwards", ok, "Success", why)

    def t_T1a(self, ctx):
        self.no_login(ctx)
        for label, kw in (("TCP", {"port": self.port}), ("WebSocket", {"port": self.ws_port, "ws": True}),
                          ("TLS", {"port": self.tls_port, "tls_ca": self.runtime / "ca.crt"})):
            ok, why = Client(ctx, f"{ctx.uid}-{label}", **kw).connect(must=False)
            ctx.check(f"no login is refused over {label}", not ok and "timeout" not in why, "refused", why)

    def t_T1b(self, ctx):
        self.no_login(ctx)
        a, apw = self.device(ctx, "tenant-a")
        b, bpw = self.device(ctx, "tenant-b")
        ca = self.sim(ctx, a, apw)
        ctx.simulated = False
        ca.sub(f"devices/{a}/cmd")
        obs = self.observer(ctx)
        cb = Client(ctx, b, b, bpw, self.port)
        cb.connect()
        answers = {}

        def attempt(what, fn):
            try:
                answers[what] = str(fn())
            except RuntimeError as e:  # no SUBACK: some brokers just hang up
                answers[what] = str(e)
            cb.wait(lambda: cb.c.is_connected(), 5)
        attempt("read A", lambda: cb.sub(f"devices/{a}/#", must=False))
        attempt("read everything", lambda: cb.sub("#", must=False))
        ca.pub(f"devices/{a}/telemetry", reading(1))
        attempt("write A's telemetry", lambda: cb.pub(f"devices/{a}/telemetry", reading(666), timeout=3))
        attempt("command A", lambda: cb.pub(f"devices/{a}/cmd", {"cmd": "reboot"}, timeout=3))
        ctx.sleep(1.5)
        ctx.evid("how the broker answered tenant B", answers)
        ctx.check("nothing of A's reached B", not cb.got(), 0, len(cb.got()))
        ctx.check("B's fake reading was dropped", seqs(obs.got(f"devices/{a}/telemetry")) == [1], [1],
                  seqs(obs.got(f"devices/{a}/telemetry")))
        ctx.check("B's command did not reach A", not ca.got(), 0, len(ca.got()))
        ca.pub(f"devices/{a}/cmd", {"cmd": "own"})
        ctx.check("A's own topic works (control)", ca.wait(lambda: ca.msgs, 5), 1, len(ca.got()))

    def _status(self, obs, name):
        m = obs.got(f"devices/{name}/status")
        return m[-1]["payload"].decode() if m else None

    presence = None  # presence(client id) -> bool, if the broker has an API for it

    def presence_check(self, ctx, name, want):
        """The broker's own opinion, next to the birth / last-will messages."""
        if not self.presence:
            ctx.note("This broker has no device list; presence here is the standard birth / last-will pattern")
            return
        end = time.time() + 10
        while self.presence(name) != want and time.time() < end:
            ctx.sleep(0.3)
        ctx.check(f"the broker's API says {'online' if want else 'offline'}", self.presence(name) == want, want,
                  self.presence(name))

    def t_H1(self, ctx):
        name, pw = self.device(ctx)
        obs = self.observer(ctx)
        t0 = time.time()
        self.sim(ctx, name, pw)
        ok = obs.wait(lambda: self._status(obs, name) == "online", 5)
        ctx.check("shows online within 5 s", ok, "online", self._status(obs, name))
        ctx.metric("online_after_s", round(time.time() - t0, 3))
        self.presence_check(ctx, name, True)

    def t_H3(self, ctx):
        ctx.simulated = True
        name, pw = self.device(ctx)
        obs = self.observer(ctx)
        st, ka = f"devices/{name}/status", 4
        raw = Raw(ctx, self.port, name)
        ctx.check("device connects", raw.connect(user=name, pw=pw, keepalive=ka, will=(st, "offline")) == 0, 0, 0)
        raw.send(publish_packet(st, "online", 1, 1, retain=True), "PUBLISH online")
        t0 = time.time()
        obs.wait(lambda: self._status(obs, name) == "online", 5)
        ctx.log("device frozen: socket open, no more packets")
        ok = obs.wait(lambda: self._status(obs, name) == "offline", 60)
        dt = round(time.time() - t0, 2)
        ctx.check("shows offline after keepalive expiry", ok, "offline", self._status(obs, name))
        ctx.check("within 1.5x keepalive plus 5 s", dt <= ka * 1.5 + 5, f"<= {ka * 1.5 + 5}s", f"{dt}s")
        ctx.check("not before the keepalive ran out", dt >= ka, f">= {ka}s", f"{dt}s")
        ctx.metric("keepalive_s", ka)
        ctx.metric("offline_after_s", dt)

    def t_H5(self, ctx):
        name, pw = self.device(ctx)
        obs = self.observer(ctx)
        for i in range(3):
            d = self.sim(ctx, name, pw, keepalive=4)
            d.pub(f"devices/{name}/telemetry", reading(i))
            d.drop()
        last = self.sim(ctx, name, pw, keepalive=4)
        ctx.sleep(8)  # past the old sessions' keepalive
        ctx.check("status is online after 3 rapid resets", self._status(obs, name) == "online", "online",
                  self._status(obs, name))
        ctx.check("last connection stayed up", not last.disconnects, 0, len(last.disconnects))
        ctx.evid("status history", [m["payload"].decode() for m in obs.got(f"devices/{name}/status")])

    def t_H2(self, ctx):
        name, pw = self.device(ctx)
        obs = self.observer(ctx)
        d = self.sim(ctx, name, pw)
        topic = f"devices/{name}/telemetry"
        d.pub(topic, reading(1))
        n = len(d.connects)
        down, ready = self.restart(ctx)
        # a login sent while the server is still starting can go unanswered; the client then gives up after its keep-alive
        ok = d.wait(lambda: len(d.connects) > n and not d.connects[-1][2], 75)
        ctx.check("device reconnects by itself within 75 s", ok, "reconnected", len(d.connects) - n)
        obs.wait(lambda: len(obs.connects) > 1, 30)
        ctx.sleep(0.5)
        d.pub(topic, reading(2))
        obs.wait(lambda: 2 in seqs(obs.got(topic)), 10)
        ctx.check("telemetry flows after the restart", 2 in seqs(obs.got(topic)), "seq 2", seqs(obs.got(topic)))
        ctx.metric("server_back_after_s", round(ready - down, 2))
        if ok:
            ctx.metric("device_back_after_s", round(d.connects[-1][0] - down, 2))

    def t_H4(self, ctx):
        name, pw = self.device(ctx)
        old = Raw(ctx, self.port, name)
        ctx.check("first login works", old.connect(user=name, pw=pw, keepalive=60) == 0, 0, 0)
        ctx.log("old socket left open, as after a crash")
        t0 = time.time()
        new = Client(ctx, name, name, pw, self.port)
        ok, why = new.connect(timeout=90, must=False)
        ctx.check("second login with the same ID is accepted", ok, "Success", why)
        ctx.metric("relogin_lockout_s", round(time.time() - t0, 3))
        t, why = old.read(5)
        ctx.check("old session was closed by the server", t is None and "closed" in str(why), "closed", str(why))
        ctx.sleep(2)
        ctx.check("new session stays up", not new.disconnects, 0, len(new.disconnects))

    # ---------- data ----------
    def t_M1(self, ctx):
        name, pw = self.device(ctx)
        obs = self.observer(ctx)
        d = self.sim(ctx, name, pw)
        topic, n = f"devices/{name}/telemetry", 100
        acks = [d.pub(topic, reading(i, temp=20 + i / 10)) for i in range(1, n + 1)]
        obs.wait(lambda: len([m for m in obs.msgs if m["topic"] == topic]) >= n, 10)
        got = seqs(obs.got(topic))
        ctx.check("every message confirmed", acks.count("Success") == n, n, acks.count("Success"))
        ctx.check("every seq delivered once, in order", got == list(range(1, n + 1)), f"1..{n}", f"{len(got)} received")
        ctx.note("Delivery only: a broker stores no history (see V3)")
        ctx.metric("sent_acked_delivered", [n, acks.count("Success"), len(got)])

    def t_A2(self, ctx):
        name, pw = self.device(ctx)
        d = self.sim(ctx, name, pw)
        attrs = {"fw_version": "1.0.0-sim", "chip": "simulated", "mac": "00:00:00:00:00:00"}
        d.pub(f"devices/{name}/attributes", attrs, retain=True)
        obs = self.observer(ctx, f"devices/{name}/attributes")
        obs.wait(lambda: obs.msgs, 5)
        got = json.loads(obs.msgs[0]["payload"]) if obs.msgs else None
        ctx.check("reported metadata is readable later", got == attrs, attrs, got)
        ctx.note("Kept as a retained message; a broker has no device page")

    def t_V1(self, ctx):
        name, pw = self.device(ctx)
        ws = self.observer(ctx, f"devices/{name}/telemetry", port=self.ws_port, ws=True)
        d = self.sim(ctx, name, pw)
        for i in range(1, 21):
            d.pub(f"devices/{name}/telemetry", reading(i))
            ctx.sleep(0.05)
        ws.wait(lambda: len(ws.msgs) >= 20, 5)
        got = seqs(ws.got())
        ctx.check("all 20 arrive over WebSocket with matching seq", got == list(range(1, 21)), "1..20", got)
        lag = [m["t"] * 1000 - json.loads(m["payload"])["ts_ms"] for m in ws.got()]
        ctx.check("live: worst lag under 1 s", lag and max(lag) < 1000, "< 1000 ms", round(max(lag), 1) if lag else None)

    def t_V3(self, ctx):
        name, pw = self.device(ctx)
        d = self.sim(ctx, name, pw)
        for i in range(1, 6):
            d.pub(f"devices/{name}/telemetry", reading(i))
        late = self.observer(ctx, f"devices/{name}/telemetry")
        ctx.sleep(1)
        ctx.evid("history seen by a client that joined after 5 readings", len(late.got()))
        if late.got():
            raise Review("past readings were returned; check for a storage plugin")
        self.missing(ctx, "No stored history: a late client gets none of 5 past readings")

    http_publish = None  # http_publish(topic, body) -> status code, if supported
    coap_publish = None  # coap_publish(ctx, topic, body) -> answer code, if supported

    def _ingest(self, ctx, how, send):
        topic, obs = f"t/{ctx.uid}", self.observer(ctx, None)
        obs.sub(topic)
        ctx.evid(f"{how} answer", send(topic, json.dumps(reading(1))))
        obs.wait(lambda: obs.msgs, 5)
        ctx.check(f"reading sent over {how} arrives like an MQTT one", seqs(obs.got()) == [1], [1], seqs(obs.got()))

    def t_P1(self, ctx):
        if self.http_publish:
            return self._ingest(ctx, "HTTP", self.http_publish)
        tried = {}
        for port in (self.port, self.ws_port):
            req = urllib.request.Request(f"http://127.0.0.1:{port}/telemetry", json.dumps(reading(1)).encode(),
                                         {"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=3) as r:
                    tried[port] = r.status
            except urllib.error.HTTPError as e:
                tried[port] = e.code
            except Exception as e:
                tried[port] = repr(e)
        ctx.evid("HTTP POST of a reading, by port", tried)
        if any(isinstance(v, int) and v < 300 for v in tried.values()):
            raise Review("an HTTP POST was accepted")
        self.missing(ctx, "No HTTP ingestion: POST is not accepted on any open port")

    def t_P2(self, ctx):
        if self.coap_publish:
            return self._ingest(ctx, "CoAP", lambda t, b: self.coap_publish(ctx, t, b))
        s = self.surface(ctx)
        if 5683 in s["listening_udp"]:
            raise Review("something listens on the CoAP port")
        raise Missing(f"No CoAP: port 5683 is closed (open UDP ports: {s['listening_udp'] or 'none'})")

    def t_G1(self, ctx):
        self.missing(ctx, "No device model, so no gateway / child-device attribution; only topic naming")

    def t_V2(self, ctx):
        self.missing(ctx, "No user dashboards or dashboard API")

    def t_VAL1(self, ctx):
        name, pw = self.device(ctx)
        obs = self.observer(ctx)
        d = self.sim(ctx, name, pw)
        topic = f"devices/{name}/telemetry"
        bad = ['{"seq": 1, "temp": ', "", b"\xff\xfe\x00\x01", '{"seq":1,"temp":99999}', "x" * 200_000]
        for p in bad:
            ctx.log(f"bad payload of {len(p)} bytes: {d.pub(topic, p)}")
        for label, data in (("garbage instead of CONNECT", b"\xde\xad\xbe\xef" * 20),
                            ("truncated CONNECT", b"\x10\xff\xff\x7f\x00\x04MQTT")):
            r = Raw(ctx, self.port, f"{ctx.uid}-bad")
            r.send(data, label)
            t, why = r.read(3)
            ctx.evid(f"server reaction to {label}", str(why))
            r.close()
        obs.wait(lambda: len(obs.got(topic)) >= len(bad), 5)
        ctx.evid("bad payloads passed on unchanged", len(obs.got(topic)))
        ctx.check("device connection survived", not d.disconnects, 0, len(d.disconnects))
        d.pub(topic, reading(42))
        obs.wait(lambda: b'"seq": 42' in obs.got(topic)[-1]["payload"], 5)
        ctx.check("a good reading still gets through", b'"seq": 42' in obs.got(topic)[-1]["payload"], "seq 42",
                  obs.got(topic)[-1]["payload"][:60].decode())
        n = self.sh("docker", "inspect", "-f", "{{.RestartCount}} {{.State.Running}}", self.cid)
        ctx.check("broker did not crash", n == "0 true", "0 true", n)
        ctx.note("A broker does not inspect payloads; it forwards malformed data to consumers")

    # ---------- broker features ----------
    def t_M2(self, ctx):
        name, pw = self.device(ctx)
        d = self.sim(ctx, name, pw)
        topic = f"devices/{name}/last"
        for i in (1, 2, 3):
            d.pub(topic, reading(i), retain=True)
        late = self.observer(ctx, topic)
        late.wait(lambda: late.msgs, 5)
        ctx.sleep(0.5)
        ctx.check("late subscriber gets only the last value", seqs(late.got()) == [3], [3], seqs(late.got()))
        ctx.check("marked as retained", late.msgs and late.msgs[0]["retain"], True, late.msgs and late.msgs[0]["retain"])

    def t_M3(self, ctx):
        obs = self.observer(ctx, f"t/{ctx.uid}")
        props = {"trace-id": ctx.uid, "unit": "°C"}
        obs.pub(f"t/{ctx.uid}", reading(1), props=props)
        obs.wait(lambda: obs.msgs, 5)
        got = obs.msgs[0]["props"] if obs.msgs else None
        ctx.check("broker's MQTT 5 Maximum Packet Size is valid (<= 268435455)", not obs.spec_violations, "valid", obs.spec_violations)
        ctx.check("user properties arrive unchanged", got == props, props, got)

    def t_M4(self, ctx):
        topic = f"t/{ctx.uid}"
        subs = [self.observer(ctx, f"$share/workers/{topic}") for _ in range(2)]
        src = self.observer(ctx, None)
        for i in range(40):
            src.pub(topic, reading(i))
        total = lambda: sum(len(s.got()) for s in subs)
        end = time.time() + 5
        while total() < 40 and time.time() < end:
            ctx.sleep(0.05)
        ctx.sleep(0.5)
        counts = [len(s.got()) for s in subs]
        ctx.check("40 received in total", sum(counts) == 40, 40, sum(counts))
        ctx.check("no message delivered twice", len({x for s in subs for x in seqs(s.got())}) == 40, 40, counts)
        ctx.check("both subscribers got a share", min(counts) > 0, "> 0 each", counts)

    def t_M5(self, ctx):
        name, pw = self.device(ctx)
        topic = f"devices/{name}/queue"
        kw = dict(clean=False, expiry=300)
        first = Client(ctx, name, name, pw, self.port, **kw)
        first.connect()
        first.sub(topic)
        first.close()
        src = self.observer(ctx, None)
        for i in range(1, 21):
            src.pub(topic, reading(i))
        back = Client(ctx, name, name, pw, self.port, **kw)
        back.connect()
        back.wait(lambda: len(back.msgs) >= 20, 10)
        ctx.sleep(0.5)
        ctx.check("all 20 queued messages arrive in order", seqs(back.got()) == list(range(1, 21)), "1..20", seqs(back.got()))

    def t_M6(self, ctx):
        topic = f"t/{ctx.uid}"
        obs = self.observer(ctx, None)
        obs.sub(topic, 2)
        for i in range(1, 21):
            obs.pub(topic, reading(i), qos=2)
        obs.wait(lambda: len(obs.msgs) >= 20, 10)
        ctx.check("20 QoS 2 messages arrive once each", sorted(seqs(obs.got())) == list(range(1, 21)), 20, len(obs.got()))
        name, pw = self.device(ctx)
        t2 = f"devices/{name}/q2"
        obs.sub(t2, 2)
        raw = Raw(ctx, self.port, name)
        raw.connect(user=name, pw=pw)
        body = json.dumps(reading(99))
        raw.send(publish_packet(t2, body, 2, 7), "PUBLISH QoS 2")
        ctx.log(f"PUBREC: {raw.read()[0]}")
        raw.send(publish_packet(t2, body, 2, 7, dup=True), "the same PUBLISH again (DUP), as after a lost PUBREC")
        ctx.log(f"PUBREC: {raw.read()[0]}")
        raw.send(b"\x62\x02\x00\x07", "PUBREL")
        raw.read()
        obs.wait(lambda: obs.got(t2), 5)
        ctx.sleep(1)
        ctx.check("a retransmitted message is delivered once", len(obs.got(t2)) == 1, 1, len(obs.got(t2)))

    def t_M7(self, ctx):
        topic = f"t/{ctx.uid}"
        src = self.observer(ctx, None)
        src.pub(topic, reading(7), retain=True)
        src.close()
        down, ready = self.restart(ctx)
        late = self.observer(ctx, topic)
        late.wait(lambda: late.msgs, 5)
        ctx.check("retained value survives the restart", seqs(late.got()) == [7], [7], seqs(late.got()))
        ctx.metric("restart_s", round(ready - down, 2))

    # ---------- commands ----------
    def _command(self, ctx, obs, d, name):
        def act(m):
            cmd = json.loads(m["payload"])
            d.state = cmd["led"]
            d.pub(f"devices/{name}/ack", {"id": cmd["id"], "led": d.state}, wait=False)
        d.on_msg, d.state = act, None
        d.sub(f"devices/{name}/cmd")
        t0 = time.time()
        obs.pub(f"devices/{name}/cmd", {"id": ctx.uid, "led": "on"})
        ack = f"devices/{name}/ack"
        obs.wait(lambda: any(m["topic"] == ack for m in obs.msgs), 5)
        got = [json.loads(m["payload"]) for m in obs.got(ack)]
        ctx.check("command executed and acknowledged once", got == [{"id": ctx.uid, "led": "on"}] and d.state == "on",
                  "1 matching ack", got)
        ctx.metric("command_round_trip_ms", round((time.time() - t0) * 1000, 1))

    def t_C1(self, ctx):
        name, pw = self.device(ctx)
        obs = self.observer(ctx)
        self._command(ctx, obs, self.sim(ctx, name, pw), name)

    def t_C0(self, ctx):
        obs = self.observer(ctx)
        name, pw = self.device(ctx, runtime=self.has_login)
        self._command(ctx, obs, self.sim(ctx, name, pw), name)
        ctx.note("Device was created moments before the command; no reload or sync step")

    def t_C2(self, ctx):
        name, pw = self.device(ctx)
        obs = self.observer(ctx)
        topic = f"devices/{name}/config"
        d = self.sim(ctx, name, pw)
        d.sub(topic)
        obs.pub(topic, {"interval_ms": 250}, retain=True)
        d.wait(lambda: d.msgs, 5)
        iv = json.loads(d.msgs[0]["payload"])["interval_ms"] if d.msgs else None
        ctx.check("device receives the new interval", iv == 250, 250, iv)
        for i in range(8):
            d.pub(f"devices/{name}/telemetry", reading(i))
            ctx.sleep((iv or 1000) / 1000)
        t = [m["t"] for m in obs.got(f"devices/{name}/telemetry")]
        gap = round(statistics.median(b - a for a, b in zip(t, t[1:])) * 1000)
        ctx.check("reporting interval really changed", 225 <= gap <= 350, "about 250 ms", f"{gap} ms")
        d.drop()
        again = self.sim(ctx, name, pw)
        again.sub(topic)
        again.wait(lambda: again.msgs, 3 if self.stores else 5)
        if self.stores:
            ctx.evid("setting sent again after a restart (see T2)", bool(again.msgs))
        else:
            ctx.check("setting is delivered again after a restart", again.msgs, 1, len(again.msgs))
        ctx.note("Saving the setting in the device's own flash is checked on the real board")

    def sync_new_devices(self):
        """Hook for platforms that need a sync step before newly created devices receive commands."""

    def t_C3(self, ctx):
        name, pw = self.device(ctx)
        d = self.sim(ctx, name, pw)
        for i in range(5):
            self.device(ctx, f"new{i}", runtime=self.has_login)
            d.pub(f"devices/{name}/telemetry", reading(i))
        self.sync_new_devices()
        ctx.sleep(1)
        ctx.check("existing connection stayed up while 5 devices were added", not d.disconnects and len(d.connects) == 1,
                  "0 disconnects", len(d.disconnects))

    add_rule = None  # add_rule(id, topic, limit, output topic): republish readings above a limit

    def _fires(self, ctx, obs, topic, out, what):
        n = len(obs.got(out))
        obs.pub(topic, reading(1, temp=20))
        obs.pub(topic, reading(2, temp=99))
        obs.wait(lambda: len(obs.got(out)) > n, 5)
        ctx.sleep(0.7)
        hits = obs.got(out)[n:]
        ctx.evid(f"rule output {what}", [m["payload"].decode("utf-8", "replace")[:200] for m in hits])
        ctx.check(f"rule fires once, for 99 °C and not 20 °C, {what}", len(hits) == 1, 1, len(hits))

    def _rule(self, ctx, suffix=""):
        topic, out = f"devices/{ctx.uid}{suffix}/telemetry", f"alerts/{ctx.uid}{suffix}"
        self.add_rule(f"r{ctx.uid}{suffix}", topic, 40, out)
        return topic, out

    def t_R1(self, ctx):
        if self.add_rule:
            topic, out = self._rule(ctx)
            obs = self.observer(ctx, out)
            return self._fires(ctx, obs, topic, out, "after it was added")
        obs = self.observer(ctx, "#")
        obs.pub(f"devices/{ctx.uid}/telemetry", reading(1, temp=99))
        ctx.sleep(1.5)
        live = [m["topic"] for m in obs.got() if not m["retain"]]  # retained ones are left over from other tests
        ctx.evid("topics seen after a 99 °C reading", live)
        if len(live) != 1:
            raise Review("something else was published; check for a rule plugin")
        self.missing(ctx, "No rule engine: a 99 °C reading triggers nothing")

    def t_R2a(self, ctx):
        self.missing(ctx, "No alarms")

    bad_rule = None  # bad_rule(id): try to add an invalid rule, return what the broker said

    def t_R3(self, ctx):
        if self.add_rule:
            topic, out = self._rule(ctx)
            ctx.evid("answer to an invalid rule", self.bad_rule(f"bad{ctx.uid}"))
            obs = self.observer(ctx, out)
            return self._fires(ctx, obs, topic, out, "next to the invalid rule")
        self.missing(ctx, "No rule engine")

    def t_R2b(self, ctx):
        self.missing(ctx, "No windowed aggregation")

    def t_H2_R(self, ctx):
        if self.add_rule:
            topic, out = self._rule(ctx)
            self.restart(ctx)
            obs = self.observer(ctx, out)
            return self._fires(ctx, obs, topic, out, "after a restart")
        self.missing(ctx, "No rule engine, so nothing to persist")

    def t_X1(self, ctx):
        if self.add_rule:
            self._rule(ctx)
            ctx.check("a rule was created through the API", True, True, True)
            return ctx.note("Brokers have no projects; the nearest thing is a rule created over the API")
        self.missing(ctx, "No flows, streams or projects to import")

    def t_T2(self, ctx):
        self.missing(ctx, "No device shadow; desired and reported state would be an application convention")

    def t_S1(self, ctx):
        self.missing(ctx, "No device store to query by value")

    # ---------- firmware ----------
    def t_F0(self, ctx):
        self.missing(ctx, f"No OTA service (broker licence: {self.licence})")

    def _rollout(self, ctx):
        self.missing(ctx, "No OTA service, so no staged rollout")

    t_F4 = t_F5 = t_F6 = _rollout
    t_F1 = t_F2 = t_F3 = t_F3b = BaseTarget._firmware
    t_H3_PWR = t_B1 = t_B1_TLS = t_NET1 = BaseTarget._firmware

    # ---------- load ----------
    def _burst(self, ctx, ts):
        name, pw = self.device(ctx)
        obs = self.observer(ctx)
        d = self.sim(ctx, name, pw)
        ctx.simulated = False
        topic, t0 = f"devices/{name}/telemetry", time.time()
        infos = [d.pub(topic, reading(i, ts), wait=False) for i in range(1, 501)]
        d.wait(lambda: all(i.mid in d.pubacks for i in infos), 20)
        sent_s = time.time() - t0
        obs.wait(lambda: len([m for m in obs.msgs if m["topic"] == topic]) >= 500, 10)
        got = seqs(obs.got(topic))
        ctx.check("500 confirmed", sum(i.mid in d.pubacks for i in infos) == 500, 500, sum(i.mid in d.pubacks for i in infos))
        ctx.check("500 distinct seq delivered", sorted(got) == list(range(1, 501)), 500, len(set(got)))
        ctx.metric("burst_msg_per_s", round(500 / sent_s))
        ctx.note("Counts delivery; the overwrite-in-storage bug can only appear on platforms with a database")

    def t_B2(self, ctx):
        self._burst(ctx, False)

    def t_B3(self, ctx):
        self._burst(ctx, True)

    def load_out(self, ctx):
        """Topic filter where the load comes out again"""
        return f"load/{ctx.uid}/#"

    def load_key(self, m):
        return m["topic"], json.loads(m["payload"])["seq"]

    def load_devices(self, ctx, fleet):
        return [{"cid": a, "user": a, "password": p, "topic": f"load/{ctx.uid}/{a}"} for a, p in fleet]

    def t_L1(self, ctx):
        L = self.cfg["l1"]
        n, rate, secs = L["devices"], L["msg_per_s"] / L["devices"], L["seconds"]
        fleet = self.fleet(ctx, n)
        devs = self.load_devices(ctx, fleet)
        obs = None if self.stores else self.observer(ctx, self.load_out(ctx))
        out = self.runtime.parent.parent / "results" / self.name / "L1-messages.jsonl"
        out.parent.mkdir(parents=True, exist_ok=True)
        job = {"port": self.port, "devices": devs, "rate": rate, "seconds": secs, "out": str(out)}
        ctx.log(f"{n} devices x {rate:g} msg/s for {secs}s, from a separate process")
        finish = self.board_load(ctx, secs) if self.board else None
        p = subprocess.run([sys.executable, "-m", "suite.loadgen"], input=json.dumps(job), capture_output=True,
                           text=True, cwd=ROOT, timeout=secs + 90)
        if p.returncode:
            raise RuntimeError(f"load generator failed: {p.stderr[-800:]}")
        r = json.loads(p.stdout)
        want = int(n * rate * secs)
        if self.stores:
            uniq, lag_s = self.load_stored(ctx, fleet, r["sent"], secs, sent_done_t=r.get("sent_done_t"))
            lag = [lag_s * 1000]
            ctx.note("Lag measures time from last publish until canary devices and full fleet are verified in storage")
        else:
            obs.wait(lambda: len(obs.msgs) >= r["sent"], 15)
            got = obs.got()
            uniq = len({self.load_key(m) for m in got})
            lag = sorted(m["t"] * 1000 - json.loads(m["payload"])["ts_ms"] for m in got)
        for k, v in r.items():
            ctx.metric(k, v)
        ctx.metric("stored" if self.stores else "delivered", uniq if self.stores else len(got))
        if lag:
            ctx.metric("lag_p99_ms", round(lag[len(lag) * 99 // 100], 1))
        target_failed = (r["connected"] < n or bool(r.get("connect_errors"))
                         or bool(r.get("send_errors")) or r.get("unacked", 0) > 0)
        if r["rate_achieved"] < 0.95 * L["msg_per_s"] and not target_failed:
            raise RuntimeError(f"generator only reached {r['rate_achieved']} msg/s; result would be invalid")
        ctx.check("all devices connected", r["connected"] == n, n, r["connected"])
        ctx.check("all messages sent", r["sent"] == want, want, r["sent"])
        ctx.check("all messages confirmed", r["acked"] == want, want, r["acked"])
        ctx.check("zero drops", uniq == want, want, uniq)
        ctx.check("worst lag under 5 s", lag and lag[-1] < 5000, "< 5000 ms", round(lag[-1], 1) if lag else None)
        if finish:
            finish()
            ctx.actor = f"host script + {self.board.label}"
        else:
            ctx.note(f"The ESP32 did not run alongside: {self.no_board}")
