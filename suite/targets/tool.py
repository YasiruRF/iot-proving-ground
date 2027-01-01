"""Companion tools. They run next to a Mosquitto broker and are tested only on what they are for;
everything else is MISSING with the reason, so a broker's result is never credited to a tool."""
import json
import secrets
import time
from types import SimpleNamespace

from ..catalog import TESTS
from ..core import Missing
from .broker import reading
from .mosquitto import Target as Mosquitto


class Tool(Mosquitto):
    covers = ()          # test ids this tool is judged on
    does = ""            # one phrase: what it is for
    tool = ""            # its compose service
    tier = "C (tool)"
    start_timeout = 240
    extra_services = ()

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.files = ["../mosquitto/compose.yml", "compose.yml"]
        for t in TESTS:
            fid = t["id"].replace("-", "_")
            if t["id"] not in self.covers:
                setattr(self, f"t_{fid}", self._not_its_job)
                setattr(self, f"b_{fid}", None)

    def _not_its_job(self, ctx):
        raise Missing(f"Outside its scope: {self.label} is {self.does}")

    def render(self):
        from .base import ROOT
        (self.runtime / "mosquitto.conf").write_text((ROOT / "targets/mosquitto/mosquitto.conf").read_text())
        init = ("mosquitto_ctrl dynsec init /mosquitto/data/dynsec.json admin \"$(cat)\" && "
                "chown -R mosquitto:mosquitto /mosquitto/data")
        self.compose("run", "--rm", "-T", "--no-deps", "--entrypoint", "sh", "broker", "-c", init, stdin=self.admin_pw)
        self.base = f"http://127.0.0.1:{self.ui_port}"
        self.render_tool()

    def render_tool(self):
        """Write config files before the tool starts."""

    def ready(self):
        self.rec.log(f"pulling and starting {self.label} (first run is slower)")
        self.before_tool()
        t0 = time.time()
        self.compose("up", "-d", self.tool, *self.extra_services)
        self.tool_cid = self.watch_more(self.tool)
        for s in self.extra_services:
            self.watch_more(s)
        self.until(self.tool_ready, self.start_timeout, self.label)
        self.rec.log(f"{self.label} ready in {time.time() - t0:.1f}s")
        self.after_tool()

    def before_tool(self):
        """The broker is up; create the tool's own login there if it needs one."""

    def tool_ready(self):
        raise NotImplementedError

    def after_tool(self):
        pass

    def watch_more(self, service):
        """Track and log a second container; the broker stays the one followed by restart()."""
        keep = self._log_proc
        cid = self.watch(service)
        self._more = getattr(self, "_more", []) + [self._log_proc]
        self._log_proc = keep
        return cid

    def own_login(self):
        """A broker login for the tool itself."""
        ctx = SimpleNamespace(rec=self.rec, clients=[], target=self)
        self.tool_user, self.tool_pw = "the-tool", secrets.token_hex(12)
        self.create(ctx, [(self.tool_user, self.tool_pw, "#")])

    # ---------- tests shared by the tools ----------
    private = ()  # API addresses that would need a login

    def t_T1a(self, ctx):
        for url in self.private:
            code, _ = self.http("GET", self.base + url, must=False)
            ctx.check(f"{url} needs a login", code in (401, 403), "401 or 403", code)
        ctx.note("Checked as installed; a login can be switched on in its settings")

    def t_X1(self, ctx):
        topic, out = self._rule(ctx)
        ctx.check("rule created through the API", True, True, True)

    def t_H2_R(self, ctx):
        topic, out = self._rule(ctx)
        self.restart_tool(ctx)
        ctx.sleep(3)
        obs = self.observer(ctx, out)
        self._fires(ctx, obs, topic, out, "after a restart")

    avg_rule = None  # avg_rule(id, topic, output topic): publish {"avg5": ...} of the last 5 seconds

    def t_R2b(self, ctx):
        topic, out, vals = f"devices/{ctx.uid}/telemetry", f"avg/{ctx.uid}", [10, 20, 30, 20, 10, 30, 14, 26]
        self.avg_rule(f"a{ctx.uid}", topic, out)
        obs = self.observer(ctx, out)
        ctx.sleep(1)
        for v in vals:
            last = time.time()
            obs.pub(topic, reading(1, temp=v))
            ctx.sleep(1)
        # the window may or may not still hold the reading sent about 5 s before the last one
        ok = [round(sum(vals[-n:]) / n, 2) for n in (5, 6)]
        after = lambda: [json.loads(m["payload"]).get("avg5") for m in obs.got(out) if m["t"] > last]
        obs.wait(after, 5)
        got = after()[:1]
        ctx.check("rolling 5 s average is right", got and got[0] is not None and round(got[0], 2) in ok, f"one of {ok}", got)

    forward = None  # forward(id, source filter, output topic): republish {"dev": topic, "seq":, "ts_ms":}

    def load_out(self, ctx):
        self.forward(f"f{ctx.uid}", f"load/{ctx.uid}/+", f"fwd/{ctx.uid}")
        ctx.sleep(1)
        return f"fwd/{ctx.uid}"

    def load_key(self, m):
        b = json.loads(m["payload"])
        return b["dev"], b["seq"]

    def board_load(self, ctx, secs):
        return None

    def restart_tool(self, ctx):
        ctx.log(f"restarting {self.label}")
        t0 = time.time()
        self.sh("docker", "restart", self.tool_cid, timeout=90)
        self.until(self.tool_ready, self.start_timeout, self.label)
        ctx.metric("restart_s", round(time.time() - t0, 1))

    def until(self, fn, timeout, what):
        end, last = time.time() + timeout, None
        while time.time() < end:
            try:
                last = fn()
                if last:
                    return last
            except Exception as e:
                last = e
            cid = getattr(self, "tool_cid", None)
            if cid and self.sh("docker", "inspect", "-f", "{{.State.Status}}", cid, check=False) == "exited":
                raise RuntimeError(f"{what} exited: {self.lines[-5:]}")
            time.sleep(0.4)
        raise RuntimeError(f"{what} not there after {timeout}s: {str(last)[:300]}")

    def version(self):
        return self.sh("docker", "inspect", "-f", "{{.Config.Image}}", self.tool_cid).split(":")[-1]

    def down(self):
        super().down()
        for p in getattr(self, "_more", []):
            p.terminate()
