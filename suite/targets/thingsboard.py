"""ThingsBoard CE: logins, storage, alarms, OTA and dashboards through its own REST API."""
import hashlib
import json
import secrets
import threading
import time
import urllib.parse
import urllib.request

import websocket

from .. import coap
from ..board import VERSIONS
from ..core import Missing
from .broker import reading
from .platform import Device, Feed, Platform

ME = "v1/devices/me/"


class Target(Platform):
    name = "thingsboard"
    label = "ThingsBoard CE"
    licence = "Apache-2.0"
    tuned = "in-memory queue, one node; offline after 8 s without activity instead of the default 10 min; TLS added"
    wrap = '{"ts":%TS%,"values":%BODY%}'
    services = ("postgres",)
    private = ("/api/tenant/devices?pageSize=1&page=0", "/api/alarms?pageSize=1&page=0", "/api/dashboard/serverTime/x")

    # ---------- start ----------
    def render(self):
        self.base = f"http://127.0.0.1:{self.ui_port}"
        self._tok, self.tenants = {}, {}
        if self.board:
            self.files.append("compose.lan.yml")
        self.rec.log("creating ThingsBoard's database (about a minute)")
        self.compose("run", "--rm", "-e", "INSTALL_TB=true", "-e", "LOAD_DEMO=false", "broker")

    def api_ready(self, timeout):
        self.until(lambda: urllib.request.urlopen(self.base + "/login", timeout=3).status == 200, timeout, "web page")

    def ready(self):
        self._login("sys", "sysadmin@thingsboard.org", "sysadmin")
        self.api("POST", "/api/auth/changePassword", {"currentPassword": "sysadmin", "newPassword": self.admin_pw}, who="sys")
        self._login("sys", "sysadmin@thingsboard.org", self.admin_pw)
        for who in ("a", "b"):
            t = self.api("POST", "/api/tenant", {"title": f"Tenant {who.upper()}"}, who="sys")
            mail = f"tenant-{who}@example.com"
            u = self.api("POST", "/api/user?sendActivationMail=false",
                         {"email": mail, "authority": "TENANT_ADMIN", "tenantId": t["id"]}, who="sys")
            link = self.api("GET", f"/api/user/{u['id']['id']}/activationLink", who="sys")
            self.api("POST", "/api/noauth/activate?sendActivationMail=false",
                     {"activateToken": link.split("activateToken=")[-1], "password": self.admin_pw}, who=None)
            self._login(who, mail, self.admin_pw)
        self._profiles = {}
        self.ui = {"url": self.base + "/entities/devices", "login": f"tenant-a@example.com / {self.admin_pw}",
                   "where": "Entities > Devices: click a device, then Latest telemetry"}

    def version(self):
        return self.sh("docker", "inspect", "-f", "{{.Config.Image}}", self.cid).split(":")[-1]

    def _login(self, who, user, pw):
        self.tenants[who] = (user, pw)
        self._tok[who] = (self.http("POST", self.base + "/api/auth/login", {"username": user, "password": pw})[1]["token"],
                          time.time())

    def api(self, method, path, body=None, who="a", must=True, full=False, headers=None, timeout=30):
        h = {"Accept": "*/*", **(headers or {})}  # the activation link comes as plain text
        if who:
            if time.time() - self._tok[who][1] > 3600:
                self._login(who, *self.tenants[who])
            h["X-Authorization"] = f"Bearer {self._tok[who][0]}"
        code, out = self.http(method, self.base + path, body, h, timeout, must)
        return (code, out) if full else out

    # ---------- devices ----------
    def login(self, name):
        return name, self.devs[name]["token"], ""

    def wrong_login(self, name):
        return {"user": "wrong-" + secrets.token_hex(6)}

    def new_device(self, ctx, name, profile=None):
        b = {"name": name, "type": profile or "default"}
        if profile:
            b["deviceProfileId"] = self._profiles[profile]
        d = self.api("POST", "/api/device", b)
        cred = self.api("GET", f"/api/device/{d['id']['id']}/credentials")
        return {"id": d["id"]["id"], "token": cred["credentialsId"]}

    def _id(self, name):
        return self.devs[name]["id"]

    def topic(self, name, kind):
        return {"telemetry": ME + "telemetry", "attributes": ME + "attributes", "config": ME + "attributes",
                "cmd": ME + "rpc/request/+", "ack": ME + "rpc/response/%RID%"}.get(kind)

    def encode(self, name, kind, body, rid):
        if kind == "status":
            return None  # ThingsBoard tracks presence itself
        if kind == "ack":
            return ME + f"rpc/response/{rid}", body
        if kind == "telemetry":
            body = {"ts": body["ts_ms"], "values": body} if "ts_ms" in body else body
        return self.topic(name, kind), body

    def inbound(self, name, kind):
        return [ME + "attributes", ME + "attributes/response/+"] if kind == "config" else [self.topic(name, kind)]

    def after_sub(self, dev, kind):
        if kind == "config":
            dev.pub(ME + "attributes/request/1", {"sharedKeys": "interval_ms"})

    def decode(self, name, topic, payload):
        b = json.loads(payload)
        if "/rpc/request/" in topic:
            return topic.rsplit("/", 1)[1], b.get("params")
        return None, b.get("shared", b)

    def history(self, name, since=0):
        q = urllib.parse.urlencode({"startTs": int(since * 1000), "endTs": int(time.time() * 1000) + 60_000, "limit": 50_000,
                                    "orderBy": "ASC", "useStrictDataTypes": "true",
                                    "keys": "seq,boot,stage,ts_ms,temp,hum,vib,batt,heap_free"})
        rows = {}
        for k, vals in (self.api("GET", f"/api/plugins/telemetry/DEVICE/{self._id(name)}/values/timeseries?{q}") or {}).items():
            for v in vals:
                rows.setdefault(v["ts"], {"_t": v["ts"] / 1000})[k] = v["value"]
        return [rows[t] for t in sorted(rows) if "seq" in rows[t]]

    def _attrs(self, name, scope):
        return {a["key"]: a["value"] for a in
                self.api("GET", f"/api/plugins/telemetry/DEVICE/{self._id(name)}/values/attributes/{scope}")}

    def online(self, name):
        return self._attrs(name, "SERVER_SCOPE").get("active")

    def attributes(self, name):
        return self._attrs(name, "CLIENT_SCOPE")

    def command(self, name, body):
        def call():
            code, out = self.api("POST", f"/api/rpc/twoway/{self._id(name)}",
                                 {"method": "cmd", "params": body, "timeout": 10000}, must=False, full=True)
            if code == 200 and out:
                self.acks.setdefault(name, []).append((time.time(), out))
        threading.Thread(target=call, daemon=True).start()

    def configure(self, name, body):
        self.api("POST", f"/api/plugins/telemetry/DEVICE/{self._id(name)}/attributes/SHARED_SCOPE", body)

    set_desired = configure

    def desired_reported(self, name, key):
        return self._attrs(name, "SHARED_SCOPE").get(key), self._attrs(name, "CLIENT_SCOPE").get(key)

    def queue_command(self, name, body):
        self.api("POST", f"/api/rpc/oneway/{self._id(name)}", {"method": "cmd", "params": body, "persistent": True})

    def live(self, ctx, name, topic):
        feed = Feed(topic)
        ws = websocket.create_connection(self.base.replace("http", "ws") + "/api/ws", timeout=10)
        ws.send(json.dumps({"authCmd": {"cmdId": 0, "token": self._tok["a"][0]}, "cmds": [
            {"type": "TIMESERIES", "entityType": "DEVICE", "entityId": self._id(name), "scope": "LATEST_TELEMETRY", "cmdId": 1}]}))
        ws.recv()  # current values; updates follow
        ws.settimeout(None)
        ctx.clients.append(ws)

        def pump():
            try:
                while True:
                    d = json.loads(ws.recv()).get("data") or {}
                    rows = {}
                    for k, vals in d.items():  # one message can carry several readings
                        for v in vals:
                            if str(v[1]).replace(".", "", 1).lstrip("-").isdigit():
                                rows.setdefault(v[0], {})[k] = float(v[1]) if "." in str(v[1]) else int(v[1])
                    for t in sorted(rows):
                        if "seq" in rows[t]:
                            feed.add(rows[t])
            except Exception:
                pass  # closed at the end of the test
        threading.Thread(target=pump, daemon=True).start()
        return feed

    def http_ingest(self, name, body):
        return self.http("POST", f"{self.base}/api/v1/{self.devs[name]['token']}/telemetry", {"ts": body["ts_ms"], "values": body})[0]

    def coap_ingest(self, name, body):
        return coap.post("127.0.0.1", self.port, f"api/v1/{self.devs[name]['token']}/telemetry", [],
                         json.dumps({"ts": body["ts_ms"], "values": body}))

    def as_other_tenant(self, ctx, name):
        i, t = self._id(name), f"/api/plugins/telemetry/DEVICE/{self._id(name)}"
        go = lambda *a: self.api(*a, who="b", must=False, full=True)
        return {"open A's device": go("GET", f"/api/device/{i}"),
                "read A's credentials": go("GET", f"/api/device/{i}/credentials"),
                "read A's data": go("GET", t + "/values/timeseries?keys=seq"),
                "write A's data": go("POST", t + "/timeseries/ANY", {"seq": 666}),
                "command A's device": go("POST", f"/api/rpc/oneway/{i}", {"method": "cmd", "params": {"led": "on"}}),
                "delete A's device": go("DELETE", f"/api/device/{i}")}

    # ---------- provisioning, gateway, dashboards ----------
    def t_D2(self, ctx):
        key, sec = secrets.token_hex(8), secrets.token_hex(8)
        kind = "ALLOW_CREATE_NEW_DEVICES"
        self._profile(f"{ctx.uid}-prov", provisionType=kind, provisionDeviceKey=key,
                      provision={"type": kind, "provisionDeviceSecret": sec})
        ask = lambda s: self.http("POST", self.base + "/api/v1/provision", {
            "deviceName": f"{ctx.uid}-self", "provisionDeviceKey": key, "provisionDeviceSecret": s}, must=False)[1]
        bad = ask("wrong")
        ctx.check("wrong secret gets no credentials", not (bad or {}).get("credentialsValue"), None, bad)
        got = ask(sec)
        ctx.check("unknown device receives credentials", got.get("status") == "SUCCESS", "SUCCESS", got.get("status"))
        name = f"{ctx.uid}-self"
        d = self.api("GET", f"/api/tenant/devices?deviceName={name}")
        self.devs[name] = {"id": d["id"]["id"], "token": got["credentialsValue"]}
        ok, why = Device(ctx, self, name).connect(must=False)
        ctx.check("those credentials work", ok, "Success", why)

    def t_G1(self, ctx):
        gw, child = self.device(ctx, "gateway")[0], f"{ctx.uid}-child"
        d = self.api("GET", f"/api/device/{self._id(gw)}")
        self.api("POST", "/api/device", {**d, "additionalInfo": {"gateway": True}})
        c = self.sim(ctx, gw)
        ctx.simulated = False
        c.pub("v1/gateway/connect", {"device": child})
        r = reading(5)
        c.pub("v1/gateway/telemetry", {child: [{"ts": r["ts_ms"], "values": r}]})
        dev = self.until(lambda: self.api("GET", f"/api/tenant/devices?deviceName={child}", must=False).get("id"), 8, "child device")
        self.devs[child] = {"id": dev["id"]}
        ok = self.observer(ctx).wait(lambda: [x["seq"] for x in self.history(child)] == [5], 8)
        ctx.check("reading belongs to the child device", ok, [5], [x["seq"] for x in self.history(child)])
        ctx.check("and not to the gateway", not self.history(gw), 0, len(self.history(gw)))

    def t_V2(self, ctx):
        name = self.device(ctx)[0]
        d = self.sim(ctx, name)
        ctx.simulated = False
        for i in range(10):
            d.pub(f"devices/{name}/telemetry", reading(i))
        alias, wid = "a1", "w1"
        conf = {"description": "", "widgets": {wid: {
            "typeFullFqn": "system.time_series_chart", "type": "timeseries", "sizeX": 24, "sizeY": 12, "config": {
                "title": "Temperature", "showTitle": True, "settings": {}, "useDashboardTimewindow": True, "datasources": [
                    {"type": "entity", "entityAliasId": alias, "dataKeys": [
                        {"name": "temp", "type": "timeseries", "label": "temp", "color": "#2196f3", "settings": {}}]}]}}},
            "entityAliases": {alias: {"id": alias, "alias": "device", "filter": {
                "type": "singleEntity", "resolveMultiple": False, "singleEntity": {"entityType": "DEVICE", "id": self._id(name)}}}},
            "states": {"default": {"name": "Main", "root": True, "layouts": {"main": {
                "widgets": {wid: {"sizeX": 24, "sizeY": 12, "row": 0, "col": 0}}, "gridSettings": {"columns": 24}}}}}}
        made = self.api("POST", "/api/dashboard", {"title": f"E2E {ctx.uid}", "configuration": conf})
        back = self.api("GET", f"/api/dashboard/{made['id']['id']}")
        ctx.check("dashboard created through the API", back["title"] == f"E2E {ctx.uid}", True, back["title"])
        ctx.check("widget points at the device", wid in back["configuration"]["widgets"], wid, list(back["configuration"]["widgets"]))
        ctx.evid("dashboard link", f"{self.base}/dashboards/{made['id']['id']}")
        ctx.note("Created and read back over the API; whether the page draws it was not checked automatically")

    # ---------- rules ----------
    def _profile(self, name, provision=None, **kw):
        p = self.api("POST", "/api/deviceProfile", {
            "name": name, "type": "DEFAULT", "transportType": "DEFAULT", "provisionType": "DISABLED", **kw, "profileData": {
                "configuration": {"type": "DEFAULT"}, "transportConfiguration": {"type": "DEFAULT"},
                "provisionConfiguration": provision or {"type": "DISABLED"}}})
        self._profiles[name] = p["id"]
        return p["id"]

    def rule_device(self, ctx, suffix="dev", bad=False):
        prof = f"{ctx.uid}-rule"
        pid = self._profile(prof)
        field = lambda name, kind, conf: self.api("POST", "/api/calculatedField", {
            "entityId": pid, "name": name, "type": kind, "configuration": {"type": kind, **conf}})
        when = lambda op: {"condition": {"type": "SIMPLE", "expression": {"type": "SIMPLE", "operation": "AND", "filters": [
            {"argument": "temp", "valueType": "NUMERIC", "predicates": [
                {"type": "NUMERIC", "operation": op, "value": {"staticValue": self.LIMIT}}]}]}}}
        latest = {"temp": {"refEntityKey": {"key": "temp", "type": "TS_LATEST"}}}
        if bad:
            out = field("broken", "SCRIPT", {"arguments": latest, "expression": "return {{{ nope", "output": {"type": "TIME_SERIES"}})
            ctx.evid("the broken rule was accepted as", out.get("name"))
        field("hot", "ALARM", {"arguments": latest, "createRules": {"CRITICAL": when("GREATER")}, "clearRule": when("LESS_OR_EQUAL")})
        field("avg", "SCRIPT", {"arguments": {"temp": {"refEntityKey": {"key": "temp", "type": "TS_ROLLING"}, "limit": 1000,
                                                       "timeWindow": 5000}},
                                "expression": 'return {"avg5": temp.mean()};', "output": {"type": "TIME_SERIES"}})
        name = f"{ctx.uid}-{suffix}"
        self.devs[name] = self.new_device(ctx, name, prof)
        return name

    def alarms(self, name):
        rows = self.api("GET", f"/api/alarm/DEVICE/{self._id(name)}?pageSize=20&page=0")["data"]
        return [a["status"].startswith("ACTIVE") for a in rows if a["type"] == "hot"]

    def average(self, name):
        r = self.api("GET", f"/api/plugins/telemetry/DEVICE/{self._id(name)}/values/timeseries?keys=avg5")
        v = (r.get("avg5") or [{}])[0].get("value")
        return None if v is None else float(v)

    def t_X1(self, ctx):
        chain = self.api("POST", "/api/ruleChain", {"name": f"import {ctx.uid}", "type": "CORE", "debugMode": False})
        meta = {"ruleChainId": chain["id"], "firstNodeIndex": 0, "connections": [], "nodes": [
            {"type": "org.thingsboard.rule.engine.action.TbLogNode", "name": "log", "configuration": {
                "scriptLang": "TBEL", "jsScript": "return '';", "tbelScript": "return JSON.stringify(msg);"}}]}
        self.api("POST", "/api/ruleChain/metadata", meta)
        back = self.api("GET", f"/api/ruleChain/{chain['id']['id']}/metadata")
        ctx.check("rule chain imported with its node", [n["name"] for n in back["nodes"]] == ["log"], ["log"],
                  [n["name"] for n in back["nodes"]])

    def find_by_value(self, key, below):
        q = {"entityFilter": {"type": "entityType", "entityType": "DEVICE"}, "pageLink": {"pageSize": 100, "page": 0},
             "entityFields": [{"type": "ENTITY_FIELD", "key": "name"}], "latestValues": [{"type": "TIME_SERIES", "key": key}],
             "keyFilters": [{"key": {"type": "TIME_SERIES", "key": key}, "valueType": "NUMERIC",
                             "predicate": {"type": "NUMERIC", "operation": "LESS", "value": {"defaultValue": below}}}]}
        return [e["latest"]["ENTITY_FIELD"]["name"]["value"] for e in self.api("POST", "/api/entitiesQuery/find", q)["data"]]

    # ---------- firmware ----------
    def _package(self, title, version, data):
        prof = self.api("GET", "/api/deviceProfileInfo/default")["id"]
        p = self.api("POST", "/api/otaPackage", {"title": title, "version": version, "type": "FIRMWARE", "usesUrl": False,
                                                "deviceProfileId": prof})
        edge = secrets.token_hex(12)
        body = (f"--{edge}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"fw.bin\"\r\n"
                "Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{edge}--\r\n".encode()
        self.api("POST", f"/api/otaPackage/{p['id']['id']}?checksumAlgorithm=SHA256", body,
                 headers={"Content-Type": f"multipart/form-data; boundary={edge}"})
        return p["id"]

    def _assign(self, name, package):
        d = self.api("GET", f"/api/device/{self._id(name)}")
        self.api("POST", "/api/device", {**d, "firmwareId": package})

    def t_F0(self, ctx):
        name, data = self.device(ctx)[0], secrets.token_bytes(50_000)
        d = self.sim(ctx, name)
        ctx.simulated = False
        d.sub(ME + "attributes")
        self._assign(name, self._package(f"fw-{ctx.uid}", "9.9.9", data))
        sha = hashlib.sha256(data).hexdigest()
        ok = d.wait(lambda: any(json.loads(m["payload"]).get("fw_checksum") == sha for m in d.msgs), 10)
        ctx.check("device is told about the new firmware with its checksum", ok, sha[:16], [m["payload"].decode()[:200] for m in d.got()])
        url = f"{self.base}/api/v1/{self.devs[name]['token']}/firmware?title=fw-{ctx.uid}&version=9.9.9"
        got = urllib.request.urlopen(url, timeout=20).read()
        ctx.check("download is the uploaded file", got == data, len(data), len(got))
        ctx.evid("service", {"licence": self.licence, "upload": "POST /api/otaPackage", "assign": "device or device profile",
                             "download": "HTTP, MQTT or CoAP", "checksum": "SHA256"})

    def _no_rollout(self, ctx):
        paths = self.api("GET", "/v3/api-docs/thingsboard", who="sys", timeout=120)["paths"]  # slow the first time
        ctx.evid("API addresses about firmware", [p for p in paths if "ota" in p.lower()])
        ctx.evid("API addresses about rollouts or campaigns", [p for p in paths if "rollout" in p.lower() or "campaign" in p.lower()])
        raise Missing("No staged rollout: firmware goes to one device or to a whole device profile at once, "
                      "without waves or an automatic stop")

    t_F4 = t_F5 = t_F6 = _no_rollout

    def board_extra(self, name):
        q = urllib.parse.urlencode({"title": "e2e"})
        return {"fw_title": "e2e",
                "fw_url": f"http://{self.board.ip}:{self.ui_port}/api/v1/{self.devs[name]['token']}/firmware?{q}&version=%V%"}

    def _ota(self, ctx, image, obs, name, url=None, wait=150):
        if url:  # NET1 downloads through the bad-network proxy
            return super()._ota(ctx, image, obs, name, url, wait)
        ctx.metric("ota_method", "ThingsBoard's own OTA service")
        self._pk = getattr(self, "_pk", {})
        if image not in self._pk:
            self._pk[image] = self._package("e2e", VERSIONS[image], self.board.images[image]["data"])
        mark, t0 = self.board.mark(), time.time()
        self._assign(name, self._pk[image])
        e = self.board.wait(("ota_written", "ota_fail"), mark, wait)
        ok = ctx.check("image downloaded, hash verified, written", e["ev"] == "ota_written", "ota_written", e.get("why", e["ev"]))
        ctx.metric("ota_download_s", round(e["t"] - t0, 1))
        return mark if ok else None
