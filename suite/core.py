"""Recorder (JSON logs + live feed), test context and statuses."""
import json
import queue
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

PASS, SIM_PASS, FAIL, ERROR = "PASS", "SIM_PASS", "FAIL", "ERROR"
MISSING, BLOCKED, REVIEW = "MISSING", "BLOCKED", "NEEDS_REVIEW"
STATUS_HELP = {
    PASS: "Every check passed",
    SIM_PASS: "Passed with a simulated device; the real board run is still pending",
    FAIL: "The target broke at least one check",
    ERROR: "The test kit itself failed or timed out; says nothing about the target",
    MISSING: "The target does not have this feature (probed, evidence saved)",
    BLOCKED: "Could not be tested; see reason",
    REVIEW: "A person must look at the evidence",
}


class Missing(Exception):
    pass


class Blocked(Exception):
    pass


class Review(Exception):
    pass


def now():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def redact(v):
    if isinstance(v, dict):
        return {k: "<redacted>" if "password" in str(k).lower() else redact(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [redact(x) for x in v]
    return v


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str))
    tmp.replace(path)


class Recorder:
    """Writes every record to disk; feeds the dashboard a rate-limited copy."""
    MSG_PER_SEC = 40  # MQTT/container lines shown live per second. The files always get all of them.

    def __init__(self, run_dir):
        self.dir = Path(run_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.files = {}
        self.subs = set()
        self.recent = deque(maxlen=1500)
        self.n = 0
        self.scope = {"target": None, "test": None}
        self.state = {}
        self._win = [0, 0, 0]  # second, shown, hidden
        self.closed = False
        self.topics = {}  # (target, topic) -> last message received, for the live data page
        self.secrets = []  # literal strings that must never reach a log
        threading.Thread(target=self._flusher, daemon=True).start()

    def _flusher(self):
        while not self.closed:
            time.sleep(1)
            with self.lock:
                for f in self.files.values():
                    f.flush()

    def _write(self, name, rec):
        with self.lock:
            if self.closed:
                return
            f = self.files.get(name)
            if not f:
                f = self.files[name] = open(self.dir / f"{name}.jsonl", "a", encoding="utf-8")
            f.write(json.dumps(rec, default=str) + "\n")

    def push(self, kind, data):
        with self.lock:
            self.n += 1
            item = (self.n, kind, data)
            if kind == "log":
                self.recent.append(data)
            for q in list(self.subs):
                try:
                    q.put_nowait(item)
                except queue.Full:
                    self.subs.discard(q)  # slow browser: it reconnects and reloads state

    def subscribe(self):
        q = queue.Queue(maxsize=5000)
        with self.lock:
            self.subs.add(q)
        return q

    def _live(self, rec):
        with self.lock:
            sec = int(time.time())
            if sec != self._win[0]:
                hidden = self._win[2]
                self._win = [sec, 0, 0]
                if hidden:
                    self.push("log", {"ts": now(), "level": "info", "source": "dashboard",
                                      "test": rec.get("test"),
                                      "msg": f"{hidden} more lines not shown here; all are saved in the .jsonl files"})
            if self._win[1] >= self.MSG_PER_SEC:
                self._win[2] += 1
                return
            self._win[1] += 1
        self.push("log", rec)

    def log(self, msg, level="info", source="suite", **data):
        rec = {"ts": now(), "level": level, "source": source, **self.scope, "msg": str(msg)}
        if data:
            rec["data"] = redact(data)
        self._write("events", rec)
        self.push("log", rec)
        print(f"{rec['ts'][11:23]} {level.upper():5} [{rec['test'] or '-'}] {msg}", flush=True)

    def mqtt(self, direction, client, topic, payload, **kw):
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8", "backslashreplace")
        if "password" in payload.lower():
            try:
                payload = json.dumps(redact(json.loads(payload)))
            except ValueError:
                payload = "<redacted>"
        rec = {"ts": now(), **self.scope, "dir": direction, "client": client, "topic": topic,
               "payload": payload, "bytes": len(payload), **kw}
        self._write("mqtt", rec)
        if direction == "RECV" and not topic.startswith("$CONTROL"):
            with self.lock:
                k = (self.scope["target"], topic)
                n = self.topics.pop(k, {"count": 0})["count"]  # re-inserting keeps the newest last
                self.topics[k] = {"topic": topic, "payload": payload[:300], "count": n + 1, "ts": rec["ts"]}
                if len(self.topics) > 400:
                    del self.topics[next(iter(self.topics))]
        self._live({"ts": rec["ts"], "level": "debug", "source": "mqtt", "test": rec["test"],
                    "msg": f"{direction} {client} {topic} {payload[:200]}"})

    def serial(self, direction, data, show=True):
        text = json.dumps(redact(data))
        for s in self.secrets:
            text = text.replace(json.dumps(s)[1:-1], "<redacted>")
        rec = {"ts": now(), **self.scope, "dir": direction, "data": json.loads(text)}
        self._write("serial", rec)
        if show:
            self._live({"ts": rec["ts"], "level": "debug", "source": "board", "test": rec["test"],
                        "msg": f"{direction} {text[:400]}"})

    def http(self, method, url, body, status, answer, ms):
        rec = {"ts": now(), **self.scope, "method": method, "url": url, "body": redact(body), "status": status,
               "ms": ms, "answer": redact(answer)}
        if "token" in json.dumps(rec["answer"], default=str).lower():
            rec["answer"] = "<not logged: contains a token>"
        self._write("http", rec)
        self._live({"ts": rec["ts"], "level": "debug", "source": "http", "test": rec["test"],
                    "msg": f"{method} {url} -> {status} in {ms} ms"})

    def container(self, name, line):
        rec = {"ts": now(), **self.scope, "container": name, "line": line}
        self._write("containers", rec)
        self._live({"ts": rec["ts"], "level": "debug", "source": name, "test": rec["test"], "msg": line})

    def telemetry(self, sample):
        self._write("telemetry", {**self.scope, **sample})
        self.state["telemetry"] = sample
        self.push("telemetry", sample)

    def close(self):
        with self.lock:
            self.closed = True
            for f in self.files.values():
                f.close()


class Ctx:
    """Handed to each test: records checks, metrics and evidence; owns its clients."""

    def __init__(self, rec, test, target):
        self.rec, self.test, self.target = rec, test, target
        self.checks, self.metrics, self.evidence, self.notes = [], {}, [], []
        self.clients = []
        self.actor = "host script"
        self.done = False
        self.uid = f"{test['id'].lower().replace('-', '')}{int(time.time() * 1000) % 1000000}"

    def _alive(self):
        if self.done:
            raise RuntimeError("test was already stopped")

    def log(self, msg, **kw):
        self._alive()
        self.rec.log(msg, **kw)

    def check(self, name, ok, expected=None, actual=None):
        self._alive()
        c = {"ts": now(), "name": name, "ok": bool(ok), "expected": expected, "actual": actual}
        self.checks.append(c)
        self.rec.push("check", {"test": self.test["id"], **c})
        self.rec.log(f"{'ok' if ok else 'NOT OK'}: {name} (expected {expected}, got {actual})",
                     level="info" if ok else "error", source="check")
        return bool(ok)

    def metric(self, name, value):
        self._alive()
        self.metrics[name] = value
        self.rec.log(f"metric {name} = {value}", source="metric")

    def evid(self, what, value):
        self._alive()
        self.evidence.append({"ts": now(), "what": what, "value": redact(value)})
        self.rec.log(f"evidence: {what}", source="evidence", value=value)

    def note(self, text):
        self._alive()
        self.notes.append(text)
        self.rec.log(f"note: {text}")

    @property
    def simulated(self):
        return self.actor == "simulated device"

    @simulated.setter
    def simulated(self, on):
        self.actor = "simulated device" if on else "host script"

    def stage(self, text):
        """Shown under the current test on the dashboard."""
        self._alive()
        self.rec.log(text, source="stage")
        if self.rec.state.get("current"):
            self.rec.state["current"]["stage"] = text
            self.rec.push("current", self.rec.state["current"])

    def prompt(self, text, step=1, seconds=120):
        """Ask the person at the bench to do something; the dashboard shows it as an alert with a countdown. None clears it."""
        p = {"text": text, "step": step, "until": time.time() + seconds} if text else None
        self.rec.state["prompt"] = p
        self.rec.push("prompt", p)
        if text:
            self.rec.log(f"ACTION NEEDED: {text}", level="warn")

    def sleep(self, s):
        end = time.time() + s
        while time.time() < end:
            self._alive()
            time.sleep(min(0.1, max(0, end - time.time())))

    def close(self):
        self.done = True
        for c in self.clients:
            try:
                c.close()
            except Exception:
                pass
