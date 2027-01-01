"""LF Edge eKuiper: SQL rules on data streams, through its REST API."""
import json

from .tool import Tool


class Target(Tool):
    name, label, licence = "ekuiper", "LF Edge eKuiper", "Apache-2.0"
    does = "a stream rule engine, with no devices, storage, dashboards or firmware service"
    tool = "ekuiper"
    covers = ("T1a", "P1", "R1", "R3", "R2b", "H2-R", "X1", "L1")
    private = ("/rules", "/streams")
    tuned = "API opened to other containers, otherwise default"

    def before_tool(self):
        self.base = f"http://127.0.0.1:{self.api_port}"
        self.own_login()

    def tool_ready(self):
        return self.http("GET", self.base + "/", must=False)[0] == 200

    def after_tool(self):
        self.mq = {"server": "tcp://broker:1883", "username": self.tool_user, "password": self.tool_pw}
        self.http("PUT", self.base + "/metadata/sources/mqtt/confKeys/e2e", self.mq)

    def stream(self, name, topic):
        self.http("POST", self.base + "/streams", {"sql": f'CREATE STREAM {name} () WITH (DATASOURCE="{topic}", FORMAT="JSON", '
                                                          'TYPE="mqtt", CONF_KEY="e2e")'})

    def rule(self, rid, sql, out):
        self.http("POST", self.base + "/rules", {"id": rid, "sql": sql, "actions": [
            {"mqtt": {**self.mq, "topic": out, "sendSingle": True, "qos": 1, "omitIfEmpty": True}}]})

    def _name(self, rid):
        return "".join(c if c.isalnum() else "_" for c in rid)

    def add_rule(self, rid, topic, limit, out):
        s = self._name("s" + rid)
        self.stream(s, topic)
        self.rule(rid, f"SELECT * FROM {s} WHERE temp > {limit}", out)

    def bad_rule(self, rid):
        return self.http("POST", self.base + "/rules", {"id": rid, "sql": "SELEC nonsense", "actions": [{"log": {}}]}, must=False)

    def avg_rule(self, rid, topic, out):
        s = self._name("s" + rid)
        self.stream(s, topic)
        self.rule(rid, f"SELECT avg(temp) AS avg5 FROM {s} GROUP BY HOPPINGWINDOW(ss, 5, 1)", out)

    def forward(self, rid, src, out):
        s = self._name("s" + rid)
        self.stream(s, src)
        self.rule(rid, f"SELECT seq, ts_ms, meta(topic) AS dev FROM {s}", out)

    def http_publish(self, topic, body):
        s = self._name("h" + topic)
        self.http("POST", self.base + "/streams", {"sql": f'CREATE STREAM {s} () WITH (DATASOURCE="/{s}", FORMAT="JSON", TYPE="httppush")'})
        self.rule("r" + s, f"SELECT * FROM {s}", topic)
        import time
        time.sleep(1)
        return self.http("POST", f"http://127.0.0.1:{self.ui_port}/{s}", json.loads(body), must=False)[0]
