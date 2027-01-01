"""Just enough CoAP (RFC 7252) to POST one payload."""
import os
import socket


def post(host, port, path, query, payload, timeout=5):
    """Returns the answer code such as '2.04', or raises TimeoutError."""
    def options():
        out, last = b"", 0
        for num, vals in ((11, path.strip("/").split("/")), (15, query)):
            for v in vals:
                b, d = v.encode(), num - last
                last = num
                n = len(b)
                out += bytes([(d << 4) | (n if n < 13 else 13)]) + (bytes([n - 13]) if n >= 13 else b"") + b
        return out
    msg = bytes([0x44, 2]) + os.urandom(2) + os.urandom(4) + options() + b"\xff" + payload.encode()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(msg, (host, port))
        while True:
            a = s.recv(1500)
            if a[1]:  # an empty ACK (code 0) means the answer comes separately
                return f"{a[1] >> 5}.{a[1] & 31:02}"
