"""Offline-Test mit synthetischen Daten (ohne Netz, ohne MQTT).

Aufruf: python3 tests/test_offline.py
Simuliert 30 Tage Stundenbetrieb mit drei Quellen unterschiedlicher Güte und prüft,
dass die App die beste Quelle am stärksten gewichtet und die Mischung besser ist als
der Durchschnitt der Quellen.
"""
import json
import math
import os
import random
import sys
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
os.environ["DATA_DIR"] = tempfile.mkdtemp()

import learn  # noqa: E402
import main  # noqa: E402
import sources  # noqa: E402

H = 3600
TZ = ZoneInfo("Europe/Vienna")
rng = random.Random(7)
REAL = {"open_meteo": sources.open_meteo, "solcast": sources.solcast}
START = int(datetime(2026, 11, 20, tzinfo=TZ).timestamp())
DAYS = 30


# ------------------------------------------------------------------ Einheiten
def test_units():
    assert sources._iso_to_ts("2026-12-20T17:30:00.0000000Z") == int(datetime(2026, 12, 20, 17, 30, tzinfo=ZoneInfo("UTC")).timestamp())
    assert sources._iso_to_ts("2026-12-20T16:00:00.123456+00:00") == int(datetime(2026, 12, 20, 16, tzinfo=ZoneInfo("UTC")).timestamp())
    # Zähler: 10:20 -> 5, 11:30 -> 7, 13:10 -> 1 (Neustart)
    b = 1797760800  # 2026-12-20 10:00 UTC
    s = [(b + 1200, 5.0), (b + H + 1800, 7.0), (b + 3 * H + 600, 1.0)]
    hrs = sources.counter_hourly(s, b, b + 4 * H)
    assert hrs == {b + H: 2.0, b + 2 * H: 0.0}, hrs  # 10-11 ohne Wert davor, 13-14 Neustart
    assert sources.pv_kwh(0, 10, 8) == 0 and 5 < sources.pv_kwh(800, 5, 8.82) < 7
    print("Einheiten ok")


class FakeResp:
    def __init__(self, js, code=200):
        self._js, self.status_code = js, code

    def json(self):
        return self._js

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def test_parsers():
    t = [1797760800 + i * H for i in range(3)]
    om = {"hourly": {"time": t, "global_tilted_irradiance_a": [0, 500, None], "temperature_2m_a": [0, 5, 5],
                     "global_tilted_irradiance_b": [100, 100, 100], "temperature_2m_b": [0, 0, 0]}}
    orig = sources.HTTP.get
    sources.HTTP.get = lambda *a, **k: FakeResp(om)
    out = REAL["open_meteo"](48, 16, [{"neigung": 7, "azimut": 180, "kwp": 8}], ["a", "b"], inverter_kw=0.5)
    assert set(out) == {"a", "b"} and out["a"][t[1] - H] == 0.5 and t[2] - H not in out["a"], out
    sc = {"forecasts": [{"pv_estimate": 2.0, "period_end": "2026-12-20T10:30:00.0000000Z", "period": "PT30M"},
                        {"pv_estimate": 4.0, "period_end": "2026-12-20T11:00:00.0000000Z", "period": "PT30M"}]}
    sources.HTTP.get = lambda *a, **k: FakeResp(sc)
    assert REAL["solcast"]("k", ["x"]) == {1797760800: 3.0}
    sources.HTTP.get = orig
    print("Parser ok")


# ------------------------------------------------------------ Simulation
def clear_sky(ts):
    loc = datetime.fromtimestamp(ts + H / 2, TZ)
    h = loc.hour + loc.minute / 60
    return max(0.0, math.sin((h - 7.8) / 8.4 * math.pi)) * 4.5 if 7.8 < h < 16.2 else 0.0


