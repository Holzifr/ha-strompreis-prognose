"""Ausgabe an Home Assistant über MQTT mit automatischer Erkennung (Discovery)."""
import json
import logging
import os

import paho.mqtt.client as mqtt
import requests

log = logging.getLogger(__name__)
PREFIX = "pv_prognose"
DEVICE = {"identifiers": ["pv_prognose_app"], "name": "PV-Prognose",
          "manufacturer": "Eigenbau", "model": "Mehrmodell-Mischung", "sw_version": "0.1.0"}
AVAIL = f"{PREFIX}/status"

_E = {"device_class": "energy", "unit_of_measurement": "kWh", "icon": "mdi:solar-power-variant"}
_P = {"device_class": "power", "unit_of_measurement": "W", "state_class": "measurement", "icon": "mdi:solar-power"}
SENSORS = {
    "leistung_jetzt": {**_P, "name": "Leistung jetzt", "attributes": True},
    "leistung_naechste_stunde": {**_P, "name": "Leistung nächste Stunde"},
    "heute": {**_E, "name": "Energie heute", "attributes": True},
    "heute_rest": {**_E, "name": "Energie Resttag heute"},
    "morgen": {**_E, "name": "Energie morgen", "attributes": True},
    "uebermorgen": {**_E, "name": "Energie übermorgen"},
    "abweichung_7d": {"name": "Abweichung 7 Tage", "unit_of_measurement": "kWh", "state_class": "measurement",
                      "icon": "mdi:target", "attributes": True},
    "status": {"name": "Status", "icon": "mdi:information-outline", "attributes": True,
               "entity_category": "diagnostic"},
}


def mqtt_settings() -> dict:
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
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="pv_prognose_app")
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
        for oid, cfg in SENSORS.items():
            cfg = dict(cfg)
            has_attr = cfg.pop("attributes", False)
            payload = {**cfg, "unique_id": f"{PREFIX}_{oid}", "default_entity_id": f"sensor.{PREFIX}_{oid}",
                       "state_topic": f"{PREFIX}/{oid}/state", "availability_topic": AVAIL, "device": DEVICE}
            if has_attr:
                payload["json_attributes_topic"] = f"{PREFIX}/{oid}/attr"
            client.publish(f"homeassistant/sensor/{PREFIX}/{oid}/config", json.dumps(payload), retain=True)
        client.publish(AVAIL, "online", retain=True)

    def state(self, oid: str, value, attrs: dict | None = None):
        self.c.publish(f"{PREFIX}/{oid}/state", "None" if value is None else str(value), retain=True)
        if attrs is not None:
            self.c.publish(f"{PREFIX}/{oid}/attr", json.dumps(attrs, ensure_ascii=False), retain=True)

    def close(self):
        self.c.publish(AVAIL, "offline", retain=True)
        self.c.loop_stop()
        self.c.disconnect()
