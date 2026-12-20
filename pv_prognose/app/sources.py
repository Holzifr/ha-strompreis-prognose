"""Datenquellen: Open-Meteo (mehrere Wettermodelle), Solcast, Home Assistant.

Alle Zeiten sind Unix-Sekunden (UTC) des Stundenbeginns. Eine Stunde mit dem
Schlüssel t umfasst [t, t + 3600). Energie in kWh je Stunde.
"""
import logging
import os
from datetime import datetime, timezone

import requests

log = logging.getLogger(__name__)
HTTP = requests.Session()
HTTP.headers["User-Agent"] = "ha-pv-prognose/0.1"
TIMEOUT = 30
H = 3600

OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
SOLCAST = "https://api.solcast.com.au/rooftop_sites/{}/forecasts"

PR = 0.86          # Systemverluste (Kabel, Wechselrichter, Verschmutzung); die App lernt den Rest
TEMP_COEFF = -0.004  # Leistung je Kelvin Zelltemperatur über 25 °C


def _iso_to_ts(s: str) -> int:
    s = s.strip().replace("Z", "+00:00")
    if "." in s:  # Solcast schickt 7 Nachkommastellen, Python nimmt höchstens 6
        head, tail = s.split(".", 1)
        frac, _, off = tail.partition("+")
        s = head + "." + frac[:6] + ("+" + off if off else "")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


# --------------------------------------------------------------- Home Assistant
def _ha(path: str, params: dict | None = None):
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise RuntimeError("Kein SUPERVISOR_TOKEN: läuft die App in Home Assistant?")
    r = HTTP.get("http://supervisor/core/api" + path, params=params,
                 headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


def ha_config() -> tuple[float, float, str]:
    c = _ha("/config")
    return float(c["latitude"]), float(c["longitude"]), c.get("time_zone") or "Europe/Vienna"


def ha_state(entity: str) -> tuple[float | None, str | None]:
    s = _ha(f"/states/{entity}")
    try:
        v = float(s["state"])
    except (TypeError, ValueError):
        v = None
    return v, (s.get("attributes") or {}).get("unit_of_measurement")


_TO_KWH = {"Wh": 0.001, "kWh": 1.0, "MWh": 1000.0}


def counter_hourly(samples: list[tuple[int, float]], start: int, end: int) -> dict[int, float]:
    """Stündliche Energie aus einem Zählerstand (total_increasing).

    samples: (Zeit, Zählerstand) sortiert. Der Zähler gilt bis zur nächsten Änderung.
    Stunden mit Rücksprung (Zähler neu gestartet) oder ohne Wert davor fallen weg.
    """
    out, i, last = {}, 0, None
    vals = {}
    for b in range(start - start % H, end + 1, H):
        while i < len(samples) and samples[i][0] <= b:
            last = samples[i][1]
            i += 1
        vals[b] = last
    for b, v in vals.items():
        nxt = vals.get(b + H)
        if v is None or nxt is None:
            continue
        d = nxt - v
        if d >= 0:
            out[b] = d
    return out


def ha_actual(entity: str, start: int, end: int) -> dict[int, float]:
    """Erzeugte kWh je Stunde aus der Verlaufsdatenbank von Home Assistant."""
    _, unit = ha_state(entity)
    f = _TO_KWH.get(unit or "kWh")
    if f is None:
        raise ValueError(f"{entity} hat die Einheit {unit}, gebraucht wird Wh, kWh oder MWh")
    t0 = datetime.fromtimestamp(start - H, tz=timezone.utc).isoformat()
    t1 = datetime.fromtimestamp(end, tz=timezone.utc).isoformat()
    js = _ha(f"/history/period/{t0}", {"filter_entity_id": entity, "end_time": t1,
                                      "minimal_response": "", "no_attributes": ""})
    samples = []
    for row in (js[0] if js else []):
        try:
            v = float(row["state"]) * f
        except (TypeError, ValueError, KeyError):
            continue
        t = row.get("last_changed") or row.get("last_updated")
        if t:
            samples.append((_iso_to_ts(t), v))
    samples.sort()
    return counter_hourly(samples, start, end)


# ------------------------------------------------------------------- Open-Meteo
def pv_kwh(gti: float, temp: float | None, kwp: float) -> float:
    """Mittlere Leistung einer Stunde in kW = Energie in kWh, aus Einstrahlung auf die Modulebene."""
    if gti is None or gti <= 0:
        return 0.0
    t_cell = (temp if temp is not None else 10.0) + 0.03 * gti
    return max(0.0, kwp * gti / 1000.0 * PR * (1 + TEMP_COEFF * (t_cell - 25)))


def open_meteo(lat: float, lon: float, planes: list[dict], models: list[str], inverter_kw: float = 0
               ) -> dict[str, dict[int, float]]:
    """kWh je Stunde und Wettermodell, alle Flächen zusammen.

    Strahlung bei Open-Meteo ist der Mittelwert der VORHERGEHENDEN Stunde:
    der Wert zum Zeitpunkt t gehört zur Stunde, die bei t - 1 h beginnt.
    """
    out: dict[str, dict[int, float]] = {m: {} for m in models}
    for p in planes:
        r = HTTP.get(OPEN_METEO, timeout=TIMEOUT, params={
            "latitude": round(lat, 3), "longitude": round(lon, 3),
            "hourly": "global_tilted_irradiance,temperature_2m",
            "tilt": p["neigung"], "azimuth": int(p["azimut"]) - 180,  # Open-Meteo: 0 = Süd
            "models": ",".join(models), "forecast_days": 3, "past_days": 1,
            "timezone": "UTC", "timeformat": "unixtime"})
        r.raise_for_status()
        hourly = r.json()["hourly"]
        times = hourly["time"]
        for m in models:
            suf = f"_{m}" if len(models) > 1 else ""
            gti, temp = hourly.get("global_tilted_irradiance" + suf), hourly.get("temperature_2m" + suf)
            if not gti:
                continue
            for i, t in enumerate(times):
                if gti[i] is None:
                    continue
                k = int(t) - H
                out[m][k] = out[m].get(k, 0.0) + pv_kwh(gti[i], temp[i] if temp else None, float(p["kwp"]))
    for m in models:
        if inverter_kw > 0:
            out[m] = {t: min(v, inverter_kw) for t, v in out[m].items()}
        if not out[m]:
            log.warning("Open-Meteo liefert für %s keine Einstrahlung", m)
    return {m: v for m, v in out.items() if v}


# ---------------------------------------------------------------------- Solcast
def solcast(api_key: str, site_ids: list[str]) -> dict[int, float]:
    """kWh je Stunde aus Solcast (Hobby-Konto: bis zu 2 Dachflächen, 10 Abrufe am Tag)."""
    out: dict[int, float] = {}
    for sid in site_ids:
        r = HTTP.get(SOLCAST.format(sid), params={"format": "json", "hours": 72},
                     headers={"Authorization": f"Bearer {api_key}"}, timeout=TIMEOUT)
        if r.status_code == 429:
            raise RuntimeError("Solcast: Tageslimit erreicht")
        r.raise_for_status()
        for f in r.json().get("forecasts", []):
            end = _iso_to_ts(f["period_end"])
            minutes = 30 if f.get("period", "PT30M") == "PT30M" else int(f["period"][2:-1])
            k = (end - 1) - (end - 1) % H
            out[k] = out.get(k, 0.0) + float(f.get("pv_estimate") or 0) * minutes / 60
    return out