CLOUD = {}
SNOW = {START // 86400 + DAYS - 4}  # 1 Tag Schnee: echte Erzeugung 0


def truth(ts):
    d = (ts - START) // 86400
    return clear_sky(ts) * CLOUD.setdefault(d, rng.choice([0.1, 0.3, 0.6, 0.9, 1.0]))


def actual(ts):
    return 0.0 if ts // 86400 in SNOW else truth(ts) * 0.92


NOISE = {"icon_seamless": (1.25, 0.05), "gfs_seamless": (0.8, 0.45)}
DAYNOISE = {}


def fake_open_meteo(lat, lon, planes, models, inv=0):
    out = {}
    for m in models:
        bias, sd = NOISE[m]
        vals = {}
        for t in range(NOW[0] - NOW[0] % H - H, NOW[0] + 72 * H, H):
            d = (t - START) // 86400
            err = DAYNOISE.setdefault((m, d), max(0.05, 1 + rng.gauss(0, sd)))
            vals[t] = truth(t) * bias * err
        out[m] = vals
    return out


def fake_solcast(key, sites):
    vals = {}
    for t in range(NOW[0] - NOW[0] % H, NOW[0] + 72 * H, H):
        d = (t - START) // 86400
        err = DAYNOISE.setdefault(("solcast", d), max(0.05, 1 + rng.gauss(0, 0.15)))
        vals[t] = truth(t) * err
    return vals


def fake_actual(entity, a, b):
    out = {t: actual(t) for t in range(a - a % H, b, H)}
    if a - a % H <= START + 30 * H < b:
        out[START + 30 * H] = 28349.7  # Zählersprung wie nach einem Neustart
    return out


NOW = [START]
sources.ha_config = lambda: (48.2, 16.3, "Europe/Vienna")
sources.open_meteo = fake_open_meteo
sources.solcast = fake_solcast
sources.ha_actual = fake_actual
sources.ha_state = lambda e: (3.9, "kWh")


class Pub:
    def __init__(self):
        self.s = {}

    def state(self, oid, v, attrs=None):
        self.s[oid] = (v, attrs)


def test_simulation():
    opts = main.load_options()
    opts.update({"modelle": ["icon_seamless", "gfs_seamless"], "solcast_api_key": "k", "solcast_site_ids": "a",
                 "solcast_abrufe_pro_tag": 6, "vergleich_sensor": "sensor.x", "lerntage": 21})
    pub = Pub()
    app = main.App(opts, pub, now_fn=lambda: NOW[0])
    out = None
    for i in range(DAYS * 24):
        NOW[0] = START + i * H + 240
        out = app.cycle()
    st = out["status"][1]
    print("Gewichte:", st["gewichte"])
    print("Faktoren:", st["korrekturfaktoren"])
    print("Ausgeschlossen:", st["ausgeschlossene_tage"])
    print("Abweichung 7 d:", out["abweichung_7d"])
    g, k = st["gewichte"], st["korrekturfaktoren"]
    assert g["om_icon_seamless"] > g["solcast"] > g["om_gfs_seamless"], g
    assert 0.65 < k["om_icon_seamless"] < 0.82, k  # 0.92 / 1.25 = 0.74
    assert len(st["ausgeschlossene_tage"]) == 1, st
    mix_err = out["abweichung_7d"][0]
    per = out["abweichung_7d"][1]["je_quelle"]
    assert mix_err is not None and mix_err < sum(per.values()) / len(per), (mix_err, per)
    # Ausgabe passt zusammen
    h, m = out["heute"], out["morgen"]
    assert h[0] is not None and abs(h[0] - h[1]["ist_bisher"] - h[1]["rest"]) < 0.02, h
    assert m[0] is not None and m[1]["spanne_min"] <= m[0] <= m[1]["spanne_max"], m
    assert set(m[1]["je_quelle"]) == {"om_icon_seamless", "om_gfs_seamless", "solcast"}, m
    assert len(out["leistung_jetzt"][1]["prognose"]) == 48
    json.dumps(out)  # alles als JSON darstellbar
    assert pub.s["status"][0] in ("OK", "OK mit Warnung")
    print("Heute:", h[0], "Morgen:", m[0], m[1])
    print("Simulation ok")


def test_fresh_start():
    """Ohne Historie: gleiche Gewichte, Faktor 1, trotzdem eine Prognose."""
    os.environ["DATA_DIR"] = tempfile.mkdtemp()
    main.DATA_DIR = os.environ["DATA_DIR"]
    NOW[0] = START + 9 * H
    opts = main.load_options()
    opts.update({"modelle": ["icon_seamless", "gfs_seamless"]})
    out = main.App(opts, None, now_fn=lambda: NOW[0]).cycle()
    g = out["status"][1]["gewichte"]
    assert g == {"om_icon_seamless": 0.5, "om_gfs_seamless": 0.5}, g
    assert out["morgen"][0] is not None and out["abweichung_7d"][0] is None
    print("Frischer Start ok")


def test_open_meteo_down():
    os.environ["DATA_DIR"] = tempfile.mkdtemp()
    main.DATA_DIR = os.environ["DATA_DIR"]

    def boom(*a, **k):
        raise RuntimeError("offline")
    keep = sources.open_meteo
    sources.open_meteo = boom
    out = main.App(main.load_options(), None, now_fn=lambda: NOW[0]).cycle()
    sources.open_meteo = keep
    assert out["status"][0] == "OK mit Warnung" and out["morgen"][0] is None
    print("Ausfall ok")


if __name__ == "__main__":
    test_units()
    test_parsers()
    test_simulation()
    test_fresh_start()
    test_open_meteo_down()
    print("Alle Tests bestanden")
