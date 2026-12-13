"""Dauerhafte Ablage in SQLite (/data/prognose.db).

Zeitstempel sind immer Unix-Sekunden (UTC) des Stundenbeginns.
"""
import sqlite3
from contextlib import closing

import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS price (ts INTEGER PRIMARY KEY, p REAL NOT NULL);
CREATE TABLE IF NOT EXISTS exog (ts INTEGER NOT NULL, name TEXT NOT NULL, v REAL,
                                 PRIMARY KEY (ts, name));
CREATE TABLE IF NOT EXISTS forecast (issue INTEGER NOT NULL, ts INTEGER NOT NULL,
                                     p REAL NOT NULL, lo REAL, hi REAL,
                                     PRIMARY KEY (issue, ts));
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


def _to_ts(index) -> list[int]:
    return [int(t.timestamp()) for t in pd.DatetimeIndex(index)]


def _from_ts(values) -> pd.DatetimeIndex:
    return pd.to_datetime(list(values), unit="s", utc=True)


class Store:
    def __init__(self, path: str):
        self.path = path
        with closing(self._conn()) as c:
            c.executescript(SCHEMA)

    def _conn(self):
        return sqlite3.connect(self.path)

    # ---- Preise ---------------------------------------------------------
    def save_prices(self, s: pd.Series) -> None:
        s = s.dropna()
        if s.empty:
            return
        with closing(self._conn()) as c, c:
            c.executemany("INSERT OR REPLACE INTO price VALUES (?, ?)",
                          zip(_to_ts(s.index), map(float, s.values)))

    def prices(self, start=None) -> pd.Series:
        q, a = "SELECT ts, p FROM price", ()
        if start is not None:
            q, a = q + " WHERE ts >= ?", (int(pd.Timestamp(start).timestamp()),)
        with closing(self._conn()) as c:
            rows = c.execute(q + " ORDER BY ts", a).fetchall()
        if not rows:
            return pd.Series(dtype=float)
        ts, p = zip(*rows)
        return pd.Series(p, index=_from_ts(ts), dtype=float)

    def last_price_time(self):
        with closing(self._conn()) as c:
            r = c.execute("SELECT MAX(ts) FROM price").fetchone()[0]
        return None if r is None else pd.Timestamp(r, unit="s", tz="UTC")

    # ---- Einflussgrößen (Wetter, Pegel, ENTSO-E) -------------------------
    def save_exog(self, df: pd.DataFrame) -> None:
        if df is None or df.empty:
            return
        long = df.stack().dropna()
        if long.empty:
            return
        rows = [(int(t.timestamp()), str(n), float(v)) for (t, n), v in long.items()]
        with closing(self._conn()) as c, c:
            c.executemany("INSERT OR REPLACE INTO exog VALUES (?, ?, ?)", rows)

    def exog(self, start=None) -> pd.DataFrame:
        q, a = "SELECT ts, name, v FROM exog", ()
        if start is not None:
            q, a = q + " WHERE ts >= ?", (int(pd.Timestamp(start).timestamp()),)
        with closing(self._conn()) as c:
            df = pd.read_sql_query(q, c, params=a)
        if df.empty:
            return pd.DataFrame()
        wide = df.pivot_table(index="ts", columns="name", values="v")
        wide.index = _from_ts(wide.index)
        wide.columns.name = None
        return wide.sort_index()

    def exog_range(self, name: str):
        with closing(self._conn()) as c:
            r = c.execute("SELECT MIN(ts), MAX(ts) FROM exog WHERE name = ?", (name,)).fetchone()
        if r[0] is None:
            return None, None
        return pd.Timestamp(r[0], unit="s", tz="UTC"), pd.Timestamp(r[1], unit="s", tz="UTC")

    # ---- Prognosen -------------------------------------------------------
    def save_forecast(self, issue: pd.Timestamp, df: pd.DataFrame) -> None:
        i = int(issue.timestamp())
        rows = [(i, int(t.timestamp()), float(r.p), float(r.lo), float(r.hi))
                for t, r in df.iterrows()]
        with closing(self._conn()) as c, c:
            c.executemany("INSERT OR REPLACE INTO forecast VALUES (?, ?, ?, ?, ?)", rows)

    def forecasts(self, ts_start) -> pd.DataFrame:
        with closing(self._conn()) as c:
            df = pd.read_sql_query(
                "SELECT issue, ts, p, lo, hi FROM forecast WHERE ts >= ? ORDER BY ts, issue",
                c, params=(int(pd.Timestamp(ts_start).timestamp()),))
        for col in ("issue", "ts"):
            df[col] = _from_ts(df[col]) if len(df) else pd.Series(dtype="datetime64[ns, UTC]")
        return df

    def prune_forecasts(self, keep_days: int = 400) -> None:
        cut = int((pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=keep_days)).timestamp())
        with closing(self._conn()) as c, c:
            c.execute("DELETE FROM forecast WHERE ts < ?", (cut,))

    # ---- Meta ------------------------------------------------------------
    def get_meta(self, k: str, default=None):
        with closing(self._conn()) as c:
            r = c.execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone()
        return default if r is None else r[0]

    def set_meta(self, k: str, v) -> None:
        with closing(self._conn()) as c, c:
            c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (k, str(v)))
