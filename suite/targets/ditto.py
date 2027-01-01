"""Eclipse Ditto: digital twins. Readings reach it through its own MQTT connection to the broker."""
import base64
import json
import secrets
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from .broker import reading
from .tool import Tool

NS = "e2e"
IN = """function mapToDittoProtocolMsg(headers, textPayload, bytePayload, contentType) {
  var p = headers['mqtt.topic'].split('/');
  var path = p[2] === 'telemetry' ? '/features/telemetry/properties' : '/attributes';
  return Ditto.buildDittoProtocolMsg('e2e', p[1], 'things', 'twin', 'commands', 'merge', path,
    {'content-type': 'application/merge-patch+json'}, JSON.parse(textPayload));
}"""
OUT = """function mapFromDittoProtocolMsg(namespace, name, group, channel, criterion, action, path, dittoHeaders, value, status, extra) {
  return Ditto.buildExternalMsg(dittoHeaders, JSON.stringify(value), null, 'application/json');
}"""


class Target(Tool):
    name, label, licence = "ditto", "Eclipse Ditto", "EPL-2.0"
    does = "a digital-twin store, with no device logins, history, alarms or firmware service"
    tool = "ditto"
    extra_services = ("web", "ditto-ui", "things", "policies", "things-search", "connectivity", "mongodb")
    covers = ("D1", "T1a", "T1b", "H2", "M1", "A2", "V1", "VAL1", "C1", "X1", "T2", "S1")
    private = ("/api/2/things", "/api/2/search/things")
    tuned = "nginx in front for logins, as in its own example"
    start_timeout = 360

    def render_tool(self):
        self.pw = {"alice": self.admin_pw, "bob": secrets.token_urlsafe(12)}
        line = lambda u: u + ":" + subprocess.run(["openssl", "passwd", "-apr1", "-stdin"], input=self.pw[u], text=True,
                                                  capture_output=True, check=True).stdout.strip()
        (self.runtime / "htpasswd").write_text("\n".join(map(line, self.pw)) + "\n")

    def before_tool(self):
        self.own_login()

    def _auth(self, user):
        pw = self.admin_pw if user == "devops" else self.pw[user]
        return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}

    def api(self, method, path, body=None, user="alice", full=False, must=True, headers=None):
        r = self.http(method, self.base + "/api/2" + path, body, {**self._auth(user), **(headers or {})}, must=must)
        return r if full else r[1]

    def tool_ready(self):
        ok = lambda p, u="alice": self.api("GET", p, user=u, full=True, must=False)[0] == 200
        return ok("/things") and ok("/search/things") and ok("/connections", "devops")

    def after_tool(self):
        who = ["nginx:the-tool"]
        self.api("PUT", f"/policies/{NS}:main", {"entries": {
            "owner": {"subjects": {"nginx:alice": {"type": "user"}}, "resources": {
                r: {"grant": ["READ", "WRITE"], "revoke": []} for r in ("thing:/", "policy:/", "message:/")}},
            "bridge": {"subjects": {who[0]: {"type": "mqtt"}}, "resources": {
                r: {"grant": ["READ", "WRITE"], "revoke": []} for r in ("thing:/", "message:/")}}}})
        js = lambda **o: {"mappingEngine": "JavaScript", "options": o}
        uri = f"tcp://{self.tool_user}:{self.tool_pw}@broker:1883"
        self.api("POST", "/connections", {
            "name": "mqtt", "connectionType": "mqtt", "connectionStatus": "open", "uri": uri, "failoverEnabled": True,
            "mappingDefinitions": {"in": js(incomingScript=IN), "out": js(outgoingScript=OUT)},
            "sources": [{"addresses": ["devices/+/telemetry", "devices/+/attributes"], "authorizationContext": who, "qos": 1,
                         "payloadMapping": ["in"], "replyTarget": {"enabled": False}}],
            "targets": [{"address": "devices/{{ thing:name }}/cmd", "topics": ["_/_/things/live/messages"],
                         "authorizationContext": who, "qos": 1, "payloadMapping": ["out"]}]}, user="devops",
            headers={"Accept": "application/json"})
        self.ui = {"url": self.base + "/ui/", "login": f"alice / {self.admin_pw}",
                   "where": f"Environments: point it at {self.base}; Things then lists the twins"}
        time.sleep(5)  # the connection opens in the background

    # ---------- helpers ----------
    def twin(self, ctx, suffix="dev", **body):
        name = f"{ctx.uid}-{suffix}"
        self.api("PUT", f"/things/{NS}:{name}", {"policyId": f"{NS}:main", "features": {"telemetry": {"properties": {}}}, **body})
        return name

    def prop(self, name):
        return self.api("GET", f"/things/{NS}:{name}/features/telemetry/properties", must=False) or {}

    def wait_for(self, fn, timeout=8):
        end = time.time() + timeout
        while not fn() and time.time() < end:
            time.sleep(0.2)
        return fn()

    def events(self, ctx, name):
        """Live changes of a twin over its event stream"""
        q = urllib.parse.urlencode({"ids": f"{NS}:{name}", "fields": "features/telemetry/properties"})
        r = urllib.request.urlopen(urllib.request.Request(f"{self.base}/api/2/things?{q}", headers={
            **self._auth("alice"), "Accept": "text/event-stream"}), timeout=60)
        out = []

        def pump():
            try:
                for line in r:
                    if line.startswith(b"data:") and len(line) > 8:
                        p = json.loads(line[5:]).get("features", {}).get("telemetry", {}).get("properties")
                        if p and "seq" in p:
                            out.append((time.time(), p))
            except Exception:
                pass  # closed at the end of the test
        threading.Thread(target=pump, daemon=True).start()
        ctx.clients.append(r)
        d, end = self.dev(ctx, name), time.time() + 20
        while not out and time.time() < end:  # the stream needs a moment before it shows anything
            d.pub(f"devices/{name}/telemetry", {"seq": 0})
            time.sleep(0.5)
        time.sleep(0.5)
        out.clear()
        return out

    def dev(self, ctx, name):
        ctx.simulated = True
        return self.observer(ctx, None)

    # ---------- tests ----------
    def t_D1(self, ctx):
        name = self.twin(ctx)
        ctx.check("device twin created through the API", self.api("GET", f"/things/{NS}:{name}")["thingId"] == f"{NS}:{name}", name, name)
        ctx.note("Ditto holds the twin only; device logins belong to the broker in front of it")

    def t_T1b(self, ctx):
        name = self.twin(ctx)
        self.api("PUT", f"/things/{NS}:{name}/attributes/secret", "a")
        go = lambda m, p, b=None: self.api(m, p, b, user="bob", full=True, must=False)[0]
        t = f"/things/{NS}:{name}"
        for what, code in (("read", go("GET", t)), ("change", go("PUT", t + "/attributes/secret", "b")),
                           ("command", go("POST", t + "/inbox/messages/led?timeout=0", {"led": "on"})), ("delete", go("DELETE", t))):
            ctx.check(f"user B cannot {what} A's device", code in (403, 404), "403 or 404", code)
        ctx.check("A's device is unchanged", self.api("GET", t + "/attributes/secret") == "a", "a", self.api("GET", t + "/attributes/secret"))

    def t_H2(self, ctx):
        name = self.twin(ctx)
        d = self.dev(ctx, name)
        d.pub(f"devices/{name}/telemetry", reading(1))
        self.wait_for(lambda: self.prop(name).get("seq") == 1)
        self.sh("docker", "restart", *[self.tel.containers[s] for s in ("things", "policies", "things-search", "connectivity", "ditto")], timeout=180)
        t0 = time.time()
        self.until(self.tool_ready, self.start_timeout, self.label)
        ctx.metric("back_after_s", round(time.time() - t0, 1))
        ctx.check("twin survived the restart", self.prop(name).get("seq") == 1, 1, self.prop(name).get("seq"))
        for i in range(2, 32):  # its MQTT connection comes back a little later
            d.pub(f"devices/{name}/telemetry", reading(i))
            ctx.sleep(1)
            if self.prop(name).get("seq", 1) > 1:
                break
        ctx.check("readings flow again", self.prop(name).get("seq", 1) > 1, "> 1", self.prop(name).get("seq"))

    def t_M1(self, ctx):
        name = self.twin(ctx)
        ev, d = self.events(ctx, name), self.dev(ctx, name)
        for i in range(1, 101):
            d.pub(f"devices/{name}/telemetry", reading(i))
        self.wait_for(lambda: len({p["seq"] for _, p in ev}) >= 100, 15)
        got = [p["seq"] for _, p in ev]
        ctx.check("all 100 readings changed the twin", sorted(set(got)) == list(range(1, 101)), 100, len(set(got)))
        ctx.check("twin holds the last one", self.prop(name).get("seq") == 100, 100, self.prop(name).get("seq"))
        ctx.note("The twin keeps the latest value only; older readings need a database next to it")

    def t_V1(self, ctx):
        name = self.twin(ctx)
        ev, d = self.events(ctx, name), self.dev(ctx, name)
        for i in range(1, 21):
            d.pub(f"devices/{name}/telemetry", reading(i))
            ctx.sleep(0.05)
        self.wait_for(lambda: len(ev) >= 20)
        ctx.check("all 20 arrive live in order", [p["seq"] for _, p in ev] == list(range(1, 21)), "1..20", [p["seq"] for _, p in ev])
        lag = [round(t * 1000 - p["ts_ms"]) for t, p in ev if "ts_ms" in p]
        ctx.check("live: worst lag under 1 s", lag and max(lag) < 1000, "< 1000 ms", max(lag) if lag else None)

    def t_A2(self, ctx):
        name, attrs = self.twin(ctx), {"fw_version": "1.0.0-sim", "chip": "simulated"}
        self.dev(ctx, name).pub(f"devices/{name}/attributes", attrs)
        get = lambda: self.api("GET", f"/things/{NS}:{name}/attributes", must=False)
        self.wait_for(lambda: get() == attrs)
        ctx.check("reported metadata is readable on the twin", get() == attrs, attrs, get())

    def t_VAL1(self, ctx):
        name = self.twin(ctx)
        d, topic = self.dev(ctx, name), f"devices/{name}/telemetry"
        for p in ('{"seq": 1, "temp": ', "not json", b"\xff\xfe\x00\x01", "x" * 20_000):
            d.pub(topic, p)
        d.pub(topic, reading(42))
        self.wait_for(lambda: self.prop(name).get("seq") == 42)
        ctx.check("a good reading still gets through after 4 bad ones", self.prop(name).get("seq") == 42, 42, self.prop(name).get("seq"))

    def t_C1(self, ctx):
        name = self.twin(ctx)
        d = self.dev(ctx, name)
        d.sub(f"devices/{name}/cmd")
        self.api("POST", f"/things/{NS}:{name}/inbox/messages/led?timeout=0", {"id": ctx.uid, "led": "on"})
        d.wait(lambda: d.msgs, 8)
        got = [json.loads(m["payload"]) for m in d.got()]
        ctx.check("message sent to the twin reaches the device's topic", got == [{"id": ctx.uid, "led": "on"}], "1 command", got)

    def t_X1(self, ctx):
        self.api("PUT", f"/policies/{NS}:{ctx.uid}", {"entries": {"o": {"subjects": {"nginx:alice": {"type": "user"}}, "resources": {
            r: {"grant": ["READ", "WRITE"], "revoke": []} for r in ("thing:/", "policy:/")}}}})
        name = self.twin(ctx, policyId=f"{NS}:{ctx.uid}", attributes={"site": "x"})
        t = self.api("GET", f"/things/{NS}:{name}")
        ctx.check("policy and twin imported through the API", t["policyId"] == f"{NS}:{ctx.uid}" and t["attributes"] == {"site": "x"}, True, t)

    def t_T2(self, ctx):
        name = self.twin(ctx)
        f = f"/things/{NS}:{name}/features/telemetry"
        self.api("PUT", f + "/desiredProperties", {"interval_ms": 500})
        st = lambda: (self.api("GET", f + "/desiredProperties").get("interval_ms"), self.prop(name).get("interval_ms"))
        ctx.check("pending while the device is offline", st() == (500, None), [500, None], st())
        self.dev(ctx, name).pub(f"devices/{name}/telemetry", {"interval_ms": 500})
        self.wait_for(lambda: st() == (500, 500))
        ctx.check("desired and reported agree after the device reports", st() == (500, 500), [500, 500], st())

    def t_S1(self, ctx):
        names = [self.twin(ctx, f"q{i}", features={"telemetry": {"properties": {"temp": v}}}) for i, v in enumerate((-41, 20, -45))]
        q = urllib.parse.urlencode({"filter": f'and(lt(features/telemetry/properties/temp,-40),like(thingId,"{NS}:{ctx.uid}*"))'})
        get = lambda: sorted(t["thingId"].split(":")[1] for t in self.api("GET", f"/search/things?{q}")["items"])
        t0 = time.time()
        self.wait_for(lambda: get() == [names[0], names[2]], 20)
        ctx.metric("found_after_s", round(time.time() - t0, 1))
        ctx.check("search for temp < -40 returns exactly the 2 cold devices", get() == [names[0], names[2]], [names[0], names[2]], get())


for _t in ("H2", "M1", "A2", "V1", "VAL1", "C1"):
    setattr(Target, f"b_{_t}", None)  # its MQTT connection is tested with simulated devices
