"""Haas Machine Data Collection (MDC): Q-commands over TCP (read-only, standard library only).

Haas Next Generation Control (NGC, 2017+): Setting 143 "Machine Data Collect" = a TCP port (Haas uses 5051 in
its own instructions; don't use 8082 or 9090-9999, the control uses those). The monitor connects to that port
and asks one question at a time:

    ?Q500  -> PROGRAM, O01234, IDLE, PARTS, 380     (program, status, M30 part counter)
              STATUS BUSY                           (while a program runs: no program, no parts. NGC sends it
                                                     as one field, without a comma; "STATUS, BUSY" also read)
              status words: IDLE, BUSY, FEED HOLD, DOOR HOLD, SINGLE BLOCK STOP, ALARM ON
    ?Q402  -> M30 #1, 380                           (M30 part counter #1 - also while a program runs)
    ?Q101  -> SOFTWARE VERSION, 100.22.000.1021     (NGC versions start with "100."; Classic mills M1.xx-M18.xx,
                                                     lathes L2.xx-L11.xx - Haas reference document RD0063)
    ?Q104  -> MODE, MEM                             (MEM, MDI, MDI_JOG / MEM_JOG = handle jog, ZERO, STARTUP_MODE
                                                     = power-up homing, ...)
    ?Q201  -> USING TOOL, 4
    ?Q600 n -> MACRO, 24.323                        (macro / system variable n; classic: MACRO, n, 24.323;
                                                     "MACRO, ?, ..." if not readable)
Commands end with a newline (NGC: "?Q500\n"); the classic control gets CR LF.
An unknown command is answered with "?, ?Q105". Answers start with ">" and end with CR LF; the classic control
wraps them in STX (0x02) ... ETB (0x17). Nothing is ever written: no E-commands (those write macro variables).

Classic Haas control (before NGC): Setting 143 is ON/OFF and the data come out of the RS-232 port; a serial to
Ethernet converter (e.g. Moxa NPort, raw TCP server mode) makes it reachable for this driver the same way. The
classic control expects the commands without "?" - the driver finds that out by itself.

Verified on a VF-3SS, NGC 100.22 (2026-12-10, docs/HAAS_TEST_PLAN.md):
- Mapping: BUSY -> RUNNING, IDLE -> IDLE, ALARM ON -> ALARM, FEED HOLD / DOOR HOLD / SINGLE BLOCK STOP ->
  PAUSED (also other words with ALARM / HOLD / STOP), anything else -> IDLE (raw status kept in extra).
  Mode MEM / DNC -> AUTO, MDI -> MDI, MDI_JOG / MEM_JOG (handle jog) and the rest -> MANUAL. Power-up homing is
  BUSY in STARTUP_MODE: SETUP, no part.
- M00, M01 and #3006 stops are not in Q500 (it stays BUSY), but the present part timer (macro #3023, ms steps)
  stops counting: BUSY with #3023 unchanged for STOP_AFTER_S -> PAUSED.
- The M30 counter #1 (Q402, else PARTS from Q500) is the completion signal: it ticks at M30, so a RESET
  without a tick is an aborted cycle.
- Program: Q500 names the selected program only when its file name is an O number (O01234.nc), and nothing
  while BUSY; macro #4115 (last O number) is the program running right now, sub-programs included. On Classic
  Haas controls running a program from USB/FNC, Q500 keeps reporting the program selected in internal memory
  while #4115 reports the executing program: when #4115 disagrees with Q500 from the start of a run, main_program
  is dropped so the engine latches #4115 (and keeps dropping that stale Q500 name on idle/M30 until another
  program matches). Only on a Classic control (Q101 version not "100.", or 3-field Q600 answers): on an NGC a
  sub-program called in the first second would look the same, so the NGC keeps Q500 as the main program.
- A Reset pressed while Single Block is on leaves Q500 on SINGLE BLOCK STOP until the next Reset or start.
  Macro #3024 (last cycle time) changes at every program end (M30 and Reset): after such a change, SINGLE BLOCK
  STOP means idle until the part timer moves again.
- No native alarm number or text: no Q-command or macro variable holds the control's alarm code (the NGC's
  built-in MTConnect agent, protocol = "mtconnect", gives alarm texts - see haas_mtconnect.py). Optional, only
  when configured (alarm_inputs = "classic_mill" or an own list; Classic controls - an NGC doesn't answer
  #1000-#1063): on ALARM ON, alarm texts from discrete inputs compared against their healthy baseline
  (auto-captured while idle/running), and/or a user #3000 staging macro (alarm_macro); "Alarm (no text
  available)" when nothing matches. Off by default: Haas doesn't document the inputs per model.
- Only ONE client at a time: a second connection is accepted, but the two then get each other's answers.
- After a network drop the control can stop answering (still accepts the connection, never answers, not even
  Q100) until Setting 143 is set to 0 and back. Reset doesn't help. connect() says so.
- Never ask for #5031-#5036 or most of #6000-#6249: the control closes the connection.
"""
from __future__ import annotations

