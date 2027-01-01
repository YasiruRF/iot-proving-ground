"""NanoMQ again, with queue, retry and storage settings chosen for weak links and restarts."""
from . import nanomq


class Target(nanomq.Target):
    name, label = "nanomq_tuned", "NanoMQ (tuned)"
    tuned = "larger message queue, quicker retries, 1.5x keepalive, SQLite persistence"
    MQTT = """
    property_size = 32
    max_topic_alias = 1024
    max_packet_size = 1MB
    max_mqueue_len = 65535
    retry_interval = 5s
    keepalive_multiplier = 1.5
    max_inflight_window = 2048
    max_awaiting_rel = 30s
    await_rel_timeout = 30s"""
    EXTRA = 'sqlite { disk_cache_size = 102400, mounted_file_path = "/data/", flush_mem_threshold = 100, resend_interval = 5000 }'
