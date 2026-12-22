"""Haas MDC driver against a fake control (NGC answers with "?", classic without, STX/ETB framing)."""
import socket
import socketserver
import threading

import pytest

from machine_monitor.drivers import make_driver
from machine_monitor.drivers.haas_mdc import map_mode, map_status, parse_answer, parse_q500, parse_q600
from machine_monitor.model import ExecState, Mode


class FakeHaas:
    """Answers Q-commands like a Haas control. answers: {"Q500": "PROGRAM, O01234, IDLE, PARTS, 380", ...}"""

    def __init__(self, answers, classic=False):
        self.answers, self.classic, self.asked, self.raw_ends = dict(answers), classic, [], set()
        fake = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                for raw in self.rfile:
                    fake.raw_ends.add(raw[-2:] if raw.endswith(b"\r\n") else raw[-1:])
                    cmd = raw.decode().strip()
                    fake.asked.append(cmd)
                    q = cmd.lstrip("?")
                    known = (cmd.startswith("?") != fake.classic) and q in fake.answers
                    text = fake.answers[q] if known else f"?, {cmd}"
                    if fake.classic:
                        self.wfile.write(b"\x02" + text.encode() + b"\x17\r\n>")
                    else:
                        self.wfile.write(b">" + text.encode() + b"\r\n")

        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


BASE = {"Q100": "SERIAL NUMBER, 1234567", "Q104": "MODE, MEM", "Q201": "USING TOOL, 4", "Q402": "M30 #1, 380",
        "Q500": "PROGRAM, O01234, IDLE, PARTS, 380"}


@pytest.fixture
def ngc():
    f = FakeHaas(BASE)
    yield f
    f.close()


def drv(port, **kw):
    return make_driver({"id": "h1", "control": "haas", "host": "127.0.0.1", "port": port, "timeout_s": 2, **kw})


def test_parsers():
    assert parse_answer(b">PROGRAM, O01234, IDLE, PARTS, 380\r") == ["PROGRAM", "O01234", "IDLE", "PARTS", "380"]
    assert parse_answer(b"\x02MODE, (MEM)") == ["MODE", "(MEM)"]
    assert parse_answer(b">") is None
    assert parse_q500(["STATUS", "BUSY"]) == {"status": "BUSY"}
    assert parse_q500(["STATUS BUSY"]) == {"status": "BUSY"}          # NGC 100.22: one field, no comma
    assert parse_q500(["PROGRAM", "MDI", "IDLE", "PARTS", "380"]) == {"program": "MDI", "status": "IDLE", "parts": 380}
    assert parse_q500(["PROGRAM", "", "IDLE", "PARTS", "380"]) == {"program": "", "status": "IDLE", "parts": 380}
    assert map_status("BUSY") == ExecState.RUNNING and map_status("IDLE") == ExecState.IDLE
    assert map_status("ALARM ON") == ExecState.ALARM and map_status("FEED HOLD") == ExecState.PAUSED
    assert map_status("DOOR HOLD") == ExecState.PAUSED and map_status("SINGLE BLOCK STOP") == ExecState.PAUSED
    assert map_mode("(MEM)") == Mode.AUTO and map_mode("MDI") == Mode.MDI and map_mode("JOG") == Mode.MANUAL
    assert map_mode("MDI_JOG") == Mode.MANUAL and map_mode("MEM_JOG") == Mode.MANUAL   # handle jog on the NGC
    assert map_mode("STARTUP_MODE") == Mode.MANUAL and map_mode("ZERO") == Mode.MANUAL
    assert map_mode("") == Mode.UNKNOWN


def test_ngc_read(ngc):
    d = drv(ngc.port)
    d.connect()
    s = d.read()
    assert (s.exec_state, s.mode, s.main_program, s.part_count, s.tool) == (ExecState.IDLE, Mode.AUTO, "O01234", 380, "4")
    assert d.completion_counter is True
    ngc.answers["Q500"] = "STATUS, BUSY"              # while running Q500 names neither program nor parts
    ngc.answers["Q402"] = "M30 #1, 381"               # ... but the M30 counter is still read
    s = d.read()
    assert (s.exec_state, s.main_program, s.part_count) == (ExecState.RUNNING, "O01234", 381)
    ngc.answers["Q500"] = "PROGRAM, O01234, FEED HOLD, PARTS, 381"
    assert d.read().exec_state == ExecState.PAUSED
    ngc.answers["Q500"] = "PROGRAM, O01234, ALARM ON, PARTS, 381"
    s = d.read()
    assert s.exec_state == ExecState.ALARM and s.alarm
    ngc.answers["Q500"] = "PROGRAM, MDI, IDLE, PARTS, 381"
    assert d.read().main_program is None
    assert all(c.startswith("?") for c in ngc.asked)
    assert ngc.raw_ends == {b"\n"}                    # NGC: a plain newline, as in the Haas manual
    d.close()


def test_classic_without_question_mark():
    f = FakeHaas({**BASE, "Q104": "MODE, (MEM)"}, classic=True)
    try:
        d = drv(f.port)
        d.connect()
        assert d.prefix == ""
        s = d.read()
        assert (s.exec_state, s.mode, s.part_count) == (ExecState.IDLE, Mode.AUTO, 380)
        d.close()
    finally:
        f.close()


def test_unknown_tool_query_is_skipped():
    f = FakeHaas({k: v for k, v in BASE.items() if k not in ("Q201", "Q402")})
    try:
        d = drv(f.port)
        d.connect()
        s = d.read()
        assert s.tool is None and s.part_count == 380      # no Q402: parts from Q500
        d.close()
    finally:
        f.close()


