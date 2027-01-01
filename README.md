# IoT Proving Ground

Find out what an IoT platform or MQTT broker really does, with a real device attached.

It runs the same 52 tests (connection and security, data, MQTT features, commands and alarms, firmware updates, stress) against
21 platforms, brokers and tools. Each one is started in Docker, tested, and removed again. Use an ESP32, your own device, or none.

![The live dashboard during a run](docs/dashboard.png)

## Quick start

```sh
git clone https://github.com/YasiruRF/iot-proving-ground && cd iot-proving-ground
./run.sh --no-board --quick --targets mosquitto   # no hardware needed, a few minutes
```

The dashboard opens at http://localhost:8800. With a device on USB:

```sh
./run.sh --setup                           # finds the device, asks for the Wi-Fi login
./run.sh                                   # everything in config.json, roughly 4 to 6 hours
```

More ways to run it:

```sh
./run.sh --targets mosquitto,thingsboard   # only these
./run.sh --only M1,C1,B3                   # only these tests
./run.sh --cleanup                         # wipe suite containers, volumes, images and caches when done (keeps results)
./run.sh --resume latest                   # carry on a stopped run
./run.sh --view latest                     # look at finished results again
```

## What you need

Python 3.12 or newer, Docker with Compose, OpenSSL and `make`. Chromium or Chrome is used for screenshots if it is there. For all
targets, plan for 16 GB of free memory and about 50 GB of disk; Mosquitto alone needs very little.

| Computer | State |
|---|---|
| Linux | Developed and tested here |
| macOS, Windows through WSL2 | Should work, not tested yet. In WSL2, pass the USB device through with `usbipd`, and use mirrored networking so the board can reach the broker |

## Devices

| Device | Support |
|---|---|
| ESP32 (classic) | Tested on real hardware, including firmware updates and power cuts |
| ESP32-S3, ESP32-C3 | The firmware builds; not tried on a real board yet |
| ESP32-S2 | The same, and only through a USB-to-serial chip |
| Any other device | Write firmware that follows the [device protocol](docs/device-protocol.md). A [reference device](examples/reference_device.py) in Python shows all of it |
| None | `--no-board` simulates devices; tests that need a real one are marked BLOCKED |

**On an ESP32, the suite overwrites the firmware and erases what was there.** The Wi-Fi details are sent over USB for each run and wiped
from the board afterwards. The computer and the device must be on the same network. ESP32 boards need a 2.4 GHz one.

If you have one of the untested boards, a report of how it went is very welcome.

### The power-cut test needs you

For test H3-PWR the dashboard shows an alert, with sound, that asks you to unplug the board and plug it back in. It comes once for each
target that can show whether a device is online, about 10 times in a full run. Nobody there? After 3 minutes the test is marked BLOCKED and
the run goes on. To do them all in one sitting: `./run.sh --only H3-PWR`. Click "Test the alert" once after opening the dashboard, because
browsers only allow sound after a click.

## Results

Every run gets its own folder in `runs/`: `summary.json`, one JSON file per test in `results/`, and every MQTT message, HTTP
call, serial line, container log line and usage sample as `.jsonl`. `dx/` has a developer-experience sheet per target with the
measured facts filled in and a screenshot; the 1-5 scores are left for a person.

| Status | Meaning |
|---|---|
| PASS / FAIL | The target did / did not do what the test asks |
| SIM_PASS | Passed with a simulated device, although the test asks for a real board |
| MISSING | The target does not have this feature; the evidence is in the result |
| BLOCKED | Could not be run here, with the reason |
| NEEDS_REVIEW | Unexpected behaviour, a person should look |
| ERROR | The test kit itself failed; says nothing about the target |

## Targets

- **Platforms:** ThingsBoard, ThingsPanel, OpenRemote, Magistrala, JetLinks, IoT DC3
- **Brokers:** Mosquitto, EMQX, VerneMQ, HiveMQ CE, FluxMQ, NanoMQ (default and tuned)
- **Tools:** hawkBit, Node-RED, FUXA, eKuiper, Ditto
- **Listed but BLOCKED:** FastBee, SagooIoT and DGIOT publish no current official image that could be installed

Magistrala's free edition allows one rule and one alarm. The suite stays within that: all devices share one channel, and the alarm
tests edit the one rule and put it back.

## Layout

- `config.json`: targets, ports, test lengths. Put your own changes in `config.local.json`; it wins and stays out of git
- `suite/catalog.py`: the 52 tests
- `suite/targets/`: one adapter per target; `broker.py`, `platform.py` and `tool.py` hold the shared tests
- `targets/`: the Docker Compose file of each target
- `examples/`, `docs/`: the reference device and the device protocol
- `firmware/`: the ESP32 test firmware, including the deliberately broken versions for the rollback tests

To add a target, see [CONTRIBUTING.md](CONTRIBUTING.md).

## Licence

MIT, see [LICENSE](LICENSE). Three folders hold unchanged files of other projects under their own licences:
`targets/thingspanel/vendor` and `targets/iotdc3/vendor` (AGPL-3.0) and `targets/magistrala/vendor` (Apache-2.0); see the `NOTICE.md` in each.

The platforms themselves are downloaded as Docker images under their own terms. VerneMQ's image asks you to accept a licence first. Read
it, and if you agree, put `{"accept_vernemq_eula": true}` in `config.local.json`. Otherwise it is skipped.

Product names belong to their owners. This project is not connected to any of them.
