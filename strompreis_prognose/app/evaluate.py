"""Laufende Erfolgskontrolle: gespeicherte Prognosen gegen echte Preise.

Fair verglichen wird je Stunde die letzte Prognose, die *vor* der Veröffentlichung
des echten Preises (Vortag ca. 12:45 Uhr) erstellt wurde.
"""
import numpy as np
import pandas as pd

from model import known_until


def publication_time(ts: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Zeitpunkt, ab dem der Day-Ahead-Preis der Stunde ts bekannt ist (Vortag 13 Uhr Ortszeit)."""
    loc = pd.DatetimeIndex(ts).tz_convert("Europe/Vienna").normalize() - pd.Timedelta(days=1)
    return pd.DatetimeIndex([(d.tz_localize(None) + pd.Timedelta(hours=13)).tz_localize("Europe/Vienna")
                             for d in loc]).tz_convert("UTC")


def fair_pairs(fc: pd.DataFrame, prices: pd.Series) -> pd.DataFrame:
    if fc.empty:
        return pd.DataFrame(columns=["ts", "ist", "prognose", "lo", "hi", "vorlauf_h"])
    fc = fc.copy()
    fc["pub"] = publication_time(pd.DatetimeIndex(fc["ts"]))
    fc = fc[fc["issue"] < fc["pub"]]
    if fc.empty:
        return pd.DataFrame(columns=["ts", "ist", "prognose", "lo", "hi", "vorlauf_h"])
    last = fc.sort_values("issue").groupby("ts").tail(1).set_index("ts").sort_index()
    ist = prices.reindex(last.index)
    out = pd.DataFrame({"ist": ist, "prognose": last["p"], "lo": last["lo"], "hi": last["hi"],
                        "vorlauf_h": (last.index - pd.DatetimeIndex(last["issue"])).total_seconds() / 3600})
    out = out.dropna(subset=["ist"])
    out.index.name = "ts"
    return out.reset_index()


def metrics(pairs: pd.DataFrame, prices: pd.Series, now: pd.Timestamp) -> dict:
    res = {}
    if pairs.empty:
        return res
    pairs = pairs[pairs["ts"] <= now].set_index("ts")
    if pairs.empty:
        return res
    err = pairs["prognose"] - pairs["ist"]
    naive = prices.reindex(pairs.index - pd.Timedelta(hours=24)).to_numpy()
    nerr = naive - pairs["ist"].to_numpy()
    for label, hours in (("24h", 24), ("7d", 24 * 7), ("30d", 24 * 30)):
        m = pairs.index >= now - pd.Timedelta(hours=hours)
        if m.sum() == 0:
            continue
        res[f"mae_{label}"] = round(float(np.abs(err[m]).mean()), 1)
        res[f"bias_{label}"] = round(float(err[m].mean()), 1)
        res[f"n_{label}"] = int(m.sum())
        if np.isfinite(nerr[m]).any():
            res[f"mae_naiv_{label}"] = round(float(np.nanmean(np.abs(nerr[m]))), 1)
        inside = (pairs["ist"][m] >= pairs["lo"][m]) & (pairs["ist"][m] <= pairs["hi"][m])
        res[f"abdeckung_80_{label}"] = round(float(inside.mean() * 100), 0)
    m7 = pairs.index >= now - pd.Timedelta(days=7)
    if m7.any():
        hrs = pairs.index[m7].tz_convert("Europe/Vienna").hour
        res["bias_je_stunde_7d"] = {int(h): round(float(v), 1)
                                    for h, v in err[m7].groupby(hrs).mean().items()}
        res["mae_je_stunde_7d"] = {int(h): round(float(v), 1)
                                   for h, v in err[m7].abs().groupby(hrs).mean().items()}
    return res


def last_24h_table(pairs: pd.DataFrame, now: pd.Timestamp) -> list[dict]:
    if pairs.empty:
        return []
    p = pairs[(pairs["ts"] >= now - pd.Timedelta(hours=24)) & (pairs["ts"] <= now)]
    return [{"t": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "ist": round(float(i), 2), "p": round(float(f), 2),
             "abw": round(float(f - i), 2)}
            for t, i, f in zip(p["ts"], p["ist"], p["prognose"])]


__all__ = ["fair_pairs", "metrics", "last_24h_table", "publication_time", "known_until"]
