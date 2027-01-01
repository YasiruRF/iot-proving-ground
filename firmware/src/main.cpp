// Test firmware for the ESP32 family (ESP32, S2, S3, C3). The host drives it with JSON lines over USB serial;
// it reports events the same way and sends its readings over Wi-Fi + MQTT.
// No credentials are compiled in: they arrive over serial, live in NVS, and "forget" wipes them.
#include <Arduino.h>
#include <Preferences.h>
#include <WiFi.h>
#include <cJSON.h>
#include <esp_freertos_hooks.h>
#include <esp_heap_caps.h>
#include <esp_http_client.h>
#include <esp_ota_ops.h>
#include <mbedtls/sha256.h>
#include <mqtt_client.h>
#include <sys/time.h>

enum { V_BASE, V_GOOD, V_CRASH, V_HANG, V_BADCRED };
#ifndef LED_PIN
#define LED_PIN 2
#endif
static const int CORES = portNUM_PROCESSORS, RING = 256, WINDOW = 32;

// Keep a new OTA image unconfirmed until it has proven itself (see health check in loop()).
extern "C" bool verifyRollbackLater() { return true; }

// ---------- output ----------
static SemaphoreHandle_t outLock;
// USB serial can lose a line, so events are numbered ("i") and the last few kept for "resend".
// Stats lines carry the latest number, which reveals a loss within a second.
static const int KEEP = 12;
static char kept[KEEP][640];
static uint32_t evCount;
static void emit(const char *fmt, ...) {
  static char buf[640];
  xSemaphoreTake(outLock, portMAX_DELAY);
  va_list a;
  va_start(a, fmt);
  int n = vsnprintf(buf, sizeof buf - 20, fmt, a);
  va_end(a);
  n = min(n, (int)sizeof buf - 21);
  bool stats = !strncmp(buf, "{\"ev\":\"stats\"", 13);
  if (!stats) evCount++;
  snprintf(buf + n - 1, 20, ",\"i\":%u}", evCount);
  if (!stats) strcpy(kept[evCount % KEEP], buf);
  Serial.println(buf);
  xSemaphoreGive(outLock);
}
static void resend(uint32_t from, uint32_t to) {
  xSemaphoreTake(outLock, portMAX_DELAY);
  for (uint32_t i = from; i <= to && i <= evCount; i++)
    if (evCount - i < KEEP) Serial.println(kept[i % KEEP]);
  xSemaphoreGive(outLock);
}

// ---------- configuration ----------
struct Cfg {
  char ssid[33], wpass[65], host[64], user[160], mpass[200], cid[128];
  char tele[180], attr[180], status[180], cmd[180], ack[180], conf[180];
  char wrap[160];   // platform envelope around a reading, with %TS% and %BODY%; empty = plain
  char wAck[80], wAttr[80];  // the same around replies and metadata, with %BODY%
  char fwUrl[220];  // native OTA: download address with %V% for the version; empty = not used
  char fwTitle[40];
  bool attrRetain;  // brokers need it to keep the metadata; platforms store it themselves
  int port, keepalive, health_s;
  bool tls;
} cfg;
static String ca;
static bool haveCfg;
static volatile uint32_t intervalMs = 1000;
static Preferences nvs;
static uint32_t boots;

