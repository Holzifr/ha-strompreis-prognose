"""Ausgabe an Home Assistant über MQTT mit automatischer Erkennung (Discovery)."""
import json
import logging
import os

import paho.mqtt.client as mqtt
import requests

log = logging.getLogger(__name__)
PREFIX = "strompreis_prognose"
DEVICE = {"identifiers": ["strompreis_prognose_app"], "name": "Strompreis-Prognose",
          "manufacturer": "Eigenbau", "model": "LightGBM 48 h", "sw_version": "0.1.2"}
AVAIL = f"{PREFIX}/status"

# object_id -> Discovery-Konfiguration
SENSORS = {
    "prognose": {"name": "Prognose", "unit_of_measurement": "EUR/MWh", "state_class": "measurement",
                 "icon": "mdi:chart-bell-curve-cumulative", "attributes": True},
    "mae_24h": {"name": "Abweichung 24 h (MAE)", "unit_of_measurement": "EUR/MWh",
                "state_class": "measurement", "icon": "mdi:target"},
    "mae_7d": {"name": "Abweichung 7 Tage (MAE)", "unit_of_measurement": "EUR/MWh",
               "state_class": "measurement", "icon": "mdi:target", "attributes": True},
    "bias_7d": {"name": "Bias 7 Tage", "unit_of_measurement": "EUR/MWh", "state_class": "measurement",
                "icon": "mdi:scale-unbalanced"},
    "mae_naiv_7d": {"name": "Vergleich Vortag 7 Tage (MAE)", "unit_of_measurement": "EUR/MWh",
                    "state_class": "measurement", "icon": "mdi:calendar-arrow-left"},
    "guenstigste_stunde": {"name": "Günstigste Stunde (24 h)", "device_class": "timestamp",
                           "icon": "mdi:clock-check-outline", "attributes": True},
    "status": {"name": "Status", "icon": "mdi:information-outline", "attributes": True,
               "entity_category": "diagnostic"},
}


def mqtt_settings(opts: dict) -> dict:
    """Zugangsdaten vom Supervisor (services: mqtt:need); Fallback auf Umgebungsvariablen."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if token:
        try:
            r = requests.get("http://supervisor/services/mqtt",
                             headers={"Authorization": f"Bearer {token}"}, timeout=15)
            r.raise_for_status()
            return r.json()["data"]
        except Exception as e:  # noqa: BLE001
            log.warning("MQTT-Zugang vom Supervisor nicht lesbar: %s", e)
    return {"host": os.environ.get("MQTT_HOST", "core-mosquitto"),
            "port": int(os.environ.get("MQTT_PORT", 1883)),
            "username": os.environ.get("MQTT_USER"), "password": os.environ.get("MQTT_PASSWORD")}


class Publisher:
    def __init__(self, settings: dict):
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="strompreis_prognose_app")
        if settings.get("username"):
            self.c.username_pw_set(settings["username"], settings.get("password"))
        if settings.get("ssl"):
            self.c.tls_set()
        self.c.will_set(AVAIL, "offline", retain=True)
        self.c.on_connect = self._on_connect
        self.c.connect(settings["host"], int(settings.get("port", 1883)), keepalive=120)
        self.c.loop_start()

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        log.info("MQTT verbunden (%s)", reason_code)
        self.discovery()
        client.publish(AVAIL, "online", retain=True)

    def discovery(self):
        for oid, cfg in SENSORS.items():
            cfg = dict(cfg)
            has_attr = cfg.pop("attributes", False)
            payload = {**cfg, "unique_id": f"{PREFIX}_{oid}", "default_entity_id": f"sensor.{PREFIX}_{oid}",
                       "state_topic": f"{PREFIX}/{oid}/state", "availability_topic": AVAIL,
                       "device": DEVICE}
            if has_attr:
                payload["json_attributes_topic"] = f"{PREFIX}/{oid}/attr"
            self.c.publish(f"homeassistant/sensor/{PREFIX}/{oid}/config", json.dumps(payload), retain=True)

    def state(self, oid: str, value, attrs: dict | None = None):
        v = "None" if value is None else value  # "None" = unbekannt in HA-MQTT
        self.c.publish(f"{PREFIX}/{oid}/state", str(v), retain=True)
        if attrs is not None:
            self.c.publish(f"{PREFIX}/{oid}/attr", json.dumps(attrs, ensure_ascii=False), retain=True)

    def close(self):
        self.c.publish(AVAIL, "offline", retain=True)
        self.c.loop_stop()
        self.c.disconnect()
