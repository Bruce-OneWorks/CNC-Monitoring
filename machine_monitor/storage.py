"""Settings › Storage: how much disk space the monitor uses, and how much is left. Read-only - nothing is deleted here.

Measured: the database (per table, and how fast it grows), the files the monitor keeps next to it (copies of replaced
NC programs, PLC message files, settings backups, the log ...), the nightly database copies and the previous version
kept for a rollback on a Raspberry Pi, and the disk itself. Measuring a large database takes a moment, so the result
is kept for a few minutes.
"""
import glob
import os
import shutil
import sqlite3
import threading
import time

KEEP_S = 300                    # a result is reused for 5 minutes ("Measure again" forces a new one)
WARN_FREE_PCT = 10              # warn below 10 % free ...
WARN_FREE_B = 1 << 30           # ... or below 1 GB free


def _size(path: str) -> tuple[int, int]:
    """(bytes, files) of a file or of everything under a folder; (0, 0) when it doesn't exist."""
    if os.path.isfile(path):
        try:
            return os.path.getsize(path), 1
        except OSError:
            return 0, 0
    total = n = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
                n += 1
            except OSError:
                pass                                    # removed while counting
    return total, n


def _paths(pattern: str) -> list[str]:
    return sorted(glob.glob(pattern))


class Storage:
    def __init__(self, db_path: str, data_dir: str, app_dir: str, home: str | None = None):
        self.db = os.path.abspath(db_path)
        self.data = os.path.abspath(data_dir)
        self.app = os.path.abspath(app_dir)
        self.home = home if home is not None else os.path.expanduser("~")
        self.lock = threading.Lock()
        self.last: tuple[float, dict] | None = None

    def report(self, fresh: bool = False) -> dict:
        with self.lock:                                 # one measurement at a time
            if not fresh and self.last and time.time() - self.last[0] < KEEP_S:
                return self.last[1]
            r = self._measure()
            self.last = (time.time(), r)
            return r

    # ------------------------------------------------------------------ the database
    def _database(self) -> dict:
        files = sum(_size(self.db + s)[0] for s in ("", "-wal", "-shm"))
        main = _size(self.db)[0]
        tables, first = [], None
        if os.path.exists(self.db):
            con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=10)
            try:
                sizes = {}
                try:                                    # size per table and index (not in every SQLite build)
                    sizes = dict(con.execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name"))
                except sqlite3.Error:
                    pass
                idx = {}
                for name, tbl in con.execute("SELECT name, tbl_name FROM sqlite_master WHERE type='index'"):
                    idx[tbl] = idx.get(tbl, 0) + sizes.get(name, 0)
                for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
                    rows = con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                    cols = [c[1] for c in con.execute(f'PRAGMA table_info("{t}")')]
                    col = next((c for c in ("start_ts", "ts", "end_ts") if c in cols), None)
                    if col and rows:
                        lo = con.execute(f'SELECT MIN({col}) FROM "{t}" WHERE {col} > 0').fetchone()[0]
                        if lo:
                            first = lo if first is None else min(first, lo)
                    tables.append({"name": t, "rows": rows,
                                   "bytes": (sizes.get(t, 0) + idx.get(t, 0)) if sizes else None})
            finally:
                con.close()
        tables.sort(key=lambda t: (-(t["bytes"] or 0), -t["rows"]))
        days = max((time.time() - first) / 86400, 1.0) if first else None
        return {"bytes": files, "since": first, "per_day": main / days if days else None, "tables": tables}

    # ------------------------------------------------------------------ everything else
    def _parts(self) -> list[dict]:
        d, h = self.data, self.home
        known = [self.db + s for s in ("", "-wal", "-shm")]
        out = []

        def add(key, label, paths, help_text, keep=None):
            paths = [p for p in paths if os.path.exists(p)]
            known.extend(paths)
            b = n = 0
            for p in paths:
                pb, pn = _size(p)
                b, n = b + pb, n + pn
            if paths:
                out.append({"key": key, "label": label, "bytes": b, "files": n, "help": help_text, "keep": keep})

        add("db_copies", "Database copies (nightly)", _paths(os.path.join(h, "backups", "monitor-*.db")),
            "A copy of the database every night, on a Raspberry Pi.", "the last 14 nights")
        add("program_copies", "Copies of replaced NC programs", [os.path.join(d, "transfer_backup")],
            "Kept when a program on a control is replaced from the dashboard.", "limited per program, by age and in total")
        add("transfer_tmp", "Programs being sent or fetched", [os.path.join(d, "transfer_tmp")],
            "Temporary, cleared after each transfer.")
        add("plc", "PLC message files", _paths(os.path.join(d, "plc_*")),
            "Copied once from a HEIDENHAIN control for its alarm texts.")
        add("demo_files", "Demo NC files", [os.path.join(d, "demo_files")], "Only in the demo.")
        add("config_backup", "Settings backups", [os.path.join(d, "config_backup")],
            "The previous versions of config.toml, from saving in Settings.", "the last 20")
        add("log", "Log", _paths(os.path.join(d, "monitor.log*")), "", "rotated, limited in size")
        add("previous", "Previous version (for a rollback)", [os.path.join(h, "machine-monitoring.previous.tgz")],
            "Kept by deploy.bat on a Raspberry Pi.", "one version")
        other = [os.path.join(d, f) for f in (os.listdir(d) if os.path.isdir(d) else [])]
        known_abs = {os.path.abspath(p) for p in known}
        add("other", "Other in the data folder", [p for p in other if os.path.abspath(p) not in known_abs],
            "Settings, groups, e-mail settings and other small files.")
        return out

    def _measure(self) -> dict:
        t0 = time.time()
        db = self._database()
        parts = self._parts()
        du = shutil.disk_usage(self.data if os.path.isdir(self.data) else self.app)
        copies = next((p for p in parts if p["key"] == "db_copies"), None)
        # every night a full copy is kept for 14 nights: what the database grows takes about 15x that on the disk
        factor = 1 + min(copies["files"], 14) if copies else 1
        grow = db["per_day"] * factor if db["per_day"] else None
        free_pct = du.free / du.total * 100 if du.total else 0
        return {
            "measured": time.time(), "took_s": round(time.time() - t0, 2),
            "disk": {"total": du.total, "used": du.used, "free": du.free, "path": self.data},
            "database": db, "parts": parts,
            "grow_per_day": grow, "years_left": du.free / grow / 365 if grow else None,
            "warn": free_pct < WARN_FREE_PCT or du.free < WARN_FREE_B,
        }
