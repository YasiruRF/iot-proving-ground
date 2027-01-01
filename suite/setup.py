"""./run.sh --setup: find the device, store the Wi-Fi login, install PlatformIO if it is missing."""
import getpass
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from serial.tools import list_ports

from .board import CHIPS, ROOT, family, find_pio, read_secrets


def ask(text, default=""):
    return input(f"{text}{f' [{default}]' if default else ''}: ").strip() or default


def yes(text):
    return ask(f"{text} (y/n)", "n").lower().startswith("y")


def stable(port):
    """The name that stays the same when the port number changes (Linux)."""
    for p in Path("/dev/serial/by-id").glob("*"):
        if p.resolve() == Path(port).resolve():
            return str(p)
    return port


def parse_chip(text):
    """Chip, MAC and flash size from esptool's output."""
    get = lambda pat: (m[1].strip() if (m := re.search(pat, text)) else None)
    return get(r"Chip is (ESP32[^\s(]*)"), get(r"MAC: ([0-9a-f:]{17})"), get(r"flash size: (\w+)")


def probe(port):
    r = subprocess.run([sys.executable, "-m", "esptool", "--port", port, "flash_id"], capture_output=True, text=True, timeout=60)
    return parse_chip(r.stdout)


def device():
    ports = [p for p in list_ports.comports() if p.vid is not None]
    if not ports:
        print("No USB serial device found. Plug one in and run this again, or use --no-board.")
        return None
    for i, p in enumerate(ports, 1):
        print(f"  {i}. {p.device}  {p.description}")
    pick = ask("Which one is the test device?", "1")
    if not pick.isdigit() or not 1 <= int(pick) <= len(ports):
        print("No such device.")
        return None
    p = ports[int(pick) - 1]
    base = {"port": p.device, "by_id": stable(p.device)}
    if not yes("Is it an ESP32 that this suite may ERASE and flash with its test firmware?"):
        print("Then it must run its own firmware that follows docs/device-protocol.md.")
        return {"type": "external", "name": ask("Name for it", "My device"), **base, "baud": int(ask("Baud rate", "115200"))}
    chip, mac, flash = probe(p.device)
    if not chip:
        print("No ESP32 answered. Hold its BOOT button, or check that no other program uses the port.")
        return None
    print(f"Found {chip}, {mac}, {flash} flash")
    if family(chip) not in CHIPS:
        print(f"There is no test firmware for {family(chip)} yet. Supported: {', '.join(CHIPS)}")
        return None
    return {**base, "chip": {"type": chip, "mac": mac}, "flash": {"size": flash}, "native_usb": p.vid == 0x303A}


def main():
    f = ROOT / "boards.json"
    if not f.exists() or yes("boards.json exists. Replace it?"):
        if d := device():
            f.write_text(json.dumps({"devices": [d]}, indent=2) + "\n")
            print("Saved boards.json")
    s = ROOT / "secrets.env"
    if not read_secrets().get("WIFI_SSID") or yes("A Wi-Fi login is stored. Replace it?"):
        ssid = ask("Wi-Fi name (2.4 GHz; empty to skip)")
        if ssid:
            pw = getpass.getpass("Wi-Fi password (not shown): ")
            with os.fdopen(os.open(s, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
                out.write(f'WIFI_SSID="{ssid}"\nWIFI_PASSWORD="{pw}"\n')
            print("Saved secrets.env (kept out of git)")
    if not find_pio() and yes("PlatformIO builds the ESP32 firmware and is missing. Install it into .venv?"):
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "platformio"], check=True)
    print("Ready. A quick first run: ./run.sh --targets mosquitto --quick")
