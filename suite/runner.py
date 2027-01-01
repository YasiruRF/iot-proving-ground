"""Runs every selected target through the 52-test catalog."""
import argparse
import fcntl
import importlib
import json
import os
import signal
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import catalog
from . import report
from .core import (BLOCKED, ERROR, FAIL, MISSING, PASS, REVIEW, SIM_PASS, STATUS_HELP, Blocked, Ctx, Missing,
                   Recorder, Review, now, write_json)
from .dashboard import serve
from .board import Board
from .external import ExternalDevice
from .telemetry import Telemetry

ROOT = Path(__file__).resolve().parent.parent



def _deep_merge(base, over):
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_cfg():
    """config.json, with your own changes from config.local.json on top."""
    if f := os.environ.get("E2E_CONFIG"):
        return json.loads(Path(f).read_text())
    cfg, mine = json.loads((ROOT / "config.json").read_text()), ROOT / "config.local.json"
    return _deep_merge(cfg, json.loads(mine.read_text())) if mine.exists() else cfg


def parse():
    p = argparse.ArgumentParser(prog="./run.sh", description="IoT Proving Ground: end-to-end tests for IoT platforms and MQTT brokers")
    p.add_argument("--setup", action="store_true", help="find your device, store the Wi-Fi login, install what is missing")
    p.add_argument("--targets", help="comma list (default: all in config.json)")
    p.add_argument("--only", help="comma list of test IDs, e.g. M1,M4,L1")
    p.add_argument("--resume", metavar="RUN", help="continue a run folder name, or 'latest'")
    p.add_argument("--view", metavar="RUN", help="open the dashboard on a finished run, or 'latest'")
    p.add_argument("--no-open", action="store_true", help="do not open a browser")
    p.add_argument("--no-board", action="store_true", help="use no real device; simulate it where possible")
    p.add_argument("--quick", action="store_true", help="short smoke run: 5 s stages, no power-cut wait")
    p.add_argument("--cleanup", action="store_true", help="wipe suite containers, volumes, networks, target images, runtime files and build caches after the run (keeps results/)")
    p.add_argument("--exit", action="store_true", help="quit when done instead of keeping the dashboard up")
    return p.parse_args()


def _docker_lines(*args):
    r = subprocess.run(["docker", *args], capture_output=True, text=True)
    return [line.strip() for line in r.stdout.splitlines() if line.strip()] if r.returncode == 0 else []


def cleanup_leftovers(rec, run_dir, target_info):
    """Remove only suite-created leftovers after a run; never touch results/ or unrelated Docker images."""
    images = set()
    for info in (target_info or {}).values():
        img = (info or {}).get("image") or ""
        if img:
            images.add(img.split()[0])
    cids = _docker_lines("ps", "-aq", "--filter", "label=e2e-suite=1")
    for cid in cids:
        images.update(_docker_lines("inspect", "-f", "{{.Config.Image}}", cid))
    for repo_tag in _docker_lines("images", "--format", "{{.Repository}}:{{.Tag}}"):
        if repo_tag.startswith("e2e-"):
            images.add(repo_tag)
    if cids:
        subprocess.run(["docker", "rm", "-fv", *cids], capture_output=True)
    for vol in _docker_lines("volume", "ls", "-q", "--filter", "label=e2e-suite=1"):
        subprocess.run(["docker", "volume", "rm", "-f", vol], capture_output=True)
    for net in _docker_lines("network", "ls", "-q", "--filter", "label=e2e-suite=1"):
        subprocess.run(["docker", "network", "rm", net], capture_output=True)
    for img in sorted(images):
        subprocess.run(["docker", "rmi", img], capture_output=True)
    removed_dirs = []
    cache_root = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    for p in ((Path(run_dir) / "runtime") if run_dir else None,
              cache_root / "iot-proving-ground", cache_root / "e2e-suite"):
        if p and p.exists():
            shutil.rmtree(p, ignore_errors=True)
            removed_dirs.append(str(p))
    rec.log(f"cleanup done: {len(cids)} containers, {len(images)} suite images removed; wiped {', '.join(removed_dirs) or 'no temp dirs'}")


def find_run(name):
    runs = ROOT / "runs"
    if name == "latest":
        found = sorted(d for d in runs.glob("*") if (d / "run.json").exists())
        if not found:
            sys.exit("No runs yet.")
        return found[-1]
    d = runs / name
    if not (d / "run.json").exists():
        sys.exit(f"No such run: {name}")
    return d


