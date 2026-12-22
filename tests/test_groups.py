"""Machine groups: storage, the week record per group, and what the API returns for a group."""
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from machine_monitor.admin import Admin
from machine_monitor.groups import Groups, MAX_GROUPS
from machine_monitor.settings import SettingsService
from machine_monitor.store import Store
from machine_monitor.web import serve
from tests.test_week_record import _setup


def test_a_machine_in_two_groups(tmp_path):
    g = Groups(str(tmp_path))
    assert g.get() == {"groups": [], "not_counted": [], "order": []}
    r = g.save({"groups": [{"name": " Mills ", "machines": ["m1", "m2", "m1"]}, {"name": "Lathes", "machines": ["m2"]}],
                "not_counted": ["p1"]})
    assert r["groups"] == [{"id": "g1", "name": "Mills", "machines": ["m1", "m2"]},
                           {"id": "g2", "name": "Lathes", "machines": ["m2"]}]
    again = Groups(str(tmp_path))                            # after a restart
    assert again.get() == r and again.machines("g2") == ["m2"] and again.machines("g9") is None


def test_ids_stay_and_are_never_used_twice(tmp_path):
    g = Groups(str(tmp_path))
    g.save({"groups": [{"name": "A"}, {"name": "B"}]})
    r = g.save({"groups": [{"id": "g1", "name": "A renamed"}, {"id": "g1", "name": "copy"}, {"id": "g77", "name": "made up"}]})
    assert [(x["id"], x["name"]) for x in r["groups"]] == [("g1", "A renamed"), ("g3", "copy"), ("g4", "made up")]


@pytest.mark.parametrize("bad, why", [
    ({"groups": [{"name": " "}]}, "name"), ({"groups": [{"name": "Mills"}, {"name": "mills"}]}, "already"),
    ({"groups": [{"name": "All  machines"}]}, "already"), ({"groups": [{"name": "x" * 41}]}, "at most"),
    ({"groups": [{"name": str(i)} for i in range(MAX_GROUPS + 1)]}, "at most"), ({}, "list"),
    ({"groups": ["x"]}, "list"), ({"groups": [{"name": "a", "machines": "m1"}]}, "list"), ({"groups": [], "not_counted": "m1"}, "list")])
def test_refused_and_nothing_changed(tmp_path, bad, why):
    g = Groups(str(tmp_path))
    before = g.save({"groups": [{"name": "Keep", "machines": ["m1"]}]})
    with pytest.raises(ValueError, match=why):
        g.save(bad)
    assert g.get() == before == Groups(str(tmp_path)).get()


def test_an_older_page_does_not_undo_newer_changes(tmp_path):
    """Two browsers have the page open. The second one to save would remove the group the first one added."""
    g = Groups(str(tmp_path))
    g.save({"groups": [{"name": "Mills", "machines": ["m1"]}]})
    a, b = g.page(), g.page()
    g.save({**b, "groups": b["groups"] + [{"name": "5-axis", "machines": ["m2"]}]})
    with pytest.raises(ValueError, match="another window"):
        g.save(a)
    again = Groups(str(tmp_path))                            # also after a restart in between
    with pytest.raises(ValueError, match="another window"):
        again.save(a)
    assert [x["name"] for x in again.get()["groups"]] == ["Mills", "5-axis"]
    again.save(again.page())                                 # the newest version can be saved
    (tmp_path / "groups.json").write_text('{"groups": [], "not_counted": [], "next": 3}')        # from before "rev"
    assert Groups(str(tmp_path)).page()["rev"] == 0


def test_damaged_file_gives_no_groups(tmp_path):
    (tmp_path / "groups.json").write_text("{oops")
    assert Groups(str(tmp_path)).get() == {"groups": [], "not_counted": [], "order": []}


def test_week_record_per_group(tmp_path):
    st, w, now = _setup(tmp_path, 32)                        # this week m1 32 h, m2 8 h; best weeks m1 30 h, m2 5 h
    r = st.week_record(now, ["m2"], {"a": ["m1", "m2"], "b": ["m2"], "c": []})
    assert r["hours"] == 32.0 and r["best"]["hours"] == 30.0 and r["record"]
    assert r["groups"]["a"]["hours"] == 40.0 and r["groups"]["a"]["record"] and r["groups"]["a"]["weeks_before"] == 3
    assert r["groups"]["b"] == {"hours": 8.0, "best": {**r["groups"]["b"]["best"], "hours": 5.0}, "record": False, "weeks_before": 1}
    assert r["groups"]["c"] == {"hours": 0, "best": None, "record": False, "weeks_before": 0}
    assert set(r["machines"]) == {"m1", "m2"}                # a machine that doesn't count keeps its own record
    assert st.week_record(now)["hours"] == 40.0              # a change shows at once, not after the 60 s cache


