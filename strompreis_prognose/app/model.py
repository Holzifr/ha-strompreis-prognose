"""Prognosemodell: LightGBM mit Quantilen (10 %, 50 %, 90 %).

Idee: Für jeden Prognosezeitpunkt ("issue") wird nachgestellt, welche Preise damals
schon bekannt waren (Day-Ahead-Auktion ca. 12:45 Uhr für den Folgetag). Das Modell
lernt nur Stunden, die zu diesem Zeitpunkt noch unbekannt waren, und sieht nur
Informationen, die es damals auch gehabt hätte. So passt das Training zum Betrieb.

Zielgröße ist der Abstand zum Durchschnittspreis der letzten 7 bekannten Tage.
Das hält das Modell stabil, wenn sich das Preisniveau verschiebt.
"""
import logging
import os

import holidays
import lightgbm as lgb
import numpy as np
import pandas as pd

log = logging.getLogger(__name__)
TZ = "Europe/Vienna"
QUANTILES = {"lo": 0.1, "p": 0.5, "hi": 0.9}
# ENTSO-E-Werte sind erst am Vorabend für den Folgetag veröffentlicht
ENTSOE_COLS_PREFIX = ("last_", "ee_", "residuallast")
PUBLISH_HOUR = 14   # ab dieser Ortszeit gelten die Preise des Folgetags als bekannt
ENTSOE_HOUR = 19    # ab dieser Ortszeit gelten ENTSO-E-Prognosen des Folgetags als bekannt

PARAMS = dict(learning_rate=0.04, num_leaves=31, min_data_in_leaf=60, bagging_fraction=0.8,
              bagging_freq=1, feature_fraction=0.8, lambda_l2=1.0, verbose=-1, num_threads=2, seed=1)
ROUNDS = 500


def _end_of_local_day(ts_utc: pd.DatetimeIndex, plus_days: np.ndarray) -> pd.DatetimeIndex:
    loc = ts_utc.tz_convert(TZ).normalize()
    ends = [(d + pd.Timedelta(days=int(n) + 1)).tz_localize(None).tz_localize(TZ) - pd.Timedelta(hours=1)
            for d, n in zip(loc, plus_days)]
    return pd.DatetimeIndex(ends).tz_convert("UTC")


def known_until(issue: pd.DatetimeIndex, hour: int = PUBLISH_HOUR) -> pd.DatetimeIndex:
    """Letzte Stunde, deren Preis/Prognose zum Zeitpunkt `issue` veröffentlicht war."""
    issue = pd.DatetimeIndex(issue)
    after = (issue.tz_convert(TZ).hour >= hour).astype(int)
    return _end_of_local_day(issue, after)


