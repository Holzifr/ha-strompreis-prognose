"""Datenquellen: Börsenpreise, Wetter, Flusspegel, Standort, ENTSO-E.

Alle Funktionen liefern stündliche Daten mit UTC-Index (Stundenbeginn).
"""
import logging
import os
import xml.etree.ElementTree as ET

import numpy as np
import pandas as pd
import requests

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)
HTTP = requests.Session()
HTTP.headers["User-Agent"] = "strompreis-prognose-ha-app/0.1"
# Kurze Aussetzer der Datendienste (503, 429, Verbindungsabbruch) selbst abfangen:
# bis zu 3 Wiederholungen mit 10 s, 20 s, 40 s Pause.
_RETRY = Retry(total=3, connect=3, read=2, status=3, backoff_factor=10,
               status_forcelist=(429, 500, 502, 503, 504), allowed_methods=("GET",),
               respect_retry_after_header=True, raise_on_status=False)
HTTP.mount("https://", HTTPAdapter(max_retries=_RETRY))
HTTP.mount("http://", HTTPAdapter(max_retries=Retry(total=2, backoff_factor=2)))
TIMEOUT = 60

# Wetterpunkte, die den Preis bestimmen: Wind im Norden, Sonne im Süden,
# Temperatur in Ballungsräumen. Die Postleitzahl kommt als Punkt "lokal" dazu.
WEATHER_POINTS = {
    "wind_sh": (54.3, 9.3),        # Schleswig-Holstein
    "wind_nordsee": (54.4, 6.8),   # Offshore Nordsee
    "wind_ost": (53.3, 12.8),      # Mecklenburg/Brandenburg
    "wind_nds": (52.8, 8.5),       # Niedersachsen
    "solar_by": (48.6, 11.0),      # Bayern
    "solar_bw": (48.7, 9.2),       # Baden-Württemberg
    "solar_mitte": (51.2, 10.5),   # Thüringen/Sachsen-Anhalt
    "temp_berlin": (52.5, 13.4),
    "temp_ruhr": (51.45, 7.0),
    "at_wien": (48.2, 16.37),
    "at_linz": (48.3, 14.29),
    "at_graz": (47.07, 15.44),
    "at_innsbruck": (47.26, 11.39),
}
WEATHER_VARS = ["temperature_2m", "wind_speed_100m", "shortwave_radiation", "cloud_cover"]

# Flusspunkte (GloFAS-Abfluss über Open-Meteo Flood API): Laufkraftwerke
RIVER_POINTS = {
    "donau_krems": (48.40, 15.60),
    "donau_linz": (48.31, 14.30),
    "inn_passau": (48.57, 13.47),
    "enns_steyr": (48.04, 14.42),
    "drau_villach": (46.61, 13.85),
}

ENTSOE_URL = "https://web-api.tp.entsoe.eu/api"
EIC = {"DE_LU": "10Y1001A1001A82H", "AT": "10YAT-APG------L"}


def _hourly(s: pd.Series) -> pd.Series:
    s = s.sort_index()
    s = s[~s.index.duplicated(keep="last")]
    return s.resample("1h").mean()