def test_no_control_gives_clear_error():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(Exception, match="Setting 143"):
        drv(port).connect()


def test_control_that_accepts_but_never_answers():
    """NGC after a network drop: the port accepts connections, nothing answers - not even Q100."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    try:
        with pytest.raises(Exception, match="Setting 143 to 0"):
            drv(srv.getsockname()[1], timeout_s=0.5, q_prefix="?").connect()
    finally:
        srv.close()


# What a VF-3SS with NGC 100.22 answered (2026-12-10), program names made generic
NGC_MACROS = {**BASE, "Q600 3023": "MACRO, 0.0", "Q600 3024": "MACRO, 30.0", "Q600 4115": "MACRO, 1234.0"}


@pytest.fixture
def ngc_macros(monkeypatch):
    import machine_monitor.drivers.haas_mdc as mdc
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(mdc.time, "time", lambda: clock["t"])
    f = FakeHaas(NGC_MACROS)
    yield f, clock
    f.close()


def test_status_busy_without_comma_is_running(ngc_macros):
    f, clock = ngc_macros
    d = drv(f.port)
    d.connect()
    f.answers["Q500"] = "STATUS BUSY"
    f.answers["Q600 3023"] = "MACRO, 1.5"
    s = d.read()
    assert s.exec_state == ExecState.RUNNING and s.mode == Mode.AUTO
    d.close()


def test_m00_stop_from_the_part_timer(ngc_macros):
    """M00 / M01 / #3006: Q500 stays STATUS BUSY, but the present part timer #3023 stops counting."""
    f, clock = ngc_macros
    d = drv(f.port)
    d.connect()
    f.answers["Q500"] = "STATUS BUSY"
    for t in (1.0, 2.0, 3.0):                       # counting: running
        f.answers["Q600 3023"] = f"MACRO, {t}"
        clock["t"] += 1
        assert d.read().exec_state == ExecState.RUNNING
    clock["t"] += 1
    assert d.read().exec_state == ExecState.RUNNING     # 1 s without change: not yet
    clock["t"] += 1.5
    s = d.read()
    assert s.exec_state == ExecState.PAUSED and "M00" in s.extra["stop"]
    f.answers["Q600 3023"] = "MACRO, 3.4"                # Cycle Start: counting again
    clock["t"] += 1
    assert d.read().exec_state == ExecState.RUNNING
    f.answers["Q500"] = "PROGRAM, O01234, FEED HOLD, PARTS, 380"
    clock["t"] += 5
    assert d.read().exec_state == ExecState.PAUSED       # feed hold: from the status word
    d.close()


def test_program_names_from_q500_and_macro_4115(ngc_macros):
    f, clock = ngc_macros
    d = drv(f.port)
    d.connect()
    f.answers["Q500"] = "PROGRAM, , IDLE, PARTS, 380"     # file name not an O number: Q500 has no name
    s = d.read()
    assert s.main_program is None and s.current_program is None   # idle: #4115 is the LAST program, not used
    f.answers["Q500"] = "STATUS BUSY"
    f.answers["Q600 3023"] = "MACRO, 1.0"
    f.answers["Q600 4115"] = "MACRO, 1234.0"
    s = d.read()
    assert s.main_program is None and s.current_program == "O01234"
    f.answers["Q600 4115"] = "MACRO, 9000.0"             # M98 sub-program
    f.answers["Q600 3023"] = "MACRO, 2.0"
    assert d.read().current_program == "O09000"
    f.answers["Q500"] = "PROGRAM, O01234, IDLE, PARTS, 381"   # O-number file name: Q500 names it
    assert d.read().main_program == "O01234"
    f.answers["Q104"] = "MODE, MDI"                       # MDI keeps the O number of the last program
    f.answers["Q500"] = "STATUS BUSY"
    f.answers["Q600 3023"] = "MACRO, 0.5"
    s = d.read()
    assert s.mode == Mode.MDI and s.current_program == "O01234"   # the kept main program, not #4115
    d.close()


def test_reset_in_single_block_is_idle(ngc_macros):
    """Reset with Single Block on leaves Q500 on SINGLE BLOCK STOP; the last cycle time (#3024) changes."""
    f, clock = ngc_macros
    d = drv(f.port)
    d.connect()
    f.answers["Q500"] = "PROGRAM, , SINGLE BLOCK STOP, PARTS, 380"
    f.answers["Q600 3023"] = "MACRO, 0.04"
    assert d.read().exec_state == ExecState.PAUSED       # between blocks
    f.answers["Q500"] = "STATUS BUSY"
    f.answers["Q600 3023"] = "MACRO, 1.5"
    assert d.read().exec_state == ExecState.RUNNING
    f.answers["Q500"] = "PROGRAM, , SINGLE BLOCK STOP, PARTS, 380"   # Reset
    f.answers["Q600 3024"] = "MACRO, 2.0"
    f.answers["Q600 3023"] = "MACRO, 2.7"
    s = d.read()
    assert s.exec_state == ExecState.IDLE and "single block" in s.extra["stop"]
    clock["t"] += 30
    assert d.read().exec_state == ExecState.IDLE         # still the same left-over status word
    f.answers["Q600 3023"] = "MACRO, 0.05"               # started again in single block: a real stop
    assert d.read().exec_state == ExecState.PAUSED
    d.close()