class Frame:
    """Stündliches Raster mit Preisen, Einflussgrößen und Kalender als numpy-Arrays."""

    def __init__(self, prices: pd.Series, exog: pd.DataFrame, end: pd.Timestamp):
        start = prices.index.min()
        self.idx = pd.date_range(start, end, freq="1h", tz="UTC")
        self.P = prices.reindex(self.idx).to_numpy(dtype=float)
        ex = exog.reindex(self.idx) if exog is not None and not exog.empty else pd.DataFrame(index=self.idx)
        # kurze Lücken in Wetter/Pegeldaten schließen
        ex = ex.interpolate(limit=6, limit_direction="both")
        self.exog_cols = list(ex.columns)
        self.X = ex.to_numpy(dtype=float) if len(ex.columns) else np.zeros((len(self.idx), 0))
        self.entsoe_mask = np.array([c.startswith(ENTSOE_COLS_PREFIX) for c in self.exog_cols], dtype=bool)
        loc = self.idx.tz_convert(TZ)
        years = range(loc.year.min() - 1, loc.year.max() + 2)
        hat = holidays.country_holidays("AT", years=years)
        hde = holidays.country_holidays("DE", years=years)
        dates = loc.date
        doy = loc.dayofyear.to_numpy()
        self.cal = np.column_stack([
            loc.hour.to_numpy(), loc.dayofweek.to_numpy(), loc.month.to_numpy(),
            (loc.dayofweek >= 5).astype(int),
            np.array([d in hat for d in dates], dtype=int),
            np.array([d in hde for d in dates], dtype=int),
            np.sin(2 * np.pi * doy / 365.25), np.cos(2 * np.pi * doy / 365.25),
        ])
        self.cal_cols = ["stunde", "wochentag", "monat", "wochenende", "feiertag_at", "feiertag_de",
                         "jahr_sin", "jahr_cos"]
        self.pos = {t: i for i, t in enumerate(self.idx)}

    @property
    def feature_names(self):
        return (["vorlauf_h", "nach_bekannt_h"] + self.cal_cols + self.exog_cols
                + ["p_lag24", "p_lag48", "p_lag168", "p_letzter_tag_gleiche_stunde",
                   "p_mittel24", "p_min24", "p_max24", "p_mittel7d", "p_std7d"])

    def samples(self, issue_pos: int, known_pos: int, entsoe_pos: int, horizon: int):
        """Merkmale für alle unbekannten Stunden (known_pos, issue_pos + horizon]."""
        j = np.arange(known_pos + 1, min(issue_pos + horizon, len(self.idx) - 1) + 1)
        if len(j) == 0 or known_pos < 24 * 7:
            return None, None, None
        P = self.P
        hist7 = P[known_pos - 24 * 7 + 1: known_pos + 1]
        hist24 = P[known_pos - 23: known_pos + 1]
        if np.isnan(hist24).all() or np.isnan(hist7).mean() > 0.3:
            return None, None, None
        base = np.nanmean(hist7)

        def lag(h):
            src = j - h
            v = np.where((src >= 0) & (src <= known_pos), P[np.clip(src, 0, len(P) - 1)], np.nan)
            return v - base

        ahead = j - known_pos
        same = j - 24 * np.ceil(ahead / 24).astype(int)
        X_ex = self.X[j].copy()
        if self.entsoe_mask.any():
            X_ex[np.ix_(j > entsoe_pos, self.entsoe_mask)] = np.nan
        n = len(j)
        feats = np.column_stack([
            j - issue_pos, ahead, self.cal[j], X_ex,
            lag(24), lag(48), lag(168), P[same] - base,
            np.full(n, np.nanmean(hist24) - base), np.full(n, np.nanmin(hist24) - base),
            np.full(n, np.nanmax(hist24) - base), np.full(n, base), np.full(n, np.nanstd(hist7)),
        ])
        return j, feats, base

    def pos_of(self, ts: pd.Timestamp) -> int:
        return self.pos.get(ts.floor("1h"), int(np.searchsorted(self.idx, ts.floor("1h"), side="right") - 1))


def build_training(fr: Frame, horizon: int, step_h: int = 5, first: pd.Timestamp | None = None,
                   last: pd.Timestamp | None = None):
    """Simulierte Prognosezeitpunkte alle `step_h` Stunden über die ganze Historie."""
    last_price = fr.idx[np.where(~np.isnan(fr.P))[0].max()]
    first = first or fr.idx[0] + pd.Timedelta(days=8)
    last = last or last_price - pd.Timedelta(hours=1)
    issues = pd.date_range(first.ceil("1h"), last.floor("1h"), freq=f"{step_h}h", tz="UTC")
    if len(issues) == 0:
        raise ValueError("Zu wenig Preishistorie für das Training")
    ku = known_until(issues)
    ke = known_until(issues, ENTSOE_HOUR)
    Xs, ys, meta = [], [], []
    for it, k, e in zip(issues, ku, ke):
        ip = fr.pos_of(it)
        kp = min(fr.pos_of(k), ip + 48)
        ep = fr.pos_of(e)
        j, X, base = fr.samples(ip, kp, ep, horizon)
        if j is None:
            continue
        y = fr.P[j] - base
        ok = ~np.isnan(y)
        if not ok.any():
            continue
        Xs.append(X[ok]); ys.append(y[ok])
        meta.append(np.column_stack([np.full(ok.sum(), ip), j[ok], np.full(ok.sum(), base)]))
    X = np.vstack(Xs); y = np.concatenate(ys); meta = np.vstack(meta)
    age_days = (len(fr.idx) - meta[:, 1]) / 24.0
    w = 0.5 ** (age_days / 180.0)  # jüngere Daten zählen mehr (Halbwertszeit 180 Tage)
    return X, y, w, meta


def fit(X, y, w, names):
    """Ein Modell je Quantil; zurück kommen LightGBM-Booster (speicherbar als Text)."""
    models = {}
    for key, q in QUANTILES.items():
        ds = lgb.Dataset(pd.DataFrame(X, columns=names), label=y, weight=w, free_raw_data=True)
        models[key] = lgb.train({**PARAMS, "objective": "quantile", "alpha": q}, ds, num_boost_round=ROUNDS)
    return models


def save_models(models, directory: str) -> None:
    for k, b in models.items():
        b.save_model(f"{directory}/modell_{k}.txt")


def load_models(directory: str, names) -> dict | None:
    if not all(os.path.exists(f"{directory}/modell_{k}.txt") for k in QUANTILES):
        return None  # erster Start: noch kein Modell gespeichert
    try:
        models = {k: lgb.Booster(model_file=f"{directory}/modell_{k}.txt") for k in QUANTILES}
    except Exception:  # noqa: BLE001
        return None
    if any(m.feature_name() != list(names) for m in models.values()):
        return None  # Merkmale haben sich geändert -> neu trainieren
    return models


