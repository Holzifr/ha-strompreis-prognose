"""PV-Prognose: mehrere Wettermodelle und Solcast holen, mit der echten Erzeugung vergleichen,
daraus eine gewichtete und korrigierte Prognose machen und an Home Assistant melden."""
import json
import logging
import os
import signal
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import learn
import sources
from store import Store

DATA_DIR = os.environ.get("DATA_DIR", "/data")
VERSION = "0.1.1"
H = 3600
LEAD = 6 * H        # bewertet wird, was mindestens 6 h vorher vorhergesagt war
log = logging.getLogger("pv")


def load_options() -> dict:
    o = {"flaechen": [{"name": "Dach", "neigung": 30, "azimut": 180, "kwp": 5.0}], "wechselrichter_kw": 0,
         "modelle": ["icon_seamless", "ecmwf_ifs025", "meteofrance_seamless", "gfs_seamless"],
         "ist_sensor": "sensor.evcc_pv_energy", "vergleich_sensor": "", "solcast_api_key": "",
         "solcast_site_ids": "", "solcast_abrufe_pro_tag": 6, "lerntage": 21, "log_level": "info"}
    try:
        with open(os.path.join(DATA_DIR, "options.json"), encoding="utf-8") as f:
            o.update(json.load(f))
    except FileNotFoundError:
        pass
    return o


def iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def solcast_hours(n: int) -> list[int]:
    """n Abrufe zwischen 5 und 17 Uhr Ortszeit, gleichmäßig verteilt (Hobby-Konto: 10 am Tag)."""
    n = max(1, min(int(n), 10))
    return sorted({round(5 + i * 12 / max(n - 1, 1)) for i in range(n)}) if n > 1 else [6]