def preflight(rec, cfg):
    """Host facts plus the boards file. Board problems are warnings until the firmware step."""
    docker = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"], capture_output=True, text=True)
    if docker.returncode:
        sys.exit(f"Docker is not reachable: {docker.stderr.strip()}")
    info = {"os": platform.platform(), "python": platform.python_version(), "docker": docker.stdout.strip(),
            "disk_free_gb": round(shutil.disk_usage("/var/lib" if Path("/var/lib").exists() else ROOT).free / 1e9, 1), "boards": []}
    path = (ROOT / cfg["boards_file"]).resolve()
    if (ROOT / "boards.json").exists():  # your own list, kept out of git
        path = ROOT / "boards.json"
    try:
        boards = json.loads(path.read_text())["devices"]
    except (OSError, ValueError, KeyError) as e:
        rec.log(f"boards file not usable: {path}: {e!r}", level="warn")
        boards = []
    for b in boards:
        port, chip = b.get("by_id") or b["port"], b.get("chip", {})
        row = {"port": b.get("port", port), "by_id": port, "chip": chip.get("type") or b.get("name", "device"), "mac": chip.get("mac", ""),
               "flash": b.get("flash", {}).get("size"), "external": b.get("type") == "external", "connected": Path(port).exists(),
               **{k: b[k] for k in ("native_usb", "led_pin", "baud") if k in b}}
        if row["connected"]:
            row["port"] = str(Path(port).resolve())  # ttyUSB numbers can change
        info["boards"].append(row)
    # One board is used: the first listed one that is plugged in.
    info["board"] = board = next((r for r in info["boards"] if r["connected"]), None)
    if not board:
        rec.log("no listed board is connected (./run.sh --setup adds one)", level="warn")
    else:
        rec.log(f"using board {board['chip']} {board['mac']} on {board['port']}")
    return info


def run_test(rec, tel, target, test, timeout):
    ctx = Ctx(rec, test, target)
    rec.scope = {"target": target.name, "test": test["id"]}
    rec.state["current"] = {"target": target.name, **test, "started": time.time(), "checks": ctx.checks}
    rec.push("current", rec.state["current"])
    rec.log(f"START {test['id']} {test['title']}")
    started, t0 = now(), time.time()
    out = {}

    def body():
        try:
            fid = test["id"].replace("-", "_")
            on_board = target.board and getattr(target, "b_" + fid, None)
            (on_board or getattr(target, "t_" + fid))(ctx)
            if not ctx.checks:
                out.update(status=ERROR, reason="test made no checks")
            elif all(c["ok"] for c in ctx.checks):
                sim = ctx.simulated and catalog.needs_board(test)
                out.update(status=SIM_PASS if sim else PASS, reason=None)
            else:
                out.update(status=FAIL, reason="; ".join(c["name"] for c in ctx.checks if not c["ok"]))
        except Missing as e:
            out.update(status=MISSING, reason=str(e))
        except Blocked as e:
            out.update(status=BLOCKED, reason=str(e))
        except Review as e:
            out.update(status=REVIEW, reason=str(e))
        except Exception as e:
            out.update(status=ERROR, reason=f"{type(e).__name__}: {e}", traceback=traceback.format_exc())

    th = threading.Thread(target=body, daemon=True)
    th.start()
    th.join(timeout)
    if th.is_alive():
        res = {"status": ERROR, "reason": f"timed out after {timeout}s"}
    else:
        res = dict(out)
    t1 = time.time()
    ctx.close()
    result = {"target": target.name, **test, **res, "actor": ctx.actor,
              "started": started, "finished": now(), "duration_s": round(t1 - t0, 3),
              "checks": list(ctx.checks), "metrics": dict(ctx.metrics), "evidence": list(ctx.evidence),
              "notes": list(ctx.notes), "usage": tel.window(t0, t1)}
    if target.board and ctx.actor in (target.board.label, f"host script + {target.board.label}"):
        result["wifi_ping"] = target.board.wifi_quality(t0, t1)
    rec.log(f"{result['status']} {test['id']} in {result['duration_s']}s" +
            (f": {result['reason']}" if result["reason"] else ""),
            level="error" if result["status"] in (FAIL, ERROR) else "info", source="result")
    return result


def save_result(rec, result):
    write_json(rec.dir / "results" / result["target"] / f"{result['id']}.json", result)
    rec.state["results"].setdefault(result["target"], {})[result["id"]] = result
    rec.push("result", result)


