"""Mosquitto: the control target. Logins go through its dynamic-security API."""
import json
import secrets

from ..mqttc import Client
from .broker import Broker

CTRL = "$CONTROL/dynamic-security/v1"


class Target(Broker):
    name, label, licence = "mosquitto", "Mosquitto", "EPL-2.0 / EDL-1.0"

    def render(self):
        (self.runtime / "mosquitto.conf").write_text((self.dir / "mosquitto.conf").read_text())
        init = ("mosquitto_ctrl dynsec init /mosquitto/data/dynsec.json admin \"$(cat)\" && "
                "chown -R mosquitto:mosquitto /mosquitto/data")
        self.compose("run", "--rm", "-T", "--no-deps", "--entrypoint", "sh", "broker", "-c", init, stdin=self.admin_pw)

    def version(self):
        return self.sh("docker", "exec", self.cid, "sh", "-c", "mosquitto -h | head -1", check=False)

    def create(self, ctx, accounts):
        cmds = []
        for name, pw, topic in accounts:
            acl = [{"acltype": a, "topic": topic, "priority": 0, "allow": True}
                   for a in ("publishClientSend", "publishClientReceive", "subscribePattern")]
            if topic == "#":
                acl.append({"acltype": "subscribePattern", "topic": "$share/#", "priority": 0, "allow": True})
            cmds += [{"command": "createRole", "rolename": f"r-{name}", "acls": acl},
                     {"command": "createClient", "username": name, "password": pw, "roles": [{"rolename": f"r-{name}"}]}]
        a = Client(ctx, f"admin-{secrets.token_hex(3)}", "admin", self.admin_pw, self.port)
        a.connect()
        a.sub(CTRL + "/response")
        for i in range(0, len(cmds), 50):
            a.pub(CTRL, {"commands": cmds[i:i + 50]})
            if not a.wait(lambda: len(a.msgs) > i // 50, 30):
                raise RuntimeError("no answer from the dynamic-security API")
        a.close()
        res = [r for m in a.msgs for r in json.loads(m["payload"])["responses"]]
        if bad := [r for r in res if "error" in r]:
            raise RuntimeError(f"dynamic-security API: {bad[:3]}")
