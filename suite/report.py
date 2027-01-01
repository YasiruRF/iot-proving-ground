"""After each target: a screenshot of its web page and a developer-experience sheet (section 5 of the plan).
Measured facts are filled in; the 1-5 scores are a person's judgement and stay empty."""
import json
import shutil
import subprocess
import time
import traceback
from collections import Counter
from pathlib import Path

from .core import BLOCKED, ERROR, FAIL, MISSING, write_json

# Obstacles met while each adapter was written and checked, in January 2027
FRICTION = {
    "thingspanel": ["Its installer has to run twice: the first pass fails because tables appear only after the backend has started",
                    "Commands reach only devices on its broker's list; refreshing that list restarts the broker",
                    "Its add-on manager needs control of Docker, which amounts to full control of the computer; left out here",
                    "A rule's 'targets' are not the devices that trigger it; those belong in the condition group's 'trigger_scope'. Without it the rule fires for every device; put at the top of the rule it is accepted but the rule never fires",
                    "It confirms messages marked 'retained' but throws them away without a word",
                    "Two readings that arrive in the same instant overwrite each other, also after both were confirmed",
                    "Once in 12 connections of the real board it kept showing the board as offline although it was connected",
                    "Error messages come in Chinese"],
    "openremote": ["Changing a device account drops that user's connections a few seconds later",
                   "Readings sent without a time replace each other when they arrive in the same millisecond"],
    "magistrala": ["Community Edition allows one rule and one alarm in the whole installation, and storing data already needs that rule",
                   "Message history is not reachable through its own web server; its port has to be opened separately",
                   "An alarm of severity 0 does not clear an alarm, it creates one"],
    "jetlinks": ["Only snapshot images are published", "It exits for good if its search database is not ready yet when it starts",
                 "It opens no MQTT port until a protocol, a network and a gateway have been set up",
                 "Seen once in two load runs: after a reconnect, a late message on the old connection made it switch back to that one. "
                 "The new connection stayed open, but nothing on it was confirmed for over 3 minutes"],
    "iotdc3": ["Its database and queue images have to be built from its source; the published ones are older than the application",
               "Every message carries one value of one point with long internal numbers; a whole JSON reading needs custom handling",
               "'Point write' always fails with the MQTT driver, because it asks for a driver setting that this driver does not have",
               "A new device works only after the driver has taken it on, seconds later; readings sent before that vanish without an error",
               "It stamps readings on arrival and keeps one per timestamp, so a few readings of a fast device are lost without an error",
               "Its API cannot add people to another tenant"],
    "ditto": ["No login page or users of its own: a web server in front has to do that"],
}


def screenshot(rec, target, out):
    url = (target.ui or {}).get("url")
    exe = next(filter(None, map(shutil.which, ("google-chrome", "chromium", "chromium-browser"))), None)
    if not url or not exe:
        return None
    # the snap version of Chromium may only write inside its own folder
    tmp = Path.home() / "snap/chromium/common" if "/snap/" in exe else out.parent
    shot = (tmp if tmp.exists() else out.parent) / f"e2e-{target.name}.png"
    got = subprocess.run([exe, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--ignore-certificate-errors", "--window-size=1400,900",
                    "--virtual-time-budget=8000", f"--screenshot={shot}", url], capture_output=True, timeout=40)
    if not shot.exists():
        rec.log("no screenshot", level="warn", exit=got.returncode, output=got.stderr.decode("utf-8", "replace")[-1000:])
        return None
    shutil.move(shot, out)
    return out.name


def after_target(rec, tel, target, began):
    try:
        _after(rec, tel, target, began)
    except Exception as e:  # a missing picture must never stop a run
        rec.log(f"DX sheet or screenshot failed: {e!r}", level="warn", trace=traceback.format_exc())


