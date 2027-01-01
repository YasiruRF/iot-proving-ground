"""Magistrala: workspaces, channels and devices on a FluxMQ cluster.
Community Edition allows ONE rule in the whole installation, so every device reports on one shared channel, one rule
stores it, and the alarm tests edit that same rule and put it back. Commands use a private channel per device."""
import base64
import json
import secrets
import shutil
import subprocess
import time

import paho.mqtt.client as paho

from ..coap import post as coap_post
from ..core import Missing
from .platform import Feed, Platform

ONE = "Community Edition allows one rule in the whole installation"
# turns {"seq": 1, "temp": 20} into the SenML records its database stores
SAVE = """local p = message.payload
if type(p) ~= 'table' or p.seq == nil then return nil end
local t, out = message.created / 1e9, {}
if p.ts_ms then t = p.ts_ms / 1000 end
for k, v in pairs(p) do
  local r = {n = k, t = t}
  if type(v) == 'number' then r.v = v elseif type(v) == 'boolean' then r.vb = v else r.vs = tostring(v) end
  out[#out + 1] = r
end
return out"""
HOT = """local t = message.payload.temp
if t == nil then return nil end
if t > %d then
  return {measurement = 'temp', value = tostring(t), unit = 'C', threshold = '%d', cause = 'hot', severity = 50}
end"""