class App:
    def __init__(self, opts: dict, publisher=None, now_fn=time.time):
        self.o = opts
        self.pub = publisher
        self.now_fn = now_fn
        self.store = Store(os.path.join(DATA_DIR, "pv.db"))
        self.status = {"phase": "Start"}
        self.lat, self.lon, tzname = sources.ha_config()
        self.tz = ZoneInfo(tzname)
        self.inv = float(opts.get("wechselrichter_kw") or 0)
        self.models = [m for m in opts.get("modelle") or [] if m]
        self.sites = [s.strip() for s in str(opts.get("solcast_site_ids") or "").split(",") if s.strip()]
        self.key = str(opts.get("solcast_api_key") or "").strip()
        # Mehr als 1,5 x die gesamte Modulleistung in einer Stunde ist unmöglich: Zählersprung
        self.cap = 1.5 * sum(float(p["kwp"]) for p in opts["flaechen"]) + 1.0
        n = self.store.drop_actual_above(self.cap)
        if n:
            log.info("%d unmögliche Stundenwert(e) aus der Ablage entfernt", n)
        log.info("Standort %.3f, %.3f (%s), %d Fläche(n), Modelle: %s, Solcast: %s", self.lat, self.lon, tzname,
                 len(opts["flaechen"]), ", ".join(self.models), "an" if self.key and self.sites else "aus")

    def _warn(self, what: str, e: Exception):
        msg = f"{what}: {str(e)[:150]}"
        log.warning(msg)
        self.status.setdefault("warnungen", []).append(msg)

    def local(self, ts: int) -> datetime:
        return datetime.fromtimestamp(ts, self.tz)

    def day_start(self, ts: int, plus_days: int = 0) -> int:
        d = self.local(ts).date() + timedelta(days=plus_days)
        return int(datetime(d.year, d.month, d.day, tzinfo=self.tz).timestamp())

    # ------------------------------------------------------------- Daten holen
    def fetch(self, now: int):
        issue = now - now % H
        try:
            om = sources.open_meteo(self.lat, self.lon, self.o["flaechen"], self.models, self.inv)
            for m, vals in om.items():
                self.store.save_fc(issue, "om_" + m, vals)
            if not om:
                raise RuntimeError("keine Werte")
        except Exception as e:  # noqa: BLE001
            self._warn("Open-Meteo", e)

        if self.key and self.sites:
            loc = self.local(now)
            slot = f"{loc.date()} {loc.hour}"
            if loc.hour in solcast_hours(self.o.get("solcast_abrufe_pro_tag", 6)) and self.store.get_meta("solcast_slot") != slot:
                self.store.set_meta("solcast_slot", slot)  # auch bei Fehler: kein zweiter Versuch in dieser Stunde
                try:
                    self.store.save_fc(issue, "solcast", sources.solcast(self.key, self.sites))
                    self.store.set_meta("solcast_ok", iso(now))
                except Exception as e:  # noqa: BLE001
                    self._warn("Solcast", e)

        last = self.store.last_actual()
        start = max(now - 10 * 86400, (last - 3 * H) if last else 0)
        try:
            vals = sources.ha_actual(self.o["ist_sensor"], start - start % H, issue)
            bad = {t: v for t, v in vals.items() if v > self.cap}
            if bad:
                log.warning("Ignoriere %d unmögliche Stundenwert(e) über %.1f kWh (Zählersprung)", len(bad), self.cap)
            self.store.save_actual({t: v for t, v in vals.items() if v <= self.cap})
        except Exception as e:  # noqa: BLE001
            self._warn(f"Ist-Erzeugung ({self.o['ist_sensor']})", e)

        ref = str(self.o.get("vergleich_sensor") or "").strip()
        if ref and self.local(now).hour >= 5:
            day = self.local(now).date().isoformat()
            if day not in self.store.refs():
                try:
                    v, _ = sources.ha_state(ref)
                    if v is not None:
                        self.store.save_ref(day, v)
                except Exception as e:  # noqa: BLE001
                    self._warn(f"Vergleich ({ref})", e)

    # ----------------------------------------------------------------- Zyklus
    def cycle(self):
        now = int(self.now_fn())
        self.status = {"phase": "Daten", "warnungen": []}
        self.fetch(now)
        days = int(self.o.get("lerntage", 21))
        today0 = self.day_start(now)
        t0 = today0 - days * 86400
        today = self.local(now).date().isoformat()
        model = learn.learn(self.store.fair(t0, today0, LEAD), self.store.actual(t0, today0), self.tz, today,
                            self.store.refs())
        # Quellen, die seit 30 h nichts Neues liefern, fallen aus der Mischung
        latest = self.store.latest(now - now % H, now - 30 * H)
        learn.add_new_sources(model, latest)
        mix = learn.blend(latest, model["quellen"], self.inv)
        self.store.prune(now - (days + 14) * 86400)
        self.status["phase"] = "OK mit Warnung" if self.status["warnungen"] else "OK"
        out = self.build_output(now, model, mix, latest)
        if self.pub is not None:
            for oid, (value, attrs) in out.items():
                self.pub.state(oid, value, attrs)
        return out

    # ---------------------------------------------------------------- Ausgabe
    def build_output(self, now: int, model: dict, mix: dict, latest: dict) -> dict:
        hour = now - now % H
        r1 = lambda x: None if x is None else round(x, 1)  # noqa: E731
        r2 = lambda x: None if x is None else round(x, 2)  # noqa: E731

        def day_sum(a, b, key="kwh"):
            return sum(v[key] for t, v in mix.items() if a <= t < b)

        def per_source(a, b, base=0.0):
            """Tagesmenge je Quelle (korrigiert), nur für Quellen, die den ganzen Zeitraum abdecken."""
            out, a = {}, max(a, hour)
            for s, vals in latest.items():
                need = [t for t in range(a, b, H) if t in mix]
                if need and all(t in vals for t in need):
                    out[s] = r2(base + q.get(s, {}).get("faktor", 1.0) * sum(vals[t] for t in need))
            return out

        q = model["quellen"]

        d0, d1, d2, d3 = (self.day_start(now, i) for i in range(4))
        ist = self.store.actual(d0, hour)
        ist_sum = sum(ist.values())
        rest = day_sum(hour, d1)
        # Für die laufende Stunde: nur der noch offene Teil zählt
        cur = mix.get(hour, {}).get("kwh", 0.0)
        rest -= cur * ((now - hour) / H)
        has_today = any(d0 <= t < d1 for t in mix)
        cur_w = r1(cur * 1000) if hour in mix else None
        nxt = mix.get(hour + H)
        fc_list = [{"t": iso(t), "kwh": round(v["kwh"], 3), "lo": round(v["lo"], 3), "hi": round(v["hi"], 3)}
                   for t, v in sorted(mix.items()) if hour <= t < hour + 48 * H]
        return {
            "leistung_jetzt": (cur_w, {"watts": {iso(t): round(v["kwh"] * 1000) for t, v in sorted(mix.items()) if t >= hour},
                                       "prognose": fc_list, "quellen_jetzt": latest and {s: r1(v.get(hour, 0) * 1000) for s, v in latest.items()}}),
            "leistung_naechste_stunde": (r1(nxt["kwh"] * 1000) if nxt else None, None),
            "heute": (r2(ist_sum + max(rest, 0)) if has_today else None,
                      {"ist_bisher": r2(ist_sum), "rest": r2(max(rest, 0)), "je_quelle": per_source(d0, d1, ist_sum)}),
            "heute_rest": (r2(max(rest, 0)) if has_today else None, None),
            "morgen": (r2(day_sum(d1, d2)) if any(d1 <= t < d2 for t in mix) else None,
                       {"spanne_min": r2(day_sum(d1, d2, "lo")), "spanne_max": r2(day_sum(d1, d2, "hi")),
                        "je_quelle": per_source(d1, d2)}),
            "uebermorgen": (r2(day_sum(d2, d3)) if any(d2 <= t < d3 for t in mix) else None, None),
            "abweichung_7d": (model["mae_mix_7d"], {
                "tage": model["tage_7d"], "vergleich_sensor": self.o.get("vergleich_sensor") or None,
                "vergleich_sensor_abweichung": model["mae_vergleich_7d"],
                "je_quelle": {s: p["mae_tag"] for s, p in q.items()}, "ist_je_tag": model["ist_je_tag"]}),
            "status": (self.status["phase"], {
                "version": VERSION, "gewichte": {s: p["gewicht"] for s, p in q.items()},
                "korrekturfaktoren": {s: p["faktor"] for s, p in q.items()},
                "bewertete_tage_je_quelle": {s: p["tage"] for s, p in q.items()},
                "ausgeschlossene_tage": model["ausgeschlossene_tage"],
                "solcast": ("an, letzter Abruf " + (self.store.get_meta("solcast_ok") or "noch keiner"))
                           if self.key and self.sites else "aus",
                "warnungen": self.status.get("warnungen") or [], "aktualisiert": iso(now)}),
        }


def seconds_to_next_run(minute: int = 4) -> float:
    now = time.time()
    nxt = now - now % H + minute * 60
    return (nxt if nxt > now else nxt + H) - now


def main():
    opts = load_options()
    logging.basicConfig(level=getattr(logging, str(opts["log_level"]).upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    from publish import Publisher, mqtt_settings
    pub = Publisher(mqtt_settings())
    app = None
    while app is None:
        try:
            app = App(opts, pub)
        except Exception as e:  # noqa: BLE001
            log.error("Home Assistant nicht erreichbar (%s), neuer Versuch in 60 s", e)
            time.sleep(60)

    def stop(*_):
        log.info("Beende")
        pub.close()
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)

    while True:
        try:
            app.cycle()
        except Exception as e:  # noqa: BLE001
            log.error("Fehler im Durchlauf: %s\n%s", e, traceback.format_exc())
            try:
                pub.state("status", "Fehler", {"fehler": str(e)[:250]})
            except Exception:  # noqa: BLE001
                pass
        time.sleep(seconds_to_next_run())


if __name__ == "__main__":
    main()