def predict(models, X, names):
    df = pd.DataFrame(X, columns=names)
    out = {k: m.predict(df) for k, m in models.items()}
    lo = np.minimum.reduce([out["lo"], out["p"], out["hi"]])
    hi = np.maximum.reduce([out["lo"], out["p"], out["hi"]])
    return out["p"], lo, hi


def backtest(fr: Frame, horizon: int, test_days: int = 28) -> dict:
    """Ehrlicher Rückblick: Training nur mit Daten vor dem Testzeitraum."""
    last_price = fr.idx[np.where(~np.isnan(fr.P))[0].max()]
    cut = last_price - pd.Timedelta(days=test_days)
    Xtr, ytr, wtr, _ = build_training(fr, horizon, last=cut - pd.Timedelta(hours=horizon))
    Xte, yte, _, meta = build_training(fr, horizon, step_h=3, first=cut)
    models = fit(Xtr, ytr, wtr, fr.feature_names)
    p, lo, hi = predict(models, Xte, fr.feature_names)
    names = fr.feature_names
    naive = Xte[:, names.index("p_letzter_tag_gleiche_stunde")]
    ahead = Xte[:, names.index("nach_bekannt_h")]
    res = {"tage": test_days, "n": int(len(yte)),
           "mae_modell": float(np.mean(np.abs(p - yte))),
           "mae_naiv_vortag": float(np.nanmean(np.abs(naive - yte))),
           "abdeckung_80": float(np.mean((yte >= lo) & (yte <= hi)))}
    # Quantil-Bänder von LightGBM sind oft zu schmal: Faktor suchen, mit dem
    # im Rückblick 80 % der echten Preise im Band liegen
    faktor = 1.0
    for f in np.arange(1.0, 6.01, 0.05):
        cov = np.mean((yte >= p - f * (p - lo)) & (yte <= p + f * (hi - p)))
        faktor = float(f)
        if cov >= 0.8:
            break
    res["band_faktor"] = round(faktor, 2)
    res["abdeckung_80_mit_faktor"] = float(np.mean((yte >= p - faktor * (p - lo)) & (yte <= p + faktor * (hi - p))))
    for a, b in ((1, 24), (25, 48), (49, 72)):
        m = (ahead >= a) & (ahead <= b)
        if m.any():
            res[f"mae_modell_{a}_{b}h"] = float(np.mean(np.abs(p[m] - yte[m])))
            res[f"mae_naiv_{a}_{b}h"] = float(np.nanmean(np.abs(naive[m] - yte[m])))
    # Wie gut wird die Reihenfolge der Stunden getroffen? (wichtig fürs Laden)
    ranks = []
    for ip in np.unique(meta[:, 0]):
        m = meta[:, 0] == ip
        if m.sum() >= 12:
            ranks.append(pd.Series(p[m]).corr(pd.Series(yte[m]), method="spearman"))
    res["rangkorrelation"] = float(np.nanmean(ranks)) if ranks else None
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in res.items()}


def importance(models, names, top: int = 12) -> dict:
    booster = getattr(models["p"], "booster_", models["p"])
    imp = booster.feature_importance(importance_type="gain")
    s = pd.Series(imp, index=names).sort_values(ascending=False)
    s = 100 * s / s.sum()
    return {k: round(float(v), 1) for k, v in s.head(top).items()}


def forecast_now(models, fr: Frame, issue: pd.Timestamp, horizon: int, band: float = 1.0) -> pd.DataFrame:
    """Prognose ab der letzten bekannten Preisstunde bis issue + horizon."""
    valid = np.where(~np.isnan(fr.P))[0]
    kp = int(valid.max())
    ip = fr.pos_of(issue)
    ep = fr.pos_of(known_until(pd.DatetimeIndex([issue]), ENTSOE_HOUR)[0])
    # ENTSO-E-Daten nehmen, soweit sie tatsächlich vorhanden sind
    if fr.entsoe_mask.any():
        has = np.where(~np.isnan(fr.X[:, fr.entsoe_mask]).all(axis=1))[0]
        if len(has):
            ep = max(ep, int(has.max()))
    j, X, base = fr.samples(ip, kp, ep, horizon)
    if j is None:
        return pd.DataFrame(columns=["p", "lo", "hi"])
    p, lo, hi = predict(models, X, fr.feature_names)
    lo, hi = p - band * (p - lo), p + band * (hi - p)
    return pd.DataFrame({"p": p + base, "lo": lo + base, "hi": hi + base}, index=fr.idx[j])
