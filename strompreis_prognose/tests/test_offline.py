"""Offline-Ende-zu-Ende-Test mit synthetischen Daten (ohne Netz, ohne MQTT).

Aufruf: python3 tests/test_offline.py
"""
import requests
import json, os, sys, tempfile, time
import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
os.environ["DATA_DIR"] = tempfile.mkdtemp()

import sources, model, evaluate  # noqa: E402
import main  # noqa: E402

rng = np.random.default_rng(1)
NOW = pd.Timestamp.now(tz="UTC").floor("1h")
IDX = pd.date_range(NOW - pd.Timedelta(days=400), NOW + pd.Timedelta(days=5), freq="1h", tz="UTC")

# synthetisches Wetter: Wind als AR-Prozess, Sonne als Tagesgang
wind = np.zeros(len(IDX)); 
for i in range(1, len(IDX)):
    wind[i] = 0.97 * wind[i-1] + rng.normal(0, 0.6)
wind = np.clip(7 + 2 * wind, 0, 25)
loc = IDX.tz_convert("Europe/Vienna")
sun = np.clip(np.sin((loc.hour - 6) / 12 * np.pi), 0, None) * (600 + 300 * np.cos(2*np.pi*(loc.dayofyear-172)/365))
temp = 10 - 10 * np.cos(2*np.pi*(loc.dayofyear-200)/365) + rng.normal(0, 2, len(IDX))
RAW = pd.DataFrame(index=IDX)
for n in sources.WEATHER_POINTS:
    RAW[f"{n}.wind_speed_100m"] = wind + rng.normal(0, 0.5, len(IDX))
    RAW[f"{n}.shortwave_radiation"] = sun
    RAW[f"{n}.temperature_2m"] = temp
    RAW[f"{n}.cloud_cover"] = 50.0
feat = sources.weather_features(RAW)
# Preis: Grundniveau + Tageskurve - Wind - Sonne + Heizlast + Wochenende + Rauschen
level = 150 + 30 * np.sin(np.arange(len(IDX)) / (24*60))
daily = 40 * np.isin(loc.hour, [7, 8, 18, 19, 20])
price = (level + daily - 180 * feat["wind_de_power"].to_numpy() - 0.08 * feat["solar_de_wm2"].to_numpy()
         + 3 * feat["hdd_de"].to_numpy() - 25 * (loc.dayofweek >= 5) + rng.normal(0, 8, len(IDX)))
PRICE = pd.Series(price, index=IDX)
KNOWN_END = model.known_until(pd.DatetimeIndex([NOW]))[0]

def fake_prices(a, b):
    s = PRICE[(PRICE.index >= a) & (PRICE.index < b)]
    return s[s.index <= KNOWN_END]
def fake_wh(points, a, b):
    return RAW[(RAW.index >= a) & (RAW.index < b + pd.Timedelta(days=1))]
def fake_wf(points):
    return RAW[(RAW.index >= NOW - pd.Timedelta(days=3)) & (RAW.index < NOW + pd.Timedelta(days=4))]
RIV = pd.DataFrame({f"abfluss_{n}": 1500 + 500*np.sin(np.arange(410)/30) for n in sources.RIVER_POINTS},
                   index=pd.date_range(NOW.normalize() - pd.Timedelta(days=402), periods=410, freq="1D", tz="UTC"))
sources.awattar_prices = fake_prices
sources.weather_history = fake_wh
sources.weather_forecast = fake_wf
sources.river_history = lambda a, b: RIV[(RIV.index >= a.normalize()) & (RIV.index <= b)]
sources.river_forecast = lambda: RIV[RIV.index >= NOW.normalize() - pd.Timedelta(days=7)]
sources.ha_location = lambda: (48.3, 14.3)

# synthetische Last/Wind/PV-Prognosen (energy-charts), nur soweit "veröffentlicht"
EC_KNOWN = model.known_until(pd.DatetimeIndex([NOW]), model.ENTSOE_HOUR)[0]
EC = pd.DataFrame({"last_de_lu": 55000 + 8000 * daily / 40 + 300 * feat["hdd_de"].to_numpy(),
                   "ee_de_lu": 40000 * feat["wind_de_power"].to_numpy() + 30 * feat["solar_de_wm2"].to_numpy(),
                   "last_at": 6500 + 900 * daily / 40, "ee_at": 2 * feat["solar_at_wm2"].to_numpy()}, index=IDX)
EC["residuallast"] = EC.last_de_lu + EC.last_at - EC.ee_de_lu - EC.ee_at
EC_CALLS = []
def fake_ec(a, b):
    EC_CALLS.append((a, b))
    return EC[(EC.index >= a) & (EC.index < b) & (EC.index <= EC_KNOWN)]
sources.energy_charts_features = fake_ec

opts = main.load_options(); opts.update(trainingstage=360, prognose_stunden=48)
app = main.App(opts, publisher=None)
assert "lokal" in app.points
assert app.lastquelle() == "energy-charts"
t0 = time.time(); app.update_data(); print(f"Daten: {time.time()-t0:.1f}s")
fr = app.frame(NOW)
print("Merkmale:", len(fr.feature_names))
t0 = time.time(); app.train(fr); print(f"Training inkl. Rückblick: {time.time()-t0:.1f}s")
bt = json.loads(app.store.get_meta("backtest")); print("Rückblick:", bt)
assert bt["mae_modell"] < bt["mae_naiv_vortag"], "Modell muss besser als Vortag sein"
print("Wichtigkeit:", app.store.get_meta("wichtigkeit"))

