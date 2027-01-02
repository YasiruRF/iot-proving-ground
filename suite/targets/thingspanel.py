"""ThingsPanel community, set up with its own installer script (without the add-on that needs control of Docker)."""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid

import websocket

from ..core import Missing
from .platform import Feed, Platform

TENANT = "tenant@tenant.cn"
POOL = 90  # devices registered before the tests; see _setup


class Target(Platform):
    name = "thingspanel"
    label = "ThingsPanel"
    licence = "AGPL-3.0"
    tuned = "its own installer files; add-on manager left out because it needs control of Docker"
    service = "backend"
    restart_with = ("mosquitto",)
    services = ("postgres", "redis", "mosquitto", "broker-owner", "encore-api", "frontend", "notification-core", "automation-scheduler",
                "thingsvis-server", "thingsvis-studio")
    private = ("/api/v1/device?page=1&page_size=5", "/api/v1/user?page=1&page_size=5", "/api/v1/board?page=1&page_size=5")
    start_timeout = 300
    mqtt_tls = False

    # ---------- start ----------
    def up(self):
        p = self.cfg["ports"]["broker"]
        self.work_copy(self.dir / "vendor")
        shutil.copy(self.dir / "slim.yml", self.root)
        files = ["docker-compose.yml", "slim.yml"]
        if self.board:
            shutil.copy(self.dir / "compose.lan.yml", self.root)
            self.lan_file = self.root / "compose.lan.yml"
        loc = "127.0.0.1:"
        env = {"COMPOSE_PROJECT_NAME": self.project, "COMPOSE_FILE": ":".join(files), "E2E_UID": os.getuid(), "E2E_GID": os.getgid(),
               "HTTP_PORT": loc + str(p["ui"]), "MQTT_PORT": loc + str(p["mqtt"]), "TP_PORT_BACKEND": loc + str(p["api"]),
               "TP_PORT_HTTP_ADAPTER": loc + "0", "TP_PORT_MODBUS": loc + "0", "TP_PORT_POSTGRES": loc + "0", "TP_PORT_REDIS": loc + "0",
               "TP_PORT_THINGSVIS_API": loc + "0", "TP_PORT_THINGSVIS_STUDIO": loc + "0",
               "TP_THINGSVIS_SERVER_CONTAINER": self.project + "-vis", "TP_THINGSVIS_STUDIO_CONTAINER": self.project + "-studio"}
        (self.root / ".env").write_text("".join(f"{k}={v}\n" for k, v in env.items()))
        self._prepare()
        self.files = [self.root / f for f in files]
        self._tok = {}
        return super().up()

    def compose(self, *args, **kw):
        self.env["E2E_TARGETS"] = str(self.dir.parent)
        return super().compose("--project-directory", str(self.root), *args, **kw)

    def down(self):
        super().down()
        self.wipe()

    def _prepare(self, *args, check=True):
        r = subprocess.run([sys.executable, "config/native/prepare.py", *args], cwd=self.root, capture_output=True, text=True, timeout=400)
        self.rec.log(f"ThingsPanel's installer {' '.join(args)}: exit {r.returncode}")
        if check and r.returncode:
            raise RuntimeError(f"ThingsPanel's installer failed: {r.stderr[-600:]}")

    def render(self):
        self.base = f"http://127.0.0.1:{self.ui_port}"
        self.rec.log("creating ThingsPanel's databases with its own installer; takes a few minutes")
        # its last step needs tables that only exist once the backend has run, so it is repeated in _setup
        self._prepare("--bootstrap", check=False)

    def psql(self, query):
        return self.compose("exec", "-T", "postgres", "psql", "-U", "postgres", "-d", "ThingsPanel", "-qAt", "-c", query)

    def _wait_ready(self, timeout=None):
        if not self._tok:
            self._setup()
        super()._wait_ready(timeout)

    def _setup(self):
        self.until(lambda: self.psql("select to_regclass('public.device_id_reservations')"), 120, "database")
        self._prepare("--bootstrap")
        off = ("dingtalk", "aliyunsms", "aliyunvoice", "wecom")
        names = [s for s in self.compose("config", "--services").split() if not s.endswith(off) and s != "netem"]
        self.compose("up", "-d", *names)
        self.api_ready(self.start_timeout)
        # a second tenant; this release has no account that could create one
        self.psql("insert into users (id,name,phone_number,email,status,authority,password,tenant_id,additional_info,created_at,updated_at) "
                  f"select '{uuid.uuid4()}','bob','+86 13111111112','bob@example.com',status,authority,password,'bbbbbbbb','{{}}',now(),now() "
                  f"from users where email='{TENANT}'")
        # It only sends commands to devices in its broker's list, and refreshing that list restarts the broker.
        # So the devices are registered first and the list is refreshed once.
        self.spare = [self._register(f"spare-{i}") for i in range(POOL)]
        self._prepare("--sync-scope")
        self.track("mosquitto")

    def api_ready(self, timeout):
        self.until(lambda: self.http("POST", self.base + "/api/v1/login", {"email": TENANT, "password": "123456"}, must=False)[1].get("code") == 200,
                   timeout, "API")

    def api(self, method, path, body=None, who="a", must=True, full=False):
        t, at = self._tok.get(who, (None, 0))
        if time.time() - at > 1200:
            t = self.http("POST", self.base + "/api/v1/login", {"email": TENANT if who == "a" else "bob@example.com", "password": "123456"})[1]["data"]["token"]
            self._tok[who] = t, time.time()
        code, out = self.http(method, self.base + path, body, {"x-token": t, "Authorization": "Bearer " + t}, must=must)
        if isinstance(out, dict) and out.get("code") not in (None, 200):  # errors also come as HTTP 200
            code = code if code >= 400 else 400
            if must:
                raise RuntimeError(f"{method} {path}: {out.get('code')} {out.get('message')}")
        out = out.get("data") if isinstance(out, dict) and "code" in out and "data" in out else out
        return (code, out) if full else out

    def ready(self):
        self.ui = {"url": self.base, "login": f"{TENANT} / 123456", "where": "Device access > Device management: click a device, then Telemetry"}

    def version(self):
        return self.http("GET", self.base + "/api/v1/sys_version", must=False)[1].get("data", {}).get("version", "")

    def _refusals(self, name, since):
        out = self.sh("docker", "logs", "--since", "20s", self.tel.containers["mosquitto"], check=False)
        return [x for x in out.splitlines() if self.REFUSED.search(x)]

    # ---------- devices ----------
    def _register(self, name, **kw):
        d = self.api("POST", "/api/v1/device", {"name": name, "device_number": f"{name}-{uuid.uuid4().hex[:6]}", **kw})
        v = json.loads(d["voucher"])
        return {"id": d["id"], "num": d["device_number"], "user": v["username"], "pw": v["password"]}

    def device(self, ctx, suffix="dev", runtime=False):
        if runtime:
            name = f"{ctx.uid}-{suffix}"
            self.devs[name] = self._register(name)
            return name, self.login(name)[2]
        return super().device(ctx, suffix, runtime=False)

    def sync_new_devices(self):
        self._prepare("--sync-scope")

    def new_device(self, ctx, name):
        if self.spare:
            d = self.spare.pop()
            self.api("PUT", "/api/v1/device", {"id": d["id"], "name": name})
            return d
        return self._register(name)  # fine for readings, but commands will not reach it

    def t_D1(self, ctx):
        super().t_D1(ctx)
        ctx.note("A new device can send readings at once, but commands only reach it after the broker's device list is refreshed, "
                 "and that restarts the broker for everyone")

    def fleet(self, ctx, n):
        keep, self.spare = self.spare, []  # load devices only send
        try:
            return super().fleet(ctx, n)
        finally:
            self.spare = keep

    def login(self, name):
        d = self.devs[name]
        return name, d["user"], d["pw"]

    def topic(self, name, kind):
        n = self.devs[name]["num"]
        return {"telemetry": "devices/telemetry", "ack": "devices/telemetry", "attributes": "devices/attributes/a1",
                "cmd": f"devices/telemetry/control/{n}", "config": f"devices/attributes/set/{n}/+"}.get(kind)

    def encode(self, name, kind, body, rid):
        t = self.topic(name, kind)
        return t and (t, {"ack": body} if kind == "ack" else body)

    def decode(self, name, topic, payload):
        return ("config" if "/attributes/set/" in topic else "cmd"), json.loads(payload)

    def board_extra(self, name):
        return {"w_ack": '{"ack":%BODY%}'}

    def _points(self, name, key, since=0):
        out, page = [], 1
        while True:
            q = urllib.parse.urlencode({"device_id": self.devs[name]["id"], "key": key, "start_time": int((since or time.time() - 86400) * 1000),
                                        "end_time": int(time.time() * 1000) + 60_000, "page": page, "page_size": 1000})
            rows = (self.api("GET", "/api/v1/telemetry/datas/history/page?" + q) or {}).get("list") or []
            out += rows
            page += 1
            if len(rows) < 1000:
                return sorted(((r["ts"], r["value"]) for r in out), key=lambda r: r[0])

    def seq_count(self, name, since):
        return len({int(v) for _, v in self._points(name, "seq", since) if str(v).lstrip("-").isdigit()})

    def history(self, name, since=0):
        rows = {}
        for key in self.reading_keys(name):
            for t, v in self._points(name, key, since):
                try:
                    rows.setdefault(t, {})[key] = float(v) if key in ("temp", "hum", "vib", "batt") else int(v)
                except (TypeError, ValueError):  # it stores rubbish as text
                    rows.setdefault(t, {})[key] = v if key != "seq" else -1
        return [{"_t": t / 1000, **r} for t, r in sorted(rows.items()) if "seq" in r]

    def get_acks(self, name):
        return [(t / 1000, json.loads(v) if isinstance(v, str) else v) for t, v in self._points(name, "ack")]

    def online(self, name):
        return self.api("GET", f"/api/v1/device/online/status/{self.devs[name]['id']}")["is_online"] == 1

    def attributes(self, name):
        rows = self.api("GET", f"/api/v1/attribute/datas/{self.devs[name]['id']}") or []
        return {r["key"]: r["value"] for r in rows}

    def command(self, name, body):
        self.api("POST", "/api/v1/telemetry/datas/pub", {"device_id": self.devs[name]["id"], "value": json.dumps(body)}, must=False)

    def configure(self, name, body):
        code, out = self.api("POST", "/api/v1/attribute/datas/pub", {"device_id": self.devs[name]["id"], "value": json.dumps(body)}, must=False, full=True)
        if code >= 400:
            self.rec.log(f"config publish was refused ({code}): {out}")

    def live(self, ctx, name, topic):
        feed = Feed(topic)
        self.api("GET", "/api/v1/board?page=1&page_size=1")
        ws = websocket.create_connection(self.base.replace("http", "ws") + "/api/v1/telemetry/datas/current/ws", timeout=10)
        ws.send(json.dumps({"device_id": self.devs[name]["id"], "token": self._tok["a"][0]}))
        ws.settimeout(None)
        ctx.clients.append(ws)

        def pump():
            try:
                while True:
                    m = json.loads(ws.recv())
                    if isinstance(m, dict) and "seq" in m:
                        feed.add({k: v for k, v in m.items() if k != "systime"})
            except Exception:
                pass  # closed at the end of the test
        threading.Thread(target=pump, daemon=True).start()
        time.sleep(1)
        return feed

    def http_ingest(self, name, body):
        raise Missing("HTTP access is an add-on, installed by a manager that needs control of Docker; left out here")

    def as_other_tenant(self, ctx, name):
        ctx.note("Tenant B (bob@example.com) was inserted directly into PostgreSQL because this release has no API account that can create a second tenant")
        i = self.devs[name]["id"]
        go = lambda *a: self.api(*a, who="b", must=False, full=True)
        code, rows = go("GET", "/api/v1/device?page=1&page_size=1000")
        return {"list A's device": (code, [d for d in (rows or {}).get("list") or [] if d["id"] == i]),
                "open A's device": go("GET", f"/api/v1/device/detail/{i}"),
                "read A's data": go("GET", f"/api/v1/telemetry/datas/current/{i}"),
                "command A's device": go("POST", "/api/v1/telemetry/datas/pub", {"device_id": i, "value": '{"led":"on"}'}),
                "delete A's device": go("DELETE", f"/api/v1/device/{i}")}

    def t_D2(self, ctx):
        raise Missing("Its API lets a gateway register sub-devices; a new device of its own has to be created by a user first")

    def t_G1(self, ctx):
        kind = lambda t: self.api("POST", "/api/v1/device_config", {"name": f"{ctx.uid}-{t}", "device_type": t, "protocol_type": "MQTT",
                                                                    "voucher_type": "BASIC"})["id"]
        gw, child = f"{ctx.uid}-gateway", f"{ctx.uid}-child"
        self.devs[gw] = self._register(gw, device_config_id=kind("2"))
        self.devs[child] = self._register(child, device_config_id=kind("3"))
        self.api("POST", "/api/v1/device/son/add", {"id": self.devs[gw]["id"], "son_id": self.devs[child]["id"]})
        self.api("PUT", "/api/v1/device", {"id": self.devs[child]["id"], "sub_device_addr": "addr1"})
        c = self.sim(ctx, gw)
        ctx.simulated = False
        c.pub("gateway/telemetry", {"sub_device_data": {"addr1": {"seq": 5, "temp": 20}}})
        seq = lambda n: [x["seq"] for x in self.history(n)]
        self.observer(ctx).wait(lambda: seq(child) == [5], 8)
        ctx.check("reading belongs to the child device", seq(child) == [5], [5], seq(child))
        ctx.check("and not to the gateway", not seq(gw), 0, len(seq(gw)))

    def t_M2(self, ctx):
        ctx.evid("retained messages on fixed topics", "ThingsPanel PUBACKs retained messages on its own topics and silently drops them")
        return super().t_M2(ctx)

    b_M2 = t_M2

    def t_V2(self, ctx):
        name = self.device(ctx)[0]
        d = self.sim(ctx, name)
        ctx.simulated = False
        d.pub(f"devices/{name}/telemetry", {"seq": 1, "temp": 25.5})
        card = [{
            "x": 0, "y": 0, "w": 6, "h": 4, "minW": 2, "minH": 2, "i": int(time.time() * 1000),
            "data": {
                "cardId": "reported-data", "type": "builtin", "title": f"E2E {ctx.uid}",
                "config": {}, "layout": {"w": 6, "h": 4, "minW": 2, "minH": 2}, "basicSettings": {},
                "dataSource": {
                    "origin": "device", "isSupportTimeRange": True, "dataTimeRange": "1h",
                    "isSupportAggregate": True, "dataAggregateRange": "1m", "systemSource": [],
                    "deviceSource": [{"deviceId": self.devs[name]["id"], "metricsId": "temp",
                                      "metricsName": "temp", "metricsType": "telemetry"}]
                }
            },
            "moved": False
        }]
        i = self.api("POST", "/api/v1/board", {"name": ctx.uid, "home_flag": "N", "config": json.dumps(card)})["id"]
        back = self.api("GET", f"/api/v1/board/{i}")
        stored = json.loads(back["config"])
        ds = stored[0]["data"]["dataSource"]["deviceSource"][0] if isinstance(stored, list) and stored else {}
        ctx.check("dashboard created with real card linked to device",
                  ds.get("deviceId") == self.devs[name]["id"] and ds.get("metricsId") == "temp",
                  {"deviceId": self.devs[name]["id"], "metricsId": "temp"}, ds)
        ctx.note("Created and read back over the API; whether the page draws it was not checked automatically")

    # ---------- rules ----------
    def _rule(self, name, definition, must=True):
        rid = str(uuid.uuid4())
        code, out = self.api("POST", "/automation-core/v1/rules", {"name": name, "definition": {"mode": "single", "scope": "device", **definition},
                                                                   "enabled": True, "request_id": rid}, must=must, full=True)
        return (out or {}).get("id") if code < 400 else [code, str(out)[:200]]

    def rule_device(self, ctx, suffix="dev", bad=False):
        name = self.device(ctx, suffix)[0]
        # the scope must sit in the condition group: at the top of the rule it is accepted, but the rule then never fires
        one = {"device_ids": [self.devs[name]["id"]]}
        cond = lambda op, key="temp": {"groups": [{"id": "g1", "trigger_scope": one, "conditions": [{
            "source": "device", "device_id": self.devs[name]["id"], "signal": "telemetry", "key": key,
                                                                               "operator": op, "value": str(self.LIMIT)}]}]}
        policy = self._rule("policy " + name, {"kind": "alarm_policy", "alarm": {"key": "hot-" + name, "level": "H", "dimension": "temp", "sources": ["event"],
                                                                                 "allowed_sources": ["automation"]}})
        rule = {"kind": "automation", "trigger": cond(">"), "recovery": cond("<="), "freshness": {"max_age": "5m", "max_gap": "5m"},
                "targets": one, "steps": [{"kind": "alarm", "device_ref": "self", "alarm_policy_id": policy}]}
        if bad:
            ctx.evid("the broken rule was answered with", self._rule("broken " + name, {**rule, "trigger": cond("nonsense")}, must=False))
        self._rule("hot " + name, rule)
        ctx.sleep(2)
        return name

    def alarms(self, name):
        rows = self.api("GET", f"/automation-core/v1/alarms?subject_id={self.devs[name]['id']}")["alarms"]
        return [a["state"] == "active" for a in rows]

    def average(self, name):
        raise Missing("Its rules compare single values and how long they last; no average over a time window")

    def t_X1(self, ctx):
        name = self.rule_device(ctx)
        got = [r["name"] for r in self.api("GET", "/automation-core/v1/rules?limit=200")["rules"]]
        ctx.check("device, alarm policy and rule created through the API", "hot " + name in got, "hot " + name, got[:4])

    def find_by_value(self, key, below):
        raise Missing("Devices can be searched by name, number, group and state, not by their latest value")