class Target(Platform):
    name = "magistrala"
    label = "Magistrala"
    licence = "Apache-2.0 (interface and rules: community edition, one rule)"
    tuned = "its own installer files; history service opened on this computer; tracing and PDF export left out"
    service = "fluxmq-node1"
    nodes = ("fluxmq-node1", "fluxmq-node2", "fluxmq-node3")
    services = ("fluxmq-node2", "fluxmq-node3", "nginx", "atom", "atom-db", "re", "alarms", "timescale", "timescale-writer",
                "timescale-reader", "ui", "ui-backend")
    start_timeout = 300

    # ---------- start ----------
    def up(self):
        for tool in ("make", "openssl"):
            if not shutil.which(tool):
                raise RuntimeError(f"Magistrala's installer needs '{tool}' on this computer")
        self.work_copy(self.dir / "vendor")
        self.files, self.g, self.subs, self.viewer, self.T = [self.root / "e2e.json"], {}, {}, None, (None, 0)
        (self.root / "e2e.json").write_text('{"services":{"none":{"image":"none"}}}')  # lets the leftover check run
        if self.board:
            self.lan_file = self.dir / "compose.lan.yml"
        return super().up()

    def compose(self, *args, **kw):
        self.env["E2E_TARGETS"] = str(self.dir.parent)
        if args[0] == "pull":  # the real file is written by render()
            return ""
        return super().compose("--project-directory", str(self.root), *args, **kw)

    def render(self):
        certs = self.root / "docker/ssl/certs"
        certs.mkdir(parents=True, exist_ok=True)
        for src, dst in (("ca.crt", "ca.crt"), ("ca.key", "ca.key"), ("server.crt", "magistrala-server.crt"), ("server.key", "magistrala-server.key")):
            shutil.copy(self.runtime / src, certs / dst)
        r = subprocess.run(["make", "-s", "check_certs", "docker/.env.tokens"], cwd=self.root, capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise RuntimeError(f"Magistrala's key generator failed: {(r.stderr or r.stdout)[-500:]}")
        self.web = f"http://localhost:{self.cfg['ports']['broker']['mqtt5']}"  # its web page; nothing else here uses this port
        (self.root / "docker/e2e.env").write_text(f"ATOM_ADMIN_SECRET={self.admin_pw}\nMG_USERS_ADMIN_PASSWORD={self.admin_pw}\n"
                                                  f"NEXTAUTH_URL={self.web}\nMG_HOST_URL={self.web}\nMG_UI_BASEURL={self.web}\n"
                                                  f"NEXTAUTH_SECRET={secrets.token_hex(32)}\n")
        out = subprocess.run(["docker", "compose", "-f", "docker/docker-compose.yaml", "--env-file", "docker/.env", "--env-file", "docker/.env.tokens",
                              "--env-file", "docker/e2e.env", "config", "--format", "json"], cwd=self.root, capture_output=True, text=True, timeout=60)
        if out.returncode:
            raise RuntimeError(f"Magistrala's compose file was refused: {out.stderr[-500:]}")
        d = json.loads(out.stdout)
        s = d["services"]
        d.pop("name", None)
        for n in ("jaeger", "pdf-generator"):
            s.pop(n, None)
        for v in s.values():
            v.pop("ports", None)
            v.pop("container_name", None)
            v["labels"] = {"e2e-suite": "1"}
            v["depends_on"] = {k: x for k, x in (v.get("depends_on") or {}).items() if k in s}
        p, loc = self.cfg["ports"]["broker"], "127.0.0.1:"
        s["nginx"]["ports"] = [f"{loc}{p['ui']}:80", f"{loc}{p['mqtt']}:1883", f"{loc}{p['mqtts']}:8883"]
        s["ui"]["ports"] = [f"{loc}{p['mqtt5']}:3000"]
        s["timescale-reader"]["ports"] = [f"{loc}{p['api']}:9011"]
        s["fluxmq-node1"]["ports"] = [f"{loc}{p['api']}:5683/udp"]
        for group in ("networks", "volumes"):
            for v in d.get(group, {}).values():
                if v:
                    v.pop("name", None)
        (self.root / "e2e.json").write_text(json.dumps(d))
        self.base, self.reader = f"http://127.0.0.1:{p['ui']}", f"http://127.0.0.1:{p['api']}"
        self.rec.log("downloading Magistrala's images (first run only)")
        super().compose("--project-directory", str(self.root), "pull", "-q", "--policy", "missing", timeout=900)

    def _wait_ready(self, timeout=None):
        if not self.g:
            self.compose("up", "-d", timeout=300)
        super()._wait_ready(timeout)

    def api_ready(self, timeout):
        self.until(lambda: self.token(), timeout, "login service")
        self.until(lambda: self.http("GET", self.reader + "/health", must=False)[0] == 200, timeout, "history service")
        if self.g:
            self.until(lambda: self.api("GET", "/rules", full=True, must=False)[0] == 200, timeout, "rule service")

    def restart(self, ctx):
        ctx.log("restarting all three broker nodes and the web server")
        t0 = time.time()
        others = [self.compose("ps", "-q", s) for s in (*self.nodes[1:], "nginx")]
        self.sh("docker", "restart", self.cid, *others, timeout=90)
        self._wait_ready()
        self._log_proc.wait(5)
        self.follow("broker", self.cid, "0")
        return t0, time.time()

    def down(self):
        if getattr(self, "viewer", None):
            self.viewer.disconnect()
            self.viewer.loop_stop()
        super().down()
        self.wipe()

    def token(self, who="admin", pw=None):
        r = self.http("POST", self.base + "/auth/login", {"identifier": who, "secret": pw or self.admin_pw}, must=False)[1]
        return isinstance(r, dict) and r.get("token")

    def _bearer(self, tok=None):
        if not tok:
            if time.time() - self.T[1] > 1200:
                self.T = self.token(), time.time()
            tok = self.T[0]
        return {"Authorization": f"Bearer {tok}"}

    def q(self, query, tok=None, must=True, **v):
        r = self.http("POST", self.base + "/graphql", {"query": query, "variables": v}, self._bearer(tok), must=must)[1]
        if must and r.get("errors"):
            raise RuntimeError(f"{query[:60]}: {str(r['errors'])[:300]}")
        return r if not must else next(iter(r["data"].values()))

    def api(self, method, path, body=None, tok=None, must=True, full=False, base=None):
        r = self.http(method, f"{base or self.base}/{self.ws}{path}", body, self._bearer(tok), must=must)
        return r if full else r[1]

    def _make(self, what, **v):
        return self.q(f"mutation($i:Create{what}Input!){{create{what}(input:$i){{id}}}}", i=v)["id"]

    def _allow(self, who, *actions, channel=None):
        scope = {"scopeMode": "object", "objectId": channel} if channel else {"scopeMode": "object_type"}
        b = self._make("PermissionBlock", tenantId=self.ws, objectKind="resource", objectType="resource:channel", effect="allow",
                       actionIds=[self.act[a] for a in actions], **scope)
        self._make("DirectPolicy", tenantId=self.ws, subjectKind="entity", subjectId=who, permissionBlockId=b)

    def _key(self, who):
        return self.q("mutation($e:ID!){createSharedKey(entityId:$e,input:{}){key}}", e=who)["key"]

    def ready(self):
        self.act = {a["name"]: a["id"] for a in self.q("{actions(limit:200){items{id name}}}")["items"]}
        self.ws = self._make("Tenant", name="e2e", alias="e2e")
        self.g = {"tele": self._make("Resource", kind="channel", name="telemetry", tenantId=self.ws)}
        self.rule = self.until(lambda: self.api("POST", "/rules", self._rule(SAVE, "save_senml"))["id"], 60, "rule service")
        other = self._make("Tenant", name="other", alias="other")
        bob = self._make("Entity", kind="human", name="bob")
        self.q("mutation($e:ID!,$p:String!){createPassword(entityId:$e,password:$p)}", e=bob, p=self.admin_pw)
        self.q("mutation($t:ID!,$e:ID!){addTenantMember(tenantId:$t,entityId:$e)}", t=other, e=bob)
        # an application that listens over WebSocket, as a dashboard would
        who = self._make("Entity", kind="application", name="viewer", tenantId=self.ws)
        self._allow(who, "publish", "subscribe")
        v = self.viewer = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id="viewer", transport="websockets")
        v.ws_set_options(path="/mqtt")
        v.username_pw_set(who, self._key(who))
        v.on_connect = lambda c, *_: self.subs and c.subscribe([(t, 1) for t in self.subs])

        def message(c, u, m):
            try:
                self.subs[m.topic](json.loads(m.payload))
            except (KeyError, ValueError):
                pass  # the malformed-payload test, or a topic no longer watched
        v.on_message = message
        v.on_disconnect = lambda c, u, f, why, p: self.rec.log(f"application's WebSocket connection ended: {why}", level="warn")
        v.reconnect_delay_set(1, 2)
        v.connect("127.0.0.1", self.ui_port)
        v.loop_start()
        self.ui = {"url": self.web, "login": f"admin / {self.admin_pw}",
                   "where": "Open workspace 'e2e', then Channels > telemetry > Messages"}

    def version(self):
        labels = json.loads(self.sh("docker", "inspect", "-f", "{{json .Config.Labels}}", "ghcr.io/absmach/magistrala/re:latest") or "null") or {}
        return labels.get("org.opencontainers.image.version") or "latest of " + self.sh(
            "docker", "inspect", "-f", "{{.Created}}", "ghcr.io/absmach/magistrala/re:latest")[:10]

    def _listen(self, topic, fn):
        self.subs[topic] = fn
        self.viewer.subscribe(topic, 1)

    # ---------- devices ----------
    def new_device(self, ctx, name):
        i = self._make("Entity", kind="device", name=name, tenantId=self.ws)
        ch = self._make("Resource", kind="channel", name=name, tenantId=self.ws)
        self._allow(i, "publish", channel=self.g["tele"])
        self._allow(i, "publish", "subscribe", channel=ch)
        self._listen(f"m/{self.ws}/c/{ch}/ack", lambda p: self.acks.setdefault(name, []).append((time.time(), p)))
        return {"id": i, "ch": ch, "key": self._key(i)}

    def login(self, name):
        d = self.devs[name]
        return name, d["id"], d["key"]

    def topic(self, name, kind):
        return f"m/{self.ws}/c/{self.g['tele']}" if kind == "telemetry" else f"m/{self.ws}/c/{self.devs[name]['ch']}/{kind}"

    def decode(self, name, topic, payload):
        return None, json.loads(payload)

    def history(self, name, since=0):
        rows, n = {}, 0
        while True:
            m = self.api("GET", f"/channels/{self.g['tele']}/messages?publisher={self.devs[name]['id']}&limit=1000&offset={n}", base=self.reader)
            page = m.get("messages") or []
            for r in page:
                v = next((r[k] for k in ("value", "string_value", "bool_value") if k in r), None)
                rows.setdefault(r["time"], {})[r["name"]] = v
            n += len(page)
            if not page or n >= m["total"]:
                return [{"_t": t / 1e9, **v} for t, v in sorted(rows.items()) if "seq" in v]

    def online(self, name):
        raise Missing("It does not show whether a device is connected")

    def attributes(self, name):
        raise Missing("A device cannot change its own record; only a user can, through the API")

    def command(self, name, body, tok=None, must=True, kind="cmd"):
        if not tok:  # as an application would, so the broker may keep it for a device that is away
            m, end = self.viewer.publish(self.topic(name, kind), json.dumps(body), 1), time.time() + 10
            while not m.is_published() and time.time() < end:  # paho sends it itself after a reconnect
                time.sleep(0.02)
            if not m.is_published():
                raise RuntimeError("the application's own connection could not deliver the command")
            return 200, None
        return self.http("POST", f"{self.base}/http/m/{self.ws}/c/{self.devs[name]['ch']}/{kind}", body, self._bearer(tok), must=must)

    def configure(self, name, body):
        self.command(name, body, kind="config")

    def live(self, ctx, name, topic):
        feed = Feed(topic)
        self._listen(self.topic(name, "telemetry"), feed.add)
        ctx.sleep(1)
        return feed

    def http_ingest(self, name, body):
        _, user, key = self.login(name)
        auth = {"Authorization": "Basic " + base64.b64encode(f"{user}:{key}".encode()).decode()}
        return self.http("POST", f"{self.base}/http/{self.topic(name, 'telemetry')}", body, auth)[0]

    def coap_ingest(self, name, body):
        _, user, key = self.login(name)
        return coap_post("127.0.0.1", self.api_port, self.topic(name, "telemetry"), [f"username={user}", f"password={key}"], json.dumps(body))

    def _refusals(self, name, since):
        rows = self.q("{auditLogs(limit:30){items{event outcome details}}}")["items"]
        return [r for r in rows if r["outcome"] == "deny" and self.devs[name]["id"] in str(r["details"])]

    def as_other_tenant(self, ctx, name):
        t, i = self.token("bob"), self.devs[name]["id"]

        def g(query):
            r = self.q(query, tok=t, must=False, i=i)
            return (403 if r.get("errors") else 200), r.get("data")
        return {"open A's device": g("query($i:ID!){entity(id:$i){name}}"),
                "read A's data": self.api("GET", f"/channels/{self.g['tele']}/messages", tok=t, must=False, full=True, base=self.reader),
                "command A's device": self.command(name, {"led": "on"}, tok=t, must=False),
                "delete A's device": g("mutation($i:ID!){deleteEntity(id:$i)}")}

    def t_T1a(self, ctx):
        for url in (f"{self.base}/{self.ws}/rules", f"{self.base}/{self.ws}/alarms", f"{self.reader}/{self.ws}/channels/{self.g['tele']}/messages"):
            code = self.http("GET", url, must=False)[0]
            ctx.check(f"/{url.split('/', 4)[4]} needs a login", code in (401, 403), "401 or 403", code)
        super().t_T1a(ctx)

    def t_G1(self, ctx):
        raise Missing("No gateway that reports for child devices; each device needs its own login")

    def t_V2(self, ctx):
        raise Missing("Dashboards are made by hand in its web pages (one in Community Edition); there is no documented API for them")

    # ---------- rules ----------
    def _rule(self, script, output):
        return {"name": "main", "input_channel": self.g["tele"], "input_topic": "", "logic": {"type": 0, "value": script}, "outputs": [{"type": output}]}

    def _set_rule(self, script, output):
        self.api("PATCH", f"/rules/{self.rule}", self._rule(script, output))

    def rule_device(self, ctx, suffix="dev", bad=False):
        if bad:
            raise Missing(f"{ONE}, so a broken rule cannot be placed next to a good one")
        name, n = self.device(ctx, suffix)[0], self.LIMIT
        ctx.note(f"{ONE}: during this test that rule raises alarms instead of storing readings")
        for a in self.api("GET", "/alarms?limit=100&status=all").get("alarms") or []:
            self.api("DELETE", f"/alarms/{a['id']}")
        ctx.note("Community Edition also keeps one alarm at a time; the previous test's alarm was deleted first")
        self._set_rule(HOT % (n, n), "alarms")

        class Restore:
            close = lambda _: self._set_rule(SAVE, "save_senml")
        ctx.clients.append(Restore())
        ctx.sleep(1)
        return name

    def alarms(self, name):
        rows = self.api("GET", "/alarms?limit=100&status=all").get("alarms") or []
        return [a["status"] == "active" for a in rows if a["device_id"] == self.devs[name]["id"]]

    def average(self, name):
        raise Missing("A rule sees one message at a time and cannot keep earlier ones; averages exist only when reading history")

    def t_X1(self, ctx):
        name = self.device(ctx)[0]
        got = [r["id"] for r in self.api("GET", "/rules?limit=10")["rules"]]
        ctx.check("device, channel, permissions and rule created through the API", name in self.devs and got == [self.rule], [self.rule], got)
        code, out = self.api("POST", "/rules", {**self._rule(SAVE, "save_senml"), "name": "second"}, must=False, full=True)
        ctx.evid("a second rule was answered with", [code, str(out)[:120]])