static void str(cJSON *j, const char *k, char *out, size_t n) {
  cJSON *v = cJSON_GetObjectItem(j, k);
  strlcpy(out, cJSON_IsString(v) ? v->valuestring : "", n);
}
static double num(cJSON *j, const char *k, double d) {
  cJSON *v = cJSON_GetObjectItem(j, k);
  return cJSON_IsNumber(v) ? v->valuedouble : d;
}
// Platforms nest the same command differently, so look for a key at any depth.
static cJSON *find(cJSON *j, const char *k, int depth = 0) {
  cJSON *v = cJSON_IsObject(j) ? cJSON_GetObjectItem(j, k) : nullptr;
  if (v || depth > 4) return v;
  for (cJSON *c = j ? j->child : nullptr; c; c = c->next)
    if ((cJSON_IsObject(c) || cJSON_IsArray(c)) && (v = find(c, k, depth + 1))) return v;
  return nullptr;
}
static void findStr(cJSON *j, const char *k, char *out, size_t n) {
  cJSON *v = find(j, k);
  if (cJSON_IsNumber(v)) snprintf(out, n, "%.0f", v->valuedouble);
  else strlcpy(out, cJSON_IsString(v) ? v->valuestring : "", n);
}
static volatile float tempAdd = 0;  // serial command "heat": fakes a hot sensor for the alarm tests
static bool loadCfg(const String &s) {
  cJSON *j = cJSON_Parse(s.c_str());
  if (!j) return false;
  str(j, "wifi_ssid", cfg.ssid, sizeof cfg.ssid);
  str(j, "wifi_password", cfg.wpass, sizeof cfg.wpass);
  str(j, "host", cfg.host, sizeof cfg.host);
  str(j, "user", cfg.user, sizeof cfg.user);
  str(j, "mqtt_password", cfg.mpass, sizeof cfg.mpass);
  str(j, "cid", cfg.cid, sizeof cfg.cid);
  str(j, "t_tele", cfg.tele, sizeof cfg.tele);
  str(j, "t_attr", cfg.attr, sizeof cfg.attr);
  str(j, "t_status", cfg.status, sizeof cfg.status);
  str(j, "t_cmd", cfg.cmd, sizeof cfg.cmd);
  str(j, "t_ack", cfg.ack, sizeof cfg.ack);
  str(j, "t_conf", cfg.conf, sizeof cfg.conf);
  str(j, "wrap", cfg.wrap, sizeof cfg.wrap);
  str(j, "w_ack", cfg.wAck, sizeof cfg.wAck);
  str(j, "w_attr", cfg.wAttr, sizeof cfg.wAttr);
  str(j, "fw_url", cfg.fwUrl, sizeof cfg.fwUrl);
  str(j, "fw_title", cfg.fwTitle, sizeof cfg.fwTitle);
  cfg.attrRetain = num(j, "attr_retain", 1) != 0;
  cfg.port = num(j, "port", 1883);
  cfg.keepalive = num(j, "keepalive", 15);
  cfg.health_s = num(j, "health_s", 30);
  cJSON *c = cJSON_GetObjectItem(j, "ca");
  cfg.tls = cJSON_IsString(c);
  if (cfg.tls) ca = c->valuestring;
  cJSON_Delete(j);
  return cfg.ssid[0] && cfg.host[0];
}
static void setInterval_(uint32_t ms) {
  if (ms < 20 || ms > 3600000) return;
  intervalMs = ms;
  nvs.putUInt("ivl", ms);
  emit("{\"ev\":\"interval\",\"ms\":%u}", ms);
}

// ---------- CPU load: sampled by the 1 kHz tick on each core ----------
static volatile uint32_t ticks[2], busy[2];
static TaskHandle_t idleTask[2];
// Plain functions, not a template: GCC drops IRAM_ATTR on templates, and code left in flash
// crashes when the tick fires during a flash write.
static void IRAM_ATTR tickHook0() {
  ticks[0]++;
  if (xTaskGetCurrentTaskHandleForCPU(0) != idleTask[0]) busy[0]++;
}
#if portNUM_PROCESSORS > 1
static void IRAM_ATTR tickHook1() {
  ticks[1]++;
  if (xTaskGetCurrentTaskHandleForCPU(1) != idleTask[1]) busy[1]++;
}
#endif
// ",\"cpu0\":5,\"cpu1\":3", or only cpu0 on a chip with one core
static const char *cpuJson(const int *v) {
  static char b[40];
  int n = snprintf(b, sizeof b, "\"cpu0\":%d", v[0]);
  if (CORES > 1) snprintf(b + n, sizeof b - n, ",\"cpu1\":%d", v[1]);
  return b;
}
static volatile int burnMode;  // 0 off, 1 = 100% below networking, 2 = ~90% above networking
static volatile uint32_t burnUntil;
static TaskHandle_t burner[2];
static void burn(void *) {
  volatile float x = 1;
  for (;;) {
    int m = burnMode;
    if (!m) {
      ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    } else if (m == 1) {
      for (int i = 0; i < 2000; i++) x = x * 1.0001f + 0.1f;
    } else {
      if (burnUntil && (int32_t)(millis() - burnUntil) >= 0) { vTaskDelay(20); continue; }
      int64_t end = esp_timer_get_time() + 18000;
      while (esp_timer_get_time() < end) x = x * 1.0001f + 0.1f;
      vTaskDelay(2);
    }
  }
}
static void setBurn(int m) {
  if (m == burnMode) return;
  if (!m) burnUntil = 0;
  if (m) disableCore0WDT();  // the idle task is starved on purpose
  for (int c = 0; c < CORES; c++) vTaskPrioritySet(burner[c], m == 2 ? 20 : 1);  // lwIP is 18, MQTT 5
  burnMode = m;
  for (int c = 0; c < CORES; c++) xTaskNotifyGive(burner[c]);
  if (!m) enableCore0WDT();
}

// ---------- RAM load ----------
struct Block { Block *next; };
static Block *ballast;
static uint32_t allocFails;
static size_t freeHeap() { return heap_caps_get_free_size(MALLOC_CAP_8BIT); }
static size_t bigBlock() { return heap_caps_get_largest_free_block(MALLOC_CAP_8BIT); }
static void fillTo(size_t target) {
  size_t sz = 4096;
  while (freeHeap() > target + 600 && sz >= 128) {
    size_t want = min(sz, freeHeap() - target);
    Block *b = (Block *)heap_caps_malloc(max(want, (size_t)64), MALLOC_CAP_8BIT);
    if (!b) { sz /= 2; continue; }
    b->next = ballast;
    ballast = b;
  }
}
static void dropBallast() {
  while (ballast) { Block *n = ballast->next; free(ballast); ballast = n; }
}