import re
import socket
import time

from ..model import ExecState, Mode, Sample
from .base import Driver, DriverError

DEFAULT_PORT = 5051
PROBE_QUERIES = ("Q100", "Q101", "Q102", "Q104", "Q200", "Q201", "Q300", "Q301", "Q303", "Q304", "Q402", "Q403",
                 "Q500", "Q600 3023", "Q600 3024", "Q600 4115")
PART_TIMER, LAST_CYCLE, LAST_O = 3023, 3024, 4115      # macro variables read every poll (NGC)
STOP_AFTER_S = 2.0          # BUSY with the part timer standing still this long = stopped at M00/M01/#3006

# Common Haas Classic Mill / Mini Mill discrete input fault signals (#1000-#1063 = Diagnostics INPUTS 1-2).
# Polarity varies by machine/wiring (often normally-closed), so the driver compares against the healthy baseline.
DEFAULT_ALARM_INPUTS = (
    (1007, "#1007", "Emergency stop"),
    (1008, "#1008", "Door open / safety interlock"),
    (1010, "#1010", "Over voltage / power supply fault"),
    (1011, "#1011", "Low air pressure"),
    (1012, "#1012", "Low lube pressure"),
    (1013, "#1013", "Regen overheat"),
    (1028, "#1028", "Ground fault"),
    (1031, "#1031", "Conveyor overcurrent"),
)
# Complementary switch pairs: fault when both switches read the same state (e.g. both 0 = stuck mid-stroke).
DEFAULT_ALARM_PAIRS = (
    (1000, 1001, "#1000/#1001", "Tool changer fault (in/out switches)"),
    (1014, 1015, "#1014/#1015", "Draw bar fault (open/closed switches)"),
)
PROBE_INPUT_RANGE = range(1000, 1032)                  # Diagnostics INPUTS 1 page (#1000-#1031)
PROBE_INPUT_HINTS = {
    1000: "Tool changer in",
    1001: "Tool changer out",
    1014: "Draw bar open",
    1015: "Draw bar closed",
    **{var: text for var, _code, text in DEFAULT_ALARM_INPUTS},
}


class QUnknown(DriverError):
    """The control answered "?, ?Qnnn": it doesn't know this command (or wants it without "?")."""


def parse_answer(line: bytes) -> list[str] | None:
    """One answer line -> its comma-separated fields, or None for an empty line / a bare prompt."""
    s = line.replace(b"\x02", b"").replace(b"\x17", b"").decode("latin-1", "replace").strip()
    s = s.lstrip(">").strip()
    if not s:
        return None
    return [f.strip() for f in s.split(",")]


def map_status(status: str | None) -> ExecState:
    st = (status or "").upper()
    if not st:
        return ExecState.IDLE
    if "ALARM" in st:
        return ExecState.ALARM
    if "BUSY" in st or "RUN" in st or "CYCLE" in st:
        return ExecState.RUNNING
    if "HOLD" in st or "STOP" in st:
        return ExecState.PAUSED
    return ExecState.IDLE