def write_summary(rec):
    st = rec.state
    write_json(rec.dir / "summary.json", {
        "run": st["run"], "status_help": STATUS_HELP,
        "targets": {t: {"info": st["target_info"].get(t), "counts": Counter(r["status"] for r in rs.values()),
                        "results": {i: {k: r[k] for k in ("title", "group", "by", "actor", "status", "reason",
                                                          "duration_s", "metrics")} for i, r in rs.items()}}
                    for t, rs in st["results"].items()}})


def set_run(rec, **kw):
    rec.state["run"].update(kw)
    write_json(rec.dir / "run.json", rec.state["run"])
    rec.push("run", rec.state["run"])


def load_results(d):
    out = {}
    for f in sorted((d / "results").glob("*/*.json")):
        r = json.loads(f.read_text())
        out.setdefault(r["target"], {})[r["id"]] = r
    return out


def view(d, cfg, no_open):
    rec = Recorder(d)
    summ = json.loads((d / "summary.json").read_text()) if (d / "summary.json").exists() else {"targets": {}}
    rec.state = {"run": json.loads((d / "run.json").read_text()), "catalog": catalog.TESTS, "status_help": STATUS_HELP,
                 "results": load_results(d), "current": None, "viewing": True,
                 "target_info": {k: v["info"] for k, v in summ["targets"].items()}}
    if (d / "events.jsonl").exists():
        for line in (d / "events.jsonl").read_text().splitlines()[-1500:]:
            rec.recent.append(json.loads(line))
    keep_up(rec, cfg, no_open)


def keep_up(rec, cfg, no_open):
    url = f"http://localhost:{cfg['dashboard_port']}"
    serve(rec, cfg["dashboard_port"], lambda: None)
    print(f"\nDashboard: {url}  (Ctrl+C to quit)")
    if not no_open:
        webbrowser.open(url)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass


def main():
    a = parse()
    cfg = load_cfg()
    if a.setup:
        from .setup import main as setup
        return setup()
    if a.quick:
        cfg.update(quick=True, b1_stage_s=5, power_cut_wait_s=1, l1={**cfg["l1"], "seconds": 10})
    if a.view:
        return view(find_run(a.view), cfg, a.no_open)

    targets = a.targets.split(",") if a.targets else cfg["targets"]
    ids = [t["id"] for t in catalog.TESTS]
    only = a.only.split(",") if a.only else ids
    if bad := [i for i in only if i not in ids]:
        sys.exit(f"Unknown test IDs: {', '.join(bad)}")
    for t in targets:
        if not (ROOT / "suite/targets" / f"{t}.py").exists():
            sys.exit(f"Unknown target: {t}")

    if a.resume:
        d = find_run(a.resume)
        old = json.loads((d / "run.json").read_text())
        targets, only = old["targets"], old["selected"]
    else:
        stamp, n = datetime.now().strftime("%Y%m%d-%H%M%S"), 1
        d = ROOT / "runs" / stamp
        while True:
            try:
                d.mkdir(parents=True)  # never share a folder with a run started in the same second
                break
            except FileExistsError:
                n += 1
                d = ROOT / "runs" / f"{stamp}-{n}"
    rec = Recorder(d)
    rec.state = {"run": {"id": d.name, "started": now(), "started_t": time.time(), "finished": None,
                         "status": "running", "targets": targets, "selected": only, "config": cfg},
                 "catalog": catalog.TESTS, "status_help": STATUS_HELP, "current": None, "target_info": {},
                 "results": load_results(d) if a.resume else {}, "telemetry": None}
    stop = threading.Event()

    def ask_stop():
        rec.log("stop requested: finishing the current test, then tearing down", level="warn")
        stop.set()

    try:
        serve(rec, cfg["dashboard_port"], ask_stop)
    except OSError as e:
        sys.exit(f"Dashboard port {cfg['dashboard_port']} is not free ({e}). Is another run open?")
    url = f"http://localhost:{cfg['dashboard_port']}"
    print(f"Dashboard: {url}\nResults:   {d}\n")
    if not a.no_open:
        webbrowser.open(url)

    # closing the terminal or `kill` must still tear down and wipe the Wi-Fi login off the board
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    tel = Telemetry(rec)
    status, target, board, no_board = "finished", None, None, "no board connected"
    try:
        info = preflight(rec, cfg)
        set_run(rec, host=info)
        if info["board"] and (a.no_board or not any(catalog.needs_board(t) or t["id"] == "L1" for t in catalog.TESTS if t["id"] in only)):
            no_board = "board not used in this run"
        elif info["board"]:
            b = None
            try:
                b = (ExternalDevice if info["board"]["external"] else Board)(rec, cfg, info["board"])
                set_run(rec, board=b.prepare())
                board = b
                rec.log("board is ready", source="board")
            except Exception as e:
                no_board = str(e)
                rec.log(f"board not usable: {e}", level="error", source="board", trace=traceback.format_exc())
                if b:
                    b.close()
        rec.state["no_board"] = None if board else no_board
        for name in targets:
            tests = [t for t in catalog.TESTS if t["id"] in only]
            done = rec.state["results"].get(name, {})
            tests = [t for t in tests if done.get(t["id"], {}).get("status") in (None, ERROR)
                     or done[t["id"]].get("setup_failed")]
            if not tests or stop.is_set():
                continue
            rec.scope = {"target": name, "test": None}
            target, lock, setup_error, began = None, None, None, time.time()
            try:  # whatever goes wrong with one target, the others still get their turn
                # two runs on one target would use, and remove, the same containers
                lock = open(Path(tempfile.gettempdir()) / f"e2e-suite-{os.getuid()}-{name}.lock", "w")
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise Blocked(f"another run is testing {name} right now; run it again when that has finished") from None
                target = importlib.import_module(f"suite.targets.{name}").Target(rec, tel, cfg, d)
                target.board, target.no_board = board, no_board
                rec.state["target_info"][name] = target.up()
                rec.state["target_info"][name]["install_s"] = round(time.time() - began, 1)
                rec.state["ui"] = {"name": name, **(target.ui or {})}
                rec.push("ui", rec.state["ui"])
                rec.push("target", {"name": name, "info": rec.state["target_info"][name]})
            except Exception as e:
                setup_error = str(e) if isinstance(e, Blocked) else f"target did not start: {type(e).__name__}: {e}"
                rec.log(f"setup failed: {setup_error}", level="error", trace=traceback.format_exc())
            for t in tests:
                if stop.is_set():
                    status = "stopped"
                    break
                if setup_error:
                    save_result(rec, {"target": name, **t, "status": BLOCKED, "reason": setup_error,
                                      "actor": None, "started": now(), "finished": now(), "duration_s": 0, "checks": [],
                                      "metrics": {}, "evidence": [], "notes": [], "usage": None, "setup_failed": True})
                    continue
                save_result(rec, run_test(rec, tel, target, t, getattr(target, "timeouts", {}).get(t["id"]) or cfg["slow_test_timeout_s"].get(t["id"], cfg["test_timeout_s"])))
                write_summary(rec)
            rec.scope = {"target": name, "test": None}
            write_summary(rec)
            if target:
                report.after_target(rec, tel, target, began)
                try:
                    target.down()
                except Exception as e:
                    rec.log(f"could not tear down {name} completely: {e!r}", level="error", trace=traceback.format_exc())
            if lock:
                lock.close()
            rec.state["ui"] = None
            rec.push("ui", None)
            target = None
        if stop.is_set():
            status = "stopped"
    except KeyboardInterrupt:
        status = "stopped"
        rec.log("interrupted", level="warn")
    except Exception as e:
        status = "crashed"
        rec.log(f"runner crashed: {e!r}", level="error", trace=traceback.format_exc())
    finally:
        rec.state["current"] = rec.state["ui"] = None
        rec.push("current", None)
        rec.push("ui", None)
        if target:
            target.down()
        if board:
            board.close()
        if tel:
            tel.close()
        rec.scope = {"target": None, "test": None}
        set_run(rec, finished=now(), finished_t=time.time(), status=status)
        write_summary(rec)
    if a.cleanup:
        cleanup_leftovers(rec, d, rec.state.get("target_info"))
    counts = Counter(r["status"] for rs in rec.state["results"].values() for r in rs.values())
    rec.log(f"run {status}: " + ", ".join(f"{v} {k}" for k, v in counts.items()))
    print(f"\nSummary: {d / 'summary.json'}")
    if not a.exit:
        print(f"Dashboard stays up at {url}  (Ctrl+C to quit)")
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
    rec.close()
    sys.exit(1 if status != "finished" or counts[FAIL] or counts[ERROR] or
             any(r.get("setup_failed") for rs in rec.state["results"].values() for r in rs.values()) else 0)


if __name__ == "__main__":
    main()