def test_cycle_completed_at_m30_and_aborted_at_reset(ngc_macros):
    """The bug from the first test on a real NGC: STATUS BUSY was read as IDLE, so no part was ever seen."""
    from machine_monitor.engine import Cycle, CycleEngine
    f, clock = ngc_macros
    d = drv(f.port)
    d.connect()
    eng = CycleEngine("h1", has_completion_signal=d.completion_counter)
    events = []

    def run(seconds, **answers):
        f.answers.update(answers)
        for _ in range(seconds):
            clock["t"] += 1
            t = float(f.answers["Q600 3023"].split(",")[1]) + 1
            f.answers["Q600 3023"] = f"MACRO, {t}"
            events.extend(e for e in eng.update(d.read()) if isinstance(e, Cycle))

    run(5, Q500="PROGRAM, O01234, IDLE, PARTS, 380")
    run(30, Q500="STATUS BUSY")
    run(10, Q500="PROGRAM, O01234, IDLE, PARTS, 381", Q402="M30 #1, 381", **{"Q600 3024": "MACRO, 30.0"})
    run(20, Q500="STATUS BUSY")
    run(10, Q500="PROGRAM, O01234, IDLE, PARTS, 381", **{"Q600 3024": "MACRO, 20.0"})    # Reset, no count
    assert [(c.result, c.end_reason, c.program, c.parts) for c in events] == [
        ("COMPLETED", "PART_COUNTER", "O01234", 1), ("ABORTED", "RESET", "O01234", 0)]
    d.close()


def test_haas_connection_choice_picks_the_driver():
    from machine_monitor.drivers import make_driver
    from machine_monitor.drivers.haas_mdc import HaasMdcDriver
    from machine_monitor.drivers.haas_mtconnect import HaasMTConnectDriver
    base = {"id": "h1", "control": "haas", "host": "192.168.1.50"}
    assert isinstance(make_driver(base), HaasMdcDriver)
    assert isinstance(make_driver({**base, "protocol": "mdc", "port": 5051}), HaasMdcDriver)
    d = make_driver({**base, "protocol": "mtconnect"})
    assert isinstance(d, HaasMTConnectDriver) and d.cfg["port"] == 8082 and d.completion_counter
    assert make_driver({**base, "protocol": "mtconnect", "port": 8083}).cfg["port"] == 8083


def test_new_machine_starts_as_ngc_and_old_ones_stay_the_same(tmp_path):
    """No protocol in config.toml has always meant Setting 143: that must not change under a machine that works."""
    import tomllib
    from machine_monitor.admin import Admin
    from machine_monitor.drivers.haas_mdc import HaasMdcDriver
    from machine_monitor.drivers.haas_mtconnect import HaasMTConnectDriver
    from machine_monitor.settings import FIELDS, SettingsService
    f = next(x for x in FIELDS if x["key"] == "protocol")
    assert f["new_value"] == f["options"][0][0] == "mtconnect" and f["default"] == "mdc"
    cfg = tmp_path / "config.toml"
    cfg.write_text('[[machine]]\nid = "old"\nname = "VF-2"\ncontrol = "haas"\nhost = "192.0.2.1"\n', encoding="utf-8")
    s = SettingsService(str(cfg), str(tmp_path), Admin(str(tmp_path)))
    ms = lambda: {m["id"]: m for m in tomllib.loads(cfg.read_text(encoding="utf-8"))["machine"]}
    assert s.machines()["machines"][0]["values"]["protocol"] == "mdc"                   # shown as Classic ...
    s.save({"id": "old", "control": "haas", "values": {**s.machines()["machines"][0]["values"], "name": "VF-2 left"}})
    assert ms()["old"]["name"] == "VF-2 left" and isinstance(make_driver(ms()["old"]), HaasMdcDriver)    # ... and stays that
    for mid, proto, cls in (("ngc", "mtconnect", HaasMTConnectDriver), ("classic", "mdc", HaasMdcDriver)):
        s.save({"id": mid, "new": True, "control": "haas", "values": {"name": mid, "host": "192.0.2.2", "protocol": proto}})
        assert isinstance(make_driver(ms()[mid]), cls)
    assert ms()["ngc"]["protocol"] == "mtconnect"


def test_haas_port_of_the_other_connection_is_explained():
    from machine_monitor.doctor import _target
    from machine_monitor.settings import haas_port_hint
    m = {"control": "haas", "host": "192.168.1.50"}
    assert "MTConnect" in haas_port_hint({**m, "port": 8082})
    assert haas_port_hint({**m, "port": 5051}) == "" and haas_port_hint(m) == ""
    assert "8082" in haas_port_hint({**m, "protocol": "mtconnect", "port": 5051})
    assert haas_port_hint({**m, "protocol": "mtconnect"}) == ""
    assert _target(m) == ("192.168.1.50", 5051)
    assert _target({**m, "protocol": "mtconnect"}) == ("192.168.1.50", 8082)


def test_parse_q600():
    # NGC 2-field responses
    assert parse_q600(["MACRO", "24.323"], 3023) == 24.323
    assert parse_q600(["MACRO", "?", "Q6004115"], 4115) is None
    assert parse_q600(["MACRO", "4115.0"], 4115) == 4115.0
    # Classic Haas 3-field responses (variable number echoed in field 1)
    assert parse_q600(["MACRO", "3023", "24.323"], 3023) == 24.323
    assert parse_q600(["MACRO", "4115", "2020.000000"], 4115) == 2020.0
    assert parse_q600(["ACRO", "4115", "2020.0"], 4115) == 2020.0
    assert parse_q600(["MACRO", "#4115", "2020.0"], 4115) == 2020.0
    assert parse_q600(["MACRO", "4115", "4115.0"], 4115) == 4115.0
    # Unreadable, mismatched variable, or non-macro responses
    assert parse_q600(["MACRO", "4115", "?"], 4115) is None
    assert parse_q600(["MACRO", "4115", ""], 4115) is None
    assert parse_q600(["MACRO", "3023", "24.323"], 4115) is None
    assert parse_q600(["STATUS", "BUSY"], 3023) is None