// ---------- readings: kept in a ring until the server confirms them ----------
struct Reading { uint32_t seq; int64_t ts; float temp; uint32_t heap, sentAt; int mid; uint8_t state, stage; };
static Reading ring[RING];
static volatile uint32_t head, tail;  // indexes only grow; slot = index % RING
static QueueHandle_t ackQ;
static volatile bool up, mqttStarted, timeSet;
static volatile uint32_t sent, acked, enqFail, resent, dropped, downs, inflight;
static esp_mqtt_client_handle_t mqtt;
RTC_NOINIT_ATTR static uint32_t rtcSeq, rtcCheck;  // survives a soft reset, not a power cut

static struct {
  volatile int n;  // 0 = none
  volatile bool sampling;
  float rate;
  int cpu, pad, drop, count, made;
  size_t heap;
  uint32_t start, ms, first, last, acked0, fail0, resent0, dropped0, downs0, ticks0[2], busy0[2], drainFrom;
  size_t heapMin, bigMin;
  int dropState;
} st;

static int64_t nowMs() {
  timeval t;
  gettimeofday(&t, nullptr);
  return (int64_t)t.tv_sec * 1000 + t.tv_usec / 1000;
}

static void netTask(void *) {
  static char body[1400], outer[1600];
  uint32_t next = millis();
  for (;;) {
    int mid;
    while (xQueueReceive(ackQ, &mid, 0) == pdTRUE)
      for (uint32_t i = tail; i != head; i++) {
        Reading &r = ring[i % RING];
        if (r.state == 1 && r.mid == mid) { r.state = 2; acked++; inflight--; break; }
      }
    while (tail != head && ring[tail % RING].state == 2) tail++;

    bool stage = st.n > 0;
    bool due = false, burst = stage && st.rate <= 0;
    if (!mqttStarted || !timeSet) next = millis();
    else if (stage ? st.sampling : true) {
      uint32_t gap = stage ? (burst ? 0 : (uint32_t)(1000 / st.rate)) : intervalMs;
      if (burst) due = head - tail < WINDOW;
      else if ((int32_t)(millis() - next) >= 0) {
        due = true;
        next += gap;
        if ((int32_t)(millis() - next) > (int32_t)gap) next = millis();  // stalled: do not catch up
      }
    } else next = millis();
    if (due) {
      if (head - tail >= RING) dropped++;
      else {
        Reading &r = ring[head % RING];
        r.seq = ++rtcSeq;
        rtcCheck = ~rtcSeq;
        r.ts = nowMs();
        static int64_t lastTs = 0;  // platforms store by time, so no two readings may share one
        if (r.ts <= lastTs) r.ts = lastTs + 1;
        lastTs = r.ts;
        r.temp = 26 + tempAdd + 3 * sinf(r.seq / 20.0f);
        r.heap = freeHeap();
        r.state = 0;
        r.stage = st.n;
        if (stage) {
          if (!st.first) st.first = r.seq;
          st.last = r.seq;
          if (st.count && ++st.made >= st.count) st.sampling = false;
        }
        head++;
      }
    }

    for (uint32_t i = tail; i != head; i++) {
      Reading &r = ring[i % RING];
      // esp-mqtt forgets unconfirmed messages after 30 s; send those again ourselves
      if (r.state == 1 && millis() - r.sentAt > 40000) { r.state = 0; inflight--; resent++; }
      if (r.state || !up || inflight >= WINDOW) continue;
      int n = snprintf(body, sizeof body,
                       "{\"seq\":%u,\"ts_ms\":%lld,\"temp\":%.2f,\"hum\":%.1f,\"vib\":%.2f,\"batt\":%.2f,"
                       "\"heap_free\":%u,\"boot\":%u,\"stage\":%d",
                       r.seq, r.ts, r.temp, 58 + 4 * cosf(r.seq / 30.0f), r.seq % 50 < 5 ? 2.4 : 0.4,
                       3.9 - (r.seq % 1000) / 5000.0, r.heap, boots, r.stage);
      if (st.pad && r.stage == st.n && n < st.pad - 10) {
        n += snprintf(body + n, sizeof body - n, ",\"pad\":\"");
        while (n < st.pad - 2) body[n++] = 'x';
        body[n++] = '"';
      }
      body[n++] = '}';
      const char *msg = body;
      if (cfg.wrap[0]) {
        body[n] = 0;
        size_t o = 0;
        for (const char *w = cfg.wrap; *w && o < sizeof outer - 1;) {
          if (!strncmp(w, "%TS%", 4)) { o += snprintf(outer + o, sizeof outer - o, "%lld", r.ts); w += 4; }
          else if (!strncmp(w, "%BODY%", 6)) { o += snprintf(outer + o, sizeof outer - o, "%s", body); w += 6; }
          else outer[o++] = *w++;
        }
        msg = outer;
        n = min(o, sizeof outer - 1);
      }
      int id = esp_mqtt_client_publish(mqtt, cfg.tele, msg, n, 1, 0);
      if (id < 0) { enqFail++; vTaskDelay(20); break; }
      r.mid = id;
      r.sentAt = millis();
      r.state = 1;
      inflight++;
      sent++;
    }
    vTaskDelay(burst ? 1 : 5);
  }
}

