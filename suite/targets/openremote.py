"""OpenRemote: assets with attributes, rules and alarms. A device is a service user linked to one asset."""
import base64
import json
import ssl
import threading
import time
import urllib.parse

import websocket

from ..core import Missing
from ..mqttc import Client
from .broker import reading
from .platform import Feed, Platform

R = "master"


class Target(Platform):
    name = "openremote"
    label = "OpenRemote"
    licence = "AGPL-3.0"
    tuned = "default services; our certificate on its proxy; password login enabled for API access"
    services = ("postgresql", "keycloak", "proxy")
    lan_file = "compose.lan.yml"
    timeouts = {"L1": 600}  # creating 200 accounts alone takes minutes
    private = ("/api/master/asset/user/current", "/api/master/alarm?realm=master", "/api/master/asset/user/link?realm=master")
    anonymous_connect = True
    start_timeout = 420
    wrap = '{"timestamp":%TS%,"value":%BODY%}'  # without a time, readings in the same millisecond replace each other

    # ---------- start ----------
    def render(self):
        self.base = f"https://localhost:{self.ui_port}"
        d = self.runtime / "proxy"
        d.mkdir(exist_ok=True)
        (d / "e2e.pem").write_text((self.runtime / "server.crt").read_text() + (self.runtime / "server.key").read_text())
        self.ssl_ctx = ssl.create_default_context(cafile=str(self.runtime / "ca.crt"))
        self._tok = {}

    def _wait_ready(self, timeout=None):
        if not self._tok:
            self.compose("up", "-d", "proxy")  # its web server starts last
        super()._wait_ready(timeout)

    def api_ready(self, timeout):
        self.until(lambda: self.http("GET", self.base + "/api/master/info", must=False)[0] == 200, timeout, "API")
        self.until(lambda: self.http("GET", self.base + "/auth/realms/master", must=False)[0] == 200, timeout, "login service")

    def _token(self, realm, user, pw, client="openremote"):
        form = urllib.parse.urlencode({"client_id": client, "username": user, "password": pw, "grant_type": "password"}).encode()
        return self.http("POST", f"{self.base}/auth/realms/{realm}/protocol/openid-connect/token", form,
                         {"Content-Type": "application/x-www-form-urlencoded"})[1]["access_token"]

    def _allow_password(self, realm):
        h = {"Authorization": "Bearer " + self._token("master", "admin", self.admin_pw, "admin-cli")}
        url = f"{self.base}/auth/admin/realms/{realm}/clients"
        c = self.http("GET", url + "?clientId=openremote", None, h)[1][0]
        self.http("PUT", f"{url}/{c['id']}", {**c, "directAccessGrantsEnabled": True}, h)

    def ready(self):
        self._allow_password("master")
        self.api("POST", "/realm", {"name": "tenantb", "displayName": "Tenant B", "enabled": True})
        self._allow_password("tenantb")
        u = self.api("POST", "/user/tenantb/users", {"username": "bob", "enabled": True, "realm": "tenantb", "email": "b@example.com",
                                                     "firstName": "B", "lastName": "B"})
        self.api("PUT", f"/user/tenantb/reset-password/{u['id']}", {"type": "password", "value": self.admin_pw, "temporary": False})
        self.api("PUT", f"/user/tenantb/userRoles/{u['id']}/openremote", ["read", "write"])
        self.ui = {"url": f"{self.base}/manager/?realm=master", "login": f"admin / {self.admin_pw}",
                   "where": "Assets: click a device, then an attribute's history. Your browser will warn about the test certificate"}

    def version(self):
        return self.api("GET", "/info")["version"]

    def api(self, method, path, body=None, who="a", must=True, full=False, token=None, realm=R):
        if not token:
            t, at = self._tok.get(who, (None, 0))
            if time.time() - at > 45:  # these tokens live for a minute
                t = self._token(*(("master", "admin") if who == "a" else ("tenantb", "bob")), self.admin_pw)
                self._tok[who] = t, time.time()
            token = t
        r = self.http(method, f"{self.base}/api/{realm}{path}", body, {"Authorization": "Bearer " + token}, must=must)
        return r if full else r[1]

    # ---------- devices ----------
    def _user(self, name):
        u = self.api("POST", "/user/master/users", {"username": name, "serviceAccount": True, "enabled": True, "realm": R})["id"]
        secret = self.api("GET", f"/user/master/reset-secret/{u}")
        self.api("PUT", f"/user/master/userRoles/{u}/openremote", ["read", "write"])
        self.api("PUT", f"/user/master/userRealmRoles/{u}", ["restricted_user"])
        return u, secret

    def _asset(self, name, parent=None):
        def a(kind, **meta):
            return {"type": kind, "meta": {"accessRestrictedRead": True, "accessRestrictedWrite": True, **meta}}
        at = {"notes": {"type": "text"}, "location": {"type": "GEO_JSONPoint"},
              "reading": a("JSONObject", storeDataPoints=True), "temp": a("number", storeDataPoints=True, ruleState=True),
              "ack": a("JSONObject", storeDataPoints=True), "cmd": a("JSONObject"), "config": a("JSONObject"),
              "attributes": a("JSONObject"), "online": {"type": "boolean", "meta": {"userConnected": name}}}
        for k in at:
            at[k]["name"] = k
        s = self.api("POST", "/asset", {"type": "ThingAsset", "name": name, "realm": R, "attributes": at,
                                        **({"parentId": parent} if parent else {})})
        # pick the temperature out of each reading, so rules can watch it
        s["attributes"]["reading"]["meta"]["attributeLinks"] = [{"ref": {"id": s["id"], "name": "temp"}, "filters": [
            {"type": "jsonPath", "path": "$.temp", "returnFirst": True, "returnLast": False}]}]
        self.api("PUT", f"/asset/{s['id']}", s)
        return s["id"]

    def new_device(self, ctx, name):
        u, secret = self._user(name)
        i = self._asset(name)
        self.api("POST", "/asset/user/link", [{"id": {"realm": R, "userId": u, "assetId": i}}])
        return {"id": i, "user": u, "secret": secret, "made": time.time()}

    def _settle(self, name):
        """OpenRemote drops a user's connections a few seconds after its account was changed."""
        time.sleep(max(0, self.devs[name].get("made", 0) + 5 - time.time()))

    def login(self, name):
        self._settle(name)
        return name, f"{R}:{name}", self.devs[name]["secret"]

    def topic(self, name, kind):
        i = self.devs[name]["id"]
        if kind in ("cmd", "config"):
            return f"{R}/{name}/attributevalue/{kind}/{i}"
        attr = {"telemetry": "reading", "ack": "ack", "attributes": "attributes"}.get(kind)
        return attr and f"{R}/{name}/writeattribute{'' if attr == 'reading' else 'value'}/{attr}/{i}"

    def encode(self, name, kind, body, rid):
        if kind == "telemetry" and isinstance(body, dict):
            body = {"timestamp": body.get("ts_ms") or int(time.time() * 1000), "value": body}
        return (self.topic(name, kind), body) if kind != "status" else None

    def decode(self, name, topic, payload):
        return None, json.loads(payload)

    def _points(self, name, attr, since):
        now = int(time.time() * 1000)
        rows = self.api("POST", f"/asset/datapoint/{self.devs[name]['id']}/{attr}", {
            "type": "all", "fromTimestamp": int(since * 1000), "toTimestamp": now + 60_000}) or []
        return sorted(((p["x"], p["y"]) for p in rows), key=lambda p: p[0])

    def history(self, name, since=0):
        return [{"_t": t / 1000, **v} for t, v in self._points(name, "reading", since or time.time() - 86400)
                if isinstance(v, dict) and "seq" in v]

    def get_acks(self, name):
        return [(t / 1000, v) for t, v in self._points(name, "ack", time.time() - 3600)]

    def _value(self, name, attr):
        a = self.api("GET", f"/asset/{self.devs[name]['id']}")["attributes"].get(attr) or {}
        return a.get("value")

    def online(self, name):
        return self._value(name, "online")

    def attributes(self, name):
        return self._value(name, "attributes") or {}

    def command(self, name, body, attr="cmd"):
        self.api("PUT", f"/asset/{self.devs[name]['id']}/attribute/{attr}", body)

    def configure(self, name, body):
        self.command(name, body, "config")

    set_desired = configure

    def desired_reported(self, name, key):
        return (self._value(name, "config") or {}).get(key), self.attributes(name).get(key)

    def live(self, ctx, name, topic):
        feed, i = Feed(topic), self.devs[name]["id"]
        self.api("GET", "/info")
        url = f"{self.base.replace('https', 'wss')}/websocket/events?Realm={R}&Authorization=" + urllib.parse.quote("Bearer " + self._tok["a"][0])
        ws = websocket.create_connection(url, timeout=10, sslopt={"ca_certs": str(self.runtime / "ca.crt")})
        ws.send("SUBSCRIBE:" + json.dumps({"eventType": "attribute", "subscriptionId": "1",
                                           "filter": {"filterType": "asset", "assetIds": [i]}}))
        ws.settimeout(None)
        ctx.clients.append(ws)

        def events(x):
            if isinstance(x, dict):
                if (x.get("ref") or {}).get("name") == "reading" and isinstance(x.get("value"), dict):
                    yield x["value"]
                else:
                    for v in x.values():
                        yield from events(v)
            elif isinstance(x, list):
                for v in x:
                    yield from events(v)

        def pump():
            try:
                while True:
                    m = ws.recv()
                    if ":" in m:
                        for v in events(json.loads(m.split(":", 1)[1])):
                            feed.add(v)
            except Exception:
                pass  # closed at the end of the test
        threading.Thread(target=pump, daemon=True).start()
        time.sleep(1)
        return feed

    def http_ingest(self, name, body):
        form = urllib.parse.urlencode({"client_id": name, "client_secret": self.devs[name]["secret"],
                                       "grant_type": "client_credentials"}).encode()
        t = self.http("POST", f"{self.base}/auth/realms/{R}/protocol/openid-connect/token", form,
                      {"Content-Type": "application/x-www-form-urlencoded"})[1]["access_token"]
        return self.api("PUT", f"/asset/{self.devs[name]['id']}/attribute/reading", body, token=t, full=True)[0]

    def as_other_tenant(self, ctx, name):
        i = self.devs[name]["id"]
        go = lambda *a: self.api(*a, who="b", must=False, full=True, realm="tenantb")
        return {"open A's device": go("GET", f"/asset/{i}"),
                "read A's data": go("POST", f"/asset/datapoint/{i}/reading", {"type": "all", "fromTimestamp": 0, "toTimestamp": int(time.time() * 1000)}),
                "write A's data": go("PUT", f"/asset/{i}/attribute/reading", {"seq": 666}),
                "command A's device": go("PUT", f"/asset/{i}/attribute/cmd", {"led": "on"}),
                "delete A's device": go("DELETE", f"/asset?assetId={i}")}

    def t_D2(self, ctx):
        sh, d, uid = self.sh, self.runtime, f"{ctx.uid}-self"
        sh("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={uid}", "-keyout", str(d / "dev.key"), "-out", str(d / "dev.csr"))
        sh("openssl", "x509", "-req", "-in", str(d / "dev.csr"), "-CA", str(d / "ca.crt"), "-CAkey", str(d / "ca.key"),
           "-CAcreateserial", "-days", "30", "-out", str(d / "dev.crt"))
        self.api("POST", "/provisioning", {"type": "x509", "name": f"p-{ctx.uid}", "realm": R, "restrictedUser": True, "disabled": False,
                                           "userRoles": ["read:assets", "write:assets", "write:attributes"],
                                           "data": {"CACertPEM": (d / "ca.crt").read_text(), "ignoreExpiryDate": False},
                                           "assetTemplate": json.dumps({"type": "ThingAsset", "name": "self", "attributes": {
                                               "notes": {"name": "notes", "type": "text"}, "location": {"name": "location", "type": "GEO_JSONPoint"}}})})
        c = Client(ctx, uid, port=self.port, v5=False)
        c.connect()
        c.sub(f"provisioning/{uid}/response")
        cert = (d / "dev.crt").read_text()

        def ask(n, body):
            c.pub(f"provisioning/{uid}/request", body)
            c.wait(lambda: len(c.msgs) >= n, 10)
            return json.loads(c.msgs[n - 1]["payload"]) if len(c.msgs) >= n else {}
        ch = ask(1, {"type": "x509-challenge-request", "cert": cert})  # it must prove it holds the private key
        ctx.check("server sends a challenge to sign", ch.get("type") == "x509-challenge", "x509-challenge", str(ch)[:200])
        (d / "challenge").write_bytes(ch.get("challenge", "").encode())
        sh("openssl", "dgst", "-sha256", "-sign", str(d / "dev.key"), "-out", str(d / "challenge.sig"), str(d / "challenge"))
        got = ask(2, {"type": "x509", "cert": cert, "signature": base64.b64encode((d / "challenge.sig").read_bytes()).decode()})
        ctx.check("unknown device registers itself with its certificate", got.get("type") == "success", "success", str(got)[:200])
        ctx.check("and gets its own asset", (got.get("asset") or {}).get("id"), "an asset", (got.get("asset") or {}).get("id"))

    def t_G1(self, ctx):
        gw = self.device(ctx, "gateway")[0]
        child = self._asset(f"{ctx.uid}-child", self.devs[gw]["id"])
        self.api("POST", "/asset/user/link", [{"id": {"realm": R, "userId": self.devs[gw]["user"], "assetId": child}}])
        self.devs[f"{ctx.uid}-child"] = {"id": child}
        self.devs[gw]["made"] = time.time()
        c = self.sim(ctx, gw)
        ctx.simulated = False
        c.pub(f"{R}/{gw}/writeattributevalue/reading/{child}", reading(5))  # no time: the server adds it
        seq = lambda n: [x["seq"] for x in self.history(n)]
        self.observer(ctx).wait(lambda: seq(f"{ctx.uid}-child") == [5], 8)
        ctx.check("reading belongs to the child device", seq(f"{ctx.uid}-child") == [5], [5], seq(f"{ctx.uid}-child"))
        ctx.check("and not to the gateway", not seq(gw), 0, len(seq(gw)))

    def t_V2(self, ctx):
        name = self.device(ctx)[0]
        w = {"id": "w1", "displayName": "temp", "widgetTypeId": "attribute-input", "gridItem": {"id": "g1", "x": 0, "y": 0, "w": 4, "h": 2},
             "widgetConfig": {"attributeRefs": [{"id": self.devs[name]["id"], "name": "temp"}]}}
        d = self.api("POST", "/dashboard", {"realm": R, "displayName": f"E2E {ctx.uid}", "access": "SHARED", "template": {
            "id": ctx.uid, "columns": 12, "maxScreenWidth": 4000, "screenPresets": [], "widgets": [w]}})
        back = self.api("GET", f"/dashboard/{R}/{d['id']}")
        ctx.check("dashboard created through the API with its widget", [x["id"] for x in back["template"]["widgets"]] == ["w1"], ["w1"],
                  [x["id"] for x in back["template"]["widgets"]])
        ctx.evid("dashboard link", f"{self.base}/insights/?realm={R}#/{d['id']}")
        ctx.note("Created and read back over the API; whether the page draws it was not checked automatically")

    # ---------- rules ----------
    def _rule(self, ctx, name, title, rules):
        return self.api("POST", "/rules/realm", {"type": "realm", "name": title, "lang": "JSON", "realm": R, "rules": json.dumps({"rules": rules})})

    def rule_device(self, ctx, suffix="dev", bad=False):
        name = self.device(ctx, suffix)[0]
        i = self.devs[name]["id"]
        when = {"operator": "AND", "items": [], "groups": [{"operator": "AND", "items": [{"assets": {
            "types": ["ThingAsset"], "ids": [i], "attributes": {"items": [{
                "name": {"predicateType": "string", "match": "EXACT", "value": "temp"},
                "value": {"predicateType": "number", "operator": "GREATER_THAN", "value": self.LIMIT}}]}}}]}]}
        hot = {"name": "hot", "recurrence": {"mins": 0}, "when": when, "then": [
            {"action": "alarm", "alarm": {"title": name, "content": "temperature", "severity": "HIGH"}}]}
        if bad:
            ctx.evid("the broken rule was accepted as", self._rule(ctx, name, "broken " + ctx.uid, [
                {**hot, "when": {"operator": "AND", "groups": [{"operator": "AND"}]}}]))
        self._rule(ctx, name, "hot " + ctx.uid, [hot])
        ctx.sleep(3)  # rules are deployed in the background
        return name

    def alarms(self, name):
        rows = self.api("GET", f"/alarm?realm={R}") or []
        return [a["status"] not in ("RESOLVED", "CLOSED") for a in rows if a["title"] == name]

    def average(self, name):
        raise Missing("Its rules compare latest values; averages over time exist only for charts")

    def t_X1(self, ctx):
        name = self.rule_device(ctx)
        got = [r["name"] for r in self.api("GET", f"/rules/realm/for/{R}")]
        ctx.check("device, user and rule created through the API", "hot " + ctx.uid in got, "hot " + ctx.uid, got[-3:])

    def find_by_value(self, key, below):
        q = {"realm": {"name": R}, "attributes": {"items": [{"name": {"predicateType": "string", "match": "EXACT", "value": key},
                                                              "value": {"predicateType": "number", "operator": "LESS_THAN", "value": below}}]}}
        return [a["name"] for a in self.api("POST", "/asset/query", q)]

    # ---------- firmware ----------
    def t_F0(self, ctx):
        code, out = self.api("GET", "/firmware/target", must=False, full=True)
        ctx.evid("its firmware API answers", [code, str(out)[:150]])
        raise Missing("No OTA service of its own: its firmware pages are a front for a separate hawkBit server, tested here as its own target")

    def _no_rollout(self, ctx):
        raise Missing("Rollouts come from a separate hawkBit server; see the hawkBit target")

    t_F4 = t_F5 = t_F6 = _no_rollout
