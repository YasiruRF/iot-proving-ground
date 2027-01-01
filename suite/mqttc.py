"""MQTT clients: a logged paho wrapper, and a raw socket client for fault injection."""
import json
import socket
import ssl
import struct
import threading
import time

import paho.mqtt.client as paho
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties


_set = Properties.__setattr__


def _lenient(self, name, value):
    """paho refuses a server's Maximum Packet Size above 268435455 and dies; MQTT 5 allows at most 268435455."""
    if name.replace(" ", "") == "MaximumPacketSize" and value > 268435455:
        object.__setattr__(self, "_bad_max_packet_size", value)
        value = 268435455
    _set(self, name, value)


Properties.__setattr__ = _lenient


class Client:
    def __init__(self, ctx, cid, user=None, pw=None, port=None, v5=True, clean=True, expiry=0,
                 keepalive=30, ws=False, tls_ca=None, will=None, quiet=False):
        self.ctx, self.cid, self.v5, self.quiet = ctx, cid, v5, quiet
        if v5 and port == getattr(ctx.target, "port", None):
            port = ctx.target.port5  # some brokers serve MQTT 5 on a port of its own
        self.host, self.port, self.keepalive = "127.0.0.1", port, keepalive
        self.cv = threading.Condition()
        self.msgs, self.connects, self.disconnects, self.spec_violations = [], [], [], []
        self.subacks, self.pubacks, self.topics = {}, {}, {}
        self.on_msg = None
        kw = {} if v5 else {"clean_session": clean}
        self.c = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id=cid,
                             protocol=paho.MQTTv5 if v5 else paho.MQTTv311,
                             transport="websockets" if ws else "tcp", **kw)
        self.connect_kw = {}
        if v5:
            self.connect_kw["clean_start"] = clean
            if expiry:
                p = Properties(PacketTypes.CONNECT)
                p.SessionExpiryInterval = expiry
                self.connect_kw["properties"] = p
        if user is not None:
            self.c.username_pw_set(user, pw)
        if tls_ca:
            self.c.tls_set(ca_certs=str(tls_ca), tls_version=ssl.PROTOCOL_TLS_CLIENT)
        if will:
            self.c.will_set(will[0], will[1], qos=1, retain=True)
        self.c.reconnect_delay_set(1, 2)
        self.c.max_queued_messages_set(0)
        self.c.on_connect = self._conn
        self.c.on_disconnect = self._disc
        self.c.on_message = self._msg
        self.c.on_subscribe = lambda c, u, mid, rcs, p: self._set(self.subacks, mid, [str(r) for r in rcs])
        self.c.on_publish = lambda c, u, mid, rc, p: self._set(self.pubacks, mid, str(rc))
        ctx.clients.append(self)

    def _set(self, d, k, v):
        with self.cv:
            d[k] = v
            self.cv.notify_all()

    def _conn(self, c, u, flags, rc, p):
        self.ctx.rec.log(f"{self.cid} CONNACK: {rc}", source="client",
                         level="warn" if rc.is_failure else "info")
        if not rc.is_failure:
            bad_mps = getattr(p, "_bad_max_packet_size", None)
            if bad_mps is not None:
                self.spec_violations.append(f"MaximumPacketSize={bad_mps} exceeds MQTT 5 max 268435455")
            limit = getattr(p, "ReceiveMaximum", None)  # MQTT 5: the broker may cap unconfirmed messages
            if limit:
                c._max_inflight_messages = min(20, limit)  # paho does not apply this by itself
            for t, q in self.topics.items():
                if self.connects:  # automatic reconnect: subscribe again
                    c.subscribe(t, q)
        with self.cv:
            self.connects.append((time.time(), str(rc), rc.is_failure))
            self.cv.notify_all()

    def _disc(self, c, u, flags, rc, p):
        self.ctx.rec.log(f"{self.cid} disconnected: {rc}", source="client")
        with self.cv:
            self.disconnects.append((time.time(), str(rc)))
            self.cv.notify_all()

    def _msg(self, c, u, m):
        t = time.time()
        props = dict(m.properties.UserProperty) if m.properties and hasattr(m.properties, "UserProperty") else {}
        rec = {"t": t, "topic": m.topic, "payload": m.payload, "qos": m.qos, "retain": m.retain, "props": props}
        self.ctx.rec.mqtt("RECV", self.cid, m.topic, m.payload, qos=m.qos, retain=m.retain, dup=m.dup,
                          **({"user_properties": props} if props else {}))
        with self.cv:
            self.msgs.append(rec)
            self.cv.notify_all()
        if self.on_msg:
            self.on_msg(rec)

    def wait(self, pred, timeout=10):
        with self.cv:
            return self.cv.wait_for(pred, timeout)

    def connect(self, timeout=10, must=True):
        """Returns (accepted, reason)."""
        n, gone = len(self.connects), len(self.disconnects)
        self.c.connect(self.host, self.port, self.keepalive, **self.connect_kw)
        self.c.loop_start()
        self.wait(lambda: len(self.connects) > n or len(self.disconnects) > gone, timeout)
        if len(self.connects) == n:
            ok, why = False, ("server hung up without a CONNACK" if len(self.disconnects) > gone else "no CONNACK (timeout)")
        else:
            ok, why = not self.connects[n][2], self.connects[n][1]
        if not ok:
            self.c.disconnect()
            self.c.loop_stop()
            if must:
                raise RuntimeError(f"{self.cid} could not connect: {why}")
        return ok, why

    def sub(self, topic, qos=1, must=True):
        _, mid = self.c.subscribe(topic, qos)
        if not self.wait(lambda: mid in self.subacks, 10):
            raise RuntimeError(f"no SUBACK for {topic}")
        res = self.subacks[mid]
        ok = all(r.startswith("Granted") for r in res)
        self.ctx.rec.log(f"{self.cid} subscribe {topic}: {res}", source="client")
        if must and not ok:
            raise RuntimeError(f"subscribe {topic} refused: {res}")
        if ok:
            self.topics[topic] = qos
        return ok, res

    def pub(self, topic, payload, qos=1, retain=False, props=None, wait=True, timeout=15):
        """Returns the PUBACK reason, or None when not waited for / not received."""
        if not isinstance(payload, (str, bytes)):
            payload = json.dumps(payload)
        pr = None
        if props:
            pr = Properties(PacketTypes.PUBLISH)
            pr.UserProperty = list(props.items())
        self.ctx.rec.mqtt("SEND", self.cid, topic, payload, qos=qos, retain=retain,
                          **({"user_properties": props} if props else {}))
        info = self.c.publish(topic, payload, qos, retain, pr)
        if not wait:
            return info
        self.wait(lambda: info.mid in self.pubacks, timeout)
        return self.pubacks.get(info.mid)

    def got(self, topic=None):
        with self.cv:
            return [m for m in self.msgs if topic is None or m["topic"] == topic]

    def drop(self):
        """Die like a crashed device: TCP reset, no MQTT DISCONNECT."""
        s = self.c.socket()
        self.c.loop_stop()
        if s:
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            except OSError:
                pass
            s.close()

    def close(self):
        self.c.disconnect()
        self.c.loop_stop()