// ---------- OTA ----------
static char otaUrl[300], otaSha[65], otaAuth[160];
static volatile bool otaBusy;
static const char *download() {
  static char buf[1024];
  const esp_partition_t *part = esp_ota_get_next_update_partition(nullptr);
  esp_ota_handle_t ota = 0;
  if (esp_ota_begin(part, OTA_WITH_SEQUENTIAL_WRITES, &ota) != ESP_OK) return "ota begin";
  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  mbedtls_sha256_starts_ret(&sha, 0);
  const char *err = nullptr, *net = nullptr;
  int total = 0, size = 0;
  // A bad link can break the download; pick up where it stopped, up to 8 times.
  for (int attempt = 0; attempt < 8 && !err; attempt++) {
    net = nullptr;
    if (attempt) { emit("{\"ev\":\"ota_resume\",\"at\":%d,\"of\":%d}", total, size); vTaskDelay(2000); }
    esp_http_client_config_t c = {};
    c.url = otaUrl;
    c.timeout_ms = 15000;
    c.buffer_size_tx = 768;
    esp_http_client_handle_t h = esp_http_client_init(&c);
    if (!h) { err = "http init"; break; }
    char range[32];
    snprintf(range, sizeof range, "bytes=%d-", total);
    if (total) esp_http_client_set_header(h, "Range", range);
    if (otaAuth[0]) esp_http_client_set_header(h, "Authorization", otaAuth);
    if (esp_http_client_open(h, 0) != ESP_OK) net = "http connect";
    else {
      int len = esp_http_client_fetch_headers(h), code = esp_http_client_get_status_code(h);
      if (code == 200 && total) err = "server cannot resume";
      else if (code != 200 && code != 206) { if (code >= 400) err = "http status"; else net = "no answer"; }
      else if (!total) size = len;
      while (!err && !net) {
        int n = esp_http_client_read(h, buf, sizeof buf);
        if (n < 0) net = "http read";
        else if (n == 0) { if (size > 0 && total < size) net = "download incomplete"; break; }
        else if (esp_ota_write(ota, buf, n) != ESP_OK) err = "flash write";
        else { mbedtls_sha256_update_ret(&sha, (uint8_t *)buf, n); total += n; }
      }
    }
    esp_http_client_cleanup(h);
    if (!net) break;
  }
  if (!err) err = net;
  uint8_t d[32];
  char hex[65];
  mbedtls_sha256_finish_ret(&sha, d);
  mbedtls_sha256_free(&sha);
  for (int i = 0; i < 32; i++) sprintf(hex + 2 * i, "%02x", d[i]);
  if (!err && strcasecmp(hex, otaSha)) err = "sha256 mismatch";
  if (err) esp_ota_abort(ota);
  else if (esp_ota_end(ota) != ESP_OK) err = "image invalid";
  else if (esp_ota_set_boot_partition(part) != ESP_OK) err = "set boot";
  if (!err) emit("{\"ev\":\"ota_written\",\"bytes\":%d,\"part\":\"%s\"}", total, part->label);
  return err;
}
static void otaTask(void *) {
  emit("{\"ev\":\"ota_start\"}");
  const char *err = download();
  if (err) emit("{\"ev\":\"ota_fail\",\"why\":\"%s\"}", err);
  else { vTaskDelay(300); esp_restart(); }
  otaBusy = false;
  vTaskDelete(nullptr);
}

// ---------- MQTT ----------
static bool startOta() {
  otaBusy = true;
  if (xTaskCreate(otaTask, "ota", 7168, nullptr, 4, nullptr) == pdPASS) return true;
  otaBusy = false;
  emit("{\"ev\":\"ota_fail\",\"why\":\"no memory\"}");
  return false;
}
static String envelope(const char *w, const char *body) {
  if (!w[0]) return body;
  String o = w;
  o.replace("%BODY%", body);
  return o;
}

