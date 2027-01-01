"""Eclipse hawkBit: firmware rollout server. Devices talk to its DDI (HTTP) interface.

The ESP32 firmware speaks MQTT, so for the board tests this kit is the bridge between the two:
it polls hawkBit as the device, passes the order on over MQTT and reports the outcome back."""
import base64
import hashlib
import json
import secrets
import time

from ..board import VERSIONS
from .tool import Tool


class Target(Tool):
    name, label, licence = "hawkbit", "Eclipse hawkBit", "EPL-2.0"
    does = "a firmware rollout server, with no telemetry, commands or rules"
    tool = "hawkbit"
    covers = ("D1", "D2", "A1", "T1a", "T1b", "A2", "S1", "X1", "H2", "F0", "F1", "F2", "F3", "F3b", "F4", "F5", "F6")
    tuned = "file database, device-token login switched on, two tenants"

    def render_tool(self):
        if self.board:
            self.files.append("compose.lan.yml")
        self.pw_b = secrets.token_urlsafe(12)
        user = lambda pw, t: {"password": "{noop}" + pw, "roles": ["TENANT_ADMIN"], "tenant": t}
        self.env["E2E_HB_JSON"] = json.dumps({
            "hawkbit.security.user": {"admin": user(self.admin_pw, "DEFAULT"), "other": user(self.pw_b, "OTHER")},
            "spring.datasource.url": "jdbc:h2:file:/opt/hawkbit/data/hawkbit;MODE=LEGACY;DB_CLOSE_ON_EXIT=FALSE",
            "hawkbit.server.ddi.security.authentication.targettoken.enabled": True}, separators=(",", ":"))
        self.base = f"http://127.0.0.1:{self.api_port}"

    def _basic(self, who):
        u, p = {"a": ("admin", self.admin_pw), "b": ("other", self.pw_b)}[who]
        return {"Authorization": "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()}

    def api(self, method, path, body=None, who="a", full=False, must=True, headers=None):
        h = {"Accept": "application/json, application/hal+json", **(self._basic(who) if who else {}), **(headers or {})}
        r = self.http(method, self.base + "/rest/v1" + path, body, h, must=must)
        return r if full else r[1]

    def tool_ready(self):
        return self.api("GET", "/targets?limit=1", full=True, must=False)[0] == 200

    def after_tool(self):
        self.api("PUT", "/system/configs/authentication.targettoken.enabled", {"value": True})
        self.ui = {"url": self.base + "/swagger-ui/index.html", "login": f"admin / {self.admin_pw}",
                   "where": "API pages; try GET /rest/v1/rollouts and /rest/v1/targets"}

    # ---------- devices ----------
    def target(self, ctx, suffix="dev"):
        cid = f"{ctx.uid}-{suffix}"
        t = self.api("POST", "/targets", [{"controllerId": cid, "name": cid}])[0]
        return cid, t["securityToken"]

    def ddi(self, cid, token, path="", method="GET", body=None, must=True, kind="TargetToken", tenant="DEFAULT"):
        h = {"Accept": "application/hal+json, application/json"}
        if token:
            h["Authorization"] = f"{kind} {token}"
        url = path if path.startswith("http") else f"{self.base}/{tenant}/controller/v1/{cid}{path}"
        return self.http(method, url, body, h, must=must)

    def order(self, cid, token):
        """The firmware order waiting for a device: (action id, artifact) or None"""
        link = self.ddi(cid, token)[1].get("_links", {}).get("deploymentBase")
        if not link:
            return None
        d = self.ddi(cid, token, link["href"])[1]
        return d["id"], d["deployment"]["chunks"][0]["artifacts"][0]

    def report(self, cid, token, action, good, text=""):
        self.ddi(cid, token, f"/deploymentBase/{action}/feedback", "POST", {
            "status": {"execution": "closed", "result": {"finished": "success" if good else "failure"}, "details": [text]}})

    def package(self, name, version, data):
        """Upload an image; returns the distribution set id."""
        m = self.api("POST", "/softwaremodules", [{"name": name, "version": version, "type": "os"}])[0]["id"]
        edge = secrets.token_hex(12)
        body = (f"--{edge}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"fw.bin\"\r\n"
                "Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{edge}--\r\n".encode()
        self.api("POST", f"/softwaremodules/{m}/artifacts", body, headers={"Content-Type": f"multipart/form-data; boundary={edge}"})
        return self.api("POST", "/distributionsets", [{"name": name, "version": version, "type": "os", "modules": [{"id": m}]}])[0]["id"]

    def t_D1(self, ctx):
        (a, ta), (b, tb) = self.target(ctx), self.target(ctx, "two")
        ctx.check("credentials are unique", ta != tb, True, ta != tb)
        ctx.check("device can log in with its token", self.ddi(a, ta)[0] == 200, 200, 200)
        code = self.ddi(a, tb, must=False)[0]
        ctx.check("another device's token is refused", code == 401, 401, code)

    def t_D2(self, ctx):
        key = secrets.token_hex(16)
        self.api("PUT", "/system/configs/authentication.gatewaytoken.key", {"value": key})
        self.api("PUT", "/system/configs/authentication.gatewaytoken.enabled", {"value": True})
        cid = f"{ctx.uid}-self"
        code = self.ddi(cid, key, must=False, kind="GatewayToken")[0]
        ctx.check("unknown device is accepted with the shared gateway token", code == 200, 200, code)
        code = self.api("GET", f"/targets/{cid}", full=True, must=False)[0]
        ctx.check("and was registered by itself", code == 200, 200, code)
        self.api("PUT", "/system/configs/authentication.gatewaytoken.enabled", {"value": False})

    def t_A1(self, ctx):
        cid, tok = self.target(ctx)
        ctx.simulated, n = True, len(self.lines)
        code = self.ddi(cid, "wrong", must=False)[0]
        ctx.check("wrong token is refused", code == 401, 401, code)
        hit = self.refusal_logged(cid, n)
        ctx.check("refusal is in the server log", bool(hit), "log line about it", hit[:2])
        ctx.check("right token still works", self.ddi(cid, tok)[0] == 200, 200, 200)

    b_A1 = None

    def _refusals(self, name, since):
        return [x for x in self.lines[since:] if name in x or self.REFUSED.search(x)]

    def t_T1a(self, ctx):
        cid, _ = self.target(ctx)
        for what, code in (("management API", self.api("GET", "/targets", who=None, full=True, must=False)[0]),
                           ("device API", self.ddi(cid, None, must=False)[0])):
            ctx.check(f"{what} needs a login", code == 401, 401, code)

    def t_T1b(self, ctx):
        cid, tok = self.target(ctx)
        go = lambda *a: self.api(*a, who="b", full=True, must=False)[0]
        for what, code in (("read", go("GET", f"/targets/{cid}")), ("change", go("PUT", f"/targets/{cid}", {"name": "stolen"})),
                           ("delete", go("DELETE", f"/targets/{cid}"))):
            ctx.check(f"tenant B cannot {what} A's device", code in (403, 404), "403 or 404", code)
        got = self.api("GET", "/targets", who="b")["total"]
        ctx.check("tenant B sees none of A's devices", got == 0, 0, got)
        ctx.check("A's device is unchanged", self.api("GET", f"/targets/{cid}")["name"] == cid, cid, True)

    def t_A2(self, ctx):
        cid, tok = self.target(ctx)
        ctx.simulated = True
        attrs = {"fw_version": "1.0.0-sim", "chip": "simulated"}
        self.ddi(cid, tok, "/configData", "PUT", {"data": attrs, "mode": "merge"})
        got = self.api("GET", f"/targets/{cid}/attributes")
        ctx.check("reported metadata is readable on the device", {k: got.get(k) for k in attrs} == attrs, attrs, got)

    b_A2 = None

    def t_S1(self, ctx):
        for i, v in enumerate(("1.0", "2.0", "1.0")):
            cid, tok = self.target(ctx, f"q{i}")
            self.ddi(cid, tok, "/configData", "PUT", {"data": {"fw": f"{ctx.uid}-{v}"}, "mode": "merge"})
        got = sorted(t["controllerId"] for t in self.api("GET", f"/targets?q=attribute.fw=={ctx.uid}-1.0")["content"])
        want = [f"{ctx.uid}-q0", f"{ctx.uid}-q2"]
        ctx.check("search by reported value returns exactly the 2 matching devices", got == want, want, got)
        ctx.note("hawkBit stores attributes such as the version, not sensor readings")

    def t_X1(self, ctx):
        ds = self.package(f"x-{ctx.uid}", "1", b"x" * 1000)
        f = self.api("POST", "/targetfilters", {"name": f"f-{ctx.uid}", "query": "controllerId==nothing*"})
        ctx.check("image, distribution set and device filter created over the API", bool(ds and f["id"]), True, [ds, f["id"]])

    def t_H2(self, ctx):
        cid, tok = self.target(ctx)
        ds = self.package(f"r-{ctx.uid}", "1", b"y" * 1000)
        self.api("POST", f"/distributionsets/{ds}/assignedTargets", [{"id": cid, "type": "forced"}])
        ctx.simulated = True
        self.restart_tool(ctx)
        ctx.check("device can log in again", self.ddi(cid, tok)[0] == 200, 200, 200)
        ctx.check("its waiting update survived", self.order(cid, tok) is not None, "an order", self.order(cid, tok) is not None)

    b_H2 = None

    # ---------- firmware ----------
    def t_F0(self, ctx):
        cid, tok = self.target(ctx)
        data = secrets.token_bytes(200_000)
        ds = self.package(f"fw-{ctx.uid}", "9.9.9", data)
        self.api("POST", f"/distributionsets/{ds}/assignedTargets", [{"id": cid, "type": "forced"}])
        action, art = self.order(cid, tok)
        sha = hashlib.sha256(data).hexdigest()
        ctx.check("order carries the right checksum", art["hashes"]["sha256"] == sha, sha[:16], art["hashes"]["sha256"][:16])
        got = self._download(art, tok)
        ctx.check("download is the uploaded file", got == data, len(data), len(got))
        self.report(cid, tok, action, True)
        st = self.api("GET", f"/targets/{cid}")["updateStatus"]
        ctx.check("server knows the device is up to date", st == "in_sync", "in_sync", st)
        ctx.evid("service", {"licence": self.licence, "management": "REST /rest/v1", "device side": "DDI over HTTP, or DMF over AMQP",
                             "checksum": "SHA256, SHA1, MD5"})

    def _download(self, art, tok):
        import urllib.request
        link = (art["_links"].get("download-http") or art["_links"].get("download"))["href"]
        return urllib.request.urlopen(urllib.request.Request(link, headers={"Authorization": f"TargetToken {tok}"}), timeout=60).read()

    def _wave(self, ctx, groups=5, n=10):
        devs = {}
        for i in range(n):
            cid, tok = self.target(ctx, f"r{i:02}")
            devs[cid] = tok
        ds = self.package(f"roll-{ctx.uid}", "2.0", b"z" * 5000)
        r = self.api("POST", "/rollouts", {
            "name": f"roll-{ctx.uid}", "distributionSetId": ds, "targetFilterQuery": f"controllerId=={ctx.uid}-r*",
            "amountGroups": groups, "successCondition": {"condition": "THRESHOLD", "expression": "100"},
            "errorCondition": {"condition": "THRESHOLD", "expression": "40"}, "errorAction": {"action": "PAUSE", "expression": ""}})["id"]
        self.until(lambda: self._state(r) == "ready", 40, "rollout ready")
        self.api("POST", f"/rollouts/{r}/start")
        self.until(lambda: self._state(r) == "running", 40, "rollout running")
        return r, devs

    def _state(self, r):
        return self.api("GET", f"/rollouts/{r}")["status"]

    def _offered(self, devs, done):
        """{device: action} for devices that have an order now"""
        out = {}
        for cid, tok in devs.items():
            if cid not in done:
                o = self.order(cid, tok)
                if o:
                    out[cid] = o[0]
        return out

    def t_F4(self, ctx):
        r, devs = self._wave(ctx)
        ctx.simulated, waves, done = True, [], set()
        while len(done) < len(devs):
            self.until(lambda: self._offered(devs, done), 45, "next wave")
            ctx.sleep(2)  # the orders of one wave are handed out one by one
            now = self._offered(devs, done)
            waves.append(len(now))
            for cid, a in now.items():
                self.report(cid, devs[cid], a, True)
                done.add(cid)
        ctx.check("10 devices updated in 5 waves of 2", waves == [2] * 5, [2] * 5, waves)
        self.until(lambda: self._state(r) == "finished", 40, "rollout finished")
        ctx.check("rollout is finished", self._state(r) == "finished", "finished", self._state(r))

    def t_F5(self, ctx):
        r, devs = self._wave(ctx)
        ctx.simulated = True
        first = self.until(lambda: self._offered(devs, set()), 45, "first wave")
        for cid, a in first.items():
            self.report(cid, devs[cid], a, False, "simulated failure")
        self.until(lambda: self._state(r) == "paused", 45, "rollout paused")
        ctx.check("rollout stopped by itself", self._state(r) == "paused", "paused", self._state(r))
        ctx.sleep(5)
        more = self._offered(devs, set(first))
        ctx.check("the other 8 devices got no update", not more, 0, len(more))

    def t_F6(self, ctx):
        r, devs = self._wave(ctx)
        ctx.simulated = True
        first = self.until(lambda: self._offered(devs, set()), 45, "first wave")
        ctx.log("the first wave took the update and now stays silent")
        ctx.sleep(40)
        more = self._offered(devs, set(first))
        ctx.check("no further wave starts while the first is silent", not more, 0, len(more))
        state = self._state(r)
        ctx.evid("state of the rollout after 40 s of silence", state)
        ctx.check("rollout auto-stopped (paused) on silent devices", state == "paused", "paused", state)
        ctx.note("It waits rather than stops: nothing marks the silent devices or raises an alarm, somebody has to look")

    # ---------- the real board, through the bridge ----------
    def _ota(self, ctx, image, obs, name, url=None, wait=150):
        ctx.metric("ota_method", "hawkBit DDI HTTP download triggered via MQTT bridge")
        img, cid = self.board.images[image], name
        if not hasattr(self, "_hb"):
            self._hb, self._ds = {}, {}
        if cid not in self._hb:
            self._hb[cid] = self.api("POST", "/targets", [{"controllerId": cid, "name": cid}])[0]["securityToken"]
        if image not in self._ds:
            self._ds[image] = self.package("esp32", VERSIONS[image], img["data"])
        self.api("POST", f"/distributionsets/{self._ds[image]}/assignedTargets", [{"id": cid, "type": "forced"}])
        self._act, art = self.order(cid, self._hb[cid])
        ctx.check("hawkBit advertises matching sha256", art["hashes"]["sha256"] == img["sha256"], img["sha256"][:16],
                  art["hashes"]["sha256"][:16])
        link = (art["_links"].get("download-http") or art["_links"].get("download"))["href"]
        direct_url = link.replace("http://127.0.0.1:", f"http://{self.board.ip}:").replace("http://localhost:", f"http://{self.board.ip}:")
        return super()._ota(ctx, image, obs, name, wait=wait, full_url=direct_url, auth=f"TargetToken {self._hb[cid]}")

    def _outcome(self, ctx, good):
        cid, tok = next(reversed(self._hb.items()))
        self.report(cid, tok, self._act, good, "reported by the board" if good else "board rolled back")
        st = self.api("GET", f"/targets/{cid}")["updateStatus"]
        want = "in_sync" if good else "error"
        ctx.check("hawkBit shows the outcome", st == want, want, st)

    def b_F1(self, ctx):
        super().b_F1(ctx)
        self._outcome(ctx, True)

    def _rollback(self, ctx, image, health=30):
        mark = super()._rollback(ctx, image, health)
        if mark is not None:
            self._outcome(ctx, False)
        return mark
