import datetime
import time

from machine_monitor.store import Store

H = 3600
WEEK = 7 * 86400


def _run(st, mid, start, hours):
    st.add_state(mid, "RUNNING", start, "P1")
    st.add_state(mid, "IDLE", start + hours * H, "P1")


def _setup(tmp_path, current_hours):
    st = Store(str(tmp_path / "w.db"))
    st.register_machine("m1", "M1", "sim")
    st.register_machine("m2", "M2", "sim")
    # "now" = Saturday noon of last week, so every week used here is complete in the past
    w = Store.week_start(Store.week_start(time.time()) - 3 * 86400)
    now = w + 5 * 86400 + 12 * H
    for i, h in ((3, 10), (2, 30), (1, 20)):              # three earlier weeks for m1: best = 30 h
        _run(st, "m1", w - i * WEEK + 86400 + 6 * H, h)    # Tuesday 06:00
    _run(st, "m2", w - WEEK + 2 * 86400, 5)                # m2: only one earlier week
    _run(st, "m1", w + 6 * H, current_hours)               # this week, Monday 06:00
    _run(st, "m2", w + 86400, 8)
    return st, w, now


def test_new_week_record(tmp_path):
    st, w, now = _setup(tmp_path, 32)
    r = st.week_record(now)
    assert (r["year"], r["week"]) == datetime.date.fromtimestamp(now).isocalendar()[:2]
    assert r["hours"] == 40.0                                # 32 h m1 + 8 h m2
    best_iso = datetime.date.fromtimestamp(w - 2 * WEEK + 86400).isocalendar()
    assert r["best"] == {"year": best_iso[0], "week": best_iso[1], "hours": 30.0}
    assert r["record"] and r["weeks_before"] == 3
    assert r["machines"]["m1"]["record"]                     # 32 > 30
    assert not r["machines"]["m2"]["record"]                 # 8 > 5, but too little history


def test_no_record(tmp_path):
    st, w, now = _setup(tmp_path, 20)
    st.refresh_daily()                                       # summarised days give the same answer
    r = st.week_record(now)
    assert r["hours"] == 28.0 and r["best"]["hours"] == 30.0  # 20 + 8 is still below the shop best (30 + 0)
    assert not r["record"] and not r["machines"]["m1"]["record"]


def test_week_start_is_monday_midnight():
    t = time.mktime((2026, 12, 4, 15, 0, 0, 0, 0, -1))      # Friday 4 Dec 2026, week 49
    s = Store.week_start(t)
    lt = time.localtime(s)
    assert (lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, lt.tm_wday) == (2026, 11, 30, 0, 0)
    assert datetime.date.fromtimestamp(t).isocalendar()[1] == 49


def test_machine_best_week_without_hours_this_week(tmp_path):
    # a machine that hasn't run yet this week still gets its best earlier week (for the machine view)
    st, w, now = _setup(tmp_path, 20)
    st.register_machine("m3", "M3", "sim")
    _run(st, "m3", w - WEEK + 3 * 86400, 12)
    m3 = st.week_record(now)["machines"]["m3"]
    best_iso = datetime.date.fromtimestamp(w - WEEK + 3 * 86400).isocalendar()
    assert m3["hours"] == 0.0 and not m3["record"] and m3["weeks_before"] == 1
    assert m3["best"] == {"year": best_iso[0], "week": best_iso[1], "hours": 12.0}