def map_mode(mode: str | None) -> Mode:
    m = (mode or "").upper().strip("() ")
    if not m:
        return Mode.UNKNOWN
    if "JOG" in m:                     # NGC: MDI_JOG / MEM_JOG = handle jog from MDI / MEM - not MDI, not AUTO
        return Mode.MANUAL
    if m.startswith("MEM") or m.startswith("DNC") or m.startswith("AUTO"):
        return Mode.AUTO
    if m.startswith("MDI"):
        return Mode.MDI
    return Mode.MANUAL


def parse_q600(fields: list[str], var: int) -> float | None:
    """Parse a Q600 <var> answer.
    NGC: 'MACRO, 24.323' (2 fields) or 'MACRO, ?, Q6004115' (unreadable).
    Classic Haas: 'MACRO, 3023, 24.323' (3 fields: variable number echoed in field 1; older builds: 'ACRO')."""
    if len(fields) < 2 or "ACRO" not in fields[0].upper():
        return None
    if len(fields) >= 3:
        if fields[1].lstrip("#") != str(var):
            return None
        raw = fields[2]
    else:
        raw = fields[1]
    try:
        return float(raw)
    except ValueError:
        return None


def _to_bit(val: float | None) -> int | None:
    """Return 0 or 1 when val represents a discrete binary input, else None."""
    if val is None:
        return None
    if abs(val) < 1e-6:
        return 0
    if abs(val - 1.0) < 1e-6:
        return 1
    return None


def _is_forbidden_macro(var: int) -> bool:
    """Variables verified on an NGC to make the control close the Setting 143 TCP connection."""
    return 5031 <= var <= 5036 or 6000 <= var <= 6249


def _load_alarm_config(cfg: dict) -> tuple[list[dict], list[dict], int | None, dict[str, str], bool]:
    """Parse alarm_inputs, alarm_macro and alarm_macro_texts from a machine config dict."""
    alarm_macro = None
    raw_macro = cfg.get("alarm_macro")
    if raw_macro not in (None, False, "", 0):
        try:
            mv = int(raw_macro)
            if mv > 0 and not _is_forbidden_macro(mv):
                alarm_macro = mv
        except (TypeError, ValueError):
            pass

    raw_texts = cfg.get("alarm_macro_texts")
    alarm_macro_texts = {str(k): str(v) for k, v in raw_texts.items()} if isinstance(raw_texts, dict) else {}

    singles: list[dict] = []
    pairs: list[dict] = []
    raw_inputs = cfg.get("alarm_inputs")
    if raw_inputs is True or (isinstance(raw_inputs, str) and raw_inputs.strip().lower() == "classic_mill"):
        # the built-in Classic mill mapping - opt-in: the inputs differ per model (mill / lathe, Classic / NGC)
        raw_inputs = None
        inputs_enabled = True
        singles = [{"var": var, "code": code, "text": text, "normal": None}
                   for var, code, text in DEFAULT_ALARM_INPUTS]
        pairs = [{"vars": (v0, v1), "code": code, "text": text, "explicit": False}
                 for v0, v1, code, text in DEFAULT_ALARM_PAIRS]
    elif isinstance(raw_inputs, list):
        inputs_enabled = True
        for item in raw_inputs:
            if not isinstance(item, dict):
                continue
            if "vars" in item:
                vs = item["vars"]
                if not isinstance(vs, (list, tuple)) or len(vs) != 2:
                    continue
                try:
                    v0, v1 = int(vs[0]), int(vs[1])
                except (TypeError, ValueError):
                    continue
                pairs.append({
                    "vars": (v0, v1),
                    "code": str(item.get("code") or f"#{v0}/#{v1}"),
                    "text": str(item.get("text") or f"Input #{v0}/#{v1} fault"),
                    "explicit": True,
                })
            elif "var" in item:
                try:
                    var = int(item["var"])
                except (TypeError, ValueError):
                    continue
                if item.get("normal") is not None:
                    normal = int(item["normal"])
                elif item.get("fault") is not None:
                    normal = 1 - int(item["fault"])
                else:
                    normal = None
                singles.append({
                    "var": var,
                    "code": str(item.get("code") or f"#{var}"),
                    "text": str(item.get("text") or f"Input #{var} fault"),
                    "normal": normal,
                })
    else:
        # not configured (or false): no alarm texts from inputs. Haas doesn't document the inputs per model and
        # they differ (a lathe's "low lube" is the hydraulic unit; an NGC doesn't answer #1000-#1063 at all)
        inputs_enabled = False

    enabled = inputs_enabled or (alarm_macro is not None)
    return singles, pairs, alarm_macro, alarm_macro_texts, enabled


