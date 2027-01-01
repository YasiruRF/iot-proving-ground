"""HiveMQ CE. Logins come from HiveMQ's own free File RBAC extension, fetched once and checked by hash."""
import hashlib
import io
import time
import urllib.request
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from .broker import Broker

EXT = "https://github.com/hivemq/hivemq-file-rbac-extension/releases/download/4.6.21/hivemq-file-rbac-extension-4.6.21.zip"
SHA = "4873f1c2aa1665ecc8b28e4ba85316eb800a9541451d1de9ca414d50cbd412f1"


class Target(Broker):
    name, label, licence = "hivemq", "HiveMQ CE", "Apache-2.0"
    account_api = False
    extra_log = "/opt/hivemq/log/event.log"  # logins and dropped messages are only logged here

    def render(self):
        cache = Path.home() / ".cache/e2e-suite/hivemq-rbac-4.6.21.zip"
        if not cache.exists():
            cache.parent.mkdir(parents=True, exist_ok=True)
            with urllib.request.urlopen(EXT, timeout=120) as r:
                cache.write_bytes(r.read())
        data = cache.read_bytes()
        if hashlib.sha256(data).hexdigest() != SHA:
            cache.unlink()
            raise RuntimeError("HiveMQ extension download does not match its published hash")
        zipfile.ZipFile(io.BytesIO(data)).extractall(self.runtime)
        ext = self.runtime / "hivemq-file-rbac-extension"
        for p in [ext, *ext.rglob("*")]:
            p.chmod(0o777 if p.is_dir() else 0o666)
        (ext / "conf/config.xml").write_text("<extension-configuration><credentials-reload-interval>1</credentials-reload-interval>"
                                             "<password-type>PLAIN</password-type></extension-configuration>")
        self.make_pool()
        self.users = [(n, p, "device" if k == "d" else "backend") for k, v in self._pool.items() for n, p in v]
        self.write_users()
        d = self.runtime
        self.sh("openssl", "pkcs12", "-export", "-in", str(d / "server.crt"), "-inkey", str(d / "server.key"),
                "-passout", "pass:changeme", "-out", str(d / "server.p12"))
        (d / "server.p12").chmod(0o644)
        (d / "config.xml").write_text("""<?xml version="1.0"?>
<hivemq><listeners>
<tcp-listener><port>1883</port><bind-address>0.0.0.0</bind-address></tcp-listener>
<tls-tcp-listener><port>8883</port><bind-address>0.0.0.0</bind-address><tls><keystore><path>/certs/server.p12</path>
<password>changeme</password><private-key-password>changeme</private-key-password></keystore></tls></tls-tcp-listener>
<websocket-listener><port>8000</port><bind-address>0.0.0.0</bind-address><path>/mqtt</path>
<subprotocols><subprotocol>mqtt</subprotocol></subprotocols></websocket-listener>
</listeners></hivemq>""")

    def write_users(self):
        perm = lambda *t: "".join(f"<permission><topic>{x}</topic></permission>" for x in t)
        u = "".join(f"<user><name>{escape(n)}</name><password>{escape(p)}</password><roles><id>{r}</id></roles></user>"
                    for n, p, r in self.users)
        f = self.runtime / "hivemq-file-rbac-extension/conf/credentials.xml"
        f.write_text(f"<file-rbac><users>{u}</users><roles><role><id>device</id><permissions>"
                     f"{perm('devices/${{username}}/#', 'load/+/${{username}}')}</permissions></role>"
                     f"<role><id>backend</id><permissions>{perm('#')}</permissions></role></roles></file-rbac>")

    def add_to_file(self, ctx, name, pw):
        self.users.append((name, pw, "device"))
        self.write_users()
        ctx.sleep(2.5)

    def version(self):
        return next((x.split("HiveMQ version:")[1].strip() for x in self.lines if "HiveMQ version:" in x), "")
