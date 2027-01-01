"""Local-only dashboard server: static page, state snapshot, live event stream, run files."""
import json
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent


def serve(rec, port, on_stop):
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, body, ctype="application/json", code=200):
            if not isinstance(body, bytes):
                body = (body if isinstance(body, str) else json.dumps(body, default=str)).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.headers.get("Host") not in hosts:  # blocks DNS rebinding
                return self._send("bad host", "text/plain", 403)
            path = unquote(urlparse(self.path).path)
            if path == "/":
                return self._send((ROOT / "web/index.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/api/state":
                with rec.lock:
                    return self._send({**rec.state, "log": list(rec.recent)})
            if path == "/data":
                return self._send((ROOT / "web/data.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/api/topics":
                with rec.lock:
                    t = rec.scope["target"]
                    return self._send({"target": t, "topics": [v for k, v in reversed(rec.topics.items()) if k[0] == t]})
            if path == "/events":
                return self._events()
            if path.startswith("/files/"):
                f = (rec.dir / path[7:]).resolve()
                if f.is_relative_to(rec.dir.resolve()) and f.is_file():
                    return self._send(f.read_bytes(), "text/plain; charset=utf-8")
            self._send("not found", "text/plain", 404)

        def do_POST(self):
            # Another website cannot set this header without a CORS preflight, which we never grant.
            if self.headers.get("Host") not in hosts or self.headers.get("X-E2E") != "1":
                return self._send("forbidden", "text/plain", 403)
            if self.path == "/api/stop":
                on_stop()
                return self._send({"ok": True})
            self._send("not found", "text/plain", 404)

        def _events(self):
            q = rec.subscribe()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                self.wfile.write(b": hello\n\n")
                while q in rec.subs:
                    try:
                        n, kind, data = q.get(timeout=10)
                        self.wfile.write(f"event: {kind}\ndata: {json.dumps(data, default=str)}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                rec.subs.discard(q)

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
