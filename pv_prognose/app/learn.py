"""Lernen aus der Vergangenheit: Korrekturfaktor und Gewicht je Quelle, dann mischen.

Bewertet wird je Tag (kWh), weil die Batterie- und Ladeplanung mit Tagesmengen rechnet.
Tage, an denen fast nichts erzeugt wurde, obwohl alle Quellen Sonne sahen (Schnee auf
den Modulen, Ausfall), zählen nicht: daraus kann keine Wetterprognose etwas lernen.
"""
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

MIN_DAYS = 3        # so viele bewertbare Tage braucht eine Quelle, bevor sie lernt
MIN_HOURS = 20      # Stunden mit Ist-Werten, damit ein Tag zählt
FACTOR_RANGE = (0.4, 2.5)


def day_of(ts: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).date().isoformat()


def by_day(values: dict[int, float], tz: ZoneInfo) -> tuple[dict[str, float], dict[str, int]]:
    s, n = defaultdict(float), defaultdict(int)
    for t, v in values.items():
        d = day_of(t, tz)
        s[d] += v
        n[d] += 1
    return dict(s), dict(n)


def _median(xs):
    xs = sorted(xs)
    if not xs:
        return 0.0
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def learn(fair: dict[str, dict[int, float]], actual: dict[int, float], tz: ZoneInfo, today: str,
          refs: dict[str, float] | None = None) -> dict:
    a_day, a_n = by_day(actual, tz)
    f_day = {}
    for src, vals in fair.items():
        s, n = by_day(vals, tz)
        f_day[src] = {d: v for d, v in s.items() if n[d] >= MIN_HOURS}
    days = sorted(d for d in a_day if d < today and a_n[d] >= MIN_HOURS)

    skipped = []
    valid = []
    for d in days:
        fs = [f_day[s][d] for s in f_day if d in f_day[s]]
        if not fs:
            continue
        med = _median(fs)
        if med > 1.0 and a_day[d] < 0.15 * med:
            skipped.append(d)  # Schnee, Abschaltung oder fehlende Messung
        else:
            valid.append(d)

    params = {}
    for src, fd in f_day.items():
        ds = [d for d in valid if d in fd]
        sf, sa = sum(fd[d] for d in ds), sum(a_day[d] for d in ds)
        learned = len(ds) >= MIN_DAYS and sf > 2.0
        k = min(max(sa / sf, FACTOR_RANGE[0]), FACTOR_RANGE[1]) if learned else 1.0
        mae = sum(abs(k * fd[d] - a_day[d]) for d in ds) / len(ds) if ds else None
        params[src] = {"faktor": round(k, 3), "mae_tag": None if mae is None else round(mae, 2),
                       "tage": len(ds), "gelernt": learned}

    # Gewichte: umgekehrt zum quadratischen Fehler. Neue Quellen bekommen den Mittelwert.
    raw = {s: 1 / max(p["mae_tag"], 0.2) ** 2 for s, p in params.items() if p["gelernt"]}
    if raw:
        mean = sum(raw.values()) / len(raw)
        for s in params:
            raw.setdefault(s, mean)
    else:
        raw = {s: 1.0 for s in params}
    tot = sum(raw.values()) or 1.0
    for s in params:
        params[s]["gewicht"] = round(raw[s] / tot, 3)

    # Gütezahlen der Mischung und des Vergleichs-Sensors über dieselben Tage
    blend_err, ref_err = [], []
    for d in valid[-7:]:
        parts = [(params[s]["gewicht"], params[s]["faktor"] * f_day[s][d]) for s in f_day if d in f_day[s]]
        w = sum(p[0] for p in parts)
        if w:
            blend_err.append(abs(sum(p[0] * p[1] for p in parts) / w - a_day[d]))
        if refs and d in refs:
            ref_err.append(abs(refs[d] - a_day[d]))
    return {
        "quellen": params,
        "bewertete_tage": valid,
        "ausgeschlossene_tage": skipped,
        "mae_mix_7d": round(sum(blend_err) / len(blend_err), 2) if blend_err else None,
        "mae_vergleich_7d": round(sum(ref_err) / len(ref_err), 2) if ref_err else None,
        "tage_7d": len(blend_err),
        "ist_je_tag": {d: round(a_day[d], 2) for d in days[-10:]},
    }


def add_new_sources(model: dict, names) -> None:
    """Quellen ohne Bewertung (frisch dazugekommen): Faktor 1, mittleres Gewicht, dann neu normieren."""
    q = model["quellen"]
    new = [s for s in names if s not in q]
    if not new:
        return
    mean = sum(p["gewicht"] for p in q.values()) / len(q) if q else 1.0
    for s in new:
        q[s] = {"faktor": 1.0, "mae_tag": None, "tage": 0, "gelernt": False, "gewicht": mean}
    tot = sum(p["gewicht"] for p in q.values()) or 1.0
    for p in q.values():
        p["gewicht"] = round(p["gewicht"] / tot, 3)


def blend(latest: dict[str, dict[int, float]], params: dict, inverter_kw: float = 0) -> dict[int, dict]:
    """Je Stunde: gewichtetes Mittel der korrigierten Quellen, dazu die Spanne zwischen ihnen."""
    hours = sorted({t for v in latest.values() for t in v})
    out = {}
    for t in hours:
        parts = []
        for s, vals in latest.items():
            if t in vals:
                p = params.get(s, {"faktor": 1.0, "gewicht": 1.0})
                parts.append((p.get("gewicht", 1.0) or 1e-6, p.get("faktor", 1.0) * vals[t]))
        if not parts:
            continue
        w = sum(p[0] for p in parts)
        v = sum(p[0] * p[1] for p in parts) / w
        lo, hi = min(p[1] for p in parts), max(p[1] for p in parts)
        if inverter_kw > 0:
            v, lo, hi = min(v, inverter_kw), min(lo, inverter_kw), min(hi, inverter_kw)
        out[t] = {"kwh": v, "lo": lo, "hi": hi, "n": len(parts)}
    return out
