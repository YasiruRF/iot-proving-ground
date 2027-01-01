# IoT end-to-end test suite

Runs the same 52 tests (connection and security, data, MQTT features, commands and alarms, firmware updates, stress)
against IoT platforms, MQTT brokers and companion tools. Each one is started in Docker, tested, and removed again.
A classic ESP32 on USB can take part; without one, devices are simulated and the board-only tests are marked BLOCKED.

## Run it

Needs Linux, Python 3.12, Docker with Compose, OpenSSL, and PlatformIO (`pio`) if you use a board.

```sh
./run.sh                                   # everything in config.json, with a live dashboard at http://localhost:8800
./run.sh --targets mosquitto,thingsboard   # only these
./run.sh --only M1,C1,B3                   # only these tests
./run.sh --no-board --quick                # no ESP32, shorter load tests
./run.sh --resume latest                   # carry on a stopped run
./run.sh --view latest                     # look at finished results again
```

The dashboard has CPU, GPU and memory gauges, the current test, results, the live log, and a button that opens the
platform being tested.

## Use your own ESP32

1. Copy `secrets.env.example` to `secrets.env` and fill in a 2.4 GHz Wi-Fi network.
2. Copy `boards.example.json` to `boards.json` and fill in the device name from `ls /dev/serial/by-id/`.

**The suite overwrites the board's firmware and erases its flash.** The Wi-Fi details are sent over USB for each run and wiped
from the board afterwards. The computer and the board must be on the same network.

## Results

Every run gets its own folder in `runs/`: `summary.json`, one JSON file per test in `results/`, and every MQTT message, HTTP
call, serial line, container log line and usage sample as `.jsonl`.

| Status | Meaning |
|---|---|
| PASS / FAIL | The target did / did not do what the test asks |
| SIM_PASS | Passed with a simulated device, although the test asks for a real board |
| MISSING | The target does not have this feature; the evidence is in the result |
| BLOCKED | Could not be run here, with the reason |
| NEEDS_REVIEW | Unexpected behaviour, a person should look |
| ERROR | The test kit itself failed; says nothing about the target |

## Layout

- `config.json`: targets, ports, test lengths
- `suite/catalog.py`: the 52 tests
- `suite/targets/`: one adapter per target; `broker.py`, `platform.py` and `tool.py` hold the shared tests
- `targets/`: the Docker Compose file of each target
- `firmware/`: the ESP32 test firmware, including the deliberately broken versions for the rollback tests

To add a target, write an adapter that fills in the hooks at the top of the matching shared file, and add a Compose file.

Some images have licences of their own. VerneMQ starts only after you accept its licence (`accept_vernemq_eula` in `config.json`).
