"""The 52 tests of the strengthened plan, in plan order.

by: B = physical board, C = host script, UI = manual browser check.
A test that needs the board can only earn SIM_PASS when a simulated device ran it.
"""
G = ["Connection & security", "Data & storage", "MQTT broker features",
     "Commands, rules & alarms", "Firmware updates", "Stress & load"]

_T = [
    (0, "D1", "Create device with unique credentials", "C", "Device created via API; its credentials work"),
    (0, "D2", "Auto-provisioning", "B/C", "Unregistered device obtains credentials automatically"),
    (0, "A1", "Wrong login refused", "B", "Rejected cleanly; error logged on the server"),
    (0, "T1a", "Unauthenticated access rejected", "C", "Protected endpoints refuse access without a login"),
    (0, "T1b", "Cross-tenant isolation", "C", "Tenant B cannot read, modify or command tenant A's device"),
    (0, "H1", "Online presence", "B+UI", "Shows online within the expected timeout"),
    (0, "H3", "Offline after USB halt", "B+UI", "Shows offline after keepalive expiry"),
    (0, "H3-PWR", "Offline after real power cut", "B+UI", "Offline after the cut; clean cold-boot reconnect; NVS intact"),
    (0, "H5", "Quick restart presence", "B+UI", "Recovers after a rapid reset with accurate status"),
    (0, "H2", "Server restart recovery", "B", "Device reconnects by itself after a server restart"),
    (0, "H4", "Re-login while old socket is open", "C/B", "Login works; exact lockout time recorded"),
    (1, "M1", "MQTT sensor telemetry", "B", "All seq IDs delivered and stored"),
    (1, "A2", "Device metadata / firmware version", "B", "Reported version and attributes are visible"),
    (1, "V1", "Live data stream (WebSocket)", "B+C", "Live updates arrive in real time with matching seq"),
    (1, "V3", "Historical data retrieval", "C+UI", "Stored history matches the exact seq count sent"),
    (1, "P1", "HTTP ingestion", "C/B", "Reading accepted and stored like MQTT"),
    (1, "P2", "CoAP ingestion", "C/B", "Reading accepted and stored"),
    (1, "G1", "Device behind a gateway", "C/B", "Telemetry attributed to the child device"),
    (1, "V2", "Dashboard creation via API", "C", "Created dashboard renders in the UI"),
    (1, "VAL1", "Malformed / out-of-range payload", "B", "Rejected or logged without crashing ingestion"),
    (2, "M2", "Retained message for late subscriber", "B+C", "New subscriber receives the last saved value"),
    (2, "M3", "MQTT 5 custom user property", "C", "Property preserved end to end"),
    (2, "M4", "Shared subscription (40 msgs / 2 subs)", "C", "40 received in total, split across both"),
    (2, "M5", "Offline queued messages (20 msgs)", "C", "Delivered upon reconnect"),
    (2, "M6", "QoS 2 exactly-once delivery", "C", "Exactly 1 delivery per message"),
    (2, "M7", "Retained value across broker restart", "C", "Value still present after restart"),
    (3, "C1", "Send command to device", "B+UI", "Device executes the command and acknowledges"),
    (3, "C0", "Command to newly created device", "B", "Delivered without a manual sync hack"),
    (3, "C2", "Remote config change (interval)", "B", "Device switches interval and persists it"),
    (3, "C3", "Sync new device without disconnect", "B", "Existing connection stays up"),
    (3, "R1", "Threshold rule on temperature", "B+C", "Rule fires when temperature crosses the limit"),
    (3, "R2a", "Alarm creation & clearing", "C+UI", "Alarm appears and clears on recovery"),
    (3, "R3", "Broken rule isolation", "C", "An invalid rule does not stop valid rules"),
    (3, "R2b", "5-second rolling average", "C", "Accurate windowed aggregation"),
    (3, "H2-R", "Rule persistence after restart", "C", "Rule still fires after a restart"),
    (3, "X1", "Provision flow/stream/project via API", "C", "Automated import succeeds"),
    (3, "T2", "Desired vs. reported state", "C/B", "Pending desired state kept until the device reports"),
    (3, "S1", "Query device by latest value", "C", "Returns the matching device(s)"),
    (4, "F0", "Built-in OTA service check", "C", "Presence, licence and API documented"),
    (4, "F1", "Install good firmware", "B", "Updates, boots, reports the new version"),
    (4, "F2", "Crashing firmware rollback", "B", "Rolls back to the previous image"),
    (4, "F3", "Silent-hang firmware rollback", "B", "Rolls back; server flagging recorded"),
    (4, "F3b", "Wrong broker/credential rollback", "B", "Rolls back; timeout exceeds the re-login delay"),
    (4, "F4", "Staged rollout (10 simulated devices)", "C", "Updates in defined waves"),
    (4, "F5", "Auto-stop on reported errors", "C", "Rollout halts after the error threshold"),
    (4, "F6", "Auto-stop on silent devices", "C", "Rollout halts when updated devices go silent"),
    (5, "B1", "12-stage CPU & RAM stress", "B", "Every message confirmed and, on platforms, stored"),
    (5, "B1-TLS", "12-stage stress over TLS", "B", "Same checks with encryption enabled"),
    (5, "B2", "500 fast readings without timestamps", "C", "Count stored vs. sent"),
    (5, "B3", "500 fast readings with timestamps", "C", "All 500 stored"),
    (5, "L1", "1,000 msg/s from 200 devices", "C", "Zero drops, lag under 5 s"),
    (5, "NET1", "Flaky Wi-Fi / packet loss (5–10%)", "B", "Telemetry recovers; OTA does not brick the device"),
]
TESTS = [{"id": i, "group": G[g], "title": t, "by": by, "criteria": c} for g, i, t, by, c in _T]
assert len(TESTS) == 52


def needs_board(test):
    """True unless the plan lets a host script do it alone (C, C+UI, C/B, B/C)."""
    return "B" in test["by"] and "/" not in test["by"]
