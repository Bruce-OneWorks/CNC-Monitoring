import os
import sqlite3
import time

from machine_monitor.storage import Storage


def _db(path, days=10):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE cycles (id INTEGER PRIMARY KEY, machine_id TEXT, start_ts REAL, note TEXT)")
    t0 = time.time() - days * 86400
    con.executemany("INSERT INTO cycles (machine_id, start_ts, note) VALUES (?, ?, ?)",
                    [("m1", t0 + i * 60, "x" * 200) for i in range(500)])
    con.commit()
    con.close()


def _write(path, n):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"\0" * n)


def test_report_counts_the_parts(tmp_path):
    data, home = tmp_path / "data", tmp_path / "home"
    data.mkdir()
    db = str(data / "monitor.db")
    _db(db)
    _write(str(data / "transfer_backup" / "m1" / "20261201_O1234"), 3000)
    _write(str(data / "plc_c42" / "msg.txt"), 1000)
    _write(str(data / "groups.json"), 50)
    for d in ("2026-12-20", "2026-12-21"):
        _write(str(home / "backups" / f"monitor-{d}.db"), 4000)
    r = Storage(db, str(data), str(tmp_path), home=str(home)).report()
    parts = {p["key"]: p for p in r["parts"]}
    assert parts["program_copies"]["bytes"] == 3000 and parts["program_copies"]["files"] == 1
    assert parts["plc"]["bytes"] == 1000
    assert parts["db_copies"]["files"] == 2 and parts["db_copies"]["bytes"] == 8000
    assert parts["other"]["bytes"] == 50                 # the database itself is not counted twice
    assert "previous" not in parts                       # what doesn't exist isn't listed
    assert r["database"]["bytes"] >= os.path.getsize(db)
    assert r["database"]["tables"][0]["name"] == "cycles" and r["database"]["tables"][0]["rows"] == 500
    assert 9 < (time.time() - r["database"]["since"]) / 86400 < 11
    # growth on the disk: the database's own growth plus a copy of it for every nightly copy kept
    assert abs(r["grow_per_day"] - r["database"]["per_day"] * 3) < 1e-6
    assert r["disk"]["total"] > 0 and r["years_left"] > 0


def test_report_is_kept_for_a_while(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    db = str(data / "monitor.db")
    _db(db)
    s = Storage(db, str(data), str(tmp_path), home=str(tmp_path / "nohome"))
    a = s.report()
    _write(str(data / "plc_x" / "f"), 5000)
    assert s.report() is a                               # cached
    assert any(p["key"] == "plc" for p in s.report(fresh=True)["parts"])


def test_storage_api_needs_login(tmp_path):
    import json
    import threading
    import urllib.error
    import urllib.request
    from machine_monitor.store import Store
    from machine_monitor.web import serve
    data = tmp_path / "data"
    data.mkdir()
    db = str(data / "monitor.db")
    store = Store(db)

    class Adm:
        def check(self, tok):
            if tok != "ok":
                raise PermissionError("login needed")

        def is_set(self):
            return True

    class Settings:
        admin = Adm()

    srv = serve(store, "127.0.0.1", 0, settings=Settings(), storage=Storage(db, str(data), str(tmp_path)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/api/storage"
    try:
        try:
            urllib.request.urlopen(url)
            raise AssertionError("no login needed")
        except urllib.error.HTTPError as e:
            assert e.code == 403
        r = json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"X-Admin-Token": "ok"})))
        assert r["available"] and r["disk"]["free"] > 0
    finally:
        srv.shutdown()
