"""VerneMQ. Starts only if you accepted its licence agreement in config.json."""
from ..core import Blocked
from .broker import Broker


class Target(Broker):
    name, label = "vernemq", "VerneMQ"
    licence = "Apache-2.0 source; the ready-made image has its own licence agreement (paid for commercial use)"
    account_api = False

    def up(self):
        if self.cfg.get("accept_vernemq_eula") is not True:
            raise Blocked("VerneMQ's image needs you to accept https://vernemq.com/end-user-license-agreement. "
                          "Read it, then set accept_vernemq_eula to true in config.local.json")
        return super().up()

    def hashed(self, accounts):
        """vmq-passwd turns plain 'user:password' lines into hashes."""
        (self.runtime / "plain").write_text("".join(f"{n}:{p}\n" for n, p in accounts))
        out = self.sh("docker", "run", "--rm", "-v", f"{self.runtime}:/in:ro", "--entrypoint", "sh", "vernemq/vernemq:latest", "-c",
                      "cp /in/plain /tmp/p && /vernemq/bin/vmq-passwd -U /tmp/p >/dev/null && cat /tmp/p")
        (self.runtime / "plain").unlink()
        return out + "\n"

    def render(self):
        self.env["E2E_EULA"] = "yes"
        pool = self.make_pool()
        (self.runtime / "vmq.passwd").write_text(self.hashed(pool["d"] + pool["o"]))
        (self.runtime / "vmq.acl").write_text("pattern devices/%u/#\npattern load/+/%u\n" +
                                              "".join(f"user {n}\ntopic #\n" for n, _ in pool["o"]))

    def ready(self):
        self.ui = {"url": f"http://localhost:{self.ui_port}/status", "where": "Status page; it shows traffic, not message contents"}

    def add_to_file(self, ctx, name, pw):
        with open(self.runtime / "vmq.passwd", "a") as f:
            f.write(self.hashed([(name, pw)]))
        ctx.sleep(3)

    def version(self):
        return self.sh("docker", "exec", self.cid, "sh", "-c", "ls /vernemq/releases | grep -v '[A-Za-z]' | head -1", check=False)
