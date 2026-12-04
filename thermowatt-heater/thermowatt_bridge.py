import sys, json, time, uuid, os, requests, urllib3, datetime
import math, queue, logging, base64
from email.utils import parsedate_to_datetime
import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# --- CONFIGURATION ---
EMAIL = sys.argv[1] if len(sys.argv) > 1 else None
PASSWORD = sys.argv[2] if len(sys.argv) > 2 else None
CONFIG_FILE = "/data/thermowatt_config.json" if os.path.exists("/data") else "thermowatt_config.json"
MQTT_HOST = os.getenv("MQTT_HOST", "core-mosquitto")
MQTT_PORT = int(os.getenv("MQTT_PORT", 1883))
MQTT_USER = os.getenv("MQTT_USER")
MQTT_PASS = os.getenv("MQTT_PASSWORD")

LOGGER = logging.getLogger("thermowatt_bridge")


class UTCFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return datetime.datetime.fromtimestamp(
            record.created, datetime.timezone.utc
        ).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def configure_logging():
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(UTCFormatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.handlers.clear()
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False


def failure_reason(exc):
    # Do not log raw request exceptions: URLs, headers and bodies can contain secrets.
    if isinstance(exc, requests.Timeout):
        return "request timed out"
    if isinstance(exc, requests.ConnectionError):
        return "connection failed"
    if isinstance(exc, requests.HTTPError):
        return "HTTP error"
    if isinstance(exc, ValueError):
        return "unsuccessful or malformed cloud response / invalid value"
    if isinstance(exc, KeyError):
        return "required response field missing"
    if isinstance(exc, RuntimeError):
        return "cloud request paused or rate limited"
    return type(exc).__name__


def token_expiry(token):
    """Return a JWT's exp claim as a Unix time, or None if it cannot be read.

    Only the unsigned payload is decoded to schedule a refresh; the token is
    never trusted or logged here.
    """
    try:
        payload = str(token).split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
    except (IndexError, ValueError, TypeError, AttributeError):
        return None
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
        return None
    return float(exp)


def error_mask(value):
    """Accept only non-negative integer masks; missing data is not zero."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return None


def device_error_diagnostics(result):
    """Interpret observed flags without inventing vendor E/I error codes.

    NonVolatileErrors bit0x02 coincided with the vendor app's high-ambient
    pause on thermostat firmware07.00.09.06. This is an observed mapping,
    not a documented cross-firmware protocol. Other bits remain unmapped.
    """
    nv = error_mask(result.get('NonVolatileErrors'))
    volatile = error_mask(result.get('VolatileErrors'))
    known_firmware = result.get('Tmec_SW_Version') == '07.00.09.06'
    pause = bool(nv & 0x02) if known_firmware and nv is not None else None
    unmapped_nv = nv & ~0x02 if known_firmware and nv is not None else nv
    if nv is None or volatile is None:
        status = 'unknown_error_status'
        message = 'Device error flags missing or invalid; check the vendor app.'
    elif unmapped_nv or volatile:
        status = 'unmapped_device_error'
        message = 'Unmapped device error flags; check the vendor app for details.'
        if pause:
            message += ' A high ambient temperature pause is also indicated.'
    elif pause:
        status = 'high_ambient_temperature_pause'
        message = ('Heating temporarily paused due to high ambient temperature. '
                   'The heater should resume automatically as conditions normalize. '
                   'Do not repeatedly restart it or force heating.')
    else:
        status = 'ok'
        message = 'No device error flags reported.'
    return {
        'device_error_status': status,
        'device_error_message': message,
        'high_ambient_temperature_pause': pause,
        'unmapped_non_volatile_errors': unmapped_nv,
        'unmapped_volatile_errors': volatile,
        'device_error_mapping': 'observed_firmware' if known_firmware else 'unverified_firmware',
    }


class MyThermowattBridge:
    API_KEY = "YVjArWssxKH631jv1dnnWOTr6gijsSAGz7rQJ4hJoUNRffxYvbQaMbePBEZalena"
    BASE_URL = "https://myapp-connectivity.com/api/v1"
    POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "300"))
    STATUS_LOG_INTERVAL = 300   # 5 minutes
    TOKEN_REFRESH_MARGIN = 120  # refresh this many seconds before the access token expires
    # WaterHeaterSts bit 0x40 coincided with implausible T_Avg dips (e.g. 25 °C on a
    # 45 °C tank) during hot-water draws on firmware 07.00.09.06. Inferred, not documented.
    UNSETTLED_FLAG = 0x40
    SETTLED_HOLD_SECONDS = 900  # hold the last settled reading at most this long
    # Topics published by earlier bridge versions that current versions no longer use.
    LEGACY_DISCOVERY_TOPICS = (
        "homeassistant/binary_sensor/{serial}/heating/config",
        "homeassistant/sensor/{serial}_energy_today/config",
        "homeassistant/sensor/{serial}_energy_month/config",
        "homeassistant/sensor/{serial}_energy_total/config",
    )

    def __init__(self):
        self.config = self._load_config()
        self.session = requests.Session()
        self.mqtt_client = mqtt.Client(CallbackAPIVersion.VERSION2)
        if MQTT_USER:
            self.mqtt_client.username_pw_set(MQTT_USER, MQTT_PASS)

        # Polling state
        self.poll_count = 0
        self.success_count = 0
        self.error_count = 0
        self.last_status_log_time = time.time()
        if not 60 <= self.POLL_INTERVAL <= 3600:
            raise ValueError("POLL_INTERVAL must be from 60 to 3600 seconds")
        self.commands = queue.Queue(maxsize=20)
        self.pending_commands = {}
        self.retry_attempt = 0
        self.phase = "starting"
        self.last_health_publish = 0
        self.last_pause_log = 0
        self._availability_state = {}
        self._unavailable_since = {}
        self._device_error_state = {}
        self._settled_temperature = {}
        self.mqtt_client.will_set("thermowatt/bridge/availability", "offline", retain=True)
        self.mqtt_client.on_connect = self.on_connect

    def _load_config(self):
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE, 'r') as f:
                config = json.load(f)
                if 'devices' not in config:
                    config['devices'] = {}
                return config
        return {
            "device_uuid": str(uuid.uuid4()),
            "access_token": None,
            "refresh_token": None,
            "devices": {}
        }

    def _save_config(self):
        temporary = CONFIG_FILE + ".tmp"
        with open(temporary, 'w') as f:
            json.dump(self.config, f)
        os.replace(temporary, CONFIG_FILE)

    def _reset_headers(self):
        auth_header = self.session.headers.get("Authorization")
        self.session.headers.clear()
        if auth_header:
            self.session.headers["Authorization"] = auth_header
        self.session.headers.update({
            "app": "MyThermowatt",
            "platform": "iOS",
            "version": "3.14",
            "lang": "en"
        })

    def _update_auth(self, access, refresh):
        self.config.update({"access_token": access, "refresh_token": refresh})
        self.session.headers["Authorization"] = f"Bearer {access}"
        self._save_config()

    def login(self):
        if time.time() < self.config.get("blocked_until", 0):
            raise RuntimeError("Cloud requests paused after rate limiting")
        self._reset_headers()
        self.session.headers["x-api-key"] = self.API_KEY
        payload = {
            "username": EMAIL,
            "password": PASSWORD,
            "device_id": self.config["device_uuid"]
        }
        r = self._send_request("POST", "/login", auth=True, json=payload)
        res = self._validate(r)['result']
        self._update_auth(res['accessToken'], res['refreshToken'])

    def refresh_session(self):
        if time.time() < self.config.get("blocked_until", 0):
            raise RuntimeError("Cloud requests paused after rate limiting")
        self._reset_headers()
        self.session.headers["x-api-key"] = self.API_KEY
        payload = {"username": EMAIL, "refreshToken": self.config["refresh_token"]}
        r = self._send_request("POST", "/refresh", auth=True, json=payload)
        if r.status_code == 200:
            res = self._validate(r)['result']
            self._update_auth(res['accessToken'], res['refreshToken'])
            return True
        self._validate(r)
        return False

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code != 0:
            return
        client.publish("thermowatt/bridge/availability", "online", retain=True)
        self.publish_bridge_discovery()
        self.publish_bridge_health(force=True)
        for serial, device in self.config.get("devices", {}).items():
            self.publish_discovery(serial, device["name"])
            self.availability(serial, False)
            client.subscribe(f"P/{serial}/CMD/#")

    def availability(self, serial, available):
        self.mqtt_client.publish(f"P/{serial}/availability",
                                 "online" if available else "offline", retain=True)
        previous = self._availability_state.get(serial)
        self._availability_state[serial] = available
        if not available and previous is not False:
            self._unavailable_since[serial] = time.monotonic()
            LOGGER.warning("[AVAILABILITY] %s: data unavailable", self._device_label(serial))
        elif available and previous is not True:
            since = self._unavailable_since.pop(serial, None)
            if since is None:
                LOGGER.info("[AVAILABILITY] %s: data available", self._device_label(serial))
            else:
                LOGGER.info("[RECOVERY] %s: fresh status received; data unavailable for %.1fs",
                            self._device_label(serial), time.monotonic() - since)

    def _device_label(self, serial):
        name = self.config.get("devices", {}).get(serial, {}).get("name", "Boiler")
        return f"{str(name).replace(chr(10), ' ').replace(chr(13), ' ')} ({serial})"

    def _send_request(self, method, endpoint, serial=None, auth=False, expected=(), **kwargs):
        """Log each HTTP attempt, including auth retries, without request/response bodies.

        Statuses in ``expected`` are handled by the caller (e.g. a 401 that triggers a
        token refresh) and are logged at INFO rather than WARNING.
        """
        started = time.monotonic()
        status = "none"
        reason = "transport error"
        level = logging.WARNING
        try:
            kwargs.setdefault("timeout", (10, 30))
            if auth:
                response = self.session.post(f"{self.BASE_URL}{endpoint}", verify=False, **kwargs)
            else:
                response = self.session.request(method, f"{self.BASE_URL}{endpoint}",
                                                verify=False, **kwargs)
            status = response.status_code
            if status in expected:
                reason = "access token expired; refreshing" if status == 401 else "handled by caller"
                level = logging.INFO
            else:
                reason = "response received" if status < 400 else "HTTP error"
                level = logging.INFO if status < 400 else logging.WARNING
            return response
        except Exception as exc:
            reason = failure_reason(exc)
            raise
        finally:
            LOGGER.log(level, "[HTTP] %s %s %s; status=%s duration=%.3fs reason=%s",
                       self._device_label(serial) if serial else "Bridge", method, endpoint,
                       status, time.monotonic() - started, reason)

    def _pause(self, seconds, reason="bridge_error"):
        until = time.time() + seconds
        if until >= self.config.get("blocked_until", 0):
            self.config["blocked_until"] = until
            self.config["cooldown_reason"] = reason
        self._save_config()
        for serial in self.config.get("devices", {}):
            self.availability(serial, False)
        self.publish_bridge_health(force=True)

    def publish_bridge_discovery(self):
        # Diagnostics depend only on MQTT connectivity, not on cloud readiness.
        device = {"identifiers": ["thermowatt_bridge"], "name": "Thermowatt Bridge",
                  "manufacturer": "Thermowatt bridge community fork"}
        sensors = [
            ("state", "Bridge State", "{{ value_json.state }}", None),
            ("next_retry", "Next Cloud Retry", "{{ value_json.next_retry }}", "timestamp"),
            ("heartbeat", "Bridge Heartbeat", "{{ value_json.heartbeat }}", "timestamp"),
            ("reason", "Cooldown Reason", "{{ value_json.reason }}", None),
        ]
        for key, name, template, device_class in sensors:
            config = {
                "unique_id": f"thermowatt_bridge_{key}", "name": name,
                "state_topic": "thermowatt/bridge/health", "value_template": template,
                "availability_topic": "thermowatt/bridge/availability",
                "payload_available": "online", "payload_not_available": "offline",
                "entity_category": "diagnostic", "device": device,
            }
            if device_class:
                config["device_class"] = device_class
            # A retry date exists only while a pause is active. Keep this sensor
            # unavailable in other phases rather than passing null as a timestamp.
            if key == "next_retry":
                config["availability"] = [
                    {"topic": "thermowatt/bridge/availability"},
                    {"topic": "thermowatt/bridge/health", "value_template":
                     "{{ 'online' if value_json.next_retry else 'offline' }}"},
                ]
                config.pop("availability_topic")
                config["availability_mode"] = "all"
                # 'None' is MQTT's explicit "no value"; an empty string is rejected by
                # timestamp sensors and logged by Home Assistant on every heartbeat.
                config["value_template"] = "{{ value_json.next_retry or 'None' }}"
            self.mqtt_client.publish(f"homeassistant/sensor/thermowatt_bridge_{key}/config",
                                     json.dumps(config), retain=True)

    def publish_bridge_health(self, force=False):
        current = time.time()
        until = self.config.get("blocked_until", 0)
        paused = current < until
        if force or current - self.last_health_publish >= 60:
            health = {
                "state": "paused" if paused else self.phase,
                "heartbeat": datetime.datetime.fromtimestamp(current, datetime.timezone.utc).isoformat(),
                "next_retry": datetime.datetime.fromtimestamp(until, datetime.timezone.utc).isoformat() if paused else None,
                "reason": self.config.get("cooldown_reason", "saved_cloud_cooldown") if paused else "none",
                "remaining_seconds": max(0, int(until - current)),
                "poll_interval": self.POLL_INTERVAL,
            }
            self.mqtt_client.publish("thermowatt/bridge/health", json.dumps(health), retain=True)
            self.last_health_publish = current
        if paused and (force or current - self.last_pause_log >= self.STATUS_LOG_INTERVAL):
            retry = datetime.datetime.fromtimestamp(until, datetime.timezone.utc).isoformat()
            LOGGER.info("[COOLDOWN] Bridge alive; no cloud requests. Reason=%s; retry at %s; %ss remaining",
                        self.config.get('cooldown_reason', 'saved_cloud_cooldown'), retry,
                        max(0, int(until-current)))
            self.last_pause_log = current

    def _validate(self, response):
        try:
            body = response.json()
        except ValueError:
            body = None
        error = str(body.get("error", "")) if isinstance(body, dict) else ""
        daily = "daily" in error.lower() and "limit" in error.lower()
        limited = response.status_code == 429 or "limit exceeded" in error.lower()
        if limited:
            self.retry_attempt += 1
            delay = 86400 if daily else min(3600, self.POLL_INTERVAL * 2 ** min(self.retry_attempt, 6))
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                try:
                    delay = max(delay, float(retry_after))
                except ValueError:
                    try:
                        delay = max(delay, parsedate_to_datetime(retry_after).timestamp() - time.time())
                    except (ValueError, TypeError, OverflowError):
                        pass
            self._pause(delay, "daily_request_limit" if daily else "cloud_rate_limit")
            raise RuntimeError(f"Cloud request limit reached; paused for {delay:.0f}s")
        response.raise_for_status()
        if not isinstance(body, dict) or body.get("success") is False:
            raise ValueError("Cloud returned an unsuccessful or malformed response")
        return body

    def _refresh_if_expiring(self):
        """Renew the access token shortly before it expires instead of waiting for a 401."""
        if not self.config.get("refresh_token"):
            return
        expires = token_expiry(self.config.get("access_token"))
        if expires is None or time.time() < expires - self.TOKEN_REFRESH_MARGIN:
            return
        try:
            self.refresh_session()
        except RuntimeError:
            raise
        except Exception as exc:
            # Fall back to the reactive 401 path with the current token.
            LOGGER.info("[AUTH] Early token refresh failed: %s", failure_reason(exc))

    def request(self, method, endpoint, serial=None, **kwargs):
        # All requests run on the main thread; MQTT callbacks only enqueue commands.
        if time.time() < self.config.get("blocked_until", 0):
            raise RuntimeError("Cloud requests paused after rate limiting")
        self._refresh_if_expiring()
        self._reset_headers()
        if serial:
            self.session.headers["seriale"] = serial
        kwargs.setdefault("timeout", (10, 30))
        can_refresh = bool(self.config.get("refresh_token"))
        response = self._send_request(method, endpoint, serial=serial,
                                      expected=(401,) if can_refresh else (), **kwargs)
        if response.status_code == 401 and can_refresh and self.refresh_session():
            self._reset_headers()
            if serial:
                self.session.headers["seriale"] = serial
            response = self._send_request(method, endpoint, serial=serial, **kwargs)
        self._validate(response)
        return response

    # -------------------------------------------------------------------------
    # MQTT Discovery
    # -------------------------------------------------------------------------

    def _pub(self, topic, payload):
        """Helper to publish a retained JSON discovery message."""
        if "state_topic" in payload or "current_temperature_topic" in payload:
            serial = payload["device"]["identifiers"][0].removeprefix("tw_")
            payload["availability"] = [
                {"topic": "thermowatt/bridge/availability"},
                {"topic": f"P/{serial}/availability"},
            ]
            payload["availability_mode"] = "all"
            payload["payload_available"] = "online"
            payload["payload_not_available"] = "offline"
            if "/sensor/" in topic or "/binary_sensor/" in topic:
                payload["expire_after"] = self.POLL_INTERVAL * 3
        self.mqtt_client.publish(topic, json.dumps(payload), retain=True)

    def _device_block(self, serial, name):
        return {
            "identifiers": [f"tw_{serial}"],
            "manufacturer": "Thermowatt",
            "name": name
        }

    def _pub_sensor(self, serial, name, sensor_id, sensor_name, state_template,
                    device_class=None, unit=None, icon=None, entity_category=None):
        cfg = {
            "unique_id": f"thermowatt_{serial}_{sensor_id}",
            "name": f"{name} {sensor_name}",
            "state_topic": f"P/{serial}/STATUS",
            "value_template": state_template,
            "device": self._device_block(serial, name)
        }
        if device_class:        cfg["device_class"] = device_class
        if unit:                cfg["unit_of_measurement"] = unit
        if icon:                cfg["icon"] = icon
        if entity_category:     cfg["entity_category"] = entity_category
        self._pub(f"homeassistant/sensor/{serial}_{sensor_id}/config", cfg)

    def _pub_binary(self, serial, name, sensor_id, sensor_name, state_template,
                    device_class=None, icon=None, entity_category=None):
        cfg = {
            "unique_id": f"thermowatt_{serial}_{sensor_id}",
            "name": f"{name} {sensor_name}",
            "state_topic": f"P/{serial}/STATUS",
            "value_template": state_template,
            "payload_on": "True",
            "payload_off": "False",
            "device": self._device_block(serial, name)
        }
        if device_class:    cfg["device_class"] = device_class
        if icon:            cfg["icon"] = icon
        if entity_category: cfg["entity_category"] = entity_category
        self._pub(f"homeassistant/binary_sensor/{serial}_{sensor_id}/config", cfg)

    def clear_legacy_discovery(self, serial):
        """Remove retained discovery configs that older versions left on the broker.

        An empty retained payload deletes the retained message. Home Assistant removes
        any entity created from that topic (the energy stubs) and ignores topics that
        never produced one (the legacy heating config, whose template was invalid).
        """
        for topic in self.LEGACY_DISCOVERY_TOPICS:
            self.mqtt_client.publish(topic.format(serial=serial), "", retain=True)

    def publish_discovery(self, serial, name):
        self.clear_legacy_discovery(serial)
        # ── Water Heater entity ───────────────────────────────────────────────
        self._pub(f"homeassistant/water_heater/{serial}/config", {
            "unique_id": f"thermowatt_{serial}_v314",
            "name": f"Boiler {name}",
            "temp_unit": "C",
            "min_temp": 20,
            "max_temp": 75,
            "optimistic": False,
            "current_temperature_topic": f"P/{serial}/STATUS",
            # T_Avg_settled holds the last stable reading while the unsettled flag is set;
            # older retained payloads without it fall back to the raw T_Avg.
            "current_temperature_template":
                "{{ (value_json.result.T_Avg_settled | default(value_json.result.T_Avg)) | float }}",
            "temperature_state_topic": f"P/{serial}/STATUS",
            "temperature_state_template": "{{ value_json.result.T_SetPoint | float }}",
            "temperature_command_topic": f"P/{serial}/CMD/TEMP",
            "mode_state_topic": f"P/{serial}/STATUS",
            "mode_state_template": (
                "{% set cmd = value_json.result.Cmd | default(0) | int %}"
                # Cmd 8 is reported while Manual heating is held by the device's
                # protective pause (observed with NonVolatileErrors bit 0x02); the
                # heater returns to 9 by itself, so it is still Manual, not Off.
                "{% if cmd in (8, 9) %}Manual"
                "{% elif cmd == 3 %}Eco"
                "{% elif cmd == 17 %}Auto"
                "{% elif cmd == 65 %}Holiday"
                "{% elif cmd == 16 %}Off"
                # Sanitation is a WaterHeaterSts flag, independent of Cmd/mode.
                "{% else %}Off{% endif %}"
            ),
            "mode_command_topic": f"P/{serial}/CMD/MODE",
            "modes": ["Off", "Eco", "Manual", "Auto", "Holiday"],
            "json_attributes_topic": f"P/{serial}/STATUS",
            "json_attributes_template": "{{ value_json.result | tojson }}",
            "device": self._device_block(serial, name)
        })

        # ── Heating active (uses injected heating field from poll_status) ─────
        self._pub_binary(
            serial, name,
            "heating", "Heating",
            "{{ value_json.result.heating }}",
            device_class="heat",
            icon="mdi:fire"
        )

        # ── Heating held by the device (Cmd 8) ────────────────────────────────
        self._pub_binary(
            serial, name,
            "heating_paused", "Heating Paused",
            "{{ value_json.result.heating_paused | default(none) }}",
            icon="mdi:pause-circle-outline"
        )

        # ── Temperature reading unsettled (WaterHeaterSts bit 0x40) ───────────
        self._pub_binary(
            serial, name,
            "temperature_unsettled", "Temperature Unsettled",
            "{{ value_json.result.temperature_unsettled | default(none) }}",
            icon="mdi:thermometer-alert",
            entity_category="diagnostic"
        )

        # ── Anti-Legionella cycle active ──────────────────────────────────────
        # WaterHeaterSts bit 0x08 is inferred from telemetry on firmware 07.00.09.06,
        # not vendor documentation. Mode and heating are independent of this flag.
        self._pub_binary(
            serial, name,
            "legionella", "Anti-Legionella Active",
            "{{ value_json.result.anti_legionella_active | default(none) }}",
            icon="mdi:bacteria-outline"
        )

        # ── Temperature sensors ───────────────────────────────────────────────
        self._pub_sensor(
            serial, name,
            "tamb", "Ambient Temperature",
            "{{ value_json.result.TAmb | default(0) | float }}",
            device_class="temperature", unit="°C"
        )

        # ── Timing sensors ────────────────────────────────────────────────────
        self._pub_sensor(
            serial, name,
            "time_remaining", "Time Remaining",
            "{{ value_json.result.TimeRemaining | default(0) | int }}",
            unit="min", icon="mdi:timer-outline"
        )

        # ── Diagnostic sensors ────────────────────────────────────────────────
        self._pub_sensor(
            serial, name,
            "rssi", "Wi-Fi Signal",
            "{{ value_json.result.Rssi | default(0) | int }}",
            device_class="signal_strength", unit="dBm",
            entity_category="diagnostic"
        )

        self._pub_sensor(
            serial, name,
            "fw_tmec", "Thermostat Firmware",
            "{{ value_json.result.Tmec_SW_Version | default('unknown') }}",
            icon="mdi:chip",
            entity_category="diagnostic"
        )

        self._pub_sensor(
            serial, name,
            "fw_wifi", "Wi-Fi Module Firmware",
            "{{ value_json.result.Wifi_SW_Version | default('unknown') }}",
            icon="mdi:wifi-cog",
            entity_category="diagnostic"
        )

        self._pub_sensor(
            serial, name,
            "volatile_errors", "Volatile Errors",
            "{{ value_json.result.VolatileErrors | default(0) | int }}",
            icon="mdi:alert-circle-outline",
            entity_category="diagnostic"
        )

        self._pub_sensor(
            serial, name,
            "non_volatile_errors", "Non-Volatile Errors",
            "{{ value_json.result.NonVolatileErrors | default(0) | int }}",
            icon="mdi:alert-circle",
            entity_category="diagnostic"
        )

        self._pub_sensor(
            serial, name,
            "device_error_status", "Device Error Status",
            "{{ value_json.result.device_error_status | default('unknown_error_status') }}",
            icon="mdi:information-outline",
            entity_category="diagnostic"
        )
        self._pub_sensor(
            serial, name,
            "device_error_message", "Device Error Message",
            "{{ value_json.result.device_error_message | default('Error details unavailable') }}",
            icon="mdi:text-box-outline",
            entity_category="diagnostic"
        )

        # ── Binary diagnostic sensors ─────────────────────────────────────────
        self._pub_binary(
            serial, name,
            "drm", "Demand Response Active",
            "{{ (value_json.result.Drm_status | default(0) | int) != 0 }}",
            icon="mdi:transmission-tower"
        )

        self._pub_binary(
            serial, name,
            "ota", "Firmware Update Available",
            "{{ (value_json.result.Ota_status | default(0) | int) != 0 }}",
            device_class="update",
            entity_category="diagnostic"
        )

        # Energy sensors are not published until poll_stats() works: the stubs were
        # permanently unavailable. clear_legacy_discovery() removes the old ones.

    # -------------------------------------------------------------------------
    # Commands (HA → API)
    # -------------------------------------------------------------------------

    def on_mqtt_message(self, client, userdata, msg):
        # Never replay retained commands after a restart/reconnect.
        if msg.retain:
            return
        try:
            parts = msg.topic.split('/')
            if len(parts) != 4 or parts[0] != "P" or parts[2] != "CMD":
                return
            serial, command = parts[1], parts[3]
            if serial not in self.config.get("devices", {}) or command not in {"TEMP", "MODE"}:
                return
            if time.time() < self.config.get("blocked_until", 0):
                LOGGER.warning("[CMD] %s: rejected while cloud requests are paused", self._device_label(serial))
                return
            self.commands.put_nowait((serial, command, msg.payload.decode()))
        except (UnicodeDecodeError, queue.Full):
            LOGGER.warning("[CMD] Invalid payload or command queue full")

    def process_command(self, serial, command, payload):
        device = self.config["devices"][serial]
        try:
            if command == "TEMP":
                value = self._whole_setpoint(float(payload), device.get("last_setpoint"))
                if not 20 <= value <= 75:
                    raise ValueError("Temperature must be from 20 to 75")
                self.request("POST", "/manual", serial=serial, json={"T_SetPoint": value})
                device["last_setpoint"] = value
            elif payload == "Manual":
                self.request("POST", "/manual", serial=serial,
                             json={"T_SetPoint": device.get("last_setpoint", 60)})
            elif payload in {"Eco", "Auto", "Off"}:
                self.request("POST", "/" + payload.lower(), serial=serial,
                             headers={"Content-Type": "text/plain"}, data="")
            elif payload == "Holiday":
                end = (datetime.datetime.now() + datetime.timedelta(days=30)).strftime("%Y-%m-%d")
                self.request("POST", "/holiday", serial=serial, json={"end_date": end})
            else:
                raise ValueError("Unsupported mode")
            self._save_config()
            # Allow the cloud time to reflect the command, without blocking MQTT.
            self.pending_commands[serial] = time.time() + 20
            LOGGER.info("[CMD] %s: accepted; waiting for a real status update", self._device_label(serial))
        except Exception as exc:
            # A failed command says nothing about the heater's data, so keep it available.
            # Poll on the next loop instead, so Home Assistant shows the real setpoint again.
            self.pending_commands[serial] = time.time()
            LOGGER.warning("[CMD] %s: failed: %s", self._device_label(serial), failure_reason(exc))

    @staticmethod
    def _whole_setpoint(value, current):
        """Round a setpoint to a whole degree in the direction it moved.

        Home Assistant's water heater dialog steps Celsius setpoints by 0.5, but the
        heater takes whole degrees: 60 -> 60.5 must become 61 and 60 -> 59.5 must
        become 59, so every tap moves the setpoint.
        """
        if not math.isfinite(value):
            raise ValueError("Temperature must be a finite number")
        if value.is_integer():
            return int(value)
        if isinstance(current, (int, float)) and not isinstance(current, bool) and value < current:
            return math.floor(value)
        return math.ceil(value)

    def _settled_reading(self, serial, raw, unsettled):
        """Hold the last stable T_Avg for a limited time while the device flags it unsettled.

        The raw T_Avg is always published unchanged; only T_Avg_settled is held.
        """
        now = time.monotonic()
        held = self._settled_temperature.get(serial)
        if unsettled and held and now - held[1] <= self.SETTLED_HOLD_SECONDS:
            settled = held[0]
        else:
            settled = raw
            if not unsettled:
                self._settled_temperature[serial] = (raw, now)
        return {"temperature_unsettled": unsettled, "T_Avg_settled": settled}

    def poll_status(self, serial):
        try:
            status = self.request("GET", "/status", serial=serial).json()
            result = status.get("result")
            if not isinstance(result, dict):
                raise ValueError("Missing status result")
            # Do not present absent, non-numeric, or non-finite temperatures as zero.
            for key in ("T_Avg", "T_SetPoint", "Cmd", "WaterHeaterSts"):
                if isinstance(result.get(key), bool) or not math.isfinite(float(result[key])):
                    raise ValueError(f"Invalid {key}")
            flags = int(result["WaterHeaterSts"])
            result["heating"] = bool(flags & 1)
            result["anti_legionella_active"] = bool(flags & 0x08)
            result["heating_paused"] = int(float(result["Cmd"])) == 8
            result.update(self._settled_reading(serial, result["T_Avg"],
                                                bool(flags & self.UNSETTLED_FLAG)))
            result.update(device_error_diagnostics(result))
            error_state = (result['device_error_status'],
                           error_mask(result.get('NonVolatileErrors')),
                           error_mask(result.get('VolatileErrors')),
                           result.get('Tmec_SW_Version'))
            previous = self._device_error_state.get(serial)
            if error_state != previous:
                self._device_error_state[serial] = error_state
                if result['device_error_status'] != 'ok':
                    LOGGER.warning('[DEVICE] %s: %s; nv=%s volatile=%s mapping=%s',
                                   self._device_label(serial), result['device_error_message'],
                                   error_state[1], error_state[2], result['device_error_mapping'])
                elif previous is not None and previous[0] != 'ok':
                    LOGGER.info('[DEVICE] %s: device error flags cleared', self._device_label(serial))
            result["last_successful_update"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            self.config["devices"][serial]["last_setpoint"] = int(float(result["T_SetPoint"]))
            self._save_config()
            self.mqtt_client.publish(f"P/{serial}/STATUS", json.dumps(status), retain=True)
            self.availability(serial, True)
            return True
        except Exception as exc:
            self.availability(serial, False)
            LOGGER.warning("[STATUS] %s: failed: %s", self._device_label(serial), failure_reason(exc))
            return False

    # -------------------------------------------------------------------------
    # Energy/stats polling (stubbed pending endpoint investigation)
    # -------------------------------------------------------------------------

    def poll_stats(self, serial):
        """
        Attempt to retrieve energy/consumption statistics from the API.

        STATUS: Under investigation. The /stats endpoint returns HTTP 200 but
        responds with {"success":false,"error":"Wrong mode"} regardless of the
        query parameters provided. The following approaches have been tried
        without success:

        GET /stats with params: mode, period, type — string values
            (daily/weekly/monthly/yearly/day/week/month/year) and numeric
            values (0–9), Italian-language values (giornaliero/mensile/annuale),
            and date-range combinations (from/to, start/end, date_from/date_to).

        POST /stats — returns HTTP 405 (GET only).

        Path variants with serial in URL rather than header — all 404.

        Italian endpoint names (/statistiche, /consumo, /energia) — all 404.

        Next steps:
        - Intercept app traffic via mitmproxy during energy screen navigation
          to observe the exact request the app makes.
        - Investigate whether "Wrong mode" refers to device operating state
          rather than a missing parameter (e.g. device must not be in Off mode).
        - Check whether a different API version prefix (v2, v3) is used for
          energy endpoints.

        Once the correct call is known, publish results to P/{serial}/ENERGY
        as JSON: {"energy_today": x, "energy_month": y, "energy_total": z}
        and add discovery for those sensors in publish_discovery() (removing their
        topics from LEGACY_DISCOVERY_TOPICS).
        """
        # TODO: implement once /stats endpoint behaviour is understood
        pass

    # -------------------------------------------------------------------------
    # Diagnostics
    # -------------------------------------------------------------------------

    def log_status_summary(self):
        elapsed = time.time() - self.last_status_log_time
        if elapsed >= self.STATUS_LOG_INTERVAL:
            LOGGER.info("[STATUS] Polled %s times, %s valid status updates, %s errors",
                        self.poll_count, self.success_count, self.error_count)
            self.poll_count = 0
            self.success_count = 0
            self.error_count = 0
            self.last_status_log_time = time.time()

    # -------------------------------------------------------------------------
    # Boot and main loop
    # -------------------------------------------------------------------------

    def run(self):
        if not EMAIL or not PASSWORD:
            raise ValueError("Missing email/password in app configuration")
        self.mqtt_client.on_message = self.on_mqtt_message
        self.mqtt_client.connect(MQTT_HOST, MQTT_PORT, 60)
        self.mqtt_client.loop_start()
        booted = False
        next_poll = 0
        try:
            while True:
                self.publish_bridge_health()
                if time.time() < self.config.get("blocked_until", 0):
                    # Drop commands rather than unexpectedly executing them hours later.
                    while not self.commands.empty():
                        self.commands.get_nowait()
                    self.pending_commands.clear()
                    time.sleep(1)
                    continue
                try:
                    if not booted:
                        self.phase = "connecting"
                        self.publish_bridge_health(force=True)
                        self.login()
                        devices = self.request("GET", "/user-info").json()["result"]["termostati"]
                        if not devices:
                            raise ValueError("No thermostats returned")
                        active = {}
                        for item in devices:
                            serial = str(item["seriale"])
                            active[serial] = self.config["devices"].get(serial, {})
                            active[serial]["name"] = item.get("nome", "Boiler")
                        self.config["devices"] = active
                        self._save_config()
                        for serial, device in active.items():
                            self.publish_discovery(serial, device["name"])
                            self.availability(serial, False)
                            self.mqtt_client.subscribe(f"P/{serial}/CMD/#")
                        booted = True
                        self.phase = "polling"
                        self.publish_bridge_health(force=True)
                    # Drain a bounded snapshot; new messages wait until the next iteration.
                    for _ in range(self.commands.qsize()):
                        self.process_command(*self.commands.get_nowait())
                    due = time.time() >= next_poll
                    targets = list(self.config["devices"]) if due else [
                        serial for serial, when in self.pending_commands.items() if time.time() >= when
                    ]
                    if targets:
                        all_ok = True
                        for serial in targets:
                            if time.time() < self.config.get("blocked_until", 0):
                                break
                            self.poll_count += 1
                            ok = self.poll_status(serial)
                            self.success_count += int(ok)
                            self.error_count += int(not ok)
                            all_ok = all_ok and ok
                            self.pending_commands.pop(serial, None)
                        if all_ok:
                            self.retry_attempt = 0
                        self.phase = "running" if all_ok else "status_error"
                        self.publish_bridge_health(force=True)
                        if due:
                            next_poll = time.time() + self.POLL_INTERVAL
                    self.log_status_summary()
                except Exception as exc:
                    LOGGER.error("[BRIDGE] %s", failure_reason(exc))
                    self._pause(self.POLL_INTERVAL)
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            self.mqtt_client.publish("thermowatt/bridge/availability", "offline", retain=True).wait_for_publish()
            self.mqtt_client.disconnect()
            self.mqtt_client.loop_stop()


if __name__ == "__main__":
    configure_logging()
    LOGGER.info("[BRIDGE] Starting Thermowatt Bridge")
    bridge = MyThermowattBridge()
    bridge.run()