def test_classic_q600_three_fields_and_warmup(monkeypatch):
    """Classic Haas echoes the variable number in Q600 field 1 ('MACRO, 3023, <value>').
    Reading field 1 caused #4115 to always read O04115 and #3023 to look stuck (false PAUSED)."""
    import machine_monitor.drivers.haas_mdc as mdc
    from machine_monitor.engine import Cycle, CycleEngine, EngineConfig
    from machine_monitor.settings import name_to_pattern

    clock = {"t": 2_000_000.0}
    monkeypatch.setattr(mdc.time, "time", lambda: clock["t"])
    answers = {
        "Q100": "SERIAL NUMBER, 1234567",
        "Q104": "MODE, (MEM)",
        "Q201": "USING TOOL, 1",
        "Q402": "M30 #1, 100",
        "Q500": "PROGRAM, O002020, IDLE, PARTS, 100",
        "Q600 3023": "MACRO, 3023, 0.0",
        "Q600 3024": "MACRO, 3024, 1200.0",
        "Q600 4115": "MACRO, 4115, 2020.000000",
    }
    f = FakeHaas(answers, classic=True)
    try:
        d = drv(f.port)
        d.connect()
        assert d.prefix == ""
        s = d.read()
        assert (s.exec_state, s.main_program, s.current_program) == (ExecState.IDLE, "O002020", "O002020")

        # Running: timer advances, so state stays RUNNING past STOP_AFTER_S; current_program preserves O002020
        f.answers["Q500"] = "STATUS, BUSY"
        for i in range(1, 6):
            clock["t"] += 1
            f.answers["Q600 3023"] = f"MACRO, 3023, {float(i)}"
            s = d.read()
            assert s.exec_state == ExecState.RUNNING
            assert s.main_program == "O002020"
            assert s.current_program == "O002020"

        # Genuine M00/M01 stop: timer stops advancing -> PAUSED
        clock["t"] += 3
        s = d.read()
        assert s.exec_state == ExecState.PAUSED and "M00" in s.extra["stop"]

        # Reconnect mid-run (Q500 never returned a program name): #4115 latches O02020, not O04115
        d2 = drv(f.port)
        d2.connect()
        f.answers["Q600 3023"] = "MACRO, 3023, 10.0"
        s2 = d2.read()
        assert s2.main_program is None and s2.current_program == "O02020"
        d2.close()

        # Feed into CycleEngine with both legacy pattern and new Settings pattern
        for pat in (r"^O?02020$", name_to_pattern("2020")):
            d3 = drv(f.port)
            d3.connect()
            eng = CycleEngine("h1", EngineConfig(warmup_programs=[pat]),
                              has_completion_signal=d3.completion_counter)
            cycles = []
            f.answers["Q500"] = "STATUS, BUSY"
            for i in range(11, 21):
                clock["t"] += 1
                f.answers["Q600 3023"] = f"MACRO, 3023, {float(i)}"
                cycles.extend(e for e in eng.update(d3.read()) if isinstance(e, Cycle))
                assert eng.raw_state.value == "WARMUP"
            assert eng.state.value == "WARMUP"
            assert eng.cycle is None
            # M30 increments part counter at end of warm-up: no cycle, no part
            clock["t"] += 1
            f.answers["Q500"] = "PROGRAM, O002020, IDLE, PARTS, 101"
            f.answers["Q402"] = "M30 #1, 101"
            cycles.extend(e for e in eng.update(d3.read()) if isinstance(e, Cycle))
            assert cycles == []
            f.answers["Q402"] = "M30 #1, 100"
            d3.close()
        d.close()
    finally:
        f.close()


def test_part_timer_stuck_at_zero_does_not_pause(monkeypatch):
    """If #3023 always returns 0.0 (never seen advancing), do not falsely mark BUSY as PAUSED."""
    import machine_monitor.drivers.haas_mdc as mdc
    clock = {"t": 3_000_000.0}
    monkeypatch.setattr(mdc.time, "time", lambda: clock["t"])
    answers = {
        **BASE,
        "Q500": "STATUS BUSY",
        "Q600 3023": "MACRO, 0.0",
        "Q600 3024": "MACRO, 30.0",
        "Q600 4115": "MACRO, 1234.0",
    }
    f = FakeHaas(answers)
    try:
        d = drv(f.port)
        d.connect()
        for _ in range(5):
            clock["t"] += 1
            assert d.read().exec_state == ExecState.RUNNING
        d.close()
    finally:
        f.close()