def is_classic_version(version: str | None) -> bool | None:
    """Q101 software version -> True for a Classic control, False for an NGC, None when unknown.
    Haas RD0063: NGC versions start with '100.'; Classic mills M1.xx-M18.xx, lathes L2.xx-L11.xx."""
    v = (version or "").strip()
    if not v:
        return None
    if v.startswith("100."):
        return False
    if v[:1].upper() in ("M", "L") and v[1:2].isdigit():
        return True
    return None


def _o_number(name: str | None) -> int | None:
    """'O002020' / 'O02020' / '2020' -> 2020; None when not an O-number."""
    m = re.fullmatch(r"[Oo]?0*(\d+)", (name or "").strip())
    return int(m.group(1)) if m else None


def parse_q500(fields: list[str]) -> dict:
    """PROGRAM, O01234, IDLE, PARTS, 380  |  STATUS BUSY  |  STATUS, BUSY  ->  {program, status, parts}
    (missing = not in it)."""
    out = {}
    up = [f.upper() for f in fields]
    if up and up[0].startswith("STATUS"):
        # NGC: "STATUS BUSY" (one field); the Haas manual and other controls: "STATUS, BUSY"
        rest = fields[0][len("STATUS"):].strip()
        out["status"] = rest or (fields[1] if len(fields) > 1 else "")
        return out
    if up and up[0] == "PROGRAM" and len(fields) >= 3:
        out["program"] = fields[1]
        out["status"] = fields[2]
    if "PARTS" in up:
        i = up.index("PARTS")
        if i + 1 < len(fields):
            try:
                out["parts"] = int(float(fields[i + 1]))
            except ValueError:
                pass
    return out


