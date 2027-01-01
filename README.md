# IoT end-to-end test suite

Runs the same 52 tests (connection and security, data, MQTT features, commands and alarms, firmware updates, stress)
against IoT platforms, MQTT brokers and companion tools. Each one is started in Docker, tested, and removed again.
A classic ESP32 on USB can take part; without one, devices are simulated and the board-only tests are marked BLOCKED.

## Run it

Needs Linux, Python 3.12, Docker with Compose, OpenSSL, `make`, and PlatformIO (`pio`) if you use a board. Chromium or Chrome is
used for screenshots if it is there. Plan for 16 GB of free memory and about 50 GB of disk for all images. The first run downloads
them; a full run takes roughly 4 to 6 hours.

```sh
./run.sh                                   # everything in config.json, with a live dashboard at http://localhost:8800
./run.sh --targets mosquitto,thingsboard   # only these
./run.sh --only M1,C1,B3                   # only these tests
./run.sh --no-board --quick                # no ESP32, shorter load tests
./run.sh --resume latest                   # carry on a stopped run
./run.sh --view latest                     # look at finished results again
```

The dashboard has CPU, GPU and memory dials, the current test, results, the live log, and a button that opens the
platform being tested.

### The power-cut test needs you

For test H3-PWR the dashboard shows an alert, with sound, that asks you to unplug the ESP32 and plug it back in. It comes once for each
target that can show whether a device is online, about 10 times in a full run. Nobody there? After 3 minutes the test is marked BLOCKED and
the run goes on. To do them all in one sitting: `./run.sh --only H3-PWR`. Click "Test the alert" once after opening the dashboard, because
browsers only allow sound after a click.

## Use your own ESP32

1. Copy `secrets.env.example` to `secrets.env` and fill in a 2.4 GHz Wi-Fi network.
2. Copy `boards.example.json` to `boards.json` and fill in the device name from `ls /dev/serial/by-id/`.

**The suite overwrites the board's firmware and erases its flash.** The Wi-Fi details are sent over USB for each run and wiped
from the board afterwards. The computer and the board must be on the same network.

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

- `config.json`: targets, ports, test lengths
- `suite/catalog.py`: the 52 tests
- `suite/targets/`: one adapter per target; `broker.py`, `platform.py` and `tool.py` hold the shared tests
- `targets/`: the Docker Compose file of each target
- `firmware/`: the ESP32 test firmware, including the deliberately broken versions for the rollback tests

To add a target, write an adapter that fills in the hooks at the top of the matching shared file, and add a Compose file.

`targets/thingspanel/vendor`, `targets/magistrala/vendor` and `targets/iotdc3/vendor` are unchanged installer files of those projects
under their own licences; see the `NOTICE.md` in each. Some images have licences of their own. VerneMQ starts only after you accept its licence (`accept_vernemq_eula` in `config.json`).
