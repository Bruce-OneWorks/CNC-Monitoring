"""Machine settings for the dashboard's Settings page: what can be edited, validation, saving to config.toml
(through config_edit, comments kept) and a connection test with unsaved values.

Only the settings listed in FIELDS are edited here. Anything else a machine has in config.toml (OPC UA node
overrides, cycle signals, transfer roots, ...) is left alone and listed as "also set in config.toml".
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import tomllib
from typing import Callable, Optional

from . import config_edit

log = logging.getLogger("settings")

CONTROLS = [
    ("fanuc", "FANUC (FOCAS2)", 8193),
    ("siemens", "SIEMENS SINUMERIK (OPC UA)", 4840),
    ("heidenhain", "HEIDENHAIN TNC (LSV2)", 19000),
    ("mtconnect", "MTConnect (agent or adapter)", 5000),
    ("dmgmdc", "DMG MORI MDC (OPC UA)", 4840),
    ("haas", "Haas", 5051),
    ("bambu", "Bambu Lab (local MQTT)", 8883),
]
TRANSFER_CONTROLS = ("fanuc", "siemens", "heidenhain")
REAL = [c[0] for c in CONTROLS]

# key, label, type, controls (None = all), default, help, extra
FIELDS = [
    {"key": "name", "label": "Name", "type": "text", "required": True},
    {"key": "host", "label": "IP address / host", "type": "text", "required": True, "controls": REAL,
     "help_for": {"mtconnect": "An IP address, or a full URL such as http://192.168.1.14:5000. "
                               "Haas NGC: its built-in agent is on port 8082.",
                  "haas": "The control's IP address. Classic control (Setting 143 only): the serial to Ethernet "
                          "converter's IP address.",
                  "bambu": "Printer IP address on your local network (shown on the printer's network / WLAN screen)."}},
    # "default" is what a machine without this key in config.toml has always been; "new_value" is only what the form
    # starts with for a new machine (and is then written), so machines that were already there don't change
    {"key": "protocol", "label": "Connection", "type": "select", "controls": ["haas"], "default": "mdc", "new_value": "mtconnect",
     "options": [["mtconnect", "MTConnect (NGC built-in agent) - port 8082"],
                 ["mdc", "Machine Data Collection (Setting 143) - port 5051"]],
     "help": "NGC: choose MTConnect (Settings > Network > MTConnect on) - state, part counter, program, tool and alarm "
             "texts, and it survives network drops.\n"
             "Classic control: choose Setting 143, only one program may connect to it at a time, and after a network drop "
             "it can stop answering until Setting 143 is set to 0 and back. Alarm texts only with 'Alarm texts from "
             "inputs' below, or alarm_macro in config.toml. Leave the port empty unless Setting 143 has another port."},
    {"key": "port", "label": "Port", "type": "int", "controls": REAL, "help": "Empty = the control's usual port",
     "help_for": {"haas": "Empty = 5051 (Setting 143) or 8082 (MTConnect), whichever connection is chosen"}},
    # alarm_inputs in config.toml: "classic_mill" (the driver's built-in list) or an own [[machine.alarm_inputs]] list;
    # an own list is never written from here ("custom" keeps it as it is)
    {"key": "alarm_inputs", "label": "Alarm texts from inputs", "type": "select", "controls": ["haas"], "default": "",
     "options": [["", "Off"], ["classic_mill", "Classic mill list (built in)"], ["custom", "Own list in config.toml"]],
     "help": "Classic control on Setting 143 only (an NGC doesn't answer these inputs; with MTConnect the alarm texts come "
             "from the control). Reads the discrete inputs on ALARM ON and names e.g. E-stop, door open, low air or low lube.\n"
             "Off unless you choose it: Haas doesn't document the inputs per model and they differ (on a lathe 'low lube' is "
             "the hydraulic unit). Check them first with --probe. An own list: [[machine.alarm_inputs]] in config.toml, "
             "see config.example.toml."},
    {"key": "enabled", "label": "Monitor this machine", "type": "bool", "default": True},
    {"key": "channel", "label": "NC channel", "type": "int", "controls": ["dmgmdc"], "default": 1,
     "help": "Which NC channel to read (default 1). Only for multi-channel machines."},
    {"key": "username", "label": "OPC UA user", "type": "text", "controls": ["siemens"]},
    {"key": "password", "label": "OPC UA password", "type": "password", "controls": ["siemens"]},
    {"key": "serial", "label": "Serial number", "type": "text", "required": True, "controls": ["bambu"],
     "help": "Printer serial number (touchscreen: Settings > Device)"},
    {"key": "access_code", "label": "LAN access code", "type": "password", "controls": ["bambu"],
     "help": "8-character LAN Access Code on the printer's touchscreen (X1/H2: Settings > LAN Mode (or Network), P1: Settings > WLAN, A1: Settings > LAN Only Mode - open it to read the code, LAN Only can stay off)"},
    {"key": "prepare_stages", "label": "Track pre-print stages as Warm-up", "type": "bool", "controls": ["bambu"], "default": True,
     "help": "Count heating, homing, bed leveling and calibration before layer 1 as Warm-up (excluded from print cycle time)"},
    {"key": "security", "label": "Encryption", "type": "select", "controls": ["siemens"], "default": "",
     "options": [["", "None"], ["Basic256Sha256,SignAndEncrypt", "Basic256Sha256, sign + encrypt"]],
     "help": "With encryption, trust the monitor's certificate once on the control"},
    {"key": "alarm_source", "label": "Alarm source", "type": "select", "controls": ["siemens"], "default": "",
     "options": [["", "Server object (standard OPC UA)"], ["sinumerik", "Sinumerik object (SINUMERIK alarm events)"]],
     "help": "Check which one works with tools\\probe_alarms_pi.bat"},
    {"key": "part_count_macro", "label": "Part counter macro", "type": "int", "controls": ["fanuc"], "default": 3901,
     "help": "0 = don't read the part counter"},
    {"key": "memory_card", "label": "Memory card", "type": "select", "controls": ["fanuc"], "default": "",
     "options": [["", "Normal (or none)"], ["dnc", "DNC card shown as CF_TEXT (e.g. 0i-D)"]]},
    {"key": "tool_life_margin", "label": "Tool life margin (%)", "type": "int",
     "controls": ["fanuc", "siemens", "heidenhain", "mtconnect"], "default": 0,
     "help": "Plan a run: extra on top of a tool's usual time per part, for tool life counted in minutes (e.g. 5 = "
             "5% more). Part-count tool life never gets a margin: one part is exactly one count."},
    {"key": "m00_waiting", "label": "M00/M01 stop = waiting for operator", "type": "bool",
     "controls": ["fanuc", "mtconnect", "haas"], "default": False,
     "help": "Off: a stop at M00/M01 shows as Paused. On: as Waiting for operator, and the time counts as waiting, "
             "not as machining - for shops where an M00 means the operator has to do something. Feed hold stays "
             "Paused. SINUMERIK and HEIDENHAIN can't tell an M00 from an NC stop, so the option isn't offered there.",
     "help_for": {"fanuc": "Off: a stop at M00/M01 shows as Paused. On: as Waiting for operator, and the time counts "
                           "as waiting, not as machining. Feed hold stays Paused. Needs 'Show M00/M01 as paused' "
                           "(the PMC signals DM00/DM01)."}},
    {"key": "read_m00_signals", "label": "Show M00/M01 as paused", "type": "bool", "controls": ["fanuc"], "default": True},
    {"key": "read_sequence_number", "label": "Show the N-number", "type": "bool", "controls": ["fanuc"], "default": False},
    {"key": "o8_digit_program_numbers", "label": "8-digit O-numbers", "type": "bool", "controls": ["fanuc"], "default": False},
    {"key": "fwlib_path", "label": "FOCAS library file", "type": "text", "controls": ["fanuc"],
     "help": "Empty = found automatically (Raspberry Pi: included; Windows: FOCAS\\ folder)"},
    {"key": "tool_in_spindle", "label": "Tool in spindle (PLC address)", "type": "text", "controls": ["heidenhain"],
     "help": "Empty = found automatically by \"Copy from control\". E.g. D17032"},
    {"key": "plc_messages", "label": "Read PLC messages", "type": "bool", "controls": ["heidenhain"], "default": True},
    {"key": "read_tool", "label": "Read the tool in the spindle", "type": "bool",
     "controls": ["fanuc", "heidenhain", "siemens", "haas", "bambu"], "default": True,
     "help_for": {"heidenhain": "Off for a machine with an external tool manager (e.g. Soflex on a Hermle): reading "
                                "the tool table can disturb it. Off = no tool, names or tool life.",
                  "bambu": "Track the active AMS slot or external spool as the active tool."}},
    {"key": "device", "label": "Device name", "type": "text", "controls": ["mtconnect"],
     "help": "Only when the agent serves several devices"},
    {"key": "path", "label": "Path / turret", "type": "text", "controls": ["mtconnect"],
     "help": "Lathes with two paths: which one counts (empty = the first)"},
    {"key": "part_count_subtype", "label": "Part count subtype", "type": "text", "controls": ["mtconnect"]},
    {"key": "transfer", "label": "Program transfer", "type": "select", "controls": list(TRANSFER_CONTROLS),
     "options": [["off", "Off"], ["read", "Browse + fetch"], ["send", "Browse + fetch + send"]],
     "help": "FANUC is off unless switched on here"},
    {"key": "transfer_folder", "label": "Default folder on the control", "type": "text",
     "controls": list(TRANSFER_CONTROLS),
     "help": "Opened first in Programs, as the folder line there shows it - e.g. TNC:\\nc_prog\\BMO\\ or "
             "//CNC_MEM/USER/PATH1/. Empty = where the selected program is."},
    {"key": "program_source", "label": "Program folder on the server", "type": "text",
     "controls": list(TRANSFER_CONTROLS),
     "help": "Where this machine's programs wait to be sent, e.g. N:\\Programma's DVF5000-BMO. Shown in Programs "
             "to send with one click. On a Raspberry Pi the share must be mounted (tools\\mount_share_pi.bat)."},
    {"key": "alarms", "label": "Read alarms & messages", "type": "bool", "default": True},
    {"key": "operator_alarms", "label": "Alarms = waiting for operator", "type": "lines",
     "help": "One per line: the alarm's number or part of its text as the dashboard shows it (whole words, any "
             "case), e.g. PLC 215 or Correct tool in spindle. While such an alarm is active the machine shows Waiting for operator, also "
             "when the control still reports the program running; inside a part that time is not machining time."},
    {"key": "warmup_programs", "label": "Warm-up programs", "type": "programs",
     "help": "Comma-separated, e.g. 9000, WARMUP.H. While one runs in automatic mode the machine shows "
             "Warm-up: no part, no cycle, not counted as machining time."},
]
SECRET = {"password", "access_code"}
ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,32}$")
_RX_CHARS = set("\\()[]{}|*+?^$")


def fields_for(control: str) -> list:
    return [f for f in FIELDS if not f.get("controls") or control in f["controls"]]


def default_of(f: dict, control: str):
    if f["key"] == "transfer":
        return "off" if control == "fanuc" else "read"
    return f.get("default")


def alarm_inputs_mode(v) -> str:
    """alarm_inputs in config.toml -> the dropdown: "" off, "classic_mill" the built-in list, "custom" an own list."""
    if isinstance(v, list):
        return "custom"
    if v is True or (isinstance(v, str) and v.strip().lower() == "classic_mill"):
        return "classic_mill"
    return ""


def transfer_mode(v, control: str) -> str:
    if v is None:
        return "off" if control == "fanuc" else "read"
    if v in (False, "off", "no"):
        return "off"
    if v in ("send", "both", True, "on"):
        return "send"
    return "read"


# ---------------------------------------------------------------- wait rules <-> plain names
def name_to_pattern(text: str) -> str:
    """'9021' / 'O9021' -> ^O?9021$, 'LOAD_PRODUCT_0.H' -> ^LOAD_PRODUCT_0\\.H$, a regular expression as is."""
    t = text.strip()
    if not t:
        raise ValueError("a wait rule needs a program name")
    if any(c in _RX_CHARS for c in t):
        try:
            re.compile(t)
        except re.error as e:
            raise ValueError(f"'{t}' is not a valid pattern: {e}")
        return t
    m = re.fullmatch(r"[Oo]?(\d{1,8})(?:\.[Nn][Cc])?", t)
    if m:
        num = m.group(1).lstrip("0") or "0"
        return rf"^O?0*{num}(\.nc)?$"
    return "^" + re.escape(t) + "$"


def pattern_to_name(p: str) -> str:
    m = re.fullmatch(r"\^O\?(?:0\*)?(\d{1,8})(?:\(\\\.nc\)\?)?\$", p)
    if m:
        return m.group(1)
    if p.startswith("^") and p.endswith("$"):
        cand = re.sub(r"\\(.)", r"\1", p[1:-1])
        if "^" + re.escape(cand) + "$" == p:
            return cand
    return p


def wait_to_ui(rules) -> list:
    out = []
    for r in rules or []:
        on = "block" if r.get("block") else "program"
        val = r.get(on) or ""
        out.append({"on": on, "value": pattern_to_name(val) if on == "program" else val,
                    "reason": "robot" if str(r.get("reason", "operator")).lower() == "robot" else "operator",
                    "action": "end" if str(r.get("action", "pause")).lower() == "end" else "pause"})
    return out


def wait_from_ui(rules) -> list:
    out = []
    for r in rules or []:
        on = "block" if r.get("on") == "block" else "program"
        val = str(r.get("value", "")).strip()
        if not val:
            continue
        if on == "program":
            pat = name_to_pattern(val)
        else:
            try:
                re.compile(val)
            except re.error as e:
                raise ValueError(f"'{val}' is not a valid pattern: {e}")
            pat = val
        out.append({on: pat, "reason": "robot" if r.get("reason") == "robot" else "operator",
                    "action": "end" if r.get("action") == "end" else "pause"})
    return out


# ---------------------------------------------------------------- service
class SettingsService:
    def __init__(self, cfg_path: str, data_dir: str, admin, on_change: Optional[Callable[[str], None]] = None):
        self.cfg_path = cfg_path
        self.data_dir = data_dir
        self.admin = admin
        self.on_change = on_change           # called with the machine id after a save (reconnects it)
        self.lock = threading.Lock()
        self.test_lock = threading.Lock()

    # ------------------------------------------------------------ read
    def _text(self) -> str:
        with open(self.cfg_path, encoding="utf-8") as f:
            return f.read()

    def machines(self) -> dict:
        cfg = tomllib.loads(self._text())
        out = []
        for m in cfg.get("machine", []):
            c = str(m.get("control", "")).strip().lower()
            vals = {}
            for f in fields_for(c):
                k = f["key"]
                if k in SECRET:
                    vals[k] = {"set": bool(m.get(k))}
                elif k == "transfer":
                    vals[k] = transfer_mode(m.get(k), c)
                elif k == "alarm_inputs":
                    vals[k] = alarm_inputs_mode(m.get(k))
                elif f["type"] == "programs":
                    v = m.get(k) or []
                    vals[k] = ", ".join(pattern_to_name(p) for p in ([v] if isinstance(v, str) else v))
                elif f["type"] == "lines":
                    v = m.get(k) or []
                    vals[k] = "\n".join(str(x) for x in ([v] if isinstance(v, str) else v))
                elif k in m:
                    vals[k] = m[k]
                else:
                    vals[k] = default_of(f, c)
            known = {f["key"] for f in fields_for(c)} | {"id", "control", "wait"}
            out.append({"id": m.get("id"), "control": c, "values": vals, "wait": wait_to_ui(m.get("wait")),
                        "other": sorted(k for k in m if k not in known)})
        return {"machines": out, "fields": FIELDS,
                "controls": [{"id": k, "label": l, "port": p} for k, l, p in CONTROLS],
                "config": os.path.basename(self.cfg_path)}

    # ------------------------------------------------------------ build / validate
    def _target(self, cur: dict, control: str, values: dict, clear: list) -> dict:
        """The machine dict as it should be in config.toml after this save."""
        new = {k: v for k, v in cur.items()}
        new["control"] = control
        keys_now = {f["key"] for f in fields_for(control)}
        for f in FIELDS:                               # settings of another control type go
            if f["key"] not in keys_now:
                new.pop(f["key"], None)
        for f in fields_for(control):
            k, t = f["key"], f["type"]
            if k not in values:
                continue
            v = values[k]
            if k == "alarm_inputs":
                old = alarm_inputs_mode(cur.get(k))
                v = str(v or "")
                if v == old:
                    continue                           # unchanged: keep how it is written
                if v == "custom" or old == "custom":
                    raise ValueError("Alarm texts from inputs: an own list is set up and changed in config.toml "
                                     "([[machine.alarm_inputs]], see config.example.toml)")
                if v == "classic_mill":
                    new[k] = "classic_mill"
                else:
                    new.pop(k, None)
                continue
            if k in SECRET:
                if k in clear:
                    new.pop(k, None)
                elif isinstance(v, str) and v:
                    new[k] = v
                continue
            if t == "lines":
                lines = [" ".join(x.split()) for x in str(v or "").splitlines() if x.strip()]
                old = cur.get(k)
                old = [old] if isinstance(old, str) else list(old or [])
                if lines == old:
                    continue
                if lines:
                    new[k] = lines
                else:
                    new.pop(k, None)
                continue
            if t == "programs":
                names = [x.strip() for x in str(v or "").split(",") if x.strip()]
                pats = [name_to_pattern(x) for x in names]
                old = cur.get(k)
                old = [old] if isinstance(old, str) else list(old or [])
                if pats == old:
                    continue
                if pats:
                    new[k] = pats
                else:
                    new.pop(k, None)
                continue
            if t == "bool":
                v = bool(v)
            elif t == "int":
                if v in ("", None):
                    v = None
                else:
                    try:
                        v = int(str(v).strip())
                    except ValueError:
                        raise ValueError(f"{f['label']}: a whole number is needed")
            else:
                v = "" if v is None else str(v).strip()
                if v == "" and t == "text":
                    v = None
            if f.get("required") and v in (None, ""):
                raise ValueError(f"{f['label']} is required")
            if k == "port" and v is not None and not 1 <= v <= 65535:
                raise ValueError("Port: 1 - 65535")
            if k == "transfer":
                if v == transfer_mode(cur.get(k), control) and k in cur:
                    continue                           # unchanged: keep how it is written (e.g. true)
            if k == "tool_in_spindle" and isinstance(v, str) and v.lower() == "false":
                v = False
            if v is None or (t == "select" and v == "" and k != "transfer"):
                new.pop(k, None)
            elif k not in cur and v == default_of(f, control):
                new.pop(k, None)                       # a default that wasn't written stays unwritten
            else:
                new[k] = v
        return new

    def save(self, payload: dict) -> dict:
        mid = str(payload.get("id", "")).strip()
        is_new = bool(payload.get("new"))
        control = str(payload.get("control", "")).strip().lower()
        if control not in {c[0] for c in CONTROLS} | {"simulator"}:
            raise ValueError("choose a control type")
        values = payload.get("values") or {}
        wait = wait_from_ui(payload.get("wait"))
        with self.lock:
            text = self._text()
            cfg = tomllib.loads(text)
            ms = cfg.get("machine", [])
            idx = next((i for i, m in enumerate(ms) if m.get("id") == mid), None)
            if is_new:
                if not ID_RE.match(mid):
                    raise ValueError("ID: letters, digits, - and _ only (e.g. m14)")
                if idx is not None:
                    raise ValueError(f"there is already a machine with ID {mid}")
                target = self._target({"id": mid}, control, values, [])
                if wait:
                    target["wait"] = wait
                order = ["id", "name", "control", "host", "port"]
                vals = {k: target[k] for k in order if k in target}
                vals.update({k: v for k, v in target.items() if k not in vals and k != "wait"})
                new_text = config_edit.add_machine(text, vals, wait)
                expect = dict(vals)
                if wait:
                    expect["wait"] = wait
            else:
                if idx is None:
                    raise ValueError(f"machine {mid} is not in {os.path.basename(self.cfg_path)} (anymore)")
                cur = ms[idx]
                target = self._target(cur, control, values, list(payload.get("clear") or []))
                if wait:
                    target["wait"] = wait
                else:
                    target.pop("wait", None)
                if target == cur:
                    return {"ok": True, "changed": False}
                setv = {k: v for k, v in target.items() if k != "wait" and cur.get(k, object()) != v}
                remove = {k for k in cur if k not in target and k != "wait"}
                for k in setv:                          # sub-tables (nodes, ...) are never edited here
                    if isinstance(setv[k], dict):
                        raise ValueError(f"{k} can only be changed in config.toml")
                new_text = config_edit.update_machine(
                    text, idx, setv, remove, wait if (cur.get("wait") or []) != wait else None)
                expect = target
            config_edit.checked(text, new_text, mid, expect)
            self._remember_deployed(text)
            config_edit.write(self.cfg_path, new_text, os.path.join(self.data_dir, "config_backup"))
        log.info("settings: machine %s %s", mid, "added" if is_new else "changed")
        if self.on_change:
            self.on_change(mid)
        return {"ok": True, "changed": True}

    def delete(self, mid: str) -> dict:
        with self.lock:
            text = self._text()
            ms = tomllib.loads(text).get("machine", [])
            idx = next((i for i, m in enumerate(ms) if m.get("id") == mid), None)
            if idx is None:
                raise ValueError(f"machine {mid} not found")
            new_text = config_edit.remove_machine(text, idx)
            config_edit.checked(text, new_text, mid, None)
            self._remember_deployed(text)
            config_edit.write(self.cfg_path, new_text, os.path.join(self.data_dir, "config_backup"))
        log.info("settings: machine %s removed", mid)
        if self.on_change:
            self.on_change(mid)
        return {"ok": True}

    def _remember_deployed(self, text: str):
        """deploy.bat keeps the Pi's config.toml when it differs from data/config.deployed.toml. Installs from
        before that file existed: record the version as it was before the first change made here."""
        p = os.path.join(self.data_dir, "config.deployed.toml")
        if not os.path.exists(p):
            try:
                os.makedirs(self.data_dir, exist_ok=True)
                with open(p, "w", encoding="utf-8", newline="") as f:
                    f.write(text)
            except OSError:
                pass

    # ------------------------------------------------------------ connection test
    def test(self, payload: dict, defaults: Optional[dict] = None, timeout: float = 25.0) -> dict:
        """Connect with the values in the form (not saved yet), read once, disconnect."""
        from .drivers import make_driver
        mid = str(payload.get("id", "")).strip() or "test"
        control = str(payload.get("control", "")).strip().lower()
        cur = {}
        if not payload.get("new"):
            for m in tomllib.loads(self._text()).get("machine", []):
                if m.get("id") == mid:
                    cur = m
        m = self._target(dict(cur) or {"id": mid}, control, payload.get("values") or {}, [])
        m = {**(defaults or {}), **m, "id": mid, "control": control}
        if not m.get("host") and control != "simulator":
            raise ValueError("fill in the IP address first")
        if not self.test_lock.acquire(blocking=False):
            raise ValueError("a connection test is already running")
        res = {"ok": False, "lines": []}

        def run():
            lines = res["lines"]
            d = None
            try:
                t0 = time.time()
                d = make_driver(m)
                d.connect()
                lines.append(f"Connected in {time.time() - t0:.1f} s")
                s = d.read()
                st = getattr(s.exec_state, "value", s.exec_state)
                md = getattr(s.mode, "value", s.mode)
                lines.append(f"Online: {'yes' if s.online else 'no'} · state {st} · mode {md}")
                if s.main_program or s.current_program:
                    lines.append(f"Program: {s.main_program or '-'}"
                                 + (f" (now in {s.current_program})" if s.current_program and s.current_program != s.main_program else ""))
                if s.part_count is not None:
                    lines.append(f"Part counter: {s.part_count}")
                if getattr(s, "tool", None):
                    lines.append(f"Tool: {s.tool_name or s.tool}")
                ex = s.extra or {}
                details = []
                if ex.get("stage"):
                    details.append(str(ex["stage"]))
                if ex.get("layer"):
                    details.append(f"layer {ex['layer']}")
                if ex.get("progress") is not None:
                    details.append(f"{ex['progress']}%")
                if ex.get("nozzle_temp") is not None:
                    details.append(f"nozzle {ex['nozzle_temp']}°C")
                if ex.get("bed_temp") is not None:
                    details.append(f"bed {ex['bed_temp']}°C")
                if details:
                    lines.append("Status: " + " · ".join(details))
                if ex.get("note"):
                    lines.append(str(ex["note"]))
                res["ok"] = bool(s.online and not ex.get("no_report"))
            except Exception as e:
                lines.append(f"Failed: {type(e).__name__}: {e}")
                hint = haas_port_hint(m)
                if hint:
                    lines.append(hint)
            finally:
                try:
                    if d is not None:
                        d.close()
                except Exception:
                    pass

        try:
            th = threading.Thread(target=run, daemon=True, name=f"settings-test-{mid}")
            th.start()
            th.join(timeout)
            if th.is_alive():
                res["lines"].append(f"No answer within {timeout:.0f} s - check the IP address, port and network")
                res["ok"] = False
        finally:
            self.test_lock.release()
        return {"ok": res["ok"], "lines": list(res["lines"])}


def haas_port_hint(m: dict) -> str:
    """A Haas set up with the port of the other connection: say so (2026-12-08, a tester typed 8082 - the
    MTConnect agent - while the connection was Setting 143)."""
    if str(m.get("control", "")).lower() != "haas":
        return ""
    try:
        port = int(m.get("port") or 0)
    except (TypeError, ValueError):
        return ""
    mtc = str(m.get("protocol") or "mdc").lower() == "mtconnect"
    if not mtc and (port == 8082 or 9090 <= port <= 9999):
        return (f"Port {port} is not the Setting 143 port: 8082 is the Haas MTConnect agent (choose Connection: "
                "MTConnect), 9090-9999 are used by the control. Leave the port empty for 5051.")
    if mtc and port and port != 8082:
        return f"The Haas MTConnect agent is on port 8082 - leave the port empty (port {port} is set)."
    return ""