# ---------------------------------------------------------------------------
# Börsenpreise (aWATTar Österreich = EPEX Day-Ahead AT)
# ---------------------------------------------------------------------------
def awattar_prices(start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    """Day-Ahead-Preise AT in EUR/MWh, stündlich gemittelt (auch bei 15-min-Produkten)."""
    parts = []
    t = start
    while t < end:
        t2 = min(t + pd.Timedelta(days=30), end)
        r = HTTP.get("https://api.awattar.at/v1/marketdata",
                     params={"start": int(t.timestamp() * 1000), "end": int(t2.timestamp() * 1000)},
                     timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json().get("data", [])
        if data:
            idx = pd.to_datetime([d["start_timestamp"] for d in data], unit="ms", utc=True)
            parts.append(pd.Series([float(d["marketprice"]) for d in data], index=idx))
        t = t2
    if not parts:
        return pd.Series(dtype=float)
    return _hourly(pd.concat(parts)).dropna()


# ---------------------------------------------------------------------------
# Standort
# ---------------------------------------------------------------------------
def ha_location():
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return None
    try:
        r = HTTP.get("http://supervisor/core/api/config",
                     headers={"Authorization": f"Bearer {token}"}, timeout=15)
        r.raise_for_status()
        j = r.json()
        return float(j["latitude"]), float(j["longitude"])
    except Exception as e:  # noqa: BLE001
        log.warning("Standort aus Home Assistant nicht lesbar: %s", e)
        return None


def geocode_plz(plz: str, land: str):
    """Postleitzahl -> (lat, lon, Ortsname) über Open-Meteo Geocoding."""
    r = HTTP.get("https://geocoding-api.open-meteo.com/v1/search",
                 params={"name": plz, "count": 20, "language": "de", "countryCode": land},
                 timeout=TIMEOUT)
    r.raise_for_status()
    res = r.json().get("results") or []
    exact = [x for x in res if plz in (x.get("postcodes") or [])]
    hit = (exact or res or [None])[0]
    if not hit:
        return None
    return float(hit["latitude"]), float(hit["longitude"]), hit.get("name", plz)


# ---------------------------------------------------------------------------
# Wetter (Open-Meteo)
# ---------------------------------------------------------------------------
def _om_frame(js, names) -> pd.DataFrame:
    items = js if isinstance(js, list) else [js]
    cols = {}
    for name, it in zip(names, items):
        h = it["hourly"]
        idx = pd.to_datetime(h["time"], utc=True)
        for v in WEATHER_VARS:
            if v in h:
                cols[f"{name}.{v}"] = pd.Series(h[v], index=idx, dtype=float)
    return pd.DataFrame(cols)


def _om_request(url: str, points: dict, extra: dict, timeout: float = TIMEOUT * 2) -> pd.DataFrame:
    names = list(points)
    params = {
        "latitude": ",".join(f"{points[n][0]:.4f}" for n in names),
        "longitude": ",".join(f"{points[n][1]:.4f}" for n in names),
        "hourly": ",".join(WEATHER_VARS),
        "wind_speed_unit": "ms",
        "timezone": "UTC",
        **extra,
    }
    r = HTTP.get(url, params=params, timeout=timeout)
    r.raise_for_status()
    return _om_frame(r.json(), names)


def weather_history(points: dict, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Archivierte Wetterprognosen (nicht Messwerte), damit Training und Betrieb zusammenpassen."""
    parts = []
    t = start.normalize()
    while t < end:
        t2 = min(t + pd.Timedelta(days=90), end)
        parts.append(_om_request("https://historical-forecast-api.open-meteo.com/v1/forecast", points,
                                 {"start_date": t.strftime("%Y-%m-%d"),
                                  "end_date": (t2 - pd.Timedelta(hours=1)).strftime("%Y-%m-%d")}))
        t = t2
    return pd.concat(parts).sort_index() if parts else pd.DataFrame()


def weather_forecast(points: dict) -> pd.DataFrame:
    return _om_request("https://api.open-meteo.com/v1/forecast", points,
                       {"past_days": 3, "forecast_days": 4}, timeout=TIMEOUT)


def weather_features(raw: pd.DataFrame) -> pd.DataFrame:
    """Rohwerte der Wetterpunkte zu preisrelevanten Größen verdichten."""
    if raw is None or raw.empty:
        return pd.DataFrame()
    raw = raw[~raw.index.duplicated(keep="last")].sort_index()

    def cols(prefixes, var):
        return [c for c in raw.columns
                if c.endswith("." + var) and any(c.startswith(p) for p in prefixes)]

    f = pd.DataFrame(index=raw.index)
    w = raw[cols(["wind_"], "wind_speed_100m")]
    if not w.empty:
        f["wind_de_ms"] = w.mean(axis=1)
        # grobe Leistungskurve: Anlauf 3 m/s, Nennleistung ab 12 m/s
        f["wind_de_power"] = ((w.clip(3, 12) - 3) / 9).pow(3).mean(axis=1)
    s = raw[cols(["solar_"], "shortwave_radiation")]
    if not s.empty:
        f["solar_de_wm2"] = s.mean(axis=1)
    c = raw[cols(["solar_", "temp_"], "cloud_cover")]
    if not c.empty:
        f["cloud_de"] = c.mean(axis=1)
    t = raw[cols(["temp_", "solar_", "wind_"], "temperature_2m")]
    if not t.empty:
        f["temp_de"] = t.mean(axis=1)
        f["hdd_de"] = (16 - f["temp_de"]).clip(lower=0)
    ta = raw[cols(["at_"], "temperature_2m")]
    if not ta.empty:
        f["temp_at"] = ta.mean(axis=1)
        f["hdd_at"] = (16 - f["temp_at"]).clip(lower=0)
    sa = raw[cols(["at_"], "shortwave_radiation")]
    if not sa.empty:
        f["solar_at_wm2"] = sa.mean(axis=1)
    for v, n in (("temperature_2m", "lokal_temp"), ("shortwave_radiation", "lokal_solar_wm2"),
                 ("cloud_cover", "lokal_cloud")):
        if f"lokal.{v}" in raw.columns:
            f[n] = raw[f"lokal.{v}"]
    return f.resample("1h").mean()


# ---------------------------------------------------------------------------
# Flusspegel / Abfluss (Open-Meteo Flood API, GloFAS, täglich)
# ---------------------------------------------------------------------------
def _river_request(extra: dict) -> pd.DataFrame:
    names = list(RIVER_POINTS)
    params = {
        "latitude": ",".join(f"{RIVER_POINTS[n][0]:.3f}" for n in names),
        "longitude": ",".join(f"{RIVER_POINTS[n][1]:.3f}" for n in names),
        "daily": "river_discharge",
        **extra,
    }
    r = HTTP.get("https://flood-api.open-meteo.com/v1/flood", params=params, timeout=TIMEOUT * 2)
    r.raise_for_status()
    js = r.json()
    items = js if isinstance(js, list) else [js]
    cols = {}
    for n, it in zip(names, items):
        d = it["daily"]
        cols[f"abfluss_{n}"] = pd.Series(d["river_discharge"], index=pd.to_datetime(d["time"], utc=True),
                                         dtype=float)
    return pd.DataFrame(cols)


def river_history(start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    return _river_request({"start_date": start.strftime("%Y-%m-%d"),
                           "end_date": end.strftime("%Y-%m-%d")})


def river_forecast() -> pd.DataFrame:
    return _river_request({"past_days": 7, "forecast_days": 7})


def river_hourly(daily: pd.DataFrame, end: pd.Timestamp) -> pd.DataFrame:
    if daily is None or daily.empty:
        return pd.DataFrame()
    daily = daily[~daily.index.duplicated(keep="last")].sort_index()
    idx = pd.date_range(daily.index.min(), max(end, daily.index.max()), freq="1h", tz="UTC")
    h = daily.reindex(idx).ffill()
    h["abfluss_summe"] = h.sum(axis=1, min_count=1)
    return h


# ---------------------------------------------------------------------------
# ENTSO-E (optional, kostenloser Token)
# ---------------------------------------------------------------------------
def _parse_entsoe(xml_text: str) -> pd.Series:
    root = ET.fromstring(xml_text)
    out = []
    for ts in root.iter():
        if not ts.tag.endswith("TimeSeries"):
            continue
        for per in ts.iter():
            if not per.tag.endswith("Period"):
                continue
            start = res = None
            pts = {}
            for el in per.iter():
                tag = el.tag.split("}")[-1]
                if tag == "start" and start is None:
                    start = pd.Timestamp(el.text)
                elif tag == "resolution":
                    res = pd.Timedelta(el.text.replace("PT", "").lower().replace("m", "min"))
                elif tag == "Point":
                    pos = qty = None
                    for c in el:
                        ct = c.tag.split("}")[-1]
                        if ct == "position":
                            pos = int(c.text)
                        elif ct == "quantity":
                            qty = float(c.text)
                    if pos is not None:
                        pts[pos] = qty
            if start is None or res is None or not pts:
                continue
            n = max(pts)
            vals = pd.Series([pts.get(i, np.nan) for i in range(1, n + 1)]).ffill()  # A03-Kurven
            idx = pd.date_range(start, periods=n, freq=res)
            s = pd.Series(vals.values, index=idx)
            out.append(s)
    if not out:
        return pd.Series(dtype=float)
    # mehrere TimeSeries (z. B. Wind on/offshore, Solar) je Zeitpunkt aufsummieren
    allp = pd.concat(out, axis=1)
    hourly = allp.resample("1h").mean()
    return hourly.sum(axis=1, min_count=1)


def _entsoe(token: str, params: dict, start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    parts = []
    t = start
    while t < end:
        t2 = min(t + pd.Timedelta(days=90), end)
        p = {"securityToken": token, **params,
             "periodStart": t.strftime("%Y%m%d%H00"), "periodEnd": t2.strftime("%Y%m%d%H00")}
        r = HTTP.get(ENTSOE_URL, params=p, timeout=TIMEOUT * 2)
        if r.status_code == 200 and "Acknowledgement_MarketDocument" not in r.text:
            parts.append(_parse_entsoe(r.text))
        elif r.status_code not in (200, 400):
            r.raise_for_status()
        t = t2
    if not parts:
        return pd.Series(dtype=float)
    s = pd.concat(parts)
    return s[~s.index.duplicated(keep="last")].sort_index()


def entsoe_features(token: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Day-Ahead-Lastprognose und Wind/PV-Prognose für DE-LU und AT, plus Residuallast."""
    cols = {}
    for zone in ("DE_LU", "AT"):
        eic = EIC[zone]
        z = zone.lower()
        cols[f"last_{z}"] = _entsoe(token, {"documentType": "A65", "processType": "A01",
                                            "outBiddingZone_Domain": eic}, start, end)
        cols[f"ee_{z}"] = _entsoe(token, {"documentType": "A69", "processType": "A01",
                                          "in_Domain": eic}, start, end)
    df = pd.DataFrame(cols)
    if df.empty:
        return df
    df["residuallast"] = (df.get("last_de_lu", 0) + df.get("last_at", 0)
                          - df.get("ee_de_lu", 0).fillna(0) - df.get("ee_at", 0).fillna(0))
    return df


# ---------------------------------------------------------------------------
# energy-charts.info (Fraunhofer ISE): Day-Ahead-Prognosen ohne Anmeldung
# ---------------------------------------------------------------------------
EC_URL = "https://api.energy-charts.info/public_power_forecast"
EC_TYPES = {"de_lu": ("de", ("load",), ("wind_onshore", "wind_offshore", "solar")),
            "at": ("at", ("load",), ("wind_onshore", "solar"))}


def _ec_series(country: str, ptype: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    """Eine Prognosereihe (MW, Viertelstunden) als Stundenmittel. Noch nicht veröffentlichte
    Werte liefert die Schnittstelle als null; sie fallen hier weg."""
    params = {"country": country, "production_type": ptype, "forecast_type": "day-ahead",
              "start": start.tz_convert("Europe/Vienna").strftime("%Y-%m-%d"),
              "end": end.tz_convert("Europe/Vienna").strftime("%Y-%m-%d")}
    r = HTTP.get(EC_URL, params=params, timeout=TIMEOUT)
    if r.status_code == 404:  # "no content available", z. B. für einen Zeitraum ohne Daten
        return pd.Series(dtype=float)
    r.raise_for_status()
    js = r.json()
    s = pd.Series(js.get("forecast_values") or [], dtype=float,
                  index=pd.to_datetime(js.get("unix_seconds") or [], unit="s", utc=True)).dropna()
    if s.empty:
        return s
    h = s.resample("1h")
    # nur volle Stunden übernehmen (4 Viertelstunden), sonst wäre der Rand verzerrt
    return h.mean()[h.count() == 4]


def energy_charts_features(start: pd.Timestamp, end: pd.Timestamp, chunk_days: int = 90) -> pd.DataFrame:
    """Lastprognose und Wind/PV-Prognose für DE und AT im gleichen Format wie entsoe_features,
    damit das Modell beide Quellen gleich behandelt."""
    parts = []
    t = start.normalize()
    while t < end:
        t2 = min(t + pd.Timedelta(days=chunk_days), end)
        cols = {}
        for z, (country, load_types, ee_types) in EC_TYPES.items():
            cols[f"last_{z}"] = _ec_series(country, load_types[0], t, t2)
            ee = [_ec_series(country, et, t, t2) for et in ee_types]
            ee = [x for x in ee if not x.empty]
            # Summe nur dort, wo alle Teile vorliegen
            cols[f"ee_{z}"] = pd.concat(ee, axis=1).sum(axis=1, min_count=len(ee)) if ee else pd.Series(dtype=float)
        parts.append(pd.DataFrame(cols))
        t = t2
    df = pd.concat(parts).sort_index() if parts else pd.DataFrame()
    if df.empty:
        return df
    df = df[~df.index.duplicated(keep="last")]
    df["residuallast"] = df["last_de_lu"] + df["last_at"] - df["ee_de_lu"] - df["ee_at"]
    return df