def test_classic_usb_fnc_program_overrides_stale_q500(monkeypatch):
    """Classic Haas running from USB/FNC: Q500 keeps reporting the internal-memory program
    while #4115 reports the executing program. Drop stale main_program so CycleEngine latches #4115."""
    import machine_monitor.drivers.haas_mdc as mdc
    from machine_monitor.engine import Cycle, CycleEngine, EngineConfig

    clock = {"t": 4_000_000.0}
    monkeypatch.setattr(mdc.time, "time", lambda: clock["t"])
    answers = {
        "Q100": "SERIAL NUMBER, 1234567",
        "Q104": "MODE, (MEM)",
        "Q201": "USING TOOL, 1",
        "Q402": "M30 #1, 100",
        "Q500": "PROGRAM, O002020, IDLE, PARTS, 100",
        "Q600 3023": "MACRO, 3023, 0.0",
        "Q600 3024": "MACRO, 3024, 1200.0",
        "Q600 4115": "MACRO, 4115, 2020.0",
    }
    f = FakeHaas(answers, classic=True)
    try:
        d = drv(f.port)
        d.connect()
        eng = CycleEngine("h1", EngineConfig(warmup_programs=[r"^O?002020$"]),
                          has_completion_signal=d.completion_counter)
        cycles = []

        # 1. Warm-up from internal memory: #4115 matches Q500 -> WARMUP, no cycle, no parts
        f.answers["Q500"] = "STATUS, BUSY"
        for i in range(1, 6):
            clock["t"] += 1
            f.answers["Q600 3023"] = f"MACRO, 3023, {float(i)}"
            cycles.extend(e for e in eng.update(d.read()) if isinstance(e, Cycle))
            assert eng.raw_state.value == "WARMUP"
        clock["t"] += 1
        f.answers["Q500"] = "PROGRAM, O002020, IDLE, PARTS, 101"
        f.answers["Q402"] = "M30 #1, 101"
        cycles.extend(e for e in eng.update(d.read()) if isinstance(e, Cycle))
        assert cycles == []

        # 2. O01001 from USB/FNC: Q500 stays stale O002020, #4115 reports 1001
        f.answers["Q500"] = "STATUS, BUSY"
        f.answers["Q600 4115"] = "MACRO, 4115, 1001.0"
        for i in range(6, 12):
            clock["t"] += 1
            f.answers["Q600 3023"] = f"MACRO, 3023, {float(i)}"
            s = d.read()
            assert s.main_program is None and s.current_program == "O01001" and s.extra.get("fnc") is True
            cycles.extend(e for e in eng.update(s) if isinstance(e, Cycle))
            assert eng.raw_state.value == "RUNNING"
        assert eng.cycle is not None and eng.cycle.program == "O01001"

        # Feed hold during FNC: Q500 echoes stale O002020 -> still suppressed
        clock["t"] += 1
        f.answers["Q500"] = "PROGRAM, O002020, FEED HOLD, PARTS, 101"
        s = d.read()
        assert s.exec_state == ExecState.PAUSED and s.main_program is None and s.current_program == "O01001"
        cycles.extend(e for e in eng.update(s) if isinstance(e, Cycle))
        assert eng.cycle.program == "O01001"

        # Sub-program call during FNC: recorded in subprograms, cycle stays O01001
        f.answers["Q500"] = "STATUS, BUSY"
        f.answers["Q600 4115"] = "MACRO, 4115, 2500.0"
        clock["t"] += 1
        f.answers["Q600 3023"] = "MACRO, 3023, 13.0"
        cycles.extend(e for e in eng.update(d.read()) if isinstance(e, Cycle))
        assert eng.cycle.program == "O01001" and "O02500" in eng.cycle.subprograms

        # M30 at end of FNC: Q500 returns stale O002020 -> stays suppressed so cycle closes as O01001
        clock["t"] += 1
        f.answers["Q500"] = "PROGRAM, O002020, IDLE, PARTS, 102"
        f.answers["Q402"] = "M30 #1, 102"
        f.answers["Q600 4115"] = "MACRO, 4115, 1001.0"
        s = d.read()
        assert s.main_program is None
        cycles.extend(e for e in eng.update(s) if isinstance(e, Cycle))
        assert [(c.program, c.result, c.end_reason, c.parts) for c in cycles] == [
            ("O01001", "COMPLETED", "PART_COUNTER", 1)
        ]

        # 3. Back to O002020 from internal memory: _fnc_prog clears -> WARMUP again
        f.answers["Q500"] = "STATUS, BUSY"
        f.answers["Q600 4115"] = "MACRO, 4115, 2020.0"
        cycles.clear()
        for i in range(14, 18):
            clock["t"] += 1
            f.answers["Q600 3023"] = f"MACRO, 3023, {float(i)}"
            s = d.read()
            assert s.main_program == "O002020" and not s.extra.get("fnc")
            cycles.extend(e for e in eng.update(s) if isinstance(e, Cycle))
            assert eng.raw_state.value == "WARMUP"
        assert cycles == []
        d.close()
    finally:
        f.close()


def test_memory_program_subprogram_keeps_main_program(monkeypatch):
    """Normal internal-memory run calling a sub-program keeps main_program throughout."""
    import machine_monitor.drivers.haas_mdc as mdc
    from machine_monitor.engine import Cycle, CycleEngine

    clock = {"t": 5_000_000.0}
    monkeypatch.setattr(mdc.time, "time", lambda: clock["t"])
    answers = {
        "Q100": "SERIAL NUMBER, 1234567",
        "Q104": "MODE, (MEM)",
        "Q201": "USING TOOL, 2",
        "Q402": "M30 #1, 50",
        "Q500": "PROGRAM, O01234, IDLE, PARTS, 50",
        "Q600 3023": "MACRO, 3023, 0.0",
        "Q600 3024": "MACRO, 3024, 60.0",
        "Q600 4115": "MACRO, 4115, 1234.0",
    }
    f = FakeHaas(answers, classic=True)
    try:
        d = drv(f.port)
        d.connect()
        eng = CycleEngine("h1", has_completion_signal=d.completion_counter)
        cycles = []
        cycles.extend(e for e in eng.update(d.read()) if isinstance(e, Cycle))

        f.answers["Q500"] = "STATUS, BUSY"
        for i, o_num in ((1, 1234.0), (2, 1234.0), (3, 2500.0), (4, 2500.0), (5, 1234.0)):
            clock["t"] += 1
            f.answers["Q600 3023"] = f"MACRO, 3023, {float(i)}"
            f.answers["Q600 4115"] = f"MACRO, 4115, {o_num}"
            s = d.read()
            assert s.main_program == "O01234" and not s.extra.get("fnc")
            cycles.extend(e for e in eng.update(s) if isinstance(e, Cycle))

        clock["t"] += 1
        f.answers["Q500"] = "PROGRAM, O01234, IDLE, PARTS, 51"
        f.answers["Q402"] = "M30 #1, 51"
        f.answers["Q600 4115"] = "MACRO, 4115, 1234.0"
        cycles.extend(e for e in eng.update(d.read()) if isinstance(e, Cycle))
        assert len(cycles) == 1
        c = cycles[0]
        assert (c.program, c.result, c.end_reason, c.parts) == ("O01234", "COMPLETED", "PART_COUNTER", 1)
        assert "O02500" in c.subprograms
        d.close()
    finally:
        f.close()


