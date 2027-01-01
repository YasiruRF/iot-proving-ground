"""EMQX: logins, rules, HTTP publish and the CoAP gateway all go through its REST API."""
import time

from .. import coap
from .broker import Broker


class Target(Broker):
    name, label = "emqx", "EMQX"
    licence = "BSL 1.1 since 5.9: free on a single node, a cluster needs a licence"
    AUTHN = "password_based:built_in_database"

    def api(self, method, path, body=None, must=True):
        return self.http(method, f"http://127.0.0.1:{self.ui_port}/api/v5{path}", body,
                         {"Authorization": f"Bearer {self.token}"} if self.token else {}, must=must)

    def ready(self):
        self.token = None
        end = time.time() + 60
        while True:
            try:
                self.token = self.api("POST", "/login", {"username": "admin", "password": self.admin_pw})[1]["token"]
                break
            except (OSError, RuntimeError):
                if time.time() > end:
                    raise
                time.sleep(0.5)
        self.api("POST", "/authentication", {"mechanism": "password_based", "backend": "built_in_database", "user_id_type": "username",
                                             "password_hash_algorithm": {"name": "sha256", "salt_position": "suffix"}})
        self.api("POST", "/authorization/sources", {"type": "built_in_database", "enable": True})
        self.api("DELETE", "/authorization/sources/file")  # its default rule allows everything
        self.retainer = self.api("GET", "/mqtt/retainer")[1]
        self.api("PUT", "/gateways/coap", {"enable": True, "mountpoint": "", "connection_required": False,
                                           "listeners": [{"type": "udp", "name": "default", "bind": "5683"}]})
        self.ui = {"url": f"http://localhost:{self.ui_port}", "login": f"admin / {self.admin_pw}",
                   "where": "Connections, Topics and Rules show the live data"}

    def t_M7(self, ctx):
        ctx.evid("retained-message storage setting", self.retainer.get("backend"))
        super().t_M7(ctx)
        ctx.note("EMQX keeps retained messages in memory unless backend.storage_type is set to disc")

    def version(self):
        return "EMQX " + self.api("GET", "/nodes")[1][0]["version"]

    def create(self, ctx, accounts):
        for name, pw, topic in accounts:
            self.api("POST", f"/authentication/{self.AUTHN}/users", {"user_id": name, "password": pw})
        rules = [{"username": n, "rules": [{"topic": t, "permission": "allow", "action": "all"}]} for n, _, t in accounts]
        self.api("POST", "/authorization/sources/built_in_database/rules/users", rules)

    def presence(self, cid):
        s, a = self.api("GET", f"/clients/{cid}", must=False)
        return s == 200 and a["connected"]

    def http_publish(self, topic, body):
        return self.api("POST", "/publish", {"topic": topic, "payload": body, "qos": 1})[0]

    def coap_publish(self, ctx, topic, body):
        name, pw = f"{ctx.uid}-coap", "coap-pass"
        self.create(ctx, [(name, pw, "#")])
        return coap.post("127.0.0.1", self.api_port, f"ps/{topic}", [f"c={name}", f"u={name}", f"p={pw}", "qos=1"], body)

    def add_rule(self, rid, topic, limit, out):
        self.api("POST", "/rules", {"id": rid, "enable": True,
                                    "sql": f'SELECT payload.temp as temp, payload FROM "{topic}" WHERE payload.temp > {limit}',
                                    "actions": [{"function": "republish", "args": {
                                        "topic": out, "payload": "${payload}", "qos": 1, "retain": False}}]})

    def bad_rule(self, rid):
        return self.api("POST", "/rules", {"id": rid, "sql": "SELEKT nonsense FORM", "actions": []}, must=False)
