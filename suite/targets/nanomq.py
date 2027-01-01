"""NanoMQ with its default tuning (see nanomq_tuned for the other run the plan asks for)."""
import base64
import json

from .broker import Broker


class Target(Broker):
    name, label, licence = "nanomq", "NanoMQ", "MIT"
    account_api = False
    MQTT = """
    property_size = 32
    max_topic_alias = 1024
    max_packet_size = 256MB
    max_mqueue_len = 2048
    retry_interval = 10s
    keepalive_multiplier = 1.25
    max_inflight_window = 2048
    max_awaiting_rel = 10s
    await_rel_timeout = 10s"""
    EXTRA = ""

    def render(self):
        self.make_pool()
        users = [f'"{n}": "{p}"' for v in self._pool.values() for n, p in v]
        (self.runtime / "pwd.conf").write_text("\n".join(users) + "\n")
        # no "action": NanoMQ silently ignores a rule that says "action": "all"
        rules = [{"permit": "allow", "username": n, "topics": ["#", "$share/#"]} for n, _ in self._pool["o"]]
        rules += [{"permit": "allow", "clientid": "http-test", "topics": ["t/#"]},  # its own HTTP publish API
                  {"permit": "allow", "topics": ["devices/${username}/#", "load/+/${username}"]},
                  {"permit": "deny", "topics": ["#"]}]
        (self.runtime / "acl.conf").write_text("rules = [\n" + "\n".join(json.dumps(r) for r in rules) + "\n]\n")
        (self.runtime / "nanomq.conf").write_text(f"""
mqtt {{{self.MQTT}
}}
listeners.tcp {{ bind = "0.0.0.0:1883" }}
listeners.ssl {{ bind = "0.0.0.0:8883", keyfile = "/cfg/server.key", certfile = "/cfg/server.crt", cacertfile = "/cfg/ca.crt",
  verify_peer = false, fail_if_no_peer_cert = false }}
listeners.ws {{ bind = "0.0.0.0:8083/mqtt" }}
http_server {{ port = 8081, limit_conn = 32, username = admin, password = "{self.admin_pw}", auth_type = basic }}
log {{ to = [console], level = info }}
{self.EXTRA}
auth {{ allow_anonymous = false, no_match = deny, deny_action = ignore
  password = {{include "/cfg/pwd.conf"}}
  acl = {{include "/cfg/acl.conf"}} }}
""")

    def api(self, method, path, body=None, must=True):
        auth = base64.b64encode(f"admin:{self.admin_pw}".encode()).decode()
        return self.http(method, f"http://127.0.0.1:{self.api_port}/api/v4{path}", body, {"Authorization": f"Basic {auth}"}, must=must)

    def t_M3(self, ctx):
        super().t_M3(ctx)
        if "256MB" in self.MQTT:
            ctx.note("With NanoMQ's default 256 MB packet limit, Python's paho client cannot connect over MQTT 5: "
                     "it wrongly rejects that value. The test kit works around it; your own paho services would not")

    def version(self):
        a = self.api("GET", "/brokers", must=False)[1]
        return "NanoMQ " + str((a.get("data") or [{}])[0].get("version", "")) if isinstance(a, dict) else ""

    def presence(self, cid):
        a = self.api("GET", f"/clients/{cid}", must=False)[1]
        d = a.get("data") if isinstance(a, dict) else None
        return bool(d) and d[0].get("conn_state") in ("connected", None)

    def http_publish(self, topic, body):
        return self.api("POST", "/mqtt/publish", {"topic": topic, "payload": body, "qos": 1, "retain": False, "clientid": "http-test"})[1]