@pytest.fixture
def site(tmp_path):
    st = Store(str(tmp_path / "t.db"))
    cfg = tmp_path / "config.toml"
    cfg.write_text("".join(f'[[machine]]\nid = "{m}"\nname = "Name {m}"\ncontrol = "fanuc"\nhost = "192.0.2.1"\n' for m in ("m1", "m2", "p1")))
    now = time.time()
    with st.lock:
        for i, m in enumerate(("m1", "m2", "p1")):
            st.db.execute("INSERT INTO machines(id,name,control) VALUES(?,?,?)", (m, m, "fanuc"))
            for k in range(400 if m == "p1" else 3):         # the printer makes far more parts than the limit
                st.db.execute("INSERT INTO cycles(machine_id,program,start_ts,end_ts,duration_s,run_s,pause_s,alarm_s,result,parts) "
                              "VALUES(?,?,?,?,5,5,0,0,'COMPLETED',1)", (m, f"PROG-{m}", now - 900 + k - 200 * (m != "p1") + i, now - 890 + k + i))
        st.db.commit()
    adm = Admin(str(tmp_path))
    srv = serve(st, "127.0.0.1", 0, settings=SettingsService(str(cfg), str(tmp_path), adm), groups=Groups(str(tmp_path)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}/api/"
    token = adm.setup("secret-1", "t")

    def call(path, body=None, tok=token):
        rq = urllib.request.Request(base + path, headers={"X-Admin-Token": tok}, data=None if body is None else json.dumps(body).encode())
        with urllib.request.urlopen(rq) as f:
            data = f.read().decode("utf-8-sig")
        return data if ".csv" in path else json.loads(data)
    yield call
    srv.shutdown()
    srv.server_close()


def test_api(site):
    g = site("groups")
    assert g["available"] and g["groups"] == [] and g["machines"][0] == {"id": "m1", "name": "Name m1", "control": "fanuc"}
    r = site("settings/groups", {"groups": [{"name": "Mills", "machines": ["m1", "m2"]}, {"name": "Printers", "machines": ["p1"]},
                                            {"name": "Empty", "machines": []}], "not_counted": ["p1"], "rev": g["rev"]})
    assert r["rev"] == site("groups")["rev"] != g["rev"]
    o = site("overview")
    assert "rev" not in o
    assert [x["id"] for x in o["groups"]] == ["g1", "g2", "g3"] and o["not_counted"] == ["p1"] and len(o["machines"]) == 3
    who = lambda rows: {r["machine_id"] for r in rows}
    rows = site("cycles?group=g1&limit=5")
    assert who(rows) == {"m1", "m2"} and len(rows) == 5      # the limit counts the group's own rows
    assert [r["start_ts"] for r in rows] == sorted((r["start_ts"] for r in rows), reverse=True)
    assert who(site("programs?group=g1")) == {"m1", "m2"} and who(site("search?q=prog&group=g2")) == {"p1"}
    assert "PROG-p1" not in site("cycles.csv?group=g1") and site("cycles?group=g3") == site("programs?group=g3") == []
    assert who(site("cycles?group=g1&machine=p1&limit=5")) == {"p1"}        # one machine goes before the group
    assert who(site("programs?group=gone")) == {"m1", "m2", "p1"}           # an old bookmark shows everything


def test_password_needed(site):
    for path, body in (("groups", None), ("settings/groups", {"groups": []})):
        with pytest.raises(urllib.error.HTTPError) as e:
            site(path, body, "wrong")
        assert e.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as e:
        site("settings/groups", {"groups": [{"name": ""}]})
    assert e.value.code == 400 and "name" in json.loads(e.value.read())["error"]


def refused(call, path, body):
    with pytest.raises(urllib.error.HTTPError) as e:
        call(path, body)
    assert e.value.code == 400
    return json.loads(e.value.read())["error"]


def test_older_version_and_size_over_the_api(site):
    old = site("groups")["rev"]
    big = {"groups": [{"name": f"Group {i}", "machines": [f"mazak-vtc-200c-{n:03d}" for n in range(60)]} for i in range(30)], "rev": old}
    assert len(json.dumps(big)) > 20_000
    assert len(site("settings/groups", big)["groups"]) == 30
    assert "another window" in refused(site, "settings/groups", {"groups": [], "rev": old})
    assert "too much" in refused(site, "settings/groups", {"groups": [{"name": "x" * 300_000}]})
    assert "too much" in refused(site, "settings/test", {"id": "x" * 30_000})                    # was: cut off, then a JSON error
    assert len(site("groups")["groups"]) == 30


def test_machine_name_that_is_a_number(site, tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(cfg.read_text().replace('name = "Name m1"', "name = 2600"))
    assert [m["name"] for m in site("groups")["machines"]] == ["2600", "Name m2", "Name p1"]


def test_order_is_kept(tmp_path):
    """A group's machines are in the order of its tab; "order" is the order of All machines. A page that doesn't send
    "order" (an older one) leaves it as it was."""
    g = Groups(str(tmp_path))
    g.save({"groups": [{"name": "Lathes", "machines": ["m3", "m1", "m2"]}], "order": ["m2", "m1"]})
    assert g.get()["groups"][0]["machines"] == ["m3", "m1", "m2"] and g.get()["order"] == ["m2", "m1"]
    g.save({"groups": g.get()["groups"]})
    assert Groups(str(tmp_path)).get()["order"] == ["m2", "m1"]


def test_overview_order(site):
    """All machines: the chosen order first, then config.toml's order (m1, m2, p1 here), not the ID as text."""
    assert [m["id"] for m in site("overview")["machines"]] == ["m1", "m2", "p1"]
    site("settings/groups", {"groups": [], "order": ["p1", "m2"], "rev": site("groups")["rev"]})
    assert [m["id"] for m in site("overview")["machines"]] == ["p1", "m2", "m1"]
