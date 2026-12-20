"""Dauerhafte Ablage in SQLite (/data/pv.db). Zeiten: Unix-Sekunden (UTC) des Stundenbeginns."""
import sqlite3
from contextlib import closing

SCHEMA = """
CREATE TABLE IF NOT EXISTS fc (issue INTEGER NOT NULL, ts INTEGER NOT NULL, src TEXT NOT NULL,
                               kwh REAL NOT NULL, PRIMARY KEY (issue, ts, src));
CREATE INDEX IF NOT EXISTS fc_ts ON fc (ts, src);
CREATE TABLE IF NOT EXISTS actual (ts INTEGER PRIMARY KEY, kwh REAL NOT NULL);
CREATE TABLE IF NOT EXISTS ref (day TEXT PRIMARY KEY, kwh REAL NOT NULL);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


class Store:
    def __init__(self, path: str):
        self.path = path
        with closing(self._c()) as c:
            c.executescript(SCHEMA)

    def _c(self):
        return sqlite3.connect(self.path)

    # ---- Prognosen -------------------------------------------------------
    def save_fc(self, issue: int, src: str, values: dict[int, float]) -> None:
        rows = [(issue, int(t), src, float(v)) for t, v in values.items() if t >= issue - 3600]
        with closing(self._c()) as c, c:
            c.executemany("INSERT OR REPLACE INTO fc VALUES (?, ?, ?, ?)", rows)

    def _pick(self, where: str, args: tuple) -> dict[str, dict[int, float]]:
        q = f"""SELECT f.src, f.ts, f.kwh FROM fc f JOIN (
                  SELECT src, ts, MAX(issue) mi FROM fc WHERE {where} GROUP BY src, ts) m
                ON f.src = m.src AND f.ts = m.ts AND f.issue = m.mi"""
        out: dict[str, dict[int, float]] = {}
        with closing(self._c()) as c:
            for src, ts, kwh in c.execute(q, args):
                out.setdefault(src, {})[ts] = kwh
        return out

    def fair(self, t0: int, t1: int, lead: int) -> dict[str, dict[int, float]]:
        """Je Quelle und Stunde die letzte Prognose, die mindestens `lead` Sekunden vorher entstand."""
        return self._pick("ts >= ? AND ts < ? AND issue <= ts - ?", (t0, t1, lead))

    def latest(self, t0: int, newer_than: int) -> dict[str, dict[int, float]]:
        """Je Quelle und Stunde ab t0 die neueste Prognose, sofern nicht älter als newer_than."""
        return self._pick("ts >= ? AND issue >= ?", (t0, newer_than))

    def prune(self, before: int) -> None:
        with closing(self._c()) as c, c:
            c.execute("DELETE FROM fc WHERE ts < ?", (before,))
            c.execute("DELETE FROM actual WHERE ts < ?", (before,))

    # ---- Ist-Erzeugung ----------------------------------------------------
    def save_actual(self, values: dict[int, float]) -> None:
        with closing(self._c()) as c, c:
            c.executemany("INSERT OR REPLACE INTO actual VALUES (?, ?)", [(int(t), float(v)) for t, v in values.items()])

    def actual(self, t0: int, t1: int) -> dict[int, float]:
        with closing(self._c()) as c:
            return dict(c.execute("SELECT ts, kwh FROM actual WHERE ts >= ? AND ts < ?", (t0, t1)).fetchall())

    def drop_actual_above(self, cap: float) -> int:
        """Unmögliche Stundenwerte löschen (Zählersprung nach Neustart des Zählers)."""
        with closing(self._c()) as c, c:
            return c.execute("DELETE FROM actual WHERE kwh > ?", (cap,)).rowcount

    def last_actual(self) -> int | None:
        with closing(self._c()) as c:
            return c.execute("SELECT MAX(ts) FROM actual").fetchone()[0]

    # ---- Vergleichs-Sensor (z. B. Forecast.Solar), 1 Wert am Morgen -----
    def save_ref(self, day: str, kwh: float) -> None:
        with closing(self._c()) as c, c:
            c.execute("INSERT OR IGNORE INTO ref VALUES (?, ?)", (day, float(kwh)))

    def refs(self) -> dict[str, float]:
        with closing(self._c()) as c:
            return dict(c.execute("SELECT day, kwh FROM ref").fetchall())

    # ---- Meta ------------------------------------------------------------
    def get_meta(self, k: str, default=None):
        with closing(self._c()) as c:
            r = c.execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone()
        return default if r is None else r[0]

    def set_meta(self, k: str, v) -> None:
        with closing(self._c()) as c, c:
            c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (k, str(v)))