def test_classic_version():
    from machine_monitor.drivers.haas_mdc import is_classic_version
    assert is_classic_version("100.22.000.1021") is False          # NGC (Haas RD0063)
    assert is_classic_version("M18.27") is True and is_classic_version("L11.02") is True   # Classic mill / lathe
    assert is_classic_version("") is None and is_classic_version(None) is None and is_classic_version("X") is None


def test_ngc_early_subprogram_keeps_main_program(monkeypatch):
    """NGC: a sub-program called within the first poll must not be taken for a USB/FNC run -
    Q500 stays the main program (the USB/FNC handling is Classic only)."""
    import machine_monitor.drivers.haas_mdc as mdc
    clock = {"t": 6_000_000.0}
    monkeypatch.setattr(mdc.time, "time", lambda: clock["t"])
    f = FakeHaas({**BASE, "Q101": "SOFTWARE VERSION, 100.22.000.1021",
                  "Q600 3023": "MACRO, 0.0", "Q600 3024": "MACRO, 60.0", "Q600 4115": "MACRO, 1234.0"})
    try:
        d = drv(f.port)
        d.connect()
        assert d.classic is False and d.version == "100.22.000.1021"
        d.read()
        f.answers["Q500"] = "STATUS BUSY"
        for i, o_num in ((1, 2500.0), (2, 2500.0), (3, 1234.0)):     # sub-program O2500 right at the start
            clock["t"] += 1
            f.answers["Q600 3023"] = f"MACRO, {float(i)}"
            f.answers["Q600 4115"] = f"MACRO, {o_num}"
            s = d.read()
            assert s.main_program == "O01234" and not s.extra.get("fnc")
        assert s.current_program == "O01234"
        d.close()
    finally:
        f.close()


def test_classic_detected_from_q101(monkeypatch):
    f = FakeHaas({**BASE, "Q101": "SOFTWARE VERSION, M18.27"}, classic=True)
    try:
        d = drv(f.port)
        d.connect()
        assert d.classic is True and d.version == "M18.27"
        d.close()
    finally:
        f.close()


def _classic_inputs(overrides=None):
    """Healthy Classic Mill discrete inputs with mixed NC (normal=1) and NO (normal=0) polarity."""
    vals = {
        3023: 0.0, 3024: 30.0, 4115: 1234.0,   # polling macros supported on this control
        1000: 1, 1001: 0,      # TC in/out (complementary)
        1007: 1,               # E-stop (NC: 1 = healthy, 0 = pressed)
        1008: 1,               # Door safety switch (NC: 1 = closed, 0 = open)
        1010: 0,               # Over voltage (NO: 0 = healthy, 1 = fault)
        1011: 0,               # Low air pressure (NO: 0 = healthy, 1 = fault)
        1012: 0,               # Low lube pressure (NO: 0 = healthy, 1 = fault)
        1013: 0,               # Regen overheat (NO: 0 = healthy, 1 = fault)
        1014: 0, 1015: 1,      # Drawbar open/closed (complementary)
        1028: 0,               # Ground fault (NO: 0 = healthy, 1 = fault)
        1031: 0,               # Conveyor overcurrent (NO: 0 = healthy, 1 = fault)
    }
    if overrides:
        vals.update(overrides)
    return {f"Q600 {k}": f"MACRO, {k}, {float(v):.6f}" for k, v in vals.items()}


