# Contributing

Reports from boards and computers marked "not tested yet" in the README help most. Include `run.json` and the failing file from
`runs/<run>/results/`. Check them first: they hold local network addresses and your board's MAC address.

## Before a pull request

```sh
.venv/bin/python -m unittest discover tests                # no Docker, no hardware
./run.sh --no-board --quick --targets mosquitto            # the real thing, without a device
.venv/bin/python -m suite.board ESP32-C3                   # if you changed the firmware
```

## Add a platform or broker

1. Add its Compose file in `targets/<name>/`. Pin the image version and bind ports to 127.0.0.1 unless the board needs them.
2. Write `suite/targets/<name>.py` with a class `Target`. Fill in the hooks at the top of `broker.py`, `platform.py` or `tool.py`; the
   tests themselves are shared. `mosquitto.py` is the smallest example.
3. Add the name to `targets` in `config.json`.

A feature the product does not have is `Missing`, with the evidence. Something that could not be run here is `Blocked`. Keep `FAIL` for
the product really doing the wrong thing.

## Add a chip

Add a row to `CHIPS` in `suite/board.py` and to the build list in `.github/workflows/ci.yml`.