static void onCommand(const char *topic, int topicLen, const char *data, int len) {
  cJSON *j = cJSON_ParseWithLength(data, len);
  if (!j) { emit("{\"ev\":\"bad_command\"}"); return; }
  char id[64], led[8];
  findStr(j, "id", id, sizeof id);
  findStr(j, "led", led, sizeof led);
  cJSON *iv = find(j, "interval_ms");
  if (cJSON_IsNumber(iv)) setInterval_(iv->valuedouble);
  else if (cJSON_IsString(iv)) setInterval_(atoi(iv->valuestring));
  if (led[0]) {
    digitalWrite(LED_PIN, !strcmp(led, "on"));
    char a[160];
    snprintf(a, sizeof a, "{\"id\":\"%s\",\"led\":\"%s\",\"gpio\":%d}", id, led, digitalRead(LED_PIN));
    if (cfg.ack[0]) {  // %RID% = last part of the topic the command came in on
      String t = cfg.ack, in = String(topic).substring(0, topicLen);
      t.replace("%RID%", in.substring(in.lastIndexOf('/') + 1));
      esp_mqtt_client_publish(mqtt, t.c_str(), envelope(cfg.wAck, a).c_str(), 0, 1, 0);
    }
    emit("{\"ev\":\"command\",\"id\":\"%s\",\"led\":\"%s\"}", id, led);
  }
  if (find(j, "ota") && !otaBusy) {
    findStr(j, "ota", otaUrl, sizeof otaUrl);
    findStr(j, "sha256", otaSha, sizeof otaSha);
    findStr(j, "auth", otaAuth, sizeof otaAuth);
    startOta();
  } else if (cfg.fwUrl[0] && find(j, "fw_version") && find(j, "fw_checksum") && !otaBusy) {
    char v[40];
    findStr(j, "fw_version", v, sizeof v);
    findStr(j, "fw_checksum", otaSha, sizeof otaSha);
    otaAuth[0] = 0;
    if (strcmp(v, FW_VERSION)) {
      String u = cfg.fwUrl;
      u.replace("%V%", v);
      strlcpy(otaUrl, u.c_str(), sizeof otaUrl);
      startOta();
    }
  }
  cJSON_Delete(j);
}
static const char *resetName() {
  switch (esp_reset_reason()) {
    case ESP_RST_POWERON: return "POWERON";
    case ESP_RST_SW: return "SOFTWARE";
    case ESP_RST_PANIC: return "PANIC";
    case ESP_RST_INT_WDT: return "INT_WDT";
    case ESP_RST_TASK_WDT: return "TASK_WDT";
    case ESP_RST_WDT: return "WDT";
    case ESP_RST_BROWNOUT: return "BROWNOUT";
    case ESP_RST_EXT: return "EXTERNAL";
    default: return "OTHER";
  }
}
static void onMqtt(void *, esp_event_base_t, int32_t id, void *data) {
  auto e = (esp_mqtt_event_handle_t)data;
  if (id == MQTT_EVENT_CONNECTED) {
    if (cfg.cmd[0]) esp_mqtt_client_subscribe(mqtt, cfg.cmd, 1);
    if (cfg.conf[0]) esp_mqtt_client_subscribe(mqtt, cfg.conf, 1);
    if (!cfg.cmd[0] && !cfg.conf[0]) { up = true; emit("{\"ev\":\"mqtt_up\",\"at_ms\":%lu}", millis()); }
    if (cfg.status[0]) esp_mqtt_client_publish(mqtt, cfg.status, "online", 0, 1, 1);
    if (cfg.attr[0]) {
      char a[220];
      snprintf(a, sizeof a, "{\"fw_version\":\"%s\",\"chip\":\"%s\",\"mac\":\"%s\",\"boot\":%u,\"reset\":\"%s\"}",
               FW_VERSION, ESP.getChipModel(), WiFi.macAddress().c_str(), boots, resetName());
      esp_mqtt_client_publish(mqtt, cfg.attr, envelope(cfg.wAttr, a).c_str(), 0, 1, cfg.attrRetain);
    }
    if (cfg.fwUrl[0]) {  // tells the platform's own OTA page what is running
      char a[160];
      snprintf(a, sizeof a, "{\"current_fw_title\":\"%s\",\"current_fw_version\":\"%s\",\"fw_state\":\"UPDATED\"}", cfg.fwTitle, FW_VERSION);
      esp_mqtt_client_publish(mqtt, cfg.tele, a, 0, 1, 0);
    }
  } else if (id == MQTT_EVENT_SUBSCRIBED) {
    static int subs;
    int want = (cfg.cmd[0] != 0) + (cfg.conf[0] != 0);
    if (!up && ++subs >= want) {  // ready only once commands can arrive
      subs = 0;
      up = true;
      emit("{\"ev\":\"mqtt_up\",\"at_ms\":%lu}", millis());
    }
  } else if (id == MQTT_EVENT_DISCONNECTED) {
    if (up) { up = false; downs++; emit("{\"ev\":\"mqtt_down\",\"at_ms\":%lu}", millis()); }
  } else if (id == MQTT_EVENT_PUBLISHED) {
    xQueueSend(ackQ, &e->msg_id, 0);
  } else if (id == MQTT_EVENT_DATA) {
    if (e->data_len == e->total_data_len) onCommand(e->topic, e->topic_len, e->data, e->data_len);
  } else if (id == MQTT_EVENT_ERROR) {
    if (e->error_handle->error_type == MQTT_ERROR_TYPE_CONNECTION_REFUSED)
      emit("{\"ev\":\"mqtt_refused\",\"code\":%d}", e->error_handle->connect_return_code);
    else
      emit("{\"ev\":\"mqtt_error\",\"errno\":%d,\"tls\":%d}", e->error_handle->esp_transport_sock_errno,
           e->error_handle->esp_tls_last_esp_err);
  }
}
static void startMqtt() {
  esp_mqtt_client_config_t c = {};
  c.host = cfg.host;
  c.port = cfg.port;
  c.transport = cfg.tls ? MQTT_TRANSPORT_OVER_SSL : MQTT_TRANSPORT_OVER_TCP;
  if (cfg.tls) c.cert_pem = ca.c_str();
  c.client_id = cfg.cid;
  // both are wrong in this build: some platforms (ThingsBoard) use the username alone as the key
  c.username = VARIANT == V_BADCRED ? "deliberately-wrong" : cfg.user;
  c.password = VARIANT == V_BADCRED ? "deliberately-wrong" : cfg.mpass;
  if (cfg.status[0]) { c.lwt_topic = cfg.status; c.lwt_msg = "offline"; c.lwt_qos = 1; c.lwt_retain = 1; }
  c.keepalive = cfg.keepalive;
  c.buffer_size = 1536;
  c.task_stack = 7168;
  c.reconnect_timeout_ms = 2000;
  c.network_timeout_ms = 8000;
  mqtt = esp_mqtt_client_init(&c);
  esp_mqtt_client_register_event(mqtt, (esp_mqtt_event_id_t)ESP_EVENT_ANY_ID, onMqtt, nullptr);
  esp_mqtt_client_start(mqtt);
  mqttStarted = true;
}

