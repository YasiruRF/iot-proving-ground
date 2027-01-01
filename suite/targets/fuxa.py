"""FUXA: web SCADA. It reads the readings from the broker and keeps history and alarms."""
import json
import time
import urllib.parse

from .broker import reading
from .tool import Tool


class Target(Tool):
    name, label, licence = "fuxa", "FUXA", "MIT"
    does = "a dashboard (SCADA) editor fed by a broker, with no device logins or firmware service"
    tool = "fuxa"
    covers = ("T1a", "V1", "V3", "V2", "C1", "R1", "R2a", "H2-R", "X1", "B3")
    private = ("/api/project", "/api/alarms")
    LIMIT = 40

    def before_tool(self):
        self.own_login()
        self.plants = {}

    def tool_ready(self):
        return self.http("GET", self.base + "/api/project", must=False)[0] == 200

    def after_tool(self):
        self.ui = {"url": self.base + "/", "login": "none needed", "where": "Main view; the editor is at /editor"}

    def plant(self, ctx):
        """Add one simulated device to the project: tags, an alarm and a view with its value."""
        u, topic = ctx.uid, f"devices/{ctx.uid}/telemetry"
        tags = {f"{u}-{k}": {"id": f"{u}-{k}", "name": f"{u}-{k}", "type": "json", "address": topic, "memaddress": k,
                             "options": {"subs": ["seq", "temp"]}, "daq": {"enabled": True, "changed": True, "interval": 1}}
                for k in ("seq", "temp")}
        tags[f"{u}-cmd"] = {"id": f"{u}-cmd", "name": f"{u}-cmd", "type": "raw", "address": f"devices/{u}/cmd"}
        on = {"enabled": True, "text": "hot", "group": "", "min": self.LIMIT, "max": 1000, "checkdelay": 1, "timedelay": 0,
              "ackmode": "float", "bkcolor": "", "color": ""}
        off = {**on, "enabled": False, "min": 0, "max": 0}
        p = self.http("GET", self.base + "/api/project")[1]
        p["devices"][u] = {"id": u, "name": u, "type": "MQTTclient", "enabled": True, "polling": 1000, "tags": tags, "property": {
            "address": "mqtt://broker:1883", "username": self.tool_user, "password": self.tool_pw}}
        p["alarms"] = p.get("alarms", []) + [{"name": u, "property": {"variableId": f"{u}-temp", "permission": 0}, "highhigh": on,
                                             "high": off, "low": off, "info": off, "actions": {"enabled": False, "values": []}}]
        item = "VAL_" + u.replace("-", "")
        svg = ('<svg width="800" height="600" xmlns="http://www.w3.org/2000/svg"><g><title>Layer 1</title>'
               f'<g type="svg-ext-value" id="{item}"><text x="100" y="100" font-size="40">##.##</text></g></g></svg>')
        p["hmi"]["views"] = [{"id": "v_" + u, "name": "V" + u, "profile": {"width": 800, "height": 600, "bkcolor": "#ffffffff"},
                              "variables": {}, "svgcontent": svg, "items": {item: {
                                  "id": item, "type": "svg-ext-value", "name": "temp",
                                  "property": {"variableId": f"{u}-temp", "events": [], "ranges": []}}}}] + p["hmi"]["views"]
        self.http("POST", self.base + "/api/project", p)
        src, end = self.observer(ctx, None), time.time() + 20
        while self.value(ctx, "seq") != 0 and time.time() < end:  # it reconnects to the broker after an import
            src.pub(topic, reading(0, temp=20))
            ctx.sleep(0.5)
        ctx.sleep(1.5)
        return topic

    def value(self, ctx, key):
        q = urllib.parse.quote(json.dumps([f"{ctx.uid}-{key}"]))
        r = self.http("GET", f"{self.base}/api/getTagValue?ids={q}", must=False)[1]
        return r[0].get("value") if isinstance(r, list) and r else None

    def alarms(self, ctx):
        r = self.http("GET", self.base + "/api/alarms")[1] or []
        return [a["value"] for a in r if a["name"].startswith(ctx.uid) and not a["offtime"]]

    def seqs(self, ctx, t0):
        q = urllib.parse.quote(json.dumps({"sids": [f"{ctx.uid}-seq"], "from": int(t0 * 1000), "to": int(time.time() * 1000) + 1000}))
        return {int(float(x["value"])) for x in self.http("GET", f"{self.base}/api/daq?query={q}")[1][0]} - {0}

    def _poll(self, fn, timeout):
        end = time.time() + timeout
        while not fn() and time.time() < end:
            time.sleep(0.2)
        return fn()

    def t_V1(self, ctx):
        topic, src, lag = self.plant(ctx), self.observer(ctx, None), []
        ctx.simulated = True
        for i in range(1, 6):
            t = time.time()
            src.pub(topic, reading(i))
            ok = self._poll(lambda: self.value(ctx, "seq") == i, 5)
            lag.append(round(time.time() - t, 2))
            ctx.check(f"value {i} shows up", ok, i, self.value(ctx, "seq"))
        ctx.metric("lag_s", lag)
        ctx.note("Read through its REST API; the web page itself gets the same values over a socket")

    b_V1 = None

    def t_V3(self, ctx):
        topic, src, t0 = self.plant(ctx), self.observer(ctx, None), time.time()
        for i in range(1, 11):
            src.pub(topic, reading(i))
            ctx.sleep(1.5)
        ctx.sleep(1.5)
        got = self.seqs(ctx, t0)
        ctx.check("10 slow readings (one per 1.5 s) are all in its history", got == set(range(1, 11)), "1..10", sorted(got))

    def _burst(self, ctx, ts):
        topic, src, t0 = self.plant(ctx), self.observer(ctx, None), time.time()
        for i in range(1, 501):
            src.pub(topic, reading(i), wait=i == 500)
        ctx.sleep(4)
        n = len(self.seqs(ctx, t0))
        ctx.check("all 500 stored", n == 500, 500, n)
        ctx.note("FUXA samples each tag once per second, so faster readings never reach its history")

    def t_V2(self, ctx):
        topic = self.plant(ctx)
        views = {v["name"]: v for v in self.http("GET", self.base + "/api/project")[1]["hmi"]["views"]}
        v = views.get("V" + ctx.uid)
        ctx.check("view created through the API and linked to the sensor", v and f"{ctx.uid}-temp" in json.dumps(v["items"]), True, bool(v))
        ctx.evid("where to see it", self.base + "/")
        ctx.note("Created and read back over the API; whether the page draws it was not checked automatically")

    def t_C1(self, ctx):
        self.plant(ctx)
        obs = self.observer(ctx, f"devices/{ctx.uid}/cmd")
        cmd = json.dumps({"id": ctx.uid, "led": "on"})
        self.http("POST", self.base + "/api/setTagValue", {"tags": [{"id": f"{ctx.uid}-cmd", "value": cmd}]})
        obs.wait(lambda: obs.msgs, 6)
        got = [m["payload"].decode() for m in obs.got()]
        ctx.simulated = True
        ctx.check("command set in FUXA reaches the device's topic", got[:1] == [cmd], cmd, got)

    b_C1 = None

    def _hot(self, ctx, topic, clear=False):
        src = self.observer(ctx, None)
        src.pub(topic, reading(1, temp=20))
        ctx.sleep(2.5)
        ctx.check("no alarm at 20 °C", not self.alarms(ctx), [], self.alarms(ctx))
        src.pub(topic, reading(2, temp=99))
        self._poll(lambda: self.alarms(ctx), 8)
        ctx.check("one alarm at 99 °C", self.alarms(ctx) == [99], [99], self.alarms(ctx))
        if clear:
            src.pub(topic, reading(3, temp=20))
            self._poll(lambda: not self.alarms(ctx), 8)
            ctx.check("alarm clears on recovery", not self.alarms(ctx), [], self.alarms(ctx))

    def t_R1(self, ctx):
        self._hot(ctx, self.plant(ctx))
        ctx.simulated = True

    def t_R2a(self, ctx):
        self._hot(ctx, self.plant(ctx), True)

    def t_H2_R(self, ctx):
        topic = self.plant(ctx)
        self.restart_tool(ctx)
        ctx.sleep(4)
        self._hot(ctx, topic)

    def t_X1(self, ctx):
        self.plant(ctx)
        p = self.http("GET", self.base + "/api/project")[1]
        ctx.check("project with device, tags, alarm and view imported", ctx.uid in p["devices"], ctx.uid, list(p["devices"])[-3:])
