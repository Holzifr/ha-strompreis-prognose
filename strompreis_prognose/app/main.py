"""Strompreis-Prognose: Daten holen, Modell trainieren, 48-h-Prognose an Home Assistant."""
import json
import logging
import os
import signal
import sys
import time
import traceback

import pandas as pd

import evaluate
import model
import sources
from store import Store

DATA_DIR = os.environ.get("DATA_DIR", "/data")
VERSION = "0.2.0"

log = logging.getLogger("strompreis")


def _minor(v) -> str:
    """'0.1.3' -> '0.1': nur eine Änderung dieser Stellen verlangt ein neues Training."""
    return ".".join(str(v or "").split(".")[:2])


def load_options() -> dict:
    defaults = {"postleitzahl": "", "land": "AT", "entsoe_token": "", "energy_charts": True, "trainingstage": 540,
                "prognose_stunden": 48, "log_level": "info"}
    try:
        with open(os.path.join(DATA_DIR, "options.json"), encoding="utf-8") as f:
            defaults.update(json.load(f))
    except FileNotFoundError:
        pass
    return defaults


def iso(t: pd.Timestamp) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class App:
    def __init__(self, opts: dict, publisher=None):
        self.o = opts
        self.H = int(opts["prognose_stunden"])
        self.store = Store(os.path.join(DATA_DIR, "prognose.db"))
        self.pub = publisher
        self.models = None
        self.status = {"phase": "Start"}
        self.points = dict(sources.WEATHER_POINTS)
        self.ort = None
        self._locate()

    # ------------------------------------------------------------------ Setup
    def _locate(self):
        loc = None
        plz = str(self.o.get("postleitzahl") or "").strip()
        if plz:
            try:
                loc = sources.geocode_plz(plz, self.o.get("land", "AT"))
                if loc:
                    self.ort = f"{plz} {loc[2]}"
            except Exception as e:  # noqa: BLE001
                log.warning("Postleitzahl %s nicht gefunden: %s", plz, e)
        if not loc:
            ha = sources.ha_location()
            if ha:
                loc = (ha[0], ha[1], "Home Assistant")
                self.ort = "Standort aus Home Assistant"
        if loc:
            self.points["lokal"] = (loc[0], loc[1])
            log.info("Standort: %s (%.3f, %.3f)", self.ort, loc[0], loc[1])

    # ---------------------------------------------------------------- Daten
    def update_data(self):
        now = pd.Timestamp.now(tz="UTC").floor("1h")
        start = now.normalize() - pd.Timedelta(days=int(self.o["trainingstage"]) + 8)

        # 1) Börsenpreise
        last = self.store.last_price_time()
        p_from = start if last is None else last - pd.Timedelta(days=2)
        log.info("Hole Preise ab %s", p_from)
        try:
            self.store.save_prices(sources.awattar_prices(p_from, now + pd.Timedelta(days=2)))
        except Exception as e:  # noqa: BLE001
            if last is None:
                raise  # ohne jede Preis-Historie geht nichts
            self._warn("Börsenpreise", e)

        # 2) Wetter: Historie einmalig, dann laufend Prognose
        lo, hi = self.store.exog_range("wind_de_ms")
        hist_end = now.normalize() - pd.Timedelta(days=2)
        if lo is None or lo > start + pd.Timedelta(days=1):
            self._weather_hist(start, hist_end)
        elif hi < hist_end:
            self._weather_hist(hi.normalize(), hist_end)
        try:
            self.store.save_exog(sources.weather_features(sources.weather_forecast(self.points)))
        except Exception as e:  # noqa: BLE001
            # Die zuletzt geholte Prognose reicht 4 Tage voraus: damit weiterrechnen.
            if hi is None:
                raise
            self._warn("Wetterprognose", e)

        # 3) Flüsse (täglicher Abfluss)
        lo, hi = self.store.exog_range("abfluss_summe")
        try:
            if lo is None or lo > start + pd.Timedelta(days=1):
                daily = sources.river_history(start, now)
            else:
                # gespeicherte Werte reichen dank Prognose in die Zukunft: Historie nur bis heute
                r_from = min(hi, now).normalize() - pd.Timedelta(days=3)
                daily = sources.river_history(r_from, now)
            fc = sources.river_forecast()
            daily = pd.concat([daily, fc])
            self.store.save_exog(sources.river_hourly(daily, now + pd.Timedelta(days=4)))
        except Exception as e:  # noqa: BLE001
            self._warn("Flussdaten", e)

        # 4) Last- und Wind/PV-Prognosen: ENTSO-E mit Token, sonst energy-charts.info
        quelle = self.lastquelle()
        if quelle:
            lo, hi = self.store.exog_range("residuallast")
            first = lo is None or lo > start + pd.Timedelta(days=1)
            e_from = start if first else hi - pd.Timedelta(days=3)
            if first:
                log.info("Hole Last/Wind/PV-Prognosen (%s) ab %s (einmalig, dauert etwas)", quelle, e_from.date())
            try:
                if quelle == "ENTSO-E":
                    df = sources.entsoe_features(self.o["entsoe_token"].strip(), e_from, now + pd.Timedelta(days=3))
                else:
                    df = sources.energy_charts_features(e_from, now + pd.Timedelta(days=3))
                self.store.save_exog(df)
            except Exception as e:  # noqa: BLE001
                if first:
                    # ohne Historie lieber gar nicht: sonst lernt das Modell mit Lücken
                    log.warning("%s-Historie nicht verfügbar: %s", quelle, e)
                    self.status.setdefault("warnungen", []).append(f"{quelle}-Historie fehlt noch, nächster Versuch in 1 h")
                else:
                    self._warn(quelle, e)

    def lastquelle(self) -> str | None:
        if (self.o.get("entsoe_token") or "").strip():
            return "ENTSO-E"
        if self.o.get("energy_charts", True):
            return "energy-charts"
        return None

    def _warn(self, quelle: str, e: Exception):
        """Eine Datenquelle fiel aus: protokollieren und im Status melden, aber weiterrechnen."""
        msg = f"{quelle} nicht erreichbar, rechne mit gespeicherten Daten weiter ({str(e)[:120]})"
        log.warning(msg)
        self.status.setdefault("warnungen", []).append(msg)

    def _weather_hist(self, a: pd.Timestamp, b: pd.Timestamp):
        log.info("Hole Wetter-Historie %s bis %s (einmalig, dauert etwas)", a.date(), b.date())
        t = a
        while t < b:
            t2 = min(t + pd.Timedelta(days=90), b)
            raw = sources.weather_history(self.points, t, t2)
            self.store.save_exog(sources.weather_features(raw))
            t = t2

    # ---------------------------------------------------------------- Modell
    def frame(self, now: pd.Timestamp) -> model.Frame:
        start = now - pd.Timedelta(days=int(self.o["trainingstage"]) + 8)
        prices = self.store.prices(start)
        exog = self.store.exog(start)
        return model.Frame(prices, exog, end=now + pd.Timedelta(hours=self.H + 48))

    def train(self, fr: model.Frame):
        self.status["phase"] = "Training"
        t0 = time.time()
        try:
            bt = model.backtest(fr, self.H)
            log.info("Rückblick (28 Tage, ehrlich): %s", bt)
            self.store.set_meta("backtest", json.dumps(bt))
        except Exception as e:  # noqa: BLE001
            log.warning("Rückblick nicht möglich: %s", e)
        X, y, w, _ = model.build_training(fr, self.H)
        self.models = model.fit(X, y, w, fr.feature_names)
        model.save_models(self.models, DATA_DIR)
        self.store.set_meta("trainiert", iso(pd.Timestamp.now(tz="UTC")))
        self.store.set_meta("version", VERSION)
        self.store.set_meta("trainingszeilen", len(y))
        self.store.set_meta("wichtigkeit", json.dumps(model.importance(self.models, fr.feature_names)))
        log.info("Training fertig: %d Zeilen, %.0f s", len(y), time.time() - t0)

    def need_training(self, fr: model.Frame) -> bool:
        if self.models is None:
            self.models = model.load_models(DATA_DIR, fr.feature_names)
        if self.models is None:
            return True
        last = self.store.get_meta("trainiert")
        if not last or _minor(self.store.get_meta("version")) != _minor(VERSION):
            return True  # nach einem Funktions-Update sofort neu trainieren (nicht bei reinen Fehlerkorrekturen)
        age = pd.Timestamp.now(tz="UTC") - pd.Timestamp(last)
        local_hour = pd.Timestamp.now(tz=model.TZ).hour
        return age > pd.Timedelta(hours=30) or (age > pd.Timedelta(hours=12) and local_hour == 3)

    # ---------------------------------------------------------------- Zyklus
    def cycle(self):
        now = pd.Timestamp.now(tz="UTC").floor("1h")
        self.status["phase"] = "Daten"
        self.status["warnungen"] = []
        self.update_data()
        fr = self.frame(now)
        if self.need_training(fr):
            self.train(fr)
        self.status["phase"] = "Prognose"
        try:
            band = float(json.loads(self.store.get_meta("backtest") or "{}").get("band_faktor", 1.0))
        except (TypeError, ValueError):
            band = 1.0
        fc = model.forecast_now(self.models, fr, now, self.H, band=band)
        if not fc.empty:
            self.store.save_forecast(now, fc)
        self.store.prune_forecasts()
        self.status["phase"] = "OK mit Warnung" if self.status.get("warnungen") else "OK"
        self.store.set_meta("letzte_prognose", iso(pd.Timestamp.now(tz="UTC")))
        self.publish(now, fc)

    # ---------------------------------------------------------------- Ausgabe
    def build_output(self, now: pd.Timestamp, fc: pd.DataFrame) -> dict:
        prices = self.store.prices(now - pd.Timedelta(days=40))
        known = prices[prices.index >= now]
        horizon_end = now + pd.Timedelta(hours=self.H)
        forecast = [{"t": iso(t), "p": round(float(p), 2), "k": "da"} for t, p in known.items()]
        fcut = fc[(fc.index > (known.index.max() if len(known) else now - pd.Timedelta(hours=1)))
                  & (fc.index <= horizon_end)]
        forecast += [{"t": iso(t), "p": round(float(r.p), 2), "k": "model",
                      "lo": round(float(r.lo), 1), "hi": round(float(r.hi), 1)} for t, r in fcut.iterrows()]
        actual = [{"t": iso(t), "p": round(float(p), 2)}
                  for t, p in prices[(prices.index >= now - pd.Timedelta(hours=24)) & (prices.index < now)].items()]
        current = prices.get(now)
        if current is None and forecast:
            current = forecast[0]["p"]

        pairs = evaluate.fair_pairs(self.store.forecasts(now - pd.Timedelta(days=31)), prices)
        met = evaluate.metrics(pairs, prices, now)
        table = evaluate.last_24h_table(pairs, now)

        next24 = [f for f in forecast if pd.Timestamp(f["t"]) < now + pd.Timedelta(hours=24)]
        cheap = sorted(next24, key=lambda f: f["p"])
        bt = self.store.get_meta("backtest")
        return {
            "prognose": (None if current is None else round(float(current), 2), {
                "updated": iso(pd.Timestamp.now(tz="UTC")), "source": "Strompreis-Prognose-App",
                "standort": self.ort, "forecast": forecast, "actual": actual, "vergleich_24h": table}),
            "mae_24h": (met.get("mae_24h"), None),
            "mae_7d": (met.get("mae_7d"), met),
            "bias_7d": (met.get("bias_7d"), None),
            "mae_naiv_7d": (met.get("mae_naiv_7d"), None),
            "guenstigste_stunde": (cheap[0]["t"] if cheap else None, {
                "guenstigste_5": [{"t": f["t"], "p": f["p"], "k": f["k"]} for f in sorted(cheap[:5], key=lambda f: f["t"])],
                "teuerste_4": [{"t": f["t"], "p": f["p"], "k": f["k"]} for f in sorted(cheap[-4:], key=lambda f: f["t"])],
            }),
            "status": (self.status.get("phase"), {
                "trainiert": self.store.get_meta("trainiert"),
                "trainingszeilen": self.store.get_meta("trainingszeilen"),
                "rueckblick_28_tage": json.loads(bt) if bt else None,
                "wichtigste_einfluesse_pct": json.loads(self.store.get_meta("wichtigkeit", "{}")),
                "entsoe_aktiv": bool((self.o.get("entsoe_token") or "").strip()),
                "last_wind_pv_quelle": self.lastquelle() or "keine",
                "standort": self.ort, "fehler": self.status.get("fehler"),
                "warnungen": self.status.get("warnungen") or [],
                "letzte_prognose": self.store.get_meta("letzte_prognose"),
            }),
        }

    def publish(self, now, fc):
        out = self.build_output(now, fc)
        if self.pub is None:
            return out
        for oid, (value, attrs) in out.items():
            self.pub.state(oid, value, attrs)
        return out


def seconds_to_next_run(minute: int = 7) -> float:
    now = pd.Timestamp.now(tz="UTC")
    nxt = now.floor("1h") + pd.Timedelta(minutes=minute)
    if nxt <= now:
        nxt += pd.Timedelta(hours=1)
    return (nxt - now).total_seconds()


def main():
    opts = load_options()
    logging.basicConfig(level=getattr(logging, str(opts["log_level"]).upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    from publish import Publisher, mqtt_settings
    pub = Publisher(mqtt_settings(opts))
    app = App(opts, pub)

    def stop(*_):
        log.info("Beende")
        pub.close()
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)

    while True:
        try:
            app.cycle()
            app.status.pop("fehler", None)
        except Exception as e:  # noqa: BLE001
            log.error("Fehler im Durchlauf: %s\n%s", e, traceback.format_exc())
            app.status.update(phase="Fehler", fehler=str(e)[:250])
            try:
                pub.state("status", "Fehler", {"fehler": str(e)[:250]})
            except Exception:  # noqa: BLE001
                pass
        time.sleep(seconds_to_next_run())


if __name__ == "__main__":
    main()
