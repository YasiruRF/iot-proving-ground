"""IoT DC3: a data-collection platform. Its MQTT driver listens on a broker; every message carries one value of one numbered point."""
import json
import time

from ..core import Missing
from .broker import reading
from .tool import Tool

DATA = "dc3/default/dc3-driver-mqtt/data"
PW = "dc3dc3dc3"


class Target(Tool):
    name, label, licence = "iotdc3", "IoT DC3", "AGPL-3.0"
    does = "a data-collection platform without device logins, twins, OTA or dashboards of its own making"
    tier = "B (platform)"
    tool = "the-tool"
    extra_services = ("gateway", "single", "driver", "postgres", "rabbitmq")
    covers = ("D1", "T1a", "T1b", "H1", "H2", "M1", "V3", "VAL1", "B2", "B3", "C1", "R1", "R2a", "R2b", "R3", "H2-R", "X1", "A2")
    private = ("/api/v3/auth/tenant/list", "/api/v3/data/point_value/list", "/api/v3/manager/device/list")
    tuned = "single-centre installation; its MQTT driver reads from the Mosquitto broker beside it"
    start_timeout = 300
    LIMIT = 40

    def before_tool(self):
        self.own_login()
        self.env.update(E2E_TOOL_USER=self.tool_user, E2E_TOOL_PW=self.tool_pw)
        self.hd, self.devs = {}, {}

    def _login(self, name, tenant, pw):
        post = lambda what, **b: self.http("POST", f"{self.base}/api/v3/auth/token/{what}", {"name": name, "tenant": tenant, **b}, must=False)
        salt = post("salt")[1]
        code, r = post("generate", salt=salt.get("salt") if isinstance(salt, dict) else "", password=pw)
        if code != 200:
            raise RuntimeError(f"login of {name} refused: {code} {str(r)[:200]}")
        return {"X-Auth-Tenant": tenant, "X-Auth-Login": name, "X-Auth-Token": r["token"], "Cookie": "dc3-token=" + r["token"]}

    def api(self, method, path, body=None, who="a", must=True, full=False):
        r = self.http(method, self.base + "/api/v3" + path, body, self.hd[who], must=must)
        return r if full else r[1]

    def _add(self, what, **body):
        return self.api("POST", f"/{what}/add", {"enableFlag": "ENABLE", **body})

    def tool_ready(self):
        self.hd["a"] = self._login("dc3", "default", PW)
        rows = self.api("POST", "/manager/point_attribute/list", {})["items"]
        self.pattr = {a["attributeCode"]: a for a in rows}
        self.cattr = {a["attributeCode"]: a["id"] for a in self.api("POST", "/manager/command_attribute/list", {})["items"]}
        return "commandTopic" in self.pattr and len(self.cattr) >= 3

    def sql(self, q):
        return self.compose("exec", "-T", "postgres", "psql", "-U", "dc3", "-d", "dc3", "-qAt", "-c", q)

    def after_tool(self):
        self.driver = self.pattr["commandTopic"]["driverId"]
        self.main = self._profile("main")
        # A second tenant. Its API can only add people to the caller's own tenant, so the last step is done in the database.
        t = self._add("auth/tenant", tenantName="tenantb", tenantCode="tenantb")["id"]
        p = self._add("auth/user_profile", userName="bob", nickName="bob", email="b@example.com", phone="13100000000")["principalId"]
        self._add("auth/local_credential", principalId=p, loginName="bob", credentialType="PASSWORD", password="Passw0rd-e2e-1", passwordAlgorithm="BCRYPT")
        rest = "remark,creator_id,creator_name,create_time,operator_id,operator_name,operate_time,deleted"
        self.sql(f"update dc3_auth.dc3_tenant_membership set tenant_id={t} where principal_id={p};"
                 f"insert into dc3_auth.dc3_role select 2,parent_role_id,role_name,role_code,role_ext,enable_flag,{t},{rest} from dc3_auth.dc3_role where id=1;"
                 f"insert into dc3_auth.dc3_role_resource_bind select id+1000,2,resource_id,{rest} from dc3_auth.dc3_role_resource_bind where role_id=1;"
                 f"insert into dc3_auth.dc3_role_principal_bind select id+1000,{t},2,{p},principal_type,{rest} from dc3_auth.dc3_role_principal_bind where role_id=1 limit 1")
        self.http("POST", self.base + "/api/v3/auth/token/change_password", {"name": "bob", "tenant": "tenantb", "password": "Passw0rd-e2e-1",
                                                                              "newPassword": "Passw0rd-e2e-2"})
        self.hd["b"] = self._login("bob", "tenantb", "Passw0rd-e2e-2")
        self.ui = {"url": self.base, "login": f"tenant default, user dc3 / {PW}", "where": "Device > open one > Point values; Alarm shows the rules"}

    # ---------- helpers ----------
    def _profile(self, name):
        p = self._add("manager/profile", profileName=name, profileShareFlag="TENANT", profileTypeFlag="USER")["id"]
        pt = lambda n, t: self._add("manager/point", pointName=f"{name}-{n}", pointTypeFlag=t, rwFlag="READ_ONLY", baseValue=0, multiple=1,
                                    valueDecimal=4, unit="", profileId=p)["id"]
        c = self._add("manager/command", commandName=f"{name}-cmd", commandTypeFlag="CUSTOM", callTypeFlag="SYNC", timeout=5000, profileId=p)["id"]
        self._add("manager/command_param", paramName="body", paramCode="body", paramDirectionFlag="INPUT", paramTypeFlag="STRING", requiredFlag=True, commandId=c)
        return {"id": p, "reading": pt("reading", "STRING"), "temp": pt("temp", "DOUBLE"), "cmd": c}

    def dev(self, ctx, suffix="dev", profile=None):
        name, p = f"{ctx.uid}-{suffix}", profile or self.main
        i = self._add("manager/device", deviceName=name, driverId=self.driver, profileId=p["id"])["id"]
        for k, v in (("commandTopic", f"devices/{name}/cmd"), ("commandQos", "1"), ("payloadTemplate", "${body}")):
            self._add("manager/command_attribute_config", attributeId=self.cattr[k], configValue=v, deviceId=i, commandId=p["cmd"])
        self.devs[name] = {**p, "id": i}
        ctx.simulated = True
        t0 = time.time()  # the driver takes on new devices in rounds; until then readings are dropped and commands refused
        if not self.wait_for(lambda: self.sql(f"select 1 from dc3_manager.dc3_device_lease where device_id={i}"), 60):
            raise RuntimeError("DC3's driver did not take on the new device within 60 s")
        ctx.metric("usable_after_s", round(time.time() - t0, 1))
        ctx.sleep(1)
        return name

    def send(self, obs, name, body, **kw):
        """One reading: the whole of it as text, and its temperature as a number for the rules."""
        d = self.devs[name]
        out = lambda point, v, **x: obs.pub(DATA, {"deviceId": int(d["id"]), "pointId": int(d[point]), "rawValue": v, "calValue": v, **x}, **kw)
        out("reading", json.dumps(body))
        if "temp" in body:
            out("temp", str(body["temp"]), numValue=body["temp"])

    def rows(self, name, point="reading", who="a"):
        out, cur = [], None
        while True:
            r = self.api("POST", "/data/point_value/list", {"deviceId": self.devs[name]["id"], "pointId": self.devs[name][point], "limit": 200,
                                                            **({"cursor": cur} if cur else {})}, who=who)
            out += r["items"]
            cur = r.get("nextCursor")
            if not cur or not r.get("hasNext"):
                return [json.loads(x["rawValue"]) for x in reversed(out)]

    def stored(self, ctx, name, got, total):
        """If its history leaves readings out, look whether they are in the database."""
        miss = sorted(set(range(1, total + 1)) - set(got))
        if miss:
            d = self.devs[name]
            n = self.sql(f"select count(distinct raw_value) from dc3_history.dc3_point_value where device_id={d['id']} and point_id={d['reading']}")
            ctx.evid("readings missing from the history page", miss[:20])
            ctx.evid("readings in the database", f"{n} of {total}. Its table keeps one reading per device, point and arrival time; the rest is dropped")

    def seqs(self, name):
        return [r["seq"] for r in self.rows(name)]

    def wait_for(self, fn, timeout=10):
        end = time.time() + timeout
        while not (r := fn()) and time.time() < end:
            time.sleep(0.3)
        return r

    # ---------- tests ----------
    def t_D1(self, ctx):
        name = self.dev(ctx)
        d = self.api("GET", f"/manager/device/get_by_id?id={self.devs[name]['id']}")
        ctx.check("device created through the API", d.get("deviceName") == name, name, d.get("deviceName"))
        ctx.note("A new device is not usable at once: see usable_after_s. Readings sent earlier are lost without an error")
        ctx.note("DC3 holds the device's description only; the login belongs to the broker in front of it")

    def t_T1b(self, ctx):
        ctx.note("Tenant B (bob) was assigned to tenantb directly in PostgreSQL because IoT DC3's API cannot add users to another tenant")
        name = self.dev(ctx)
        i, obs = self.devs[name]["id"], self.observer(ctx, None)
        self.send(obs, name, reading(1))
        self.wait_for(lambda: self.seqs(name))
        ctx.simulated = False
        own = self.api("POST", "/data/point_value/list", {}, who="b", full=True, must=False)
        ctx.check("user B may use the same page for its own tenant", own[0] == 200, 200, own[0])
        go = lambda *a: self.api(*a, who="b", full=True, must=False)
        for what, (code, r) in (("open", go("GET", f"/manager/device/get_by_id?id={i}")),
                                ("read", go("POST", "/data/point_value/list", {"deviceId": i})),
                                ("command", go("POST", "/data/command_history/call", {"deviceId": i, "commandId": self.devs[name]["cmd"], "paramValues": {"body": "x"}})),
                                ("delete", go("DELETE", f"/manager/device/delete?id={i}"))):
            leak = r.get("items", r) if isinstance(r, dict) else r
            ctx.check(f"tenant B cannot {what} A's device", code >= 400 or not leak, "refused", [code, str(leak)[:150]])
        ctx.check("A's data is unchanged", self.seqs(name) == [1], [1], self.seqs(name))

    def t_H1(self, ctx):
        raise Missing("Its online state follows the driver's own broker connection: a device that never sent anything is shown online")

    def t_A2(self, ctx):
        raise Missing("A device cannot report facts about itself; its description is typed in by a user")

    def t_M1(self, ctx):
        name = self.dev(ctx)
        obs = self.observer(ctx, None)
        for i in range(1, 101):
            self.send(obs, name, {"seq": i})
        self.wait_for(lambda: len(self.seqs(name)) >= 100, 15)
        got = self.seqs(name)
        self.stored(ctx, name, got, 100)
        ctx.check("all 100 readings are stored", sorted(set(got)) == list(range(1, 101)), 100, len(set(got)))

    def t_V3(self, ctx):
        name = self.dev(ctx)
        obs = self.observer(ctx, None)
        for i in range(1, 301):
            self.send(obs, name, {"seq": i}, wait=i == 300)
        self.wait_for(lambda: len(self.seqs(name)) >= 300, 20)
        got = self.seqs(name)
        self.stored(ctx, name, got, 300)
        ctx.check("history holds exactly the 300 readings sent", sorted(got) == list(range(1, 301)), "1..300", f"{len(got)} rows")
        ctx.evid("in the order they were sent", got == sorted(got))
        ctx.note("DC3 stamps readings when they arrive; a device's own time is thrown away, so buffered readings get the wrong time")

    def t_B2(self, ctx):
        name = self.dev(ctx)
        obs, t0 = self.observer(ctx, None), time.time()
        for i in range(1, 501):
            self.send(obs, name, {"seq": i}, wait=i % 50 == 0)
        ctx.metric("burst_msg_per_s", round(500 / (time.time() - t0)))
        self.wait_for(lambda: len(self.seqs(name)) >= 500, 20)
        self.stored(ctx, name, self.seqs(name), 500)
        ctx.metric("stored", len(set(self.seqs(name))))
        ctx.check("all 500 stored", len(set(self.seqs(name))) == 500, 500, len(set(self.seqs(name))))

    def t_B3(self, ctx):
        raise Missing("IoT DC3 ignores device timestamps and stamps readings on arrival; see B2")

    def t_VAL1(self, ctx):
        name = self.dev(ctx)
        obs, d = self.observer(ctx, None), self.devs[name]
        for p in ('{"deviceId": 1, "pointId": ', "not json", b"\xff\xfe\x00\x01", "x" * 20_000,
                  {"deviceId": int(d["id"]), "pointId": int(d["temp"]), "rawValue": "a\u0000b", "calValue": "hot", "numValue": 1}):
            obs.pub(DATA, p)
        self.send(obs, name, reading(42))
        ok = self.wait_for(lambda: self.seqs(name) == [42])
        ctx.check("a good reading still gets stored after 5 bad ones", ok, [42], self.seqs(name))

    def t_H2(self, ctx):
        name = self.dev(ctx)
        obs = self.observer(ctx, None)
        self.send(obs, name, reading(1))
        self.wait_for(lambda: self.seqs(name) == [1])
        self._restart(ctx)
        ctx.check("reading survived the restart", self.wait_for(lambda: self.seqs(name) == [1]), [1], self.seqs(name))
        for i in range(2, 62):  # its MQTT connection comes back a little later
            self.send(obs, name, reading(i))
            ctx.sleep(1)
            if len(self.seqs(name)) > 1:
                break
        ctx.check("readings flow again within a minute", len(self.seqs(name)) > 1, "> 1", self.seqs(name))

    def _restart(self, ctx):
        ctx.log("restarting DC3's centre, gateway and driver")
        t0 = time.time()
        self.sh("docker", "restart", *[self.tel.containers[s] for s in ("single", "gateway", "driver")], timeout=120)

        def up():
            self.hd["a"] = self._login("dc3", "default", PW)
            return self.api("POST", "/data/point_value/list", {}, full=True, must=False)[0] == 200
        self.until(up, self.start_timeout, self.label)
        ctx.metric("back_after_s", round(time.time() - t0, 1))

    def call(self, name, body):
        d = self.devs[name]
        return self.api("POST", "/data/command_history/call", {"deviceId": d["id"], "commandId": d["cmd"], "paramValues": {"body": json.dumps(body)}})

    def t_C1(self, ctx):
        name = self.dev(ctx)
        obs = self.observer(ctx, f"devices/{name}/cmd")
        self.call(name, {"id": ctx.uid, "led": "on"})
        obs.wait(lambda: obs.msgs, 10)
        got = [json.loads(m["payload"]) for m in obs.got()]
        ctx.check("command reaches the device's topic once", got == [{"id": ctx.uid, "led": "on"}], "1 command", got)
        ctx.evid("its other command route, 'point write', is refused by this driver because of an empty driver setting", "known fault in 2026.10")

    # ---------- rules ----------
    def rule(self, ctx, name, window=None, bad=False, **cond):
        body = {"condition": {"field": "numValue", "operator": "nonsense" if bad else ">", "threshold": self.LIMIT, **cond}, "window": window or {"mode": "LAST"},
                "recovery": {"enabled": True, "operator": "<", "threshold": self.LIMIT}, "severity": "P1", "eventType": "HOT"}
        r = self.api("POST", "/data/rule/add", {"alarmTargetTypeFlag": "POINT", "ruleName": ("broken " if bad else "hot ") + ctx.uid, "enableFlag": "ENABLE",
                                                "entityId": self.devs[name]["temp"], "ruleExt": {"type": "rule", "version": 1, "content": body}},
                     must=not bad, full=True)
        return r if bad else r[1]["id"]

    def rule_dev(self, ctx):
        return self.dev(ctx, profile=self._profile(ctx.uid))  # rules watch a profile's point, so each test gets its own

    def state(self, rule):
        rows = self.api("POST", "/data/rule/state/list", {"ruleId": rule})["items"]
        return [s["entityStateFlag"] for s in rows if s["ruleId"] == rule and s["entityStateFlag"] in ("FIRING", "RECOVERED")]

    def _alarm(self, ctx, name, rule, what=""):
        obs = self.observer(ctx, None)
        self.send(obs, name, reading(1, temp=20))
        ctx.sleep(2)
        ctx.check(f"no alarm at 20 °C{what}", self.state(rule) == [], [], self.state(rule))
        t0 = time.time()
        self.send(obs, name, reading(2, temp=99))
        ok = self.wait_for(lambda: self.state(rule) == ["FIRING"])
        ctx.check(f"one alarm at 99 °C{what}", ok, ["FIRING"], self.state(rule))
        ctx.metric("alarm_after_s", round(time.time() - t0, 2))
        return obs

    def t_R1(self, ctx):
        name = self.rule_dev(ctx)
        self._alarm(ctx, name, self.rule(ctx, name))

    def t_R2a(self, ctx):
        name = self.rule_dev(ctx)
        r = self.rule(ctx, name)
        obs = self._alarm(ctx, name, r)
        self.send(obs, name, reading(3, temp=20))
        ok = self.wait_for(lambda: self.state(r) == ["RECOVERED"])
        ctx.check("alarm clears on recovery", ok, ["RECOVERED"], self.state(r))

    def t_R3(self, ctx):
        name = self.rule_dev(ctx)
        ctx.evid("the broken rule was answered with", [str(x)[:200] for x in self.rule(ctx, name, bad=True)])
        self._alarm(ctx, name, self.rule(ctx, name), " next to a broken rule")

    def t_H2_R(self, ctx):
        name = self.rule_dev(ctx)
        r = self.rule(ctx, name)
        self._restart(ctx)
        ctx.sleep(15)  # until its driver is back on the broker
        self._alarm(ctx, name, r, " after a restart")

    def t_R2b(self, ctx):
        name = self.rule_dev(ctx)
        r, obs = self.rule(ctx, name, window={"mode": "AVG", "duration": "PT5S", "minSamples": 3}), self.observer(ctx, None)
        for v in (10, 20, 30, 20, 70):  # averages 30 over five readings and 35 over the last four
            self.send(obs, name, reading(1, temp=v))
            ctx.sleep(1)
        ctx.sleep(1)
        ctx.check("one spike does not lift the 5 s average over the limit", self.state(r) == [], [], self.state(r))
        for _ in range(6):
            self.send(obs, name, reading(1, temp=70))
            ctx.sleep(1)
        ok = self.wait_for(lambda: self.state(r) == ["FIRING"], 5)
        ctx.check("a lasting rise does", ok, ["FIRING"], self.state(r))
        ctx.note("DC3 uses the average only inside a rule and does not show its value")

    def t_X1(self, ctx):
        name = self.rule_dev(ctx)
        r = self.rule(ctx, name)
        got = self.api("GET", f"/data/rule/get_by_id?id={r}")
        ctx.check("profile, points, device and rule created through the API", got.get("ruleName") == "hot " + ctx.uid, "hot " + ctx.uid, got.get("ruleName"))


for _t in ("H2", "M1", "VAL1", "C1", "B2"):
    setattr(Target, f"b_{_t}", None)  # its data format is not one the board can produce
