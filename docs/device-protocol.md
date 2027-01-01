# Bring your own device

Any device with a serial port and an MQTT client can take part: a Pico W, an STM32 with Ethernet, a Raspberry Pi. It runs your own
firmware and follows the small protocol below. [`examples/reference_device.py`](../examples/reference_device.py) is a complete
implementation in plain Python; you can run it on your computer to see every message.

Add the device with `./run.sh --setup`, or write `boards.json` yourself:

```json
{"devices": [{"type": "external", "name": "My Pico W", "port": "/dev/ttyACM0", "baud": 115200}]}
```

The suite never erases or flashes such a device.

## The line format

One JSON object per line, in both directions. The suite sends commands (`{"cmd": ...}`), the device sends events (`{"ev": ...}`).
Anything else the device prints is logged and ignored. An empty line must be ignored.

Write events without spaces and with `ev` first, because the suite looks for `{"ev"`.

Every event has a number `i`. It starts at 1 after each restart and goes up by one per event. `stats` does not count up; it repeats the
latest number, so the suite notices a lost line and asks for it with `resend`.

## Commands the device must handle

| Command | What to do |
|---|---|
| `cfg` | Save everything in it permanently, send `cfg_saved`, restart, and connect with it |
| `forget` | Erase the saved `cfg` including the Wi-Fi login, send `forgotten`, restart |
| `reboot` | Restart at once, without closing the MQTT connection properly |
| `time` `{"ms": ...}` | Set the clock (Unix time in ms), send `time_set`. Send no readings before this |
| `resend` `{"from": a, "to": b}` | Print those events again, if still kept. Keep the last 12 |

### Settings in `cfg`

| Key | Meaning |
|---|---|
| `wifi_ssid`, `wifi_password` | The network to join |
| `host`, `port`, `cid`, `user`, `mqtt_password`, `keepalive` | The MQTT login |
| `ca` | PEM certificate. If present, connect over TLS and check the server with it |
| `t_tele`, `t_attr`, `t_status`, `t_cmd`, `t_conf`, `t_ack` | Topics. Leave out whatever is missing or empty |
| `wrap` | Envelope around a reading: replace `%BODY%` with the reading and `%TS%` with its time in ms |
| `w_attr`, `w_ack` | The same for metadata and replies, with `%BODY%` |
| `attr_retain` | 1 (default): publish the metadata retained |
| `interval_ms` | Time between readings, default 1000. Must survive a restart |

## Events the device must send

| Event | When, and its fields |
|---|---|
| `hello` | After every start: `fw` (version), `reset` (`POWERON` after a power cut), `boots` (counter that survives power cuts), `nvs_ok` (storage works), `cfg` (settings present), `cid`, `interval_ms`, `mac`, `caps` |
| `cfg_saved` | `ok` |
| `wifi_up` / `wifi_down` | On the network: `ip`, `at_ms` (ms since start). Use it for Ethernet too |
| `mqtt_up` / `mqtt_down` | `at_ms`. Send `mqtt_up` only when the subscriptions are confirmed |
| `mqtt_refused` | `code` 4 (wrong login) or 5 (not authorised) |
| `mqtt_error` | Any other connection problem |
| `interval` | `ms`, after the interval was changed over MQTT |
| `time_set`, `forgotten` | As above |
| `stats` | Once a second: `up_ms`, `mqtt`. Shown on the dashboard if present: `cpu0`, `cpu1`, `heap`, `heap_total`, `largest` (bytes), `rssi` |

## What to publish

- **Readings** to `t_tele`, QoS 1, every `interval_ms`. Keep them while the server is away and send them later:
  `{"seq":1,"ts_ms":1700000000000,"temp":27.5,"hum":61.5,"vib":0.4,"batt":3.9,"heap_free":200000,"boot":7,"stage":0}`.
  `seq` starts at 1 after a restart; `boot` is the boot counter.
- **Status** to `t_status`, retained, QoS 1: `online` after connecting, and `offline` as the last will.
- **Metadata** to `t_attr` after connecting: `{"fw_version":"...","chip":"...","mac":"...","boot":7,"reset":"POWERON"}`.

## What arrives on `t_cmd` and `t_conf`

Platforms nest the same command differently, so look for these keys at any depth:

- `led` (`on` / `off`) with `id`: switch a pin, read it back, and answer on `t_ack` with `{"id":"...","led":"on","gpio":1}`.
  Replace `%RID%` in the topic with the last part of the topic the command came in on.
- `interval_ms`: change and save the interval, then send `interval`.

Invalid JSON must not disturb the device.

## Optional abilities

List the ones you have in `caps`. Tests that need a missing one are marked BLOCKED, never failed.

| In `caps` | Command and behaviour | Used by |
|---|---|---|
| `stage` | `{"n","rate","secs","count","pad"}`: make `rate` readings a second (0 = as fast as possible) for `secs`, or until `count`, padded to `pad` bytes. Mark them with `"stage": n`. Wait for the confirmations, then send `stage_end` with `n, ms, first_seq, last_seq, made, acked, unacked, disconnects` | Delivery tests |
| `load` | `stage` also takes `cpu` (1: 100%, 2: 90% above networking), `heap` (bytes to leave free) and `drop` (seconds without Wi-Fi), and `stage_end` has `cpu0, heap_min, heap_after` | 12-stage stress test |
| `heat` | `{"add": 40}`: add this to the temperature, for the alarm tests | Alarms |
| `raw` | `{"text": "..."}`: publish this text unchanged to `t_tele` | Malformed data |
| `info` | Answer with an `info` event holding any facts worth recording | Stress baseline |

The firmware update tests and "offline while held in reset" always need the suite's own ESP32 firmware.