// ---------- Wi-Fi ----------
static volatile bool wifiUp, wifiHold;
static uint32_t wifiTry;
static void onWifi(arduino_event_id_t id, arduino_event_info_t info) {
  if (id == ARDUINO_EVENT_WIFI_STA_GOT_IP) {
    wifiUp = true;
    emit("{\"ev\":\"wifi_up\",\"ip\":\"%s\",\"rssi\":%d,\"channel\":%d,\"at_ms\":%lu}",
         WiFi.localIP().toString().c_str(), WiFi.RSSI(), WiFi.channel(), millis());
  } else if (id == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) {
    wifiUp = false;
    emit("{\"ev\":\"wifi_down\",\"reason\":%d}", info.wifi_sta_disconnected.reason);
  }
}

// ---------- stages ----------
static void startStage(cJSON *j) {
  memset((void *)&st, 0, sizeof st);
  st.rate = num(j, "rate", 1);
  st.cpu = num(j, "cpu", 0);
  st.heap = num(j, "heap", 0);
  st.pad = num(j, "pad", 0);
  st.drop = num(j, "drop", 0);
  st.count = num(j, "count", 0);
  st.ms = num(j, "secs", 20) * 1000;
  st.acked0 = acked; st.fail0 = enqFail; st.resent0 = resent; st.dropped0 = dropped; st.downs0 = downs;
  st.heapMin = st.bigMin = SIZE_MAX;
  st.start = millis();
  burnUntil = st.start + st.ms;
  setBurn(st.cpu);
  for (int c = 0; c < CORES; c++) { st.ticks0[c] = ticks[c]; st.busy0[c] = busy[c]; }
  allocFails = 0;
  st.sampling = true;
  st.n = num(j, "n", 99);
  emit("{\"ev\":\"stage_start\",\"n\":%d,\"heap\":%u}", st.n, freeHeap());
}
static int cpuPct(int c) {
  uint32_t t = ticks[c] - st.ticks0[c];
  return t ? (int)(100ULL * (busy[c] - st.busy0[c]) / t) : 0;
}
static int cpuEnd[2];
static void runStage() {
  if (!st.n) return;
  uint32_t el = millis() - st.start;
  if (!st.drainFrom) {
    if (st.heap) {
      fillTo(st.heap);
      if (st.heap < 8192) { void *p = malloc(8192); if (p) free(p); else allocFails++; }
    }
    st.heapMin = min(st.heapMin, freeHeap());
    st.bigMin = min(st.bigMin, bigBlock());
    if (st.drop && st.dropState == 0 && el > st.ms / 4) {
      st.dropState = 1;
      wifiHold = true;
      WiFi.disconnect();
    } else if (st.dropState == 1 && el > st.ms / 4 + st.drop * 1000) {
      st.dropState = 2;
      wifiHold = false;
      WiFi.begin(cfg.ssid, cfg.wpass);
      wifiTry = millis();
    }
    bool dropping = st.drop && st.dropState < 2;  // never end a stage with the Wi-Fi still held down
    if ((el >= st.ms && !dropping) || (st.count && !st.sampling)) {
      st.sampling = false;
      for (int c = 0; c < CORES; c++) cpuEnd[c] = cpuPct(c);
      setBurn(0);
      dropBallast();
      st.drainFrom = millis() | 1;
      st.ms = el;
    }
    return;
  }
  if (head != tail && millis() - st.drainFrom < 30000) return;  // wait for the last confirmations
  emit("{\"ev\":\"stage_end\",\"n\":%d,\"ms\":%u,\"first_seq\":%u,\"last_seq\":%u,\"made\":%u,\"acked\":%u,"
       "\"unacked\":%u,\"resent\":%u,\"enqueue_fails\":%u,\"dropped_on_board\":%u,\"disconnects\":%u,"
       "\"heap_min\":%u,\"largest_block_min\":%u,\"alloc_fails\":%u,%s,\"heap_after\":%u,"
       "\"drain_ms\":%lu}",
       st.n, st.ms, st.first, st.last, st.first ? st.last - st.first + 1 : 0, acked - st.acked0, head - tail,
       resent - st.resent0, enqFail - st.fail0, dropped - st.dropped0, downs - st.downs0, st.heapMin, st.bigMin,
       allocFails, cpuJson(cpuEnd), freeHeap(), millis() - st.drainFrom);
  st.n = 0;
}

