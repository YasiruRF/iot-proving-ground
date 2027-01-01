"""Samples host CPU/RAM/disk/network, GPU and container usage once a second."""
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

import psutil

from .core import now

GPU_Q = "utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,name"


def num(x):
    try:
        return float(x)
    except ValueError:
        return None


class Telemetry:
    def __init__(self, rec):
        self.rec = rec
        self.samples = deque(maxlen=7200)
        self.containers = {}  # name -> full container id
        self.prev = {}
        self.gpu = None
        self.cgroups = Path("/sys/fs/cgroup/cgroup.controllers").exists()
        self.asking, self.dstats = False, {}
        self.stop = threading.Event()
        self.proc = None
        threading.Thread(target=self._gpu, daemon=True).start()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _gpu(self):
        if not shutil.which("nvidia-smi"):
            return
        self.proc = subprocess.Popen(["nvidia-smi", f"--query-gpu={GPU_Q}", "--format=csv,noheader,nounits", "-l", "1"],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        for line in self.proc.stdout:
            p = [x.strip() for x in line.split(",")]
            if len(p) >= 6:
                self.gpu = {"util_pct": num(p[0]), "mem_used_mb": num(p[1]), "mem_total_mb": num(p[2]),
                            "temp_c": num(p[3]), "power_w": num(p[4]), "name": p[5]}
        self.gpu = None

    def _container(self, name, cid):
        """Read cgroup v2 directly: cheap, and survives container restarts. Elsewhere (Docker Desktop) ask `docker stats`."""
        if not self.cgroups:
            if not self.asking:
                self.asking = True
                threading.Thread(target=self._docker_stats, daemon=True).start()
            return self.dstats.get(cid[:12], {"running": False, "cpu_pct": None, "mem_mb": None})
        d = next((p for p in (Path(f"/sys/fs/cgroup/system.slice/docker-{cid}.scope"), Path(f"/sys/fs/cgroup/docker/{cid}")) if p.exists()), Path("/nonexistent"))
        try:
            usec = int((d / "cpu.stat").read_text().split("usage_usec ")[1].split()[0])
            mem = int((d / "memory.current").read_text())
            cache = int((d / "memory.stat").read_text().split("inactive_file ")[1].split()[0])
        except (OSError, IndexError, ValueError):
            self.prev.pop(name, None)
            return {"running": False, "cpu_pct": None, "mem_mb": None}
        t = time.monotonic()
        last, self.prev[name] = self.prev.get(name), (t, usec)
        cpu = None
        if last and usec >= last[1]:
            cpu = round((usec - last[1]) / 1e4 / (t - last[0]), 1)  # 100% = one core, as docker stats
        return {"running": True, "cpu_pct": cpu, "mem_mb": round((mem - cache) / 1048576, 1)}

    @staticmethod
    def parse_docker_stats(text):
        unit = {"B": 1 / 1048576, "KiB": 1 / 1024, "MiB": 1, "GiB": 1024, "TiB": 1048576,
                "kB": 1000 / 1048576, "MB": 1e6 / 1048576, "GB": 1e9 / 1048576, "TB": 1e12 / 1048576}
        rows = {}
        for line in text.splitlines():
            m = re.match(r"(\w{12})\w* ([\d.]+)% ([\d.]+)(TiB|GiB|MiB|KiB|TB|GB|MB|kB|B)", line)
            if m:
                rows[m[1]] = {"running": True, "cpu_pct": float(m[2]), "mem_mb": round(float(m[3]) * unit[m[4]], 1)}
        return rows

    def _docker_stats(self):
        while not self.stop.wait(1):
            r = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.ID}} {{.CPUPerc}} {{.MemUsage}}"], capture_output=True, text=True)
            self.dstats = self.parse_docker_stats(r.stdout)

    def _loop(self):
        psutil.cpu_percent(percpu=True)
        net, disk = psutil.net_io_counters(), psutil.disk_io_counters()
        while not self.stop.wait(1):
            try:
                cores = psutil.cpu_percent(percpu=True)
                vm = psutil.virtual_memory()
                n, d = psutil.net_io_counters(), psutil.disk_io_counters()
                temps = getattr(psutil, "sensors_temperatures", dict)()
                temp = next((temps[k][0].current for k in ("coretemp", "k10temp", "zenpower") if temps.get(k)), None)
                s = {"ts": now(), "t": time.time(),
                     "cpu_pct": round(sum(cores) / len(cores), 1), "cpu_cores_pct": cores,
                     "cpu_temp_c": temp, "load_1m": round(psutil.getloadavg()[0], 2),
                     "ram_pct": vm.percent, "ram_used_mb": round((vm.total - vm.available) / 1048576),
                     "ram_total_mb": round(vm.total / 1048576),
                     "net_rx_bytes_s": n.bytes_recv - net.bytes_recv, "net_tx_bytes_s": n.bytes_sent - net.bytes_sent,
                     "disk_read_bytes_s": d.read_bytes - disk.read_bytes,
                     "disk_write_bytes_s": d.write_bytes - disk.write_bytes,
                     "gpu": self.gpu,
                     "containers": {k: self._container(k, v) for k, v in list(self.containers.items())}}
                net, disk = n, d
                self.samples.append(s)
                self.rec.telemetry(s)
            except Exception as e:
                self.rec.log(f"telemetry sample failed: {e!r}", level="warn")

    def window(self, t0, t1):
        """Average and peak usage between two times, for a test's result."""
        rows = [s for s in list(self.samples) if t0 <= s["t"] <= t1]

        def agg(vals):
            vals = [v for v in vals if v is not None]
            return {"avg": round(sum(vals) / len(vals), 1), "max": max(vals)} if vals else None

        names = {k for s in rows for k in s["containers"]}
        return {"samples": len(rows), "cpu_pct": agg([s["cpu_pct"] for s in rows]),
                "ram_used_mb": agg([s["ram_used_mb"] for s in rows]),
                "gpu_pct": agg([(s["gpu"] or {}).get("util_pct") for s in rows]),
                "containers": {k: {m: agg([s["containers"].get(k, {}).get(m) for s in rows])
                                   for m in ("cpu_pct", "mem_mb")} for k in sorted(names)}}

    def close(self):
        self.stop.set()
        if self.proc:
            self.proc.terminate()
        self.thread.join(3)