def _after(rec, tel, target, began):
    d = rec.dir / "dx"
    d.mkdir(exist_ok=True)
    try:
        shot = screenshot(rec, target, d / f"{target.name}.png")
    except (OSError, subprocess.TimeoutExpired) as e:
        shot = None
        rec.log(f"no screenshot: {e!r}", level="warn")
    info, results = rec.state["target_info"].get(target.name) or {}, rec.state["results"].get(target.name, {})
    by = lambda s: {i: r["reason"] for i, r in results.items() if r["status"] == s}
    use = tel.window(began, time.time())["containers"]
    total = lambda k, m: round(sum((c.get(m) or {}).get(k) or 0 for c in use.values()), 1)
    metric = lambda *names: {f"{i} {k}": v for i, r in results.items() for k, v in (r.get("metrics") or {}).items() if k in names}
    sheet = {"target": target.name, "label": target.label, "version": info.get("version"), "installed_in_s": info.get("install_s"),
             "containers": len(use), "memory_mb": {"average": total("avg", "mem_mb"), "sum_of_peaks": total("max", "mem_mb")},
             "cpu_pct": {"average": total("avg", "cpu_pct"), "sum_of_peaks": total("max", "cpu_pct")},
             "counts": Counter(r["status"] for r in results.values()), "failed": by(FAIL), "missing": by(MISSING), "blocked": by(BLOCKED),
             "kit_errors": by(ERROR), "friction": FRICTION.get(target.name, []), "screenshot": shot, "scores": {}}
    write_json(d / f"{target.name}.json", sheet)
    pick = lambda what, *ids: "; ".join(f"{i}: {what[i]}" for i in ids if i in what)
    fails, gone = sheet["failed"], sheet["missing"]
    line = lambda *c: "| " + " | ".join(str(x or "").replace("|", "/").replace("\n", " ") for x in c) + " |"
    rows = [
        ("1. Setup & Install", f"{info.get('install_s') or '?'} s, {len(use)} containers", "; ".join(sheet["friction"]) or pick(sheet["blocked"], *list(sheet["blocked"])[:1])),
        ("2. Documentation & Language", "", ""),
        ("3. Device Onboarding & Auth", "", pick({**gone, **fails}, "D1", "D2", "T1a", "T1b")),
        ("4. Debugging & Observability", "", pick({**gone, **fails}, "A1", "VAL1", "R3")),
        ("5. OTA & Failure Recovery", json.dumps(metric("server_back_after_s", "device_back_after_s", "relogin_lockout_s")),
         pick({**gone, **fails}, "H1", "H2", "H3", "H4", "F0", "F1", "F2", "F3")),
        ("6. Resource Footprint & Stability", f"avg {sheet['memory_mb']['average']} MB, {sheet['cpu_pct']['average']} % CPU",
         f"peaks added up: {sheet['memory_mb']['sum_of_peaks']} MB, {sheet['cpu_pct']['sum_of_peaks']} % CPU; " + pick(fails, "L1", "B1", "B2", "B3")),
        ("7. Overall Verdict", ", ".join(f"{v} {k}" for k, v in sheet["counts"].items()), ""),
    ]
    text = [f"# {target.label}: developer experience", "", f"Version: {info.get('version') or 'unknown'}", "",
            "Measured columns are filled in by the suite. Scores (1 = painful, 5 = effortless) are yours to give.", "",
            line("Category", "Score (1-5)", "Time / Metric", "Evidence & Notes"), line("---", ":---:", "---", "---"), *(line(c, "", m, n) for c, m, n in rows), "",
            "## Failed", "", *(f"- {i}: {r}" for i, r in fails.items()), "" if fails else "None.", "", "## Missing", "",
            *(f"- {i}: {r}" for i, r in gone.items()), "" if gone else "None."]
    if shot:
        text += ["", "## First page", "", f"![{target.label}]({shot})", "", "Taken automatically without logging in."]
    (d / f"{target.name}.md").write_text("\n".join(text) + "\n")
    rec.log(f"DX sheet written: dx/{target.name}.md", screenshot=shot)
