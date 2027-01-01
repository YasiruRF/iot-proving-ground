"""FluxMQ, the broker inside Magistrala. MQTT 3.1.1 and 5 live on separate ports."""
from .. import coap
from .broker import Broker


class Target(Broker):
    name, label, licence = "fluxmq", "FluxMQ", "Apache-2.0"
    has_login = False

    def render(self):
        tls = '{addr: ":8883", cert_file: /cfg/server.crt, key_file: /cfg/server.key, min_version: TLS1.2}'
        (self.runtime / "fluxmq.yaml").write_text(f"""
server:
  mqtt:
    tcp: {{v3: {{addr: ":1883"}}, v5: {{addr: ":1884"}}, tls: {tls}}}
    websocket: {{v3: {{addr: ":8083", path: /mqtt}}, v5: {{addr: ":8084", path: /mqtt}}}}
  http: {{plain: {{addr: ":8080"}}}}
  coap: {{plain: {{addr: ":5683"}}}}
  health_enabled: true
  health_addr: ":8081"
storage: {{type: badger, badger_dir: /tmp/fluxmq/data, badger_sync_writes: false}}
cluster: {{enabled: false}}
log: {{level: info, format: text}}
""")
        self.port5 = self.env["E2E_V5"]

    def create(self, ctx, accounts):
        ctx.log("FluxMQ has no logins; any name and password work")

    def version(self):
        return next((x.split("version=")[1].split()[0] for x in self.lines if "version=" in x), "")

    def http_publish(self, topic, body):
        import base64
        return self.http("POST", f"http://127.0.0.1:{self.ui_port}/publish",
                         {"topic": topic, "payload": base64.b64encode(body.encode()).decode(), "qos": 1},
                         # it insists on a login here, but takes any
                         {"Authorization": "Basic " + base64.b64encode(b"any:any").decode()})[0]

    def coap_publish(self, ctx, topic, body):
        return coap.post("127.0.0.1", self.api_port, f"mqtt/publish/{topic}", ["qos=1"], body)
