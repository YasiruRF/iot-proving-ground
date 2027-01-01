"""Separate-process load generator. Job JSON on stdin, summary JSON on stdout,
one line per message in the job's "out" file."""
import asyncio
import json
import struct
import sys
import time

from suite.mqttc import connect_packet, publish_packet


async def read_packet(r):
    h = (await r.readexactly(1))[0]
    n = shift = 0
    while True:
        d = (await r.readexactly(1))[0]
        n |= (d & 127) << shift
        shift += 7
        if d < 128:
            return h >> 4, await r.readexactly(n)


async def device(job, i, d, start, out, res):
    try:
        r, w = await asyncio.open_connection("127.0.0.1", job["port"])
        w.write(connect_packet(d["cid"], d["user"], d["password"], 60))
        t, body = await asyncio.wait_for(read_packet(r), 20)
        if t != 2 or body[1]:
            raise ConnectionError(f"CONNACK {body.hex()}")
    except Exception as e:
        res["connect_errors"].append(f"{d['cid']}: {e!r}")
        start["left"] -= 1
        return
    res["connected"] += 1
    start["left"] -= 1
    pending = {}

    async def acks():
        while True:
            t, body = await read_packet(r)
            if t == 4:
                mid = struct.unpack("!H", body[:2])[0]
                seq, sent = pending.pop(mid)
                ms = (time.perf_counter() - sent) * 1000
                res["ack_ms"].append(ms)
                out.write(json.dumps({"dev": d["cid"], "seq": seq, "ack_ms": round(ms, 3)}) + "\n")

    reader = asyncio.create_task(acks())
    await start["go"].wait()
    gap = 1 / job["rate"]
    t0 = start["t0"] + gap * i / len(job["devices"])  # spread the devices evenly
    try:
        for seq in range(1, int(job["rate"] * job["seconds"]) + 1):
            delay = t0 + (seq - 1) * gap - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            body = json.dumps({"seq": seq, "ts_ms": int(time.time() * 1000), "temp": 26.4, "hum": 58.1,
                               "vib": 0.42, "batt": 3.91, "heap_free": 41200})
            if d.get("wrap"):
                body = d["wrap"].replace("%TS%", str(int(time.time() * 1000))).replace("%BODY%", body)
            pending[seq] = (seq, time.perf_counter())
            w.write(publish_packet(d["topic"], body, 1, seq))
            await w.drain()
            res["sent"] += 1
        res["last_send"] = max(res["last_send"], time.perf_counter())
        res["sent_done_t"] = max(res["sent_done_t"], time.time())
        end = time.time() + 10
        while pending and time.time() < end:
            await asyncio.sleep(0.05)
    except Exception as e:
        res["send_errors"].append(f"{d['cid']}: {e!r}")
    reader.cancel()
    res["unacked"] += len(pending)
    w.write(b"\xe0\x00")
    w.close()


async def main():
    job = json.load(sys.stdin)
    res = {"connected": 0, "sent": 0, "unacked": 0, "ack_ms": [], "connect_errors": [],
           "send_errors": [], "last_send": 0, "sent_done_t": 0}
    start = {"go": asyncio.Event(), "t0": 0, "left": len(job["devices"])}
    with open(job["out"], "w") as out:
        tasks = [asyncio.create_task(device(job, i, d, start, out, res)) for i, d in enumerate(job["devices"])]
        while start["left"]:
            await asyncio.sleep(0.05)
        start["t0"] = time.perf_counter() + 0.5
        start["go"].set()
        await asyncio.gather(*tasks)
    ms = sorted(res.pop("ack_ms"))
    last = res.pop("last_send")
    res["acked"] = len(ms)
    res["rate_achieved"] = round(res["sent"] / max(last - start["t0"], 0.001), 1)
    for p in (50, 95, 99):
        res[f"ack_p{p}_ms"] = round(ms[min(len(ms) - 1, len(ms) * p // 100)], 3) if ms else None
    print(json.dumps(res))


if __name__ == "__main__":
    asyncio.run(main())