class HaasMdcDriver(Driver):
    control = "haas"
    completion_counter = True          # the M30 counter decides completed vs aborted from the first cycle on

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self.sock = None
        self.buf = b""
        self.prefix = cfg.get("q_prefix")          # "?" on NGC, "" on the classic control; None = find out
        self.last = {"program": None, "parts": None, "mode": None, "tool": None}
        self.q402 = None                           # None = not tried yet, False = this control doesn't know Q402
        self.q600 = None                           # None = not tried yet, False = this control doesn't know Q600
        self._timer = None                         # (part timer #3023, when it last changed) while BUSY
        self._timer_works = False                  # True once #3023 has been seen advancing
        self._last_cycle = None                    # macro #3024 at the previous poll
        self._ended_at = None                      # part timer value when a program end (M30/Reset) was seen
        (self._alarm_singles, self._alarm_pairs, self._alarm_macro,
         self._alarm_macro_texts, self._alarm_enabled) = _load_alarm_config(cfg)
        self._last_exec: ExecState | None = None
        self._in_alarm = False
        self._baseline: dict[int, int] = {}
        self._baseline_done = False
        self._baseline_confirmed = False
        self._run_prog_ok = None                   # True once #4115 matches Q500 during the current run
        self._fnc_prog = None                      # stale Q500 internal-memory name seen during USB/FNC run
        self.version = None                        # Q101 software version, read once per connection
        self.classic = None                        # True = Classic control, False = NGC, None = not known yet

    # ---- connection --------------------------------------------------------------------------------------
    def _port(self):
        return int(self.cfg.get("port") or DEFAULT_PORT)

    def connect(self) -> None:
        self.close()
        host, port = self.cfg["host"], self._port()
        try:
            self.sock = socket.create_connection((host, port), timeout=self.cfg.get("timeout_s", 4))
        except ConnectionRefusedError as e:
            raise DriverError(f"Haas MDC: {host} refuses port {port} - is Setting 143 set to {port}? ({e})") from e
        except OSError as e:
            raise DriverError(f"Haas MDC not reachable at {host}:{port} - network down or machine off? "
                              f"(Setting 143 must be {port}) ({e})") from e
        self.buf = b""
        self._timer = self._last_cycle = self._ended_at = None
        self._last_exec = None
        self._in_alarm = False
        self._timer_works = False
        self._run_prog_ok = None
        self._fnc_prog = None
        prefixes = [self.prefix] if self.prefix is not None else ["?", ""]
        unknown = 0
        for p in prefixes:
            self.prefix = p
            try:
                self.ask("Q100")
                self._read_version()
                return
            except QUnknown:
                unknown += 1
                continue
            except DriverError:
                if p == prefixes[-1]:
                    break
        if unknown == len(prefixes):
            raise DriverError("Haas MDC: the control does not know Q100 (with or without '?')")
        # verified on a NGC (2026-12-10): after a network drop the control kept accepting connections on the
        # Setting 143 port but never answered again - until Setting 143 was set to 0 and back
        raise DriverError(f"Haas MDC: the control accepts port {port} but does not answer - Setting 143 can hang "
                          f"after a network drop: set Setting 143 to 0 and back to {port}. Also check that no other "
                          f"program is connected to it (only one at a time).")

    def _read_version(self) -> None:
        """Q101 once per connection: tells a Classic control from an NGC (only Classic gets the USB/FNC handling)."""
        try:
            a = self.ask("Q101")
        except QUnknown:
            return
        except DriverError:
            return
        if len(a) >= 2 and "VERSION" in a[0].upper():
            self.version = a[1].strip()
            c = is_classic_version(self.version)
            if c is not None:
                self.classic = c

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def _readline(self, deadline):
        while b"\n" not in self.buf and b"\x17" not in self.buf:
            left = deadline - time.time()
            if left <= 0:
                raise DriverError("Haas MDC: no answer (timeout)")
            self.sock.settimeout(left)
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout as e:
                raise DriverError("Haas MDC: no answer (timeout)") from e
            except OSError as e:
                raise DriverError(f"Haas MDC: connection lost: {e}") from e
            if not chunk:
                raise DriverError("Haas MDC: the control closed the connection")
            self.buf += chunk
        cut = min(i for i in (self.buf.find(b"\n"), self.buf.find(b"\x17")) if i >= 0)
        line, self.buf = self.buf[:cut], self.buf[cut + 1:]
        return line

    def ask(self, q: str) -> list[str]:
        """Send one Q-command, return the answer's fields (the first is the answer's name, e.g. 'MODE')."""
        if self.sock is None:
            raise DriverError("not connected")
        # anything still waiting (a late answer to an earlier question) would put us one answer behind
        try:
            self.sock.settimeout(0)
            while True:
                stale = self.sock.recv(4096)
                if not stale:
                    raise DriverError("Haas MDC: the control closed the connection")
        except (BlockingIOError, socket.timeout):
            pass
        except OSError as e:
            raise DriverError(f"Haas MDC: connection lost: {e}") from e
        self.buf = b""
        try:
            eol = "\n" if self.prefix else "\r\n"          # NGC: a newline (Haas manual); classic: CR LF
            self.sock.sendall(f"{self.prefix}{q}{eol}".encode("ascii"))
        except OSError as e:
            raise DriverError(f"Haas MDC: send failed: {e}") from e
        deadline = time.time() + self.cfg.get("timeout_s", 4)
        while True:
            f = parse_answer(self._readline(deadline))
            if f is None:
                continue
            if f[0] == "?":
                raise QUnknown(f"Haas MDC: unknown command {q} ({', '.join(f)})")
            return f

    # ---- reading -----------------------------------------------------------------------------------------
    def read(self) -> Sample:
        q500 = parse_q500(self.ask("Q500"))
        status = q500.get("status")
        if "program" in q500:                      # "STATUS, BUSY" carries neither: keep the last known value
            self.last["program"] = q500["program"]
        if "parts" in q500 and not self.q402:
            self.last["parts"] = q500["parts"]
        if self.q402 is not False:                 # M30 counter #1: Q500 has no parts while a program runs
            try:
                c = self.ask("Q402")
                self.last["parts"] = int(float(c[1]))
                self.q402 = True
            except QUnknown:
                self.q402 = False
            except (IndexError, ValueError):
                pass
        try:
            m = self.ask("Q104")
            if m and m[0].upper() == "MODE" and len(m) > 1:
                self.last["mode"] = m[1]
        except QUnknown:
            pass
        if self.cfg.get("read_tool", True):
            try:
                t = self.ask("Q201")
                if t and "TOOL" in t[0].upper() and len(t) > 1:
                    self.last["tool"] = t[1] if t[1] not in ("", "0") else None
            except QUnknown:
                pass
        macros = self._read_macros()
        now = time.time()
        mode = map_mode(self.last["mode"])
        exec_state = map_status(status)
        extra = {"status": status, "mode": self.last["mode"]}
        st = (status or "").upper()
        t = macros.get(PART_TIMER)

        # M00 / M01 / #3006: Q500 stays BUSY, but the part timer stops counting
        if exec_state == ExecState.RUNNING and t is not None:
            if self._timer is None:
                self._timer = (t, now)
            elif t != self._timer[0]:
                self._timer = (t, now)
                self._timer_works = True
            elif (self._timer_works or t > 0) and now - self._timer[1] >= STOP_AFTER_S:
                exec_state = ExecState.PAUSED
                extra["stop"] = "program stop (M00 / M01)"
        else:
            self._timer = None

        # a program end (M30 or Reset) moves the last cycle time; a Reset with Single Block on leaves Q500 on
        # SINGLE BLOCK STOP although nothing runs any more: idle until the part timer moves again
        lc = macros.get(LAST_CYCLE)
        if lc is not None:
            if self._last_cycle is not None and lc != self._last_cycle:
                self._ended_at = t
            self._last_cycle = lc
        if self._ended_at is not None and (t != self._ended_at or "SINGLE BLOCK" not in st):
            self._ended_at = None
        if self._ended_at is not None:
            exec_state = ExecState.IDLE
            extra["stop"] = "program ended (single block stop left over)"

        prog = self.last["program"] or None
        if prog and prog.upper() == "MDI":
            prog = None
        cur = prog
        o = macros.get(LAST_O)
        if exec_state in (ExecState.RUNNING, ExecState.PAUSED) and mode != Mode.MDI:
            if o and int(o) > 0:
                n = int(o)
                if prog and _o_number(prog) == n:
                    self._run_prog_ok = True
                    self._fnc_prog = None
                    cur = prog
                elif self._run_prog_ok or self.classic is not True:
                    cur = f"O{n:05d}"                 # sub-program called from the main program (and always on an
                                                      # NGC: Q500 stays the main program there)
                else:
                    # #4115 does not match Q500's internal-memory program (e.g. running from USB / FNC):
                    # drop main_program so CycleEngine latches the actual executing program from #4115.
                    self._fnc_prog = prog
                    prog = None
                    cur = f"O{n:05d}"
                    extra["fnc"] = True
        else:
            self._run_prog_ok = None
            if prog and self._fnc_prog and prog == self._fnc_prog:
                # Keep suppressing the stale internal-memory Q500 name after an FNC run (especially on
                # the M30 -> IDLE poll, before CycleEngine closes the latched FNC cycle).
                prog = None
                cur = None
            elif prog and self._fnc_prog and prog != self._fnc_prog:
                self._fnc_prog = None
        self._last_exec = exec_state
        self._in_alarm = exec_state == ExecState.ALARM
        return Sample(ts=now, online=True, exec_state=exec_state, mode=mode,
                      alarm=exec_state == ExecState.ALARM, main_program=prog, current_program=cur,
                      part_count=self.last["parts"], tool=self.last["tool"], extra=extra,
                      m_stop="M00 / M01" if extra.get("stop") else None)

    def _read_macro(self, var: int) -> float | None:
        if self.q600 is False or _is_forbidden_macro(var):
            return None
        try:
            a = self.ask(f"Q600 {var}")
        except QUnknown:
            self.q600 = False
            return None
        self.q600 = True
        if self.classic is None and len(a) >= 3 and a[1].lstrip("#") == str(var):
            self.classic = True                    # only a Classic control echoes the variable number
        return parse_q600(a, var)

    def _read_macros(self) -> dict:
        """Macro variables #3023 (present part timer), #3024 (last cycle time), #4115 (last O number) -> floats;
        left out when the control doesn't have them (classic control, older software)."""
        out = {}
        if self.q600 is False:
            return out
        for v in (PART_TIMER, LAST_CYCLE, LAST_O):
            val = self._read_macro(v)
            if self.q600 is False:
                return out
            if val is not None:
                out[v] = val
        return out

    def _capture_baseline(self, upgrade: bool = False) -> None:
        if self.q600 is False or not (self._alarm_singles or self._alarm_pairs):
            return
        single_vars = [e["var"] for e in self._alarm_singles if e["normal"] is None]
        pair_entries = [e for e in self._alarm_pairs if not e["explicit"]]
        need: list[int] = []
        seen: set[int] = set()
        for v in single_vars:
            if v not in seen:
                need.append(v)
                seen.add(v)
        for e in pair_entries:
            for v in e["vars"]:
                if v not in seen:
                    need.append(v)
                    seen.add(v)
        if not need:
            return
        vals: dict[int, int | None] = {}
        for v in need:
            vals[v] = _to_bit(self._read_macro(v))
            if self.q600 is False:
                return
        single_set = set(single_vars)
        for v in single_set:
            bit = vals.get(v)
            if bit is not None:
                self._baseline[v] = bit
        for e in pair_entries:
            v0, v1 = e["vars"]
            b0, b1 = vals.get(v0), vals.get(v1)
            if b0 is not None and b1 is not None:
                if not upgrade or b0 != b1:
                    self._baseline[v0] = b0
                    self._baseline[v1] = b1

    def read_alarms(self) -> list[dict] | None:
        """Infer active hardware alarms on ALARM ON from discrete inputs (#1000-#1063) and optional alarm_macro.
        Display only: never changes states or cycles."""
        if not self._alarm_enabled:
            return None
        if self.sock is None or self._last_exec is None:
            return None
        if not self._in_alarm:
            if not self._baseline_done and self._last_exec in (ExecState.IDLE, ExecState.RUNNING):
                self._capture_baseline(upgrade=False)
                self._baseline_done = True
                if self._last_exec == ExecState.RUNNING:
                    self._baseline_confirmed = True
            elif not self._baseline_confirmed and self._last_exec == ExecState.RUNNING:
                self._capture_baseline(upgrade=True)
                self._baseline_confirmed = True
            return []

        alarms: list[dict] = []
        if self._alarm_macro is not None and self.q600 is not False:
            val = self._read_macro(self._alarm_macro)
            if val is not None and val != 0:
                code_str = str(int(val)) if val == int(val) else f"{val:g}"
                text = self._alarm_macro_texts.get(code_str) or f"Programmed macro alarm (#{self._alarm_macro})"
                alarms.append({"code": code_str, "text": text})
        seen_bits: dict[int, int | None] = {}
        if self.q600 is not False:

            def read_bit(var: int) -> int | None:
                if var not in seen_bits:
                    seen_bits[var] = _to_bit(self._read_macro(var))
                return seen_bits[var]

            for entry in self._alarm_singles:
                if self.q600 is False:
                    break
                normal = entry["normal"] if entry["normal"] is not None else self._baseline.get(entry["var"])
                if normal is None:
                    continue
                bit = read_bit(entry["var"])
                if bit is not None and bit != normal:
                    alarms.append({"code": entry["code"], "text": entry["text"]})
            for entry in self._alarm_pairs:
                if self.q600 is False:
                    break
                v0, v1 = entry["vars"]
                if not entry["explicit"]:
                    if v0 not in self._baseline or v1 not in self._baseline or self._baseline[v0] == self._baseline[v1]:
                        continue
                b0 = read_bit(v0)
                if self.q600 is False:
                    break
                b1 = read_bit(v1)
                if b0 is not None and b1 is not None and b0 == b1:
                    alarms.append({"code": entry["code"], "text": entry["text"]})
        if not alarms:
            if self._alarm_macro is None and not any(b is not None for b in seen_bits.values()):
                return None                        # nothing readable (e.g. an NGC): behave as without this feature
            alarms.append({"code": "ALARM", "text": "Alarm (no text available)"})
        return alarms

    # ---- --probe -----------------------------------------------------------------------------------------
    def probe(self, out) -> None:
        host = self.cfg["host"]
        ports = [self.cfg.get("port")] if self.cfg.get("port") else [DEFAULT_PORT]
        out.append(f"Haas MDC (Setting 143) on {host}:{ports[0]} ...")
        try:
            self.connect()
        except DriverError as e:
            out.append(f"FAILED: {e}")
            out.append("   on the control: Settings > 143 Machine Data Collect = 5051 (NGC; classic: ON + serial)")
        else:
            out.append(f"CONNECT OK - commands {'with' if self.prefix else 'without'} '?'")
            kind = {True: "Classic", False: "NGC"}.get(self.classic, "not known yet")
            out.append(f"   software version (Q101): {self.version or '-'} -> {kind} control")
            for q in PROBE_QUERIES:
                try:
                    out.append(f"   {q}: {', '.join(self.ask(q))}")
                except DriverError as e:
                    out.append(f"   {q}: {e}")
            try:
                out.append("monitor reads: " + repr(self.read()))
            except DriverError as e:
                out.append(f"read failed: {e}")
            if self.q600 is not False:
                out.append("discrete inputs (#1000-#1031, Diagnostics INPUTS 1):")
                any_in = False
                for v in PROBE_INPUT_RANGE:
                    try:
                        a = self.ask(f"Q600 {v}")
                    except QUnknown:
                        if self.q600 is True:
                            continue
                        self.q600 = False
                        out.append("   Q600 not supported by this control")
                        break
                    except DriverError as e:
                        out.append(f"   #{v}: {e}")
                        break
                    self.q600 = True
                    bit = _to_bit(parse_q600(a, v))
                    if bit is not None:
                        any_in = True
                        hint = PROBE_INPUT_HINTS.get(v)
                        out.append(f"   #{v} (IN {v - 1000:2d}) = {bit}" + (f"  [{hint}]" if hint else ""))
                if self.q600 is not False and not any_in:
                    out.append("   (none readable)")
                if self._alarm_macro is not None and self.q600 is not False:
                    val = self._read_macro(self._alarm_macro)
                    out.append(f"   alarm_macro #{self._alarm_macro}: {val}")
            out.append("samples for 30 s (start/stop a program, feed hold, open the door to see the status words):")
            last = None
            for _ in range(15):
                try:
                    raw = ", ".join(self.ask("Q500"))
                    s = self.read()
                    al = self.read_alarms() if self._alarm_enabled else None
                    al_str = (", ".join(f"{a['code']} {a['text']}" for a in al)
                              if s.exec_state == ExecState.ALARM and al else "")
                    key = (raw, s.mode, s.tool, al_str)
                    if key != last:
                        suffix = f" alarms=[{al_str}]" if al_str else ""
                        out.append(f"  {time.strftime('%H:%M:%S')} Q500 = {raw} -> {s.exec_state.value} "
                                   f"{s.mode.value} tool={s.tool}{suffix}")
                        last = key
                except DriverError as e:
                    out.append(f"  read failed: {e}")
                    break
                time.sleep(2)
            self.close()
        # the NGC's own MTConnect agent: gives alarm texts too
        import urllib.request
        url = f"http://{host}:8082/current"
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                n = len(r.read())
            out.append(f"MTConnect agent answers at {url} ({n} bytes): also usable with control = \"mtconnect\", "
                       f"port = 8082 (gives alarm texts) - see README")
        except Exception as e:
            out.append(f"no MTConnect agent at {url}: {type(e).__name__}: {e}")
