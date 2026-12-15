"""Plan a run: does a planned list of programs x parts fit in the tool life that is left?"""
from machine_monitor.drivers.mtconnect import tool_life_groups
from machine_monitor.engine import Cycle
from machine_monitor.store import Store


def _store(tmp_path):
    st = Store(str(tmp_path / "p.db"))
    # T20: 41 min left (minutes), T1400: 12 min left, T7: 10 parts left (part count)
    for g in tool_life_groups([
        {"num": 20, "life_type": "minutes", "life": 60, "used": 19, "expired": False, "pot": None},
        {"num": 1400, "life_type": "minutes", "life": 30, "used": 18, "expired": False, "pot": None},
        {"num": 7, "life_type": "cycles", "life": 500, "used": 490, "expired": False, "pot": None},
    ]):
        st.add_tool_life("m", 1000.0, g)
    t = 2000.0
    for prog, times, dur in [("BRACKET", {"20": 60, "1400": 90, "7": 20}, 300),
                             ("HOUSING", {"20": 72, "1400": 120}, 600)]:
        for i in range(5):
            st.add_cycle(Cycle("m", prog, None, "control", t, end_ts=t + dur, result="COMPLETED",
                               tool_times=dict(times), tool_info={k: {"name": None, "group": None} for k in times}))
            t += dur + 10
    return st


def test_a_plan_that_fits(tmp_path):
    st = _store(tmp_path)
    p = st.plan_run("m", [("BRACKET", 3), ("HOUSING", 2)], start=0)
    assert p["fits"] and p["first_out"] is None
    tl = {t["label"]: t for t in p["tools"]}
    assert tl["T20"]["needs"] == 5.4 and tl["T20"]["after"] == 35.6        # 3 x 1.0 + 2 x 1.2 min
    assert tl["T1400"]["needs"] == 8.5 and tl["T1400"]["used_in"] == [1, 2]
    assert tl["T7"]["unit"] == "parts" and tl["T7"]["needs"] == 3 and tl["T7"]["after"] == 7
    assert p["more"]["program"] == "HOUSING" and p["more"]["parts"] == 1    # T1400: 3.5 min left / 2.0 per part


def test_where_it_runs_out_and_when(tmp_path):
    st = _store(tmp_path)
    p = st.plan_run("m", [("BRACKET", 3), ("HOUSING", 5)], start=0)
    assert not p["fits"]
    f = p["first_out"]
    # T1400: 12 min, BRACKET uses 1.5 x 3 = 4.5 -> 7.5 left; HOUSING 2.0 per part -> part 4 takes it below 0
    assert f["label"] == "T1400" and f["program"] == "HOUSING" and f["item"] == 2 and f["part"] == 4
    assert f["eta"] == 3 * 300 + 3 * 600 + 300                            # in the middle of that part
    assert p["more"] is None


def test_margin_only_on_minutes_and_programs_without_history(tmp_path):
    st = _store(tmp_path)
    p = st.plan_run("m", [("BRACKET", 3), ("NEW-PART", 2)], margin_pct=10, start=0)
    tl = {t["label"]: t for t in p["tools"]}
    assert tl["T20"]["needs"] == 3.3                                       # 3 x 1.0 min x 1.10
    assert tl["T7"]["needs"] == 3                                          # part count: no margin
    assert p["no_data"] == ["NEW-PART"] and p["items"][1]["has_data"] is False
    assert [x["program"] for x in st.plan_programs("m")] == ["HOUSING", "BRACKET"]
    assert [x["program"] for x in st.plan_programs("m", "brack")] == ["BRACKET"]     # search, any case
    assert st.plan_programs("m", "%") == []                                         # LIKE wildcards are literal


def test_a_program_without_tool_life_tools_is_named(tmp_path):
    st = _store(tmp_path)
    st.add_cycle(Cycle("m", "DEBURR", None, "control", 9000, end_ts=9100, result="COMPLETED",
                       tool_times={"99": 50}, tool_info={"99": {"name": None, "group": None}}))
    p = st.plan_run("m", [("DEBURR", 6), ("HOUSING", 3)], start=0)
    assert p["no_tools"] == ["DEBURR"] and p["no_data"] == []
    assert {t["label"]: t["used_in"] for t in p["tools"]}["T20"] == [2]
