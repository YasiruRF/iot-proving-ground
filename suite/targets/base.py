"""Shared target plumbing: an isolated Docker Compose project per target."""
import json
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from ..core import Blocked

ROOT = Path(__file__).resolve().parent.parent.parent


class BaseTarget:
    name = ""
    extra_log = None  # a log file inside the container worth following as well
    _extra_proc = None
    ssl_ctx = None  # for platforms whose API is HTTPS with our own certificate
    ui = None  # {"url":, "login":, "where":} once up() has run, if the platform has a web page

    def __init__(self, rec, tel, cfg, run_dir):
        self.rec, self.tel, self.cfg = rec, tel, cfg
        self.dir = ROOT / "targets" / self.name
        self.runtime = run_dir / "runtime" / self.name
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.project = f"e2e-{self.name}"
        self.env = {}
        self.lines = []  # container log lines, for checks on server-side logging
        self._log_proc = None
        self.board, self.no_board = None, None
        self.files = ["compose.yml"]

    def sh(self, *cmd, check=True, timeout=900, stdin=None):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=stdin)
        if r.returncode:
            err = (r.stderr or r.stdout).strip()[-1500:]
            self.rec.log(f"command failed ({r.returncode}): {' '.join(cmd[:4])} ...", level="error", output=err)
            if check:
                raise RuntimeError(err)
        return r.stdout.strip()

    def compose(self, *args, **kw):
        envs = [f"{k}={v}" for k, v in self.env.items()]
        return self.sh("env", *envs, "docker", "compose", "-p", self.project,
                       *[x for f in self.files for x in ("-f", str(self.dir / f))], *args, **kw)

    def need_port(self, port):
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                raise RuntimeError(f"port {port} is already in use; change it in config.json")

    def http(self, method, url, body=None, headers=None, timeout=30, must=True):
        """JSON over HTTP, logged. Returns (status, parsed body)."""
        data = None if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        h = {"Content-Type": "application/json", "Accept": "application/json", **(headers or {})}
        t0 = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data, h, method=method), timeout=timeout,
                                        context=self.ssl_ctx if url.startswith("https") else None) as r:
                status, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        try:
            out = json.loads(raw) if raw else None
        except ValueError:
            out = raw.decode("utf-8", "replace")
        self.rec.http(method, url, body if not isinstance(body, bytes) else f"<{len(body)} bytes>", status, out,
                      round((time.time() - t0) * 1000, 1))
        if must and status >= 400:
            raise RuntimeError(f"{method} {url}: HTTP {status}: {str(out)[:400]}")
        return status, out

    def watch(self, service):
        """Track a container's usage and follow its log."""
        cid = self.compose("ps", "-aq", service)
        if not self.compose("ps", "-q", service):
            last = self.compose("logs", "--no-color", "--tail", "15", service, check=False)
            raise RuntimeError(f"its service '{service}' stopped right after starting: {str(last)[-1500:]}")
        cid = self.sh("docker", "inspect", "-f", "{{.Id}}", cid)
        self.tel.containers[service] = cid
        self.follow(service, cid, "all")
        return cid

    def follow(self, service, cid, tail):
        p = self._log_proc = subprocess.Popen(["docker", "logs", "-f", "--tail", tail, cid], stdout=subprocess.PIPE,
                                              stderr=subprocess.STDOUT, text=True, errors="replace")

        def pump():
            for line in p.stdout:
                line = re.sub(r"\x1b\[[0-9;]*m", "", line.rstrip())
                self.lines.append(line)
                self.rec.container(service, line)
        threading.Thread(target=pump, daemon=True).start()
        if self.extra_log:
            e = self._extra_proc = subprocess.Popen(["docker", "exec", cid, "tail", "-n", "+1", "-F", self.extra_log],
                                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace")

            def pump_extra():
                for line in e.stdout:
                    self.lines.append(line.rstrip())
                    self.rec.container(f"{service} log file", line.rstrip())
            threading.Thread(target=pump_extra, daemon=True).start()

    def down(self):
        """Removes only this target's own compose project and volumes."""
        self.rec.log(f"tearing down {self.project}")
        self.tel.containers.clear()
        try:
            self.compose("--profile", "*", "down", "-v", "--remove-orphans", check=False, timeout=120)
        finally:
            if self._log_proc:
                self._log_proc.terminate()
            if self._extra_proc:
                self._extra_proc.terminate()

    def _firmware(self, ctx):
        raise Blocked(f"needs the real ESP32: {self.no_board}")