def test_classic_alarm_discrete_inputs_auto_baseline():
    from machine_monitor.notify import is_door_open
    answers = {**BASE, "Q104": "MODE, (MEM)", **_classic_inputs()}
    f = FakeHaas(answers, classic=True)
    try:
        d = drv(f.port, alarm_inputs="classic_mill")
        d.connect()
        # Healthy IDLE captures baseline and returns []
        assert d.read().exec_state == ExecState.IDLE
        assert d.read_alarms() == []
        # Confirm baseline on RUNNING with same values
        f.answers["Q500"] = "STATUS, BUSY"
        assert d.read().exec_state == ExecState.RUNNING
        assert d.read_alarms() == []
        # Steady-state healthy read_alarms() sends ZERO Q600 queries
        f.asked.clear()
        assert d.read_alarms() == []
        assert not any("Q600" in c for c in f.asked)

        # E-stop pressed (NC bit flips 1 -> 0)
        f.answers["Q500"] = "PROGRAM, O01234, ALARM ON, PARTS, 380"
        f.answers["Q600 1007"] = "MACRO, 1007, 0.000000"
        assert d.read().exec_state == ExecState.ALARM
        assert d.read_alarms() == [{"code": "#1007", "text": "Emergency stop"}]

        # Door open (NC bit flips 1 -> 0) matches notify.is_door_open()
        f.answers.update(_classic_inputs({1008: 0}))
        al = d.read_alarms()
        assert al == [{"code": "#1008", "text": "Door open / safety interlock"}]
        assert is_door_open(al[0]["text"]) is True

        # Multiple simultaneous faults (NO air + NO lube)
        f.answers.update(_classic_inputs({1011: 1, 1012: 1}))
        assert d.read_alarms() == [
            {"code": "#1011", "text": "Low air pressure"},
            {"code": "#1012", "text": "Low lube pressure"},
        ]

        # Tool changer stuck mid-stroke (both 0)
        f.answers.update(_classic_inputs({1000: 0, 1001: 0}))
        assert d.read_alarms() == [{"code": "#1000/#1001", "text": "Tool changer fault (in/out switches)"}]

        # Drawbar switch fault (both 0)
        f.answers.update(_classic_inputs({1014: 0, 1015: 0}))
        assert d.read_alarms() == [{"code": "#1014/#1015", "text": "Draw bar fault (open/closed switches)"}]

        # Non-input alarm (e.g. servo fault): fallback label
        f.answers.update(_classic_inputs())
        assert d.read_alarms() == [{"code": "ALARM", "text": "Alarm (no text available)"}]

        # Cleared back to IDLE
        f.answers["Q500"] = "PROGRAM, O01234, IDLE, PARTS, 380"
        assert d.read().exec_state == ExecState.IDLE
        assert d.read_alarms() == []
        d.close()
    finally:
        f.close()


def test_alarm_baseline_upgrades_on_running():
    """Startup in IDLE with door open (#1008=0), then RUNNING with door closed (#1008=1) upgrades baseline."""
    f = FakeHaas({**BASE, **_classic_inputs({1008: 0})}, classic=True)
    try:
        d = drv(f.port, alarm_inputs="classic_mill")
        d.connect()
        assert d.read().exec_state == ExecState.IDLE
        assert d.read_alarms() == []
        assert d._baseline[1008] == 0

        f.answers["Q500"] = "STATUS, BUSY"
        f.answers["Q600 1008"] = "MACRO, 1008, 1.000000"
        assert d.read().exec_state == ExecState.RUNNING
        assert d.read_alarms() == []
        assert d._baseline[1008] == 1

        f.answers["Q500"] = "PROGRAM, O01234, ALARM ON, PARTS, 380"
        f.answers["Q600 1008"] = "MACRO, 1008, 0.000000"
        assert d.read().exec_state == ExecState.ALARM
        assert d.read_alarms() == [{"code": "#1008", "text": "Door open / safety interlock"}]
        d.close()
    finally:
        f.close()


def test_non_complementary_pair_does_not_false_trigger():
    """If #1000=0 and #1001=0 at healthy idle, do not falsely infer a TC fault during an unrelated alarm."""
    f = FakeHaas({**BASE, **_classic_inputs({1000: 0, 1001: 0})}, classic=True)
    try:
        d = drv(f.port, alarm_inputs="classic_mill")
        d.connect()
        assert d.read().exec_state == ExecState.IDLE
        assert d.read_alarms() == []

        f.answers["Q500"] = "PROGRAM, O01234, ALARM ON, PARTS, 380"
        assert d.read().exec_state == ExecState.ALARM
        assert d.read_alarms() == [{"code": "ALARM", "text": "Alarm (no text available)"}]
        d.close()
    finally:
        f.close()


def test_custom_alarm_inputs_config():
    """Explicit [[machine.alarm_inputs]] works immediately on ALARM ON without querying default inputs."""
    answers = {
        **BASE,
        "Q500": "PROGRAM, O01234, ALARM ON, PARTS, 380",
        "Q600 3023": "MACRO, 3023, 0.0",
        "Q600 3024": "MACRO, 3024, 30.0",
        "Q600 4115": "MACRO, 4115, 1234.0",
        "Q600 1020": "MACRO, 1020, 0.0",
        "Q600 1021": "MACRO, 1021, 1.0",
        "Q600 1032": "MACRO, 1032, 1.0",
        "Q600 1033": "MACRO, 1033, 1.0",
    }
    f = FakeHaas(answers, classic=True)
    try:
        d = drv(f.port, alarm_inputs=[
            {"var": 1020, "normal": 1, "code": "CUSTOM-E", "text": "Custom E-stop"},
            {"var": 1021, "fault": 1, "text": "Coolant fault"},
            {"vars": [1032, 1033], "text": "Fixture clamp fault"},
        ])
        d.connect()
        assert d.read().exec_state == ExecState.ALARM
        f.asked.clear()
        assert d.read_alarms() == [
            {"code": "CUSTOM-E", "text": "Custom E-stop"},
            {"code": "#1021", "text": "Coolant fault"},
            {"code": "#1032/#1033", "text": "Fixture clamp fault"},
        ]
        q600s = [c for c in f.asked if c.startswith("Q600")]
        assert q600s == ["Q600 1020", "Q600 1021", "Q600 1032", "Q600 1033"]
        d.close()
    finally:
        f.close()


def test_alarm_inputs_disabled():
    f = FakeHaas({**BASE, **_classic_inputs()}, classic=True)
    try:
        d = drv(f.port, alarm_inputs=False)
        d.connect()
        f.asked.clear()
        assert d.read().exec_state == ExecState.IDLE
        assert d.read_alarms() is None
        f.answers["Q500"] = "PROGRAM, O01234, ALARM ON, PARTS, 380"
        assert d.read().exec_state == ExecState.ALARM
        assert d.read_alarms() is None
        assert not any("Q600 10" in c for c in f.asked)
        d.close()
    finally:
        f.close()