// ---------- serial commands ----------
static size_t heapAtBoot;
static TaskHandle_t netHandle;
static void onLine(const String &line) {
  cJSON *j = cJSON_Parse(line.c_str());
  if (!j) { emit("{\"ev\":\"bad_line\",\"len\":%u}", line.length()); return; }
  char c[16];
  str(j, "cmd", c, sizeof c);
  if (!strcmp(c, "cfg")) {
    bool ok = nvs.putString("cfg", line) == line.length();
    nvs.putUInt("ivl", num(j, "interval_ms", 1000));
    emit("{\"ev\":\"cfg_saved\",\"ok\":%s}", ok ? "true" : "false");
    delay(50);
    esp_restart();
  } else if (!strcmp(c, "forget")) {
    if (nvs.isKey("cfg")) nvs.remove("cfg");
    WiFi.disconnect(true, true);
    emit("{\"ev\":\"forgotten\"}");
    delay(50);
    esp_restart();
  } else if (!strcmp(c, "time")) {
    int64_t ms = num(j, "ms", 0);
    timeval t = {(time_t)(ms / 1000), (suseconds_t)(ms % 1000 * 1000)};
    settimeofday(&t, nullptr);
    timeSet = true;
    emit("{\"ev\":\"time_set\"}");
  } else if (!strcmp(c, "resend")) {
    resend(num(j, "from", 1), num(j, "to", 0));
  } else if (!strcmp(c, "heat")) {
    tempAdd = num(j, "add", 0);
  } else if (!strcmp(c, "stage")) {
    startStage(j);
  } else if (!strcmp(c, "raw") && mqtt) {
    cJSON *p = cJSON_GetObjectItem(j, "text");
    int id = cJSON_IsString(p) ? esp_mqtt_client_publish(mqtt, cfg.tele, p->valuestring, strlen(p->valuestring), 1, 0) : -1;
    emit("{\"ev\":\"raw_sent\",\"mid\":%d}", id);
  } else if (!strcmp(c, "info")) {
    emit("{\"ev\":\"info\",\"firmware_bytes\":%u,\"heap_at_boot\":%u,\"heap_free\":%u,\"heap_total\":%u,\"largest_block\":%u,"
         "\"heap_min_ever\":%u,\"stack_left_net\":%u,\"stack_left_main\":%u,\"rssi\":%d,\"cpu_mhz\":%u,\"idf\":\"%s\"}",
         ESP.getSketchSize(), heapAtBoot, freeHeap(), heap_caps_get_total_size(MALLOC_CAP_8BIT), bigBlock(),
         heap_caps_get_minimum_free_size(MALLOC_CAP_8BIT), uxTaskGetStackHighWaterMark(netHandle),
         uxTaskGetStackHighWaterMark(nullptr), WiFi.RSSI(), getCpuFrequencyMhz(), esp_get_idf_version());
  }
  cJSON_Delete(j);
}