# Prognosen für die letzten 3 Tage nachstellen (jeweils nur damals bekannte Preise)
for h in range(72, 0, -1):
    iss = NOW - pd.Timedelta(hours=h)
    ku = model.known_until(pd.DatetimeIndex([iss]))[0]
    fr_i = model.Frame(PRICE[(PRICE.index >= NOW - pd.Timedelta(days=60)) & (PRICE.index <= ku)],
                       app.store.exog(NOW - pd.Timedelta(days=60)), end=NOW + pd.Timedelta(days=4))
    fc = model.forecast_now(app.models, fr_i, iss, 48)
    app.store.save_forecast(iss, fc)
fc = model.forecast_now(app.models, fr, NOW, 48)
app.store.save_forecast(NOW, fc)
out = app.publish(NOW, fc)
st, attrs = out["prognose"]
f = attrs["forecast"]
print("Jetzt:", st, "| Prognosepunkte:", len(f), "davon Modell:", sum(x["k"] == "model" for x in f))
assert len(f) >= 48 and all(x.get("lo", 0) <= x.get("p") <= x.get("hi", 1e9) for x in f if x["k"] == "model")
assert pd.Timestamp(f[-1]["t"]) <= NOW + pd.Timedelta(hours=48)
print("Vergleich 24h:", len(attrs["vergleich_24h"]), "Stunden")
m = out["mae_7d"][1]
print({k: v for k, v in m.items() if not isinstance(v, dict)})
assert out["mae_24h"][0] is not None and 20 <= len(attrs["vergleich_24h"]) <= 25
print("Günstigste Stunde:", out["guenstigste_stunde"][0])
print("Größe Attribute (Bytes):", len(json.dumps(attrs)))
assert len(json.dumps(attrs)) < 16000, "HA speichert Attribute über 16 KB nicht"
print("ALLE TESTS OK")

# Zweiter Durchlauf: Flussdaten-Abfrage darf nicht in der Zukunft beginnen
calls = []
orig = sources.river_history
def spy(a, b):
    calls.append((a, b)); return orig(a, b)
sources.river_history = spy
app.update_data()
assert calls and all(a <= b for a, b in calls), calls
print("Flussdaten-Folgeabruf OK:", calls[-1][0].date(), "bis", calls[-1][1].date())
assert app.need_training(fr) is False
app.store.set_meta("version", "0.0.0")
assert app.need_training(fr) is True, "nach Versionswechsel muss neu trainiert werden"
print("Versionswechsel-Training OK")
app.store.set_meta("version", main.VERSION.rsplit(".", 1)[0] + ".99")
assert app.need_training(fr) is False, "Fehlerkorrektur-Update darf kein Neutraining auslösen"
print("Patch-Update ohne Neutraining OK")

# Ausfall von Wetter-, Preis- und Flussdienst: Durchlauf muss mit gespeicherten Daten weiterlaufen
def down(*_a, **_k):
    raise requests.exceptions.HTTPError("503 Server Error: Service Unavailable")
sources.weather_forecast = down
sources.awattar_prices = down
sources.river_history = down
sources.energy_charts_features = down
app.cycle()
assert app.status["phase"] == "OK mit Warnung", app.status
assert len(app.status["warnungen"]) == 4, app.status["warnungen"]
out = app.publish(NOW, fc)
assert out["status"][1]["warnungen"] and out["status"][1]["letzte_prognose"]
print("Ausfall-Test OK:", app.status["warnungen"][0][:70], "...")

# energy-charts: Merkmale im Modell, Abruf läuft
assert any(n.startswith(("last_", "ee_", "residuallast")) for n in fr.feature_names), fr.feature_names
assert EC_CALLS and EC_CALLS[0][0] < NOW - pd.Timedelta(days=300), "Historie muss einmalig geholt werden"
print("energy-charts-Merkmale OK:", [n for n in fr.feature_names if n.startswith(("last_", "ee_", "resid"))])

# Auswertung einer echten Antwort: null-Werte und angebrochene Stunden fallen weg
class R:
    status_code = 200
    def raise_for_status(self): pass
    def json(self):
        t0 = int(pd.Timestamp("2026-01-01T00:00Z").timestamp())
        return {"unix_seconds": [t0 + 900 * i for i in range(10)],
                "forecast_values": [1, 2, 3, 4, 5, 6, 7, 8, None, None]}
orig_get = sources.HTTP.get
sources.HTTP.get = lambda *a, **k: R()
s_ec = sources._ec_series("de", "load", pd.Timestamp("2026-01-01", tz="UTC"), pd.Timestamp("2026-01-02", tz="UTC"))
sources.HTTP.get = orig_get
assert list(s_ec.round(2)) == [2.5, 6.5], s_ec
print("energy-charts-Auswertung OK")
