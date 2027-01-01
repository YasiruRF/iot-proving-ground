"""Node-RED: flows deployed through its admin API."""
import json
import time

from .tool import Tool


class Target(Tool):
    name, label, licence = "nodered", "Node-RED", "Apache-2.0"
    does = "a flow builder, with no device list, storage or firmware service"
    tool = "nodered"
    covers = ("T1a", "P1", "R1", "R3", "R2b", "H2-R", "X1", "L1")
    private = ("/flows", "/nodes")

    def before_tool(self):
        self.own_login()

    def tool_ready(self):
        return self.http("GET", self.base + "/flows", must=False)[0] == 200

    def after_tool(self):
        self.ui = {"url": self.base + "/", "login": "none needed", "where": "Each test adds its own tab with a flow"}

    def flow(self, fid, label, nodes):
        """nodes: [(type, settings)], wired one after the other"""
        fid = "".join(c for c in fid if c.isalnum())
        ids = [f"{fid}n{i}" for i in range(len(nodes))]
        out = [{"id": ids[i], "type": t, "name": "", "x": 150 + 200 * i, "y": 100,
                "wires": s.pop("wires", [[ids[i + 1]]] if i + 1 < len(nodes) else []), **s,
                **({"broker": fid + "b"} if t.startswith("mqtt") else {})} for i, (t, s) in enumerate(nodes)]
        self.http("POST", self.base + "/flow", {"label": label, "nodes": out, "configs": [
            {"id": fid + "b", "type": "mqtt-broker", "name": "broker", "broker": "broker", "port": "1883", "clientid": fid,
             "autoConnect": True, "usetls": False, "protocolVersion": "4", "keepalive": "60", "cleansession": True,
             "credentials": {"user": self.tool_user, "password": self.tool_pw}}]})
        time.sleep(1.5)  # the new flow connects to the broker

    def _mqtt(self, rid, src, out, code):
        self.flow(rid, rid, [("mqtt in", {"topic": src, "qos": "1", "datatype": "json"}),
                             ("function", {"func": code, "outputs": 1}), ("mqtt out", {"topic": out, "qos": "1", "retain": "false"})])

    def add_rule(self, rid, topic, limit, out):
        self._mqtt(rid, topic, out, f"if (msg.payload.temp > {limit}) return {{payload: msg.payload}};")

    def bad_rule(self, rid):
        self._mqtt(rid, "devices/#", "never", "this is (not JavaScript")
        return "accepted; it only shows an error in the log and editor"

    def avg_rule(self, rid, topic, out):
        self._mqtt(rid, topic, out, "const now = Date.now(); const w = (context.get('w') || []).filter(x => now - x[0] < 5000);"
                                    "w.push([now, msg.payload.temp]); context.set('w', w);"
                                    "return {payload: {avg5: w.reduce((a, x) => a + x[1], 0) / w.length}};")

    def t_R2b(self, ctx):
        super().t_R2b(ctx)
        ctx.note("The window is a few lines of our own JavaScript; Node-RED has no built-in rolling average")

    def forward(self, rid, src, out):
        self._mqtt(rid, src, out, "return {payload: {dev: msg.topic, seq: msg.payload.seq, ts_ms: msg.payload.ts_ms}};")

    def http_publish(self, topic, body):
        path = "/" + topic.replace("/", "-")
        fid = "h" + "".join(c for c in topic if c.isalnum())
        self.flow(fid, path, [("http in", {"url": path, "method": "post", "wires": [[fid + "n1", fid + "n2"]]}),
                              ("mqtt out", {"topic": topic, "qos": "1", "retain": "false", "wires": []}),
                              ("http response", {"statusCode": "200", "headers": {}})])
        return self.http("POST", self.base + path, json.loads(body), must=False)[0]