// ---------- main ----------
static bool pendingVerify;
void setup() {
  heapAtBoot = freeHeap();
  Serial.setRxBufferSize(4096);
  Serial.begin(115200);
  outLock = xSemaphoreCreateMutex();
  ackQ = xQueueCreate(128, sizeof(int));
  pinMode(LED_PIN, OUTPUT);
  if (rtcCheck != ~rtcSeq || esp_reset_reason() == ESP_RST_POWERON) { rtcSeq = 0; rtcCheck = ~0u; }

  bool nvsOk = nvs.begin("e2e", false);
  boots = nvs.getUInt("boots", 0) + 1;
  nvsOk &= nvs.putUInt("boots", boots) > 0;
  intervalMs = nvs.getUInt("ivl", 1000);
  haveCfg = nvs.isKey("cfg") && loadCfg(nvs.getString("cfg"));
  const esp_partition_t *run = esp_ota_get_running_partition();
  esp_ota_img_states_t os;
  pendingVerify = esp_ota_get_state_partition(run, &os) == ESP_OK && os == ESP_OTA_IMG_PENDING_VERIFY;
  Serial.println();
  emit("{\"ev\":\"hello\",\"fw\":\"%s\",\"build\":\"%s\",\"reset\":\"%s\",\"boots\":%u,\"nvs_ok\":%s,\"cfg\":%s,"
       "\"cid\":\"%s\",\"interval_ms\":%u,\"part\":\"%s\",\"unconfirmed\":%s,\"heap\":%u}",
       FW_VERSION, FW_BUILD, resetName(), boots, nvsOk ? "true" : "false", haveCfg ? "true" : "false", cfg.cid,
       intervalMs, run->label, pendingVerify ? "true" : "false", freeHeap());
  if (VARIANT == V_CRASH) { Serial.flush(); abort(); }

  for (int c = 0; c < CORES; c++) {
    idleTask[c] = xTaskGetIdleTaskHandleForCPU(c);
    xTaskCreatePinnedToCore(burn, "burn", 2048, nullptr, 1, &burner[c], c);
  }
  esp_register_freertos_tick_hook_for_cpu(tickHook0, 0);
#if portNUM_PROCESSORS > 1
  esp_register_freertos_tick_hook_for_cpu(tickHook1, 1);
#endif
  xTaskCreatePinnedToCore(netTask, "net", 6144, nullptr, 6, &netHandle, CORES - 1);
  WiFi.persistent(false);
  WiFi.onEvent(onWifi);
  if (haveCfg) {
    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);
    WiFi.setAutoReconnect(false);  // loop() retries, so a deliberate drop stays down
    WiFi.begin(cfg.ssid, cfg.wpass);
    wifiTry = millis();
  }
}

void loop() {
  static String line;
  static uint32_t lastStats, t0[2], b0[2];
  while (Serial.available()) {
    char ch = Serial.read();
    if (ch == '\n') { if (line.length()) onLine(line); line = ""; }
    else if (ch != '\r' && line.length() < 3500) line += ch;
  }
  if (haveCfg && !wifiUp && !wifiHold && millis() - wifiTry > 8000) {
    wifiTry = millis();
    WiFi.disconnect();
    WiFi.begin(cfg.ssid, cfg.wpass);
  }
  if (wifiUp && !mqttStarted && VARIANT != V_HANG) startMqtt();
  runStage();

  if (pendingVerify) {
    if (acked >= 3) {
      pendingVerify = false;
      esp_ota_mark_app_valid_cancel_rollback();
      emit("{\"ev\":\"confirmed\",\"at_ms\":%lu}", millis());
    } else if (millis() > (uint32_t)cfg.health_s * 1000) {
      emit("{\"ev\":\"rolling_back\",\"at_ms\":%lu}", millis());
      delay(50);
      esp_ota_mark_app_invalid_rollback_and_reboot();
    }
  }
  if (millis() - lastStats >= 1000) {
    lastStats = millis();
    int cpu[2];
    for (int c = 0; c < CORES; c++) {
      uint32_t t = ticks[c] - t0[c];
      cpu[c] = t ? 100 * (busy[c] - b0[c]) / t : 0;
      t0[c] += t;
      b0[c] = busy[c];
    }
    emit("{\"ev\":\"stats\",\"up_ms\":%lu,\"heap\":%u,\"heap_total\":%u,\"largest\":%u,%s,\"rssi\":%d,"
         "\"mqtt\":%s,\"stage\":%d,\"seq\":%u,\"acked\":%u,\"waiting\":%u}",
         millis(), freeHeap(), heap_caps_get_total_size(MALLOC_CAP_8BIT), bigBlock(), cpuJson(cpu),
         wifiUp ? WiFi.RSSI() : 0, up ? "true" : "false", st.n, rtcSeq, acked, head - tail);
  }
  delay(st.n ? 50 : 10);
}