def test_alarm_macro_staging_variable():
    answers = {
        **BASE,
        "Q500": "PROGRAM, O01234, ALARM ON, PARTS, 380",
        "Q600 3023": "MACRO, 3023, 0.0",
        "Q600 3024": "MACRO, 3024, 30.0",
        "Q600 4115": "MACRO, 4115, 1234.0",
        "Q600 520": "MACRO, 520, 1015.000000",
    }
    f = FakeHaas(answers, classic=True)
    try:
        d = drv(f.port, alarm_inputs=False, alarm_macro=520,
                alarm_macro_texts={"1015": "Spindle load limit exceeded"})
        d.connect()
        assert d.read().exec_state == ExecState.ALARM
        assert d.read_alarms() == [{"code": "1015", "text": "Spindle load limit exceeded"}]

        f.answers["Q600 520"] = "MACRO, 520, 1099.000000"
        assert d.read_alarms() == [{"code": "1099", "text": "Programmed macro alarm (#520)"}]

        f.answers["Q600 520"] = "MACRO, 520, 0.000000"
        assert d.read_alarms() == [{"code": "ALARM", "text": "Alarm (no text available)"}]
        d.close()
    finally:
        f.close()


def test_q600_unsupported_alarm_fallback():
    """Control rejecting Q600 returns [] when healthy and None (no alarm text) on ALARM ON without retrying Q600."""
    f = FakeHaas(BASE, classic=True)
    try:
        d = drv(f.port, alarm_inputs="classic_mill")
        d.connect()
        assert d.read().exec_state == ExecState.IDLE
        assert d.q600 is False
        f.asked.clear()
        assert d.read_alarms() == []
        f.answers["Q500"] = "PROGRAM, O01234, ALARM ON, PARTS, 380"
        assert d.read().exec_state == ExecState.ALARM
        assert d.read_alarms() is None                  # nothing readable: as without the feature
        assert not any("Q600" in c for c in f.asked)
        d.close()
    finally:
        f.close()


def test_probe_prints_discrete_inputs(monkeypatch):
    import urllib.request
    import machine_monitor.drivers.haas_mdc as mdc
    monkeypatch.setattr(mdc.time, "sleep", lambda s: None)

    def no_mtc(*a, **kw):
        raise OSError("refused")
    monkeypatch.setattr(urllib.request, "urlopen", no_mtc)

    answers = {**BASE, **_classic_inputs(), "Q600 520": "MACRO, 520, 0.000000"}
    f = FakeHaas(answers, classic=True)
    try:
        d = drv(f.port, alarm_macro=520)
        lines = []
        d.probe(lines)
        text = "\n".join(lines)
        assert "discrete inputs (#1000-#1031" in text
        assert "#1007 (IN  7) = 1  [Emergency stop]" in text
        assert "#1008 (IN  8) = 1  [Door open / safety interlock]" in text
        assert "#1011 (IN 11) = 0  [Low air pressure]" in text
        assert "alarm_macro #520: 0.0" in text
    finally:
        f.close()


def test_collector_tracks_haas_inferred_alarms(tmp_path):
    from machine_monitor.collector import MachineWorker
    from machine_monitor.store import Store
    answers = {**BASE, **_classic_inputs()}
    f = FakeHaas(answers, classic=True)
    st = Store(str(tmp_path / "t.db"))
    try:
        w = MachineWorker({"id": "h1", "control": "haas", "name": "Mini Mill",
                           "host": "127.0.0.1", "port": f.port, "timeout_s": 2, "alarm_inputs": "classic_mill"}, {}, st)
        w.driver.connect()
        w.connected = True
        s = w.driver.read()
        w.handle(s)
        w.poll_alarms(100.0)
        assert st.alarms("h1", 0, 1e12)["active"] == []
        assert st.alarms("h1", 0, 1e12)["supported"] is True

        f.answers["Q500"] = "PROGRAM, O01234, ALARM ON, PARTS, 380"
        f.answers["Q600 1011"] = "MACRO, 1011, 1.000000"
        w.driver.read()
        w.poll_alarms(110.0)
        r = st.alarms("h1", 0, 1e12)
        assert len(r["active"]) == 1
        assert (r["active"][0]["code"], r["active"][0]["text"]) == ("#1011", "Low air pressure")

        f.answers["Q500"] = "PROGRAM, O01234, IDLE, PARTS, 380"
        f.answers["Q600 1011"] = "MACRO, 1011, 0.000000"
        w.driver.read()
        w.poll_alarms(140.0)
        r = st.alarms("h1", 0, 1e12)
        assert r["active"] == []
        assert r["summary"][0]["count"] == 1
        assert r["summary"][0]["total_s"] == pytest.approx(30.0)
        w.driver.close()
    finally:
        st.db.close()
        f.close()


def test_alarm_inputs_off_by_default():
    """Without alarm_inputs no input is guessed: the inputs differ per Haas model and an NGC doesn't answer them."""
    f = FakeHaas({**BASE, **_classic_inputs()}, classic=True)
    try:
        d = drv(f.port)
        d.connect()
        assert d.read().exec_state == ExecState.IDLE
        f.answers["Q500"] = "PROGRAM, O01234, ALARM ON, PARTS, 380"
        f.answers["Q600 1007"] = "MACRO, 1007, 0.000000"
        assert d.read().exec_state == ExecState.ALARM
        f.asked.clear()
        assert d.read_alarms() is None
        assert not any(c.endswith("Q600 1007") for c in f.asked)
        d.close()
    finally:
        f.close()