def _s(x):
    b = x.encode() if isinstance(x, str) else x
    return struct.pack("!H", len(b)) + b


def packet(head, body=b""):
    n, out = len(body), b""
    while True:
        d, n = n % 128, n // 128
        out += bytes([d | (128 if n else 0)])
        if not n:
            return bytes([head]) + out + body


def connect_packet(cid, user=None, pw=None, keepalive=30, will=None):
    flags, tail = 2, _s(cid)
    if will:
        flags |= 0x04 | 0x08 | 0x20  # will, QoS 1, retain
        tail += _s(will[0]) + _s(will[1])
    if user is not None:
        flags |= 0xC0
        tail += _s(user) + _s(pw)
    return packet(0x10, _s("MQTT") + bytes([4, flags]) + struct.pack("!H", keepalive) + tail)


def publish_packet(topic, payload, qos=0, mid=1, dup=False, retain=False):
    if isinstance(payload, str):
        payload = payload.encode()
    head = 0x30 | (8 if dup else 0) | (qos << 1) | int(retain)
    return packet(head, _s(topic) + (struct.pack("!H", mid) if qos else b"") + payload)


class Raw:
    """Bare MQTT 3.1.1 socket that can freeze, send garbage or repeat packets."""

    def __init__(self, ctx, port, cid):
        self.ctx, self.cid = ctx, cid
        self.s = socket.create_connection(("127.0.0.1", port), 10)
        ctx.clients.append(self)

    def send(self, data, what="raw bytes"):
        self.ctx.rec.log(f"{self.cid} raw send {what}: {data[:48].hex()}", source="client")
        self.s.sendall(data)

    def _exact(self, n):
        b = b""
        while len(b) < n:
            d = self.s.recv(n - len(b))
            if not d:
                raise ConnectionError("closed by server")
            b += d
        return b

    def read(self, timeout=5):
        """(type, body); (None, reason) when the server closed or stayed silent."""
        self.s.settimeout(timeout)
        try:
            h = self._exact(1)[0]
            n = shift = 0
            while True:
                d = self._exact(1)[0]
                n |= (d & 127) << shift
                shift += 7
                if d < 128:
                    break
            return h >> 4, self._exact(n)
        except socket.timeout:
            return None, "timeout"
        except OSError as e:
            return None, f"closed: {e}"

    def connect(self, **kw):
        self.send(connect_packet(self.cid, **kw), "CONNECT")
        t, body = self.read(10)
        return body[1] if t == 2 else None

    def close(self):
        self.s.close()
