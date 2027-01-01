"""JetLinks Community: products and devices, its official MQTT protocol, scenes (rules) and alarms."""
import hashlib
import json
import threading
import time
import urllib.parse

import websocket

from ..core import Missing
from .platform import Feed, Platform

P = "e2e"  # the product all test devices belong to


class Target(Platform):
    name = "jetlinks"
    label = "JetLinks CE"
    licence = "Apache-2.0"
    tuned = "its official protocol package; reply waiting turned off for commands"
    services = ("redis", "postgres", "elasticsearch", "ui")
    private = ("/device/instance/_query", "/alarm/record/_query", "/scene/_query")
    start_timeout = 300
    v5 = False

    # ---------- start ----------
    def render(self):
        self.base = f"http://127.0.0.1:{self.api_port}"
        self._tok = {}
        self.users = {"a": ("admin", "admin"), "b": ("bob", "B0b-" + self.admin_pw)}

    def api_ready(self, timeout):
        self.until(lambda: self.http("POST", self.base + "/authorize/login", {"username": "admin", "password": "admin"},
                                     must=False)[0] == 200, timeout, "API")

    def api(self, method, path, body=None, who="a", must=True, full=False):
        t, at = self._tok.get(who, (None, 0))
        if time.time() - at > 900:
            u, p = self.users[who]
            t = self.http("POST", self.base + "/authorize/login", {"username": u, "password": p})[1]["result"]["token"]
            self._tok[who] = t, time.time()
        code, out = self.http(method, self.base + path, body, {"X-Access-Token": t}, must=must)
        out = out.get("result") if isinstance(out, dict) and "result" in out else out
        return (code, out) if full else out

    def _wait_ready(self, timeout=None):
        self.api_ready(timeout or self.start_timeout)
        self._setup()  # its MQTT entrance only exists once it is configured
        try:
            super()._wait_ready(60)
        except RuntimeError:
            self.rec.log("its MQTT entrance says started but does not answer; starting it again", level="warn")
            for n in ("mqtt", "mqtts"):
                self.api("POST", f"/network/config/{n}/_shutdown", {})
                self.api("POST", f"/network/config/{n}/_start", {})
            super()._wait_ready(timeout)

    def _setup(self):
        self._tok = {}
        if self.api("GET", "/protocol/supports"):
            return  # a restart: everything is stored already
        # it refuses 127.0.0.1 here; the name only has to work inside its own network
        self.api("POST", "/system/config/scope/_save", [{"scope": "paths", "properties": {"base-path": "http://broker:8848"}}])
        self.api("POST", "/protocol/default-protocol/_save", {})
        pid = self.api("GET", "/protocol/_query/no-paging?paging=false")[0]["id"]
        self.api("POST", f"/protocol/{pid}/_deploy", {})
        cert = self.api("POST", "/network/certificate", {"id": "tls", "name": "tls", "type": "common", "mode": "server", "authenticationMethod": "single",
                                                         "configs": {"cert": (self.runtime / "server.crt").read_text(),
                                                                     "key": (self.runtime / "server.key").read_text(),
                                                                     "trust": (self.runtime / "ca.crt").read_text()}}, must=False, full=True)
        self.tls_note = str(cert)[:200]
        for i, kind, port, extra in (("mqtt", "MQTT_SERVER", 1883, {}), ("http", "HTTP_SERVER", 1885, {}),
                                     ("mqtts", "MQTT_SERVER", 8883, {"secure": True, "certId": "tls"})):
            c = {"host": "0.0.0.0", "port": port, "publicHost": "broker", "publicPort": port, "maxMessageSize": 1 << 20, "secure": False, **extra}
            gw, tr = ("http-server-gateway", "HTTP") if kind == "HTTP_SERVER" else ("mqtt-server-gateway", "MQTT")
            must = i != "mqtts"
            self.api("POST", "/network/config", {"id": i, "name": i, "type": kind, "shareCluster": True, "configuration": c}, must=must)
            self.api("POST", f"/network/config/{i}/_start", {}, must=must)
            self.api("POST", "/gateway/device", {"id": i, "name": i, "provider": gw, "channel": "network", "channelId": i,
                                                 "protocol": pid, "transport": tr}, must=must)
            self.api("POST", f"/gateway/device/{i}/_startup", {}, must=must)

        def prop(i, kind):
            return {"id": i, "name": i, "valueType": {"type": kind}, "expands": {"source": "device", "type": ["read", "write", "report"]}}
        num = {"stage": "long", "seq": "long", "ts_ms": "long", "interval_ms": "long", "heap_free": "long", "heap_largest": "long"}
        props = [prop(k, num.get(k, "double")) for k in ("seq", "ts_ms", "temp", "hum", "vib", "batt", "rssi", "heap_free", "heap_largest", "interval_ms", "stage")]
        props += [prop(k, "string") for k in ("id", "led", "ota", "sha256")] + [prop("ack", "object")] + [prop(k, "string") for k in self.ATTRS]
        meta = json.dumps({"properties": props, "functions": [], "events": [], "tags": []})
        for p, parent in ((P, "device"), (P + "gw", "gateway"), (P + "child", "childrenDevice")):
            self.api("POST", "/device/product", {"id": p, "name": p, "deviceType": parent, "accessId": "mqtt", "accessProvider": "mqtt-server-gateway",
                                                 "accessName": "mqtt", "messageProtocol": pid, "protocolName": "official", "transportProtocol": "MQTT",
                                                 "metadata": meta, "storePolicy": "default-row"})
            self.api("POST", f"/device/product/{p}/deploy", {})
        u = self.api("POST", "/user/detail/_create", {"user": {"name": "bob", "username": "bob", "password": self.users["b"][1], "status": 1},
                                                      "roleIdList": [], "orgIdList": []})
        for perm in ("device-instance", "device-product"):
            self.api("POST", "/autz-setting", {"dimensionType": "user", "dimensionTypeName": "user", "dimensionTarget": u, "dimensionTargetName": "bob",
                                               "permission": perm, "state": 1, "actions": ["query", "save", "delete"], "priority": 10, "merge": True})

    def ready(self):
        self.ui = {"url": f"http://127.0.0.1:{self.ui_port}", "login": "admin / admin",
                   "where": "IoT > Device > Device: click one, then Running status"}

    def version(self):
        v = self.api("GET", "/system/version")
        return f"{v['version']} {v['edition']} (image 2.3.0-SNAPSHOT)"

    # ---------- devices ----------
    def new_device(self, ctx, name, product=P):
        key = hashlib.sha256((name + self.admin_pw).encode()).hexdigest()[:24]
        self.api("POST", "/device/instance", {"id": name, "name": name, "productId": product, "configuration": {
            "secureId": name, "secureKey": key, "bearer_token": key}})
        self.api("POST", f"/device/instance/{name}/deploy", {})
        return {"key": key, "product": product}

    def login(self, name):
        user = f"{name}|{int(time.time() * 1000)}"  # the login is only valid within 5 minutes of this time
        return name, user, hashlib.md5(f"{user}|{self.devs[name]['key']}".encode()).hexdigest()

    def topic(self, name, kind):
        t = {"cmd": "properties/write", "config": "properties/write", "telemetry": "properties/report", "ack": "properties/report",
             "attributes": "properties/report"}.get(kind)
        return t and f"/{self.devs[name]['product']}/{name}/{t}"

    def encode(self, name, kind, body, rid):
        t = self.topic(name, kind)
        if not t:
            return None
        if kind == "ack":
            body = {kind: body}
        if not isinstance(body, dict):
            return t, body
        msg = {"properties": body}
        if "ts_ms" in body:
            msg["timestamp"] = body["ts_ms"]
        return t, msg

    def decode(self, name, topic, payload):
        p = {k: v for k, v in (json.loads(payload).get("properties") or {}).items()}
        return ("config" if "interval_ms" in p else "cmd"), p

    def board_extra(self, name):
        return {"wrap": '{"timestamp":%TS%,"properties":%BODY%}', "w_ack": '{"properties":{"ack":%BODY%}}',
                "w_attr": '{"properties":%BODY%}'}

    ATTRS = ("fw_version", "chip", "mac", "boot", "reset")  # one object-type field per product is allowed, so these are plain fields
    wrap = '{"timestamp":%TS%,"properties":%BODY%}'

    def _points(self, name, prop, since=0):
        out, seen, cur_since, page = [], set(), int(since * 1000), 0
        while True:
            r = self.api("POST", f"/device/instance/{name}/property/{prop}/_query", {
                "pageIndex": page, "pageSize": 1000, "sorts": [{"name": "timestamp", "order": "asc"}],
                "terms": [{"column": "timestamp", "termType": "gte", "value": cur_since}]})
            batch = r["data"]
            added = 0
            for p in batch:
                key = (p["timestamp"], json.dumps(p["value"], sort_keys=True))
                if key not in seen:
                    seen.add(key)
                    out.append(p)
                    added += 1
            if len(batch) < 1000:
                return out
            if page >= 9:  # Elasticsearch stops at 10,000 rows per query window; advance gte
                if not added:
                    return out
                cur_since = batch[-1]["timestamp"]
                page = 0
            else:
                page += 1

    def seq_count(self, name, since):
        return len({p["value"] for p in self._points(name, "seq", since)})

    def history(self, name, since=0):
        rows = {}
        for prop in self.reading_keys(name):
            for p in self._points(name, prop, since):
                # "boot" is also among the board's facts, which are kept as text
                rows.setdefault(p["timestamp"], {})[prop] = int(p["value"]) if prop == "boot" else p["value"]
        return [{"_t": t / 1000, **r} for t, r in sorted(rows.items()) if "seq" in r]

    def get_acks(self, name):
        return [(p["timestamp"] / 1000, self._obj(p["value"])) for p in self._points(name, "ack")]

    @staticmethod
    def _obj(v):
        return json.loads(v) if isinstance(v, str) else v

    def online(self, name):
        return self.api("GET", f"/device/instance/{name}/state")["value"] == "online"

    def attributes(self, name):
        return {r["property"]: r["value"] for r in self.api("GET", f"/device/instance/{name}/properties/latest") or []
                if r["property"] in self.ATTRS + ("interval_ms",) and r.get("value") is not None}

    def command(self, name, body):
        code, out = self.api("POST", f"/device/instance/{name}/message", {"messageType": "WRITE_PROPERTY", "properties": body,
                                                                         "headers": {"async": True}}, must=False, full=True)
        if code >= 400:
            self.rec.log(f"command was refused: {out}")

    configure = command

    def live(self, ctx, name, topic):
        feed = Feed(topic)
        self.api("GET", "/system/version")
        ws = websocket.create_connection(f"{self.base.replace('http', 'ws')}/messaging/{self._tok['a'][0]}", timeout=10)
        ws.send(json.dumps({"type": "sub", "topic": f"/device/{P}/{name}/message/property/report", "parameter": {}, "id": "1"}))
        ws.settimeout(None)
        ctx.clients.append(ws)

        def pump():
            try:
                while True:
                    p = (json.loads(ws.recv()).get("payload") or {}).get("properties") or {}
                    if "seq" in p:
                        feed.add(p)
            except Exception:
                pass  # closed at the end of the test
        threading.Thread(target=pump, daemon=True).start()
        time.sleep(1)
        return feed

    def http_ingest(self, name, body):
        return self.http("POST", f"http://127.0.0.1:{self.ws_port}/{P}/{name}/properties/report", {"properties": body},
                         {"Authorization": "Bearer " + self.devs[name]["key"]})[0]

    def as_other_tenant(self, ctx, name):
        ctx.note("JetLinks CE has no multi-tenancy (Pro only); this checks user-level isolation between two users in the same instance")
        ctx.evid("user B", "a second user with the same rights on devices, not on any of A's data")
        go = lambda *a: self.api(*a, who="b", must=False, full=True)
        code, rows = go("POST", "/device/instance/_query", {"terms": [{"column": "id", "value": name}]})
        return {"list A's device": (code, (rows or {}).get("data") if code < 400 else None),
                "read A's data": go("POST", f"/device/instance/{name}/property/seq/_query", {}),
                "command A's device": go("POST", f"/device/instance/{name}/message", {"messageType": "WRITE_PROPERTY", "properties": {"led": "on"},
                                                                                     "headers": {"async": True}}),
                "delete A's device": go("DELETE", f"/device/instance/{name}")}

    def t_D2(self, ctx):
        raise Missing("Its official protocol has no self-registration for unknown devices; devices are created or imported by an administrator")

    def t_G1(self, ctx):
        gw, child = self.device(ctx, "gateway")[0], f"{ctx.uid}-child"
        self.devs[child] = self.new_device(ctx, child, P + "child")
        self.api("POST", f"/device/gateway/{gw}/bind/{child}", {})
        c = self.sim(ctx, gw)
        ctx.simulated = False
        c.pub(f"/{P}/{gw}/child/{child}/properties/report", {"timestamp": int(time.time() * 1000), "properties": {"seq": 5, "temp": 20}})
        seq = lambda n: [x["seq"] for x in self.history(n)]
        self.observer(ctx).wait(lambda: seq(child) == [5], 8)
        ctx.check("reading belongs to the child device", seq(child) == [5], [5], seq(child))
        ctx.check("and not to the gateway", not seq(gw), 0, len(seq(gw)))

    def t_V2(self, ctx):
        raise Missing("The community edition has fixed device pages and no dashboard builder (that is in the paid edition)")

    # ---------- rules ----------
    def rule_device(self, ctx, suffix="dev", bad=False):
        name = self.device(ctx, suffix)[0]

        def branch(op, mode):
            return {"when": [{"type": "and", "terms": [{"column": "properties.temp.current", "termType": op, "type": "and",
                                                        "value": {"source": "manual", "value": self.LIMIT}}]}],
                    "shakeLimit": {"enabled": False}, "then": [{"parallel": True, "actions": [{"executor": "alarm", "alarm": {"mode": mode}}]}]}

        def scene(i, branches):
            trig = {"type": "device", "device": {"productId": P, "selector": "fixed", "selectorValues": [{"value": name, "name": name}],
                                                 "operation": {"operator": "reportProperty"}}}
            code, out = self.api("POST", "/scene", {"id": i, "name": i, "trigger": trig, "branches": branches}, must=not i.startswith("bad"), full=True)
            return code, self.api("PUT", f"/scene/{i}/_enable", {}, must=not i.startswith("bad"), full=True)[0]
        if bad:
            b = branch("gt", "trigger")
            b["when"][0]["terms"][0]["column"] = "properties.nonsense.current"
            ctx.evid("the broken rule was answered with", scene("bad" + ctx.uid, [b]))
        self.api("POST", "/alarm/config", {"id": "al" + name, "name": "hot " + name, "targetType": "device", "level": 1, "state": "enabled"})
        scene("sc" + name, [branch("gt", "trigger"), branch("lte", "relieve")])
        self.api("POST", "/alarm/rule/bind", {"alarmId": "al" + name, "ruleId": "sc" + name, "branchIndex": -1})
        self.api("POST", f"/alarm/config/al{name}/_enable", {})
        ctx.sleep(2)
        return name

    def alarms(self, name):
        rows = self.api("POST", "/alarm/record/_query", {"terms": [{"column": "targetId", "value": name}]})["data"]
        return [r["state"]["value"] == "warning" for r in rows]

    def average(self, name):
        raise Missing("Its scenes compare single values; averages over a time window are not offered in the scene editor")

    def t_X1(self, ctx):
        name = self.rule_device(ctx)
        got = self.api("GET", f"/scene/sc{name}")
        ctx.check("device, alarm and rule created through the API", got["state"]["value"] not in ("disable", "disabled"), "enabled", got["state"]["value"])

    def find_by_value(self, key, below):
        raise Missing("Devices can be searched by name, product and tags, not by their latest value")
