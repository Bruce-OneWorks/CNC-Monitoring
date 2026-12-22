"""SQLite storage: state timeline, closed cycles and live machine status."""
from __future__ import annotations

import datetime
import json
import math
import os
import sqlite3
import statistics
import threading
import time
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS machines (
    id TEXT PRIMARY KEY,
    name TEXT,
    control TEXT,
    live_json TEXT,
    has_completion_signal INTEGER DEFAULT 0,
    updated_ts REAL
);
CREATE TABLE IF NOT EXISTS state_segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id TEXT NOT NULL,
    state TEXT NOT NULL,
    start_ts REAL NOT NULL,
    end_ts REAL,
    program TEXT
);
CREATE INDEX IF NOT EXISTS ix_seg ON state_segments(machine_id, start_ts);
CREATE INDEX IF NOT EXISTS ix_seg_end ON state_segments(machine_id, end_ts);
CREATE TABLE IF NOT EXISTS cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id TEXT NOT NULL,
    program TEXT,
    program_path TEXT,
    program_source TEXT,
    start_ts REAL NOT NULL,
    end_ts REAL NOT NULL,
    duration_s REAL,
    run_s REAL,
    pause_s REAL,
    alarm_s REAL,
    result TEXT,
    end_reason TEXT,
    parts INTEGER,
    part_count_end INTEGER,
    subprograms TEXT,
    mode TEXT
);
CREATE INDEX IF NOT EXISTS ix_cyc ON cycles(machine_id, start_ts);
CREATE INDEX IF NOT EXISTS ix_cyc_prog ON cycles(program, start_ts);
CREATE TABLE IF NOT EXISTS alarms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id TEXT NOT NULL,
    code TEXT,
    text TEXT,
    start_ts REAL NOT NULL,
    end_ts REAL
);
CREATE INDEX IF NOT EXISTS ix_alm ON alarms(machine_id, start_ts);
CREATE INDEX IF NOT EXISTS ix_alm_end ON alarms(machine_id, end_ts);
CREATE TABLE IF NOT EXISTS transfers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id TEXT NOT NULL,
    ts REAL NOT NULL,
    direction TEXT NOT NULL,      -- 'send' (to the control) or 'fetch' (from the control)
    path TEXT NOT NULL,
    size INTEGER,
    result TEXT NOT NULL,         -- 'ok' / 'error' / 'refused'
    detail TEXT,
    backup TEXT,                  -- file kept on the monitor before a program was replaced
    client TEXT                   -- address of the browser that asked
);
CREATE INDEX IF NOT EXISTS ix_trf ON transfers(machine_id, ts);

-- tool life read from the control (FANUC tool groups), one row per CHANGE of a group
CREATE TABLE IF NOT EXISTS tool_life (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id TEXT NOT NULL,
    ts REAL NOT NULL,
    grp INTEGER NOT NULL,
    count_type TEXT,              -- 'cycles' or 'minutes'
    life INTEGER,
    count INTEGER,
    ntool INTEGER,
    nfree INTEGER,
    use_tool INTEGER,             -- position (1-based) of the tool in use within the group
    tools TEXT,                   -- JSON [{"num": .., "status": ..}]
    left_amount INTEGER,          -- what is left in the group, in left_unit ('parts' / 'min')
    left_unit TEXT
);
CREATE INDEX IF NOT EXISTS ix_tl ON tool_life(machine_id, grp, ts);
-- daily summary (local calendar days) for month/year views - derived data, can always be rebuilt
CREATE TABLE IF NOT EXISTS daily_state (
    machine_id TEXT NOT NULL, day TEXT NOT NULL, state TEXT NOT NULL, secs REAL NOT NULL,
    PRIMARY KEY (machine_id, day, state)
);
CREATE TABLE IF NOT EXISTS daily_prog (
    machine_id TEXT NOT NULL, day TEXT NOT NULL, program TEXT NOT NULL,
    cycles INTEGER, completed INTEGER, aborted INTEGER, parts INTEGER, last_end REAL,
    PRIMARY KEY (machine_id, day, program)
);
CREATE TABLE IF NOT EXISTS daily_done (day TEXT PRIMARY KEY, built_ts REAL);
CREATE INDEX IF NOT EXISTS ix_cyc_end ON cycles(end_ts);
"""

STATES = ["RUNNING", "SETUP", "WARMUP", "PAUSED", "WAITING", "WAIT_ROBOT", "IDLE", "ALARM", "OFFLINE"]


class Store:
    def __init__(self, path: str):
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        self.lock = threading.RLock()
        self._live: dict = {}          # machine id -> (live dict, has_completion_signal, ts)
        self._live_written: dict = {}
        self._alarm_supported: dict = {}   # machine id -> True once the driver has read alarms
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            # columns added later - upgrade existing databases in place
            cols = {r[1] for r in self.db.execute("PRAGMA table_info(cycles)")}
            for col, typ in (("wait_s", "REAL DEFAULT 0"), ("sub_times", "TEXT"), ("tool_times", "TEXT"),
                             ("tool_info", "TEXT")):
                if col not in cols:
                    self.db.execute(f"ALTER TABLE cycles ADD COLUMN {col} {typ}")
            # v1: the first PLC-message version read unverified marker addresses - remove what it recorded
            if self.db.execute("PRAGMA user_version").fetchone()[0] < 1:
                self.db.execute("DELETE FROM alarms WHERE code LIKE 'PLC %'")
                self.db.execute("PRAGMA user_version = 1")
            # v2: Siemens alarms were stored as code 'SystemCondition' + '700209 | text' - split the number out
            if self.db.execute("PRAGMA user_version").fetchone()[0] < 2:
                from .drivers.siemens_opcua import split_alarm_text
                for rid, text in self.db.execute(
                        "SELECT id, text FROM alarms WHERE code='SystemCondition'").fetchall():
                    code, rest = split_alarm_text(text)
                    if code:
                        self.db.execute("UPDATE alarms SET code=?, text=? WHERE id=?", (code, rest, rid))
                self.db.execute("PRAGMA user_version = 2")
            # v3: Heidenhain programs that ended STARTED -> IDLE (FINISHED too short to see) were closed by the
            # RESET fallback and classed ABORTED. A real abort shows CANCELLED there, so these were normal ends.
            # Only cycles without pause time (a stopped-then-deselected program stays ABORTED).
            if self.db.execute("PRAGMA user_version").fetchone()[0] < 3:
                self.db.execute(
                    "UPDATE cycles SET result='COMPLETED', parts=MAX(parts, 1) "
                    "WHERE result='ABORTED' AND end_reason='RESET' AND COALESCE(pause_s, 0) < 1 "
                    "AND machine_id IN (SELECT id FROM machines WHERE control='heidenhain')")
                self.db.execute("PRAGMA user_version = 3")
            self.db.commit()

    # ------------------------------------------------------------------ writes
    def register_machine(self, mid: str, name: str, control: str) -> bool:
        """Returns the stored has_completion_signal flag."""
        with self.lock:
            self.db.execute(
                "INSERT INTO machines(id,name,control,updated_ts) VALUES(?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name, control=excluded.control",
                (mid, name, control, time.time()))
            # a service restart leaves open segments behind - close them at the last update
            row = self.db.execute("SELECT updated_ts, has_completion_signal FROM machines WHERE id=?", (mid,)).fetchone()
            self.db.execute("UPDATE state_segments SET end_ts=? WHERE machine_id=? AND end_ts IS NULL",
                            (row["updated_ts"], mid))
            self.db.execute("UPDATE alarms SET end_ts=MAX(start_ts, ?) WHERE machine_id=? AND end_ts IS NULL",
                            (row["updated_ts"], mid))
            self.db.commit()
            return bool(row["has_completion_signal"])

    # ------------------------------------------------------------------ alarms (display only)
    def alarm_open(self, mid: str, code: str, text: str, ts: float) -> int:
        with self.lock:
            # the same alarm with the same start (its own time, read again after a restart or reconnect):
            # continue that row instead of logging it twice
            row = self.db.execute("SELECT id FROM alarms WHERE machine_id=? AND code=? AND text=? "
                                  "AND ABS(start_ts-?) < 1 ORDER BY id DESC LIMIT 1", (mid, code, text, ts)).fetchone()
            if row:
                self.db.execute("UPDATE alarms SET end_ts=NULL WHERE id=?", (row[0],))
                self.db.commit()
                return row[0]
            cur = self.db.execute("INSERT INTO alarms(machine_id,code,text,start_ts) VALUES(?,?,?,?)",
                                  (mid, code, text, ts))
            self.db.commit()
            return cur.lastrowid

    def alarm_close(self, alarm_id: int, ts: float) -> None:
        with self.lock:
            self.db.execute("UPDATE alarms SET end_ts=? WHERE id=? AND end_ts IS NULL", (ts, alarm_id))
            self.db.commit()

    def set_alarm_supported(self, mid: str, supported: bool) -> None:
        self._alarm_supported[mid] = supported

    def add_transfer(self, mid: str, direction: str, path: str, size, result: str, detail: str = "",
                     backup: str = "", client: str = "") -> None:
        with self.lock:
            self.db.execute("INSERT INTO transfers(machine_id,ts,direction,path,size,result,detail,backup,client) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (mid, time.time(), direction, path, size, result, detail, backup, client))
            self.db.commit()

    def transfers(self, mid: str, limit: int = 50) -> list:
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT ts,direction,path,size,result,detail,backup FROM transfers WHERE machine_id=? "
                "ORDER BY ts DESC LIMIT ?", (mid, limit))]

    def alarms(self, mid: str, t0: float, t1: float, limit: int = 50) -> dict:
        """Active alarms, a per-alarm summary for the period and the most recent occurrences."""
        now = time.time()
        with self.lock:
            active = [dict(r) for r in self.db.execute(
                "SELECT code,text,start_ts FROM alarms WHERE machine_id=? AND end_ts IS NULL ORDER BY start_ts DESC",
                (mid,))]
            rows = [dict(r) for r in self.db.execute(
                "SELECT code,text,start_ts,end_ts FROM alarms WHERE machine_id=? AND start_ts<? "
                "AND (end_ts IS NULL OR end_ts>?) ORDER BY start_ts DESC", (mid, t1, t0))]
        summary = {}
        for r in rows:
            a, b = max(r["start_ts"], t0), min(r["end_ts"] if r["end_ts"] is not None else now, t1)
            k = (r["code"] or "", r["text"] or "")
            s = summary.setdefault(k, {"code": k[0], "text": k[1], "count": 0, "total_s": 0.0, "last_ts": 0})
            s["count"] += 1
            s["total_s"] += max(0.0, b - a)
            s["last_ts"] = max(s["last_ts"], r["start_ts"])
        for r in rows:
            r["duration_s"] = (r["end_ts"] if r["end_ts"] is not None else now) - r["start_ts"]
        return {"supported": self._alarm_supported.get(mid),
                "active": active,
                "summary": sorted(summary.values(), key=lambda s: (-s["count"], -s["total_s"])),
                "recent": rows[:limit],
                "total": len(rows)}

    def add_state(self, mid: str, state: str, start_ts: float, program: Optional[str]):
        with self.lock:
            self.db.execute("UPDATE state_segments SET end_ts=? WHERE machine_id=? AND end_ts IS NULL",
                            (start_ts, mid))
            self.db.execute("INSERT INTO state_segments(machine_id,state,start_ts,program) VALUES(?,?,?,?)",
                            (mid, state, start_ts, program))
            self.db.commit()

    def add_cycle(self, c) -> None:
        with self.lock:
            self.db.execute(
                "INSERT INTO cycles(machine_id,program,program_path,program_source,start_ts,end_ts,duration_s,"
                "run_s,pause_s,alarm_s,result,end_reason,parts,part_count_end,subprograms,mode,wait_s,sub_times,"
                "tool_times,tool_info) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (c.machine_id, c.program, c.program_path, c.program_source, c.start_ts, c.end_ts,
                 c.duration_s, c.run_s, c.pause_s, c.alarm_s, c.result, c.end_reason, c.parts,
                 c.part_count_end, json.dumps(c.subprograms), c.mode, c.wait_s,
                 json.dumps({k: round(v, 1) for k, v in c.sub_times.items()}),
                 json.dumps({k: round(v, 1) for k, v in getattr(c, "tool_times", {}).items()}) or None,
                 json.dumps(getattr(c, "tool_info", {})) or None))
            self.db.commit()

    # ---------------------------------------------------------------- tools
    def add_tool_life(self, machine_id: str, ts: float, g: dict) -> bool:
        """Store a group's state if it changed since the last stored row. Returns True if stored."""
        from .tool_life import group_left
        amount, unit = group_left(g)
        tools = json.dumps(g.get("tools") or [])
        key = (g.get("count_type"), g.get("life"), g.get("count"), g.get("ntool"), g.get("nfree"),
               g.get("use_tool"), tools)
        with self.lock:
            last = self.db.execute(
                "SELECT count_type,life,count,ntool,nfree,use_tool,tools FROM tool_life "
                "WHERE machine_id=? AND grp=? ORDER BY ts DESC LIMIT 1", (machine_id, g["grp"])).fetchone()
            if last is not None and tuple(last) == key:
                return False
            self.db.execute(
                "INSERT INTO tool_life(machine_id,ts,grp,count_type,life,count,ntool,nfree,use_tool,tools,"
                "left_amount,left_unit) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (machine_id, ts, g["grp"], *key, amount, unit))
            self.db.commit()
        return True

    def tool_life_now(self, machine_id: str) -> dict:
        """Latest stored state per group: {grp: {...}}."""
        with self.lock:
            rows = self.db.execute(
                "SELECT t.* FROM tool_life t JOIN (SELECT grp, MAX(ts) ts FROM tool_life WHERE machine_id=? "
                "GROUP BY grp) m ON t.grp=m.grp AND t.ts=m.ts WHERE t.machine_id=?",
                (machine_id, machine_id)).fetchall()
        out = {}
        for r in rows:
            d = dict(r)
            d["tools"] = json.loads(d["tools"] or "[]")
            out[d["grp"]] = d
        return out

    def tool_status(self, machine_id: str, program, live: dict) -> dict:
        """For the card: the tool life of the running program with the least left. Candidates = the FANUC groups
        this program called in its recent cycles (+ the group in use now) and the single tools with a life of
        their own (HEIDENHAIN, stored as group -T). Minutes are turned into parts with the tool's median running
        time per part; during a part the tool's running time so far is taken off (corrected at the end of it)."""
        ptools = self.program_tools(machine_id, program) if program else []
        groups = {t["group"] for t in ptools if t.get("group")}
        if live.get("tool_group"):
            groups.add(int(live["tool_group"]))
        per_part = {}                            # group -> median running seconds per part
        for t in ptools:
            if not t.get("group") and str(t["tool"]).isdigit():
                groups.add(-int(t["tool"]))
                per_part[-int(t["tool"])] = t["median_s"]
        if live.get("tool") and str(live["tool"]).isdigit() and not live.get("tool_group"):
            groups.add(-int(live["tool"]))
        if not groups:
            return {}
        now = self.tool_life_now(machine_id)
        running = live.get("cycle_tool_times") or {}
        cstart = live.get("cycle_start") or 0
        best = None
        for g in groups:
            r = now.get(g)
            if not r or r.get("left_amount") is None:
                continue
            amount, unit, minutes = r["left_amount"], r["left_unit"], None
            expired = unit == "parts" and amount <= 0
            if g < 0 and unit == "min":
                tl = (r.get("tools") or [{}])[0]
                t1 = float(tl.get("time1", r["life"]) or 0)        # older rows: life = TIME1 (or TIME2)
                t2 = float(tl.get("time2") or 0)
                c0 = float(r["count"] or 0)                        # CUR_TIME when read
                used = running.get(str(-g), 0) / 60 if r["ts"] <= cstart else 0.0   # this part, since then
                c_now = c0 + used
                expired = tl.get("status") == 2 or (t2 > 0 and c_now >= t2) or (t1 > 0 and c_now >= t1)
                minutes = max(0.0, (t1 or t2) - c_now)
                med = per_part.get(g)
                if med and med > 0:
                    # parts that can still be made, counted from the start of the part now running (so - like
                    # a FANUC counter - the part in progress is included and the number drops at its end):
                    # a part may start while CUR_TIME < TIME2 (checked at TOOL CALL only, the tool then keeps
                    # cutting) and must not take the tool past TIME1
                    u = med / 60
                    lim = []
                    if t2 > 0:
                        lim.append(max(0, math.ceil((t2 - c0) / u)))
                    if t1 > 0:
                        lim.append(max(0, math.floor((t1 - c0) / u + 1e-9)))
                    amount, unit = (min(lim) if lim else 0), "parts"
                else:
                    amount = int(minutes)
            key = amount if unit == "parts" else amount / 10    # minutes without a part time: rank them late
            if best is None or key < best[0]:
                best = (key, r, amount, unit, minutes, expired)
        if best is None:
            return {}
        _, r, amount, unit, minutes, expired = best
        tools = r.get("tools") or []
        use = r.get("use_tool") or 0
        cur = tools[use - 1]["num"] if 0 < use <= len(tools) else None
        name = next((t.get("name") for t in ptools if str(t["tool"]) == str(cur)), None) if r["grp"] < 0 else None
        if r["grp"] < 0 and not name and str(live.get("tool")) == str(cur):
            name = live.get("tool_name")
        return {"tool_left": amount, "tool_left_unit": unit, "tool_left_group": r["grp"] if r["grp"] > 0 else None,
                "tool_left_tool": cur, "tool_left_name": name, "tool_left_min": None if minutes is None else int(minutes),
                "tool_left_groups": len(groups), "tool_left_ts": r["ts"], "tool_left_expired": expired}

    def program_tools(self, machine_id: str, program: str, n: int = 10) -> list:
        """Tools a program uses: median running time per tool over its last n completed cycles."""
        with self.lock:
            rows = self.db.execute(
                "SELECT tool_times, tool_info FROM cycles WHERE machine_id=? AND program=? AND result='COMPLETED' "
                "AND tool_times IS NOT NULL AND tool_times != '{}' ORDER BY end_ts DESC LIMIT ?",
                (machine_id, program, n)).fetchall()
        if not rows:
            return []
        # sister tools of a FANUC tool group (T0199 -> T0101, later T1313 ...) are one tool to the program:
        # combine them under the group ("G1"), and remember which tools of the group were seen
        per, info, order, seen = {}, {}, {}, {}
        for r in rows:
            tt = json.loads(r["tool_times"] or "{}")
            ti = json.loads(r["tool_info"] or "{}")
            cyc = {}
            for i, (k, v) in enumerate(tt.items()):
                g = (ti.get(k) or {}).get("group")
                key = f"G{g}" if g else k
                cyc[key] = cyc.get(key, 0.0) + v
                order[key] = min(order.get(key, 99), i)
                info.setdefault(key, {"name": (ti.get(k) or {}).get("name"), "group": g})
                if g:
                    seen.setdefault(key, [])
                    if k not in seen[key]:
                        seen[key].append(k)
            for key, v in cyc.items():
                per.setdefault(key, []).append(v)
        out = []
        for k, vals in per.items():
            vals = sorted(vals + [0.0] * (len(rows) - len(vals)))      # a cycle without this tool counts as 0
            med = vals[len(vals) // 2] if len(vals) % 2 else (vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2
            out.append({"tool": k, "name": (info.get(k) or {}).get("name"), "group": (info.get(k) or {}).get("group"),
                        "median_s": round(med, 1), "cycles": len(rows), "used_in": sum(1 for x in vals if x > 0),
                        "tools_seen": seen.get(k, [])})
        out.sort(key=lambda t: order.get(t["tool"], 99))
        return out

    # ------------------------------------------------------------ plan a run
    def plan_programs(self, machine_id: str, q: str = "", limit: int = 20) -> list:
        """Programs that can be planned (completed parts with tool times), from all history, most recently run
        first. q: only names containing it (any case) - for the search field with thousands of programs."""
        sql = ("SELECT program, MAX(end_ts) last, COUNT(*) n FROM cycles WHERE machine_id=? AND result='COMPLETED' "
               "AND program IS NOT NULL AND tool_times IS NOT NULL AND tool_times != '{}'")
        args = [machine_id]
        if q:
            sql += " AND LOWER(program) LIKE ? ESCAPE '\\'"
            args.append("%" + q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        with self.lock:
            rows = self.db.execute(sql + " GROUP BY program ORDER BY last DESC LIMIT ?", (*args, limit)).fetchall()
        return [{"program": r["program"], "last": r["last"], "parts": r["n"]} for r in rows]

    def _median_cycle(self, machine_id: str, program: str, n: int = 10):
        with self.lock:
            rows = self.db.execute(
                "SELECT end_ts-start_ts d FROM cycles WHERE machine_id=? AND program=? AND result='COMPLETED' "
                "ORDER BY end_ts DESC LIMIT ?", (machine_id, program, n)).fetchall()
        d = sorted(r["d"] for r in rows if r["d"] and r["d"] > 0)
        if not d:
            return None
        return d[len(d) // 2] if len(d) % 2 else (d[len(d) // 2 - 1] + d[len(d) // 2]) / 2

    def plan_run(self, machine_id: str, items: list, margin_pct: float = 0.0, start=None) -> dict:
        """Will a planned run fit in the tool life that is left? items = [(program, parts), ...] in the order
        they will run. Per program and tool: the use per part from its last 10 completed parts (median running
        time in the spindle; + margin_pct for tool life in minutes - part-count life uses exactly one count per
        part in which the tool is used). Tools whose life the control does not report are left out."""
        start = time.time() if start is None else start
        now_tl = self.tool_life_now(machine_id)
        f = 1 + max(0.0, float(margin_pct or 0)) / 100
        plan, tools = [], {}
        for prog, qty in items:
            qty = max(0, int(qty))
            pt = self.program_tools(machine_id, prog) if prog else []
            uses = {}
            for t in pt:
                g = t.get("group")
                grp = int(g) if g else (-int(t["tool"]) if str(t["tool"]).isdigit() else None)
                r = now_tl.get(grp) if grp is not None else None
                if not r or r.get("left_amount") is None:
                    continue
                if r["left_unit"] == "min":
                    use = t["median_s"] / 60 * f
                else:                                       # parts: one count per part that uses the tool
                    use = 1.0 if t["used_in"] * 2 >= t["cycles"] else 0.0
                if use <= 0:
                    continue
                uses[grp] = use
                if grp not in tools:
                    label = f"Group {grp}" if grp > 0 else f"T{-grp}"
                    tl = r.get("tools") or []
                    use_t = r.get("use_tool") or 0
                    cur = tl[use_t - 1]["num"] if grp > 0 and 0 < use_t <= len(tl) else None
                    tools[grp] = {"grp": grp, "label": label, "tool": cur, "name": t.get("name") if grp < 0 else None,
                                  "unit": r["left_unit"], "left": float(r["left_amount"]), "needs": 0.0,
                                  "used_in": [], "out": None}
            plan.append({"program": prog, "parts": qty, "has_data": bool(pt), "cycle_s": self._median_cycle(machine_id, prog),
                         "uses": uses})
        rem = {g: t["left"] for g, t in tools.items()}
        clock, first = start, None
        for i, it in enumerate(plan, 1):
            for g, use in it["uses"].items():
                tools[g]["needs"] += use * it["parts"]
                if i not in tools[g]["used_in"]:
                    tools[g]["used_in"].append(i)
            cyc = it["cycle_s"] or 0
            for k in range(1, it["parts"] + 1):
                for g, use in it["uses"].items():
                    rem[g] -= use
                    if rem[g] < -1e-9 and tools[g]["out"] is None:
                        tools[g]["out"] = {"item": i, "program": it["program"], "part": k,
                                           "eta": clock + cyc / 2 if cyc else None}
                        if first is None or (i, k) < (first["item"], first["part"]):
                            first = {"grp": g, "label": tools[g]["label"], **tools[g]["out"]}
                clock += cyc
        for g, t in tools.items():
            t["after"] = rem[g]
            for k in ("left", "needs", "after"):
                t[k] = round(t[k], 1)
        more = None
        last = next((it for it in reversed(plan) if it["has_data"] and it["uses"]), None)
        if first is None and last:
            more = {"program": last["program"],
                    "parts": int(min(max(0.0, rem[g]) // u for g, u in last["uses"].items()))}
        for it in plan:
            it["tooled"] = bool(it.pop("uses"))
        return {"items": plan, "tools": sorted(tools.values(), key=lambda t: (t["out"] is None, t["after"])),
                "fits": first is None, "first_out": first, "more": more, "margin_pct": margin_pct, "start": start,
                "no_data": [it["program"] for it in plan if not it["has_data"]],
                "no_tools": [it["program"] for it in plan if it["has_data"] and not it["tooled"]],
                "has_tool_life": bool(now_tl)}

    LIVE_PERSIST_S = 60

    def update_live(self, mid: str, live: dict, has_completion_signal: bool):
        """Live status is kept in memory (dashboard reads it from here). It is written to the database
        only once a minute, or when the learned completion flag changes - this saves the SD card/drive
        ~40 000 writes per machine per day. The stored copy is only used after a restart."""
        now = time.time()
        with self.lock:
            prev = self._live.get(mid)
            self._live[mid] = (live, has_completion_signal, now)
            last = self._live_written.get(mid, 0.0)
            if now - last >= self.LIVE_PERSIST_S or (prev and prev[1] != has_completion_signal):
                self.db.execute("UPDATE machines SET live_json=?, has_completion_signal=?, updated_ts=? WHERE id=?",
                                (json.dumps(live, default=str), int(has_completion_signal), now, mid))
                self.db.commit()
                self._live_written[mid] = now

    def set_offline(self, mid: str) -> None:
        """A machine switched off on the Settings page: close its open state and show it offline."""
        now = time.time()
        self.add_state(mid, "OFFLINE", now, None)
        with self.lock:
            prev = self._live.get(mid)
            live = dict(prev[0]) if prev else {}
            live.update(state="OFFLINE", online=False)
            self._live[mid] = (live, prev[1] if prev else False, now)
            self.db.execute("UPDATE machines SET live_json=?, updated_ts=? WHERE id=?",
                            (json.dumps(live, default=str), now, mid))
            self.db.commit()

    def forget_machine(self, mid: str) -> None:
        """A machine removed on the Settings page disappears from the dashboard. Its history (cycles, states,
        alarms) stays in the database; adding a machine with the same ID shows it again."""
        with self.lock:
            self.db.execute("UPDATE state_segments SET end_ts=? WHERE machine_id=? AND end_ts IS NULL",
                            (time.time(), mid))
            self.db.execute("DELETE FROM machines WHERE id=?", (mid,))
            self.db.commit()
            self._live.pop(mid, None)
            self._live_written.pop(mid, None)

    # ------------------------------------------------------------------- reads
    def typical(self, mid: str, program: str) -> dict:
        """Usual cycle time of a program on a machine (median of the last 10 completed cycles) and the end
        of the last completed part. Cached for a minute - used for the progress line on the machine card."""
        if not program:
            return {}
        key, now = (mid, program), time.time()
        cache = self.__dict__.setdefault("_typical", {})
        hit = cache.get(key)
        if hit and now - hit[0] < 60:
            return hit[1]
        with self.lock:
            durs = [r[0] for r in self.db.execute(
                "SELECT duration_s FROM cycles WHERE machine_id=? AND program=? AND result='COMPLETED' "
                "ORDER BY start_ts DESC LIMIT 10", (mid, program)).fetchall()]
            starts = [r[0] for r in self.db.execute(
                "SELECT start_ts FROM cycles WHERE machine_id=? AND result IN ('COMPLETED','PARTIAL') "
                "AND program=? ORDER BY start_ts DESC LIMIT 21", (mid, program)).fetchall()]
            last = self.db.execute("SELECT MAX(end_ts) FROM cycles WHERE machine_id=? AND result IN "
                                   "('COMPLETED','PARTIAL')", (mid,)).fetchone()[0]
        typ = statistics.median(durs) if durs else None
        res = {"typical_s": typ, "last_part_ts": last, "pitch_s": self._pitch(starts, typ)}
        cache[key] = (now, res)
        return res

    @staticmethod
    def _pitch(starts: list, typ) -> Optional[float]:
        """Usual time from the start of one part to the start of the next: the median of the gaps between the
        last part starts of the program - the cycle plus everything between parts (robot loading, door, ...).
        The median keeps an occasional break or night from counting. None with fewer than 3 gaps."""
        gaps = [a - b for a, b in zip(starts, starts[1:]) if a - b > 0]
        if len(gaps) < 3:
            return None
        return statistics.median(gaps)

    def machines(self) -> list:
        with self.lock:
            rows = self.db.execute("SELECT * FROM machines ORDER BY id").fetchall()
            mem = dict(self._live)
        out = []
        for r in rows:
            if r["id"] in mem:
                live, _, ts = mem[r["id"]]
            else:
                live, ts = (json.loads(r["live_json"]) if r["live_json"] else {}), r["updated_ts"]
            out.append({"id": r["id"], "name": r["name"], "control": r["control"],
                        "updated_ts": ts, "live": live})
        return out

    def segments(self, t0: float, t1: float, mid: Optional[str] = None) -> list:
        now = time.time()
        q = ("SELECT machine_id,state,start_ts,end_ts,program FROM state_segments "
             "WHERE start_ts < ? AND (end_ts IS NULL OR end_ts > ?)")
        args = [t1, t0]
        if mid:
            q += " AND machine_id=?"
            args.append(mid)
        q += " ORDER BY machine_id, start_ts"
        with self.lock:
            rows = self.db.execute(q, args).fetchall()
        out = []
        for r in rows:
            s = max(r["start_ts"], t0)
            e = min(r["end_ts"] if r["end_ts"] is not None else now, t1, now)
            if e > s:
                out.append({"machine_id": r["machine_id"], "state": r["state"], "start": s, "end": e,
                            "program": r["program"], "open": r["end_ts"] is None})
        return out

    def utilization(self, t0: float, t1: float) -> dict:
        res: dict = {}
        for seg in self.segments(t0, t1):
            m = res.setdefault(seg["machine_id"], {s: 0.0 for s in STATES})
            m[seg["state"]] = m.get(seg["state"], 0.0) + seg["end"] - seg["start"]
        return res

    def cycles(self, t0: float, t1: float, mid: Optional[str] = None, program: Optional[str] = None,
               limit: int = 500) -> list:
        q = "SELECT * FROM cycles WHERE end_ts > ? AND start_ts < ?"
        args: list = [t0, t1]
        if mid:
            q += " AND machine_id=?"
            args.append(mid)
        if program:
            q += " AND program=?"
            args.append(program)
        q += " ORDER BY start_ts DESC LIMIT ?"
        args.append(limit)
        with self.lock:
            rows = self.db.execute(q, args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["subprograms"] = json.loads(d["subprograms"] or "[]")
            d["sub_times"] = json.loads(d.get("sub_times") or "{}")
            d["tool_times"] = json.loads(d.get("tool_times") or "{}")
            d["tool_info"] = json.loads(d.get("tool_info") or "{}")
            d["wait_s"] = d.get("wait_s") or 0.0
            out.append(d)
        return out

    def search_programs(self, text: str, mid: Optional[str] = None, limit: int = 200) -> list:
        """Search program names over the WHOLE history (no date limit), case-insensitive,
        partial match on name or full path. '*' works as wildcard."""
        text = (text or "").strip()
        if not text:
            return []
        pat = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_").replace("*", "%")
        like = f"%{pat}%"
        q = ("SELECT machine_id, program, COUNT(*) AS cycles, "
             "SUM(result='COMPLETED') AS completed, SUM(result='ABORTED') AS aborted, "
             "SUM(CASE WHEN result IN ('COMPLETED','PARTIAL') THEN parts ELSE 0 END) AS parts, "
             "MIN(start_ts) AS first_ts, MAX(end_ts) AS last_ts, "
             "MIN(CASE WHEN result='COMPLETED' THEN duration_s END) AS min_s, "
             "MAX(CASE WHEN result='COMPLETED' THEN duration_s END) AS max_s "
             "FROM cycles WHERE (program LIKE ? ESCAPE '\\' OR program_path LIKE ? ESCAPE '\\')")
        args: list = [like, like]
        if mid:
            q += " AND machine_id=?"
            args.append(mid)
        q += " GROUP BY machine_id, program ORDER BY last_ts DESC LIMIT ?"
        args.append(limit)
        with self.lock:
            rows = [dict(r) for r in self.db.execute(q, args).fetchall()]
            for r in rows:
                durs = [x[0] for x in self.db.execute(
                    "SELECT duration_s FROM cycles WHERE machine_id=? AND program=? AND result='COMPLETED' "
                    "ORDER BY start_ts DESC", (r["machine_id"], r["program"])).fetchall()]
                r["median_s"] = statistics.median(durs) if durs else None
                # median of the last 10 runs = what the program does now (after optimising)
                r["recent_median_s"] = statistics.median(durs[:10]) if durs else None
        return rows

    def clear_alarms(self, mid: str) -> int:
        """Delete one machine's whole alarm history (e.g. after a driver logged it wrongly)."""
        with self.lock:
            n = self.db.execute("DELETE FROM alarms WHERE machine_id=?", (mid,)).rowcount
            self.db.commit()
            return n

    def reset_cycles_to_aborted(self, mid: str, dry_run: bool = False) -> list:
        """Cold-start cleanup: on a machine that has a part counter, a cycle ended by RESET without the counter
        advancing is an abort. Cycles logged before the engine knew the machine had a counter were marked
        COMPLETED/RESET. Reclassify those to ABORTED (parts 0). Only touches end_reason='RESET' COMPLETED cycles."""
        with self.lock:
            rows = self.db.execute(
                "SELECT start_ts, end_ts, duration_s, program FROM cycles "
                "WHERE machine_id=? AND result='COMPLETED' AND end_reason='RESET' ORDER BY start_ts", (mid,)
            ).fetchall()
            if rows and not dry_run:
                self.db.execute(
                    "UPDATE cycles SET result='ABORTED', parts=0 "
                    "WHERE machine_id=? AND result='COMPLETED' AND end_reason='RESET'", (mid,))
                self.db.commit()
            return [dict(r) for r in rows]

    def merge_split_cycles(self, max_fragment_s: float = 15.0, dry_run: bool = False) -> list:
        """Repair history written before the 'counter before program end' fix: a part that was split
        into [cycle ended by PART_COUNTER] + [short fragment starting right after it] becomes one cycle."""
        merged = []
        with self.lock:
            rows = [dict(r) for r in self.db.execute("SELECT * FROM cycles ORDER BY machine_id, start_ts")]
            for a, b in zip(rows, rows[1:]):
                if (a["machine_id"] == b["machine_id"] and a["program"] == b["program"]
                        and a["end_reason"] == "PART_COUNTER" and b["end_reason"] in ("PROGRAM_END", "RESET", "FINISHED")
                        and 0 <= b["start_ts"] - a["end_ts"] < 1.5
                        and (b["end_ts"] - b["start_ts"]) <= max_fragment_s and not a.get("_gone")):
                    merged.append((a["machine_id"], a["program"], a["start_ts"], b["end_ts"] - b["start_ts"]))
                    b["_gone"] = True
                    if dry_run:
                        continue
                    self.db.execute(
                        "UPDATE cycles SET end_ts=?, duration_s=duration_s+?, run_s=run_s+?, pause_s=pause_s+?, "
                        "alarm_s=alarm_s+? WHERE id=?",
                        (b["end_ts"], b["end_ts"] - a["end_ts"] - (b.get("wait_s") or 0), b["run_s"], b["pause_s"],
                         b["alarm_s"], a["id"]))
                    self.db.execute("DELETE FROM cycles WHERE id=?", (b["id"],))
            if not dry_run:
                self.db.commit()
        if merged and not dry_run:
            self.invalidate_daily(min(m[2] for m in merged))
        return merged

    def mark_partial_cycles(self, dry_run: bool = False) -> list:
        """Repair history from before 'partial' existed: a completed cycle whose start directly follows a
        gap in the timeline (monitor not running) or an OFFLINE period only saw the tail of the part."""
        marked = []
        with self.lock:
            for c in [dict(r) for r in self.db.execute("SELECT id, machine_id, program, start_ts FROM cycles "
                                                       "WHERE result='COMPLETED'")]:
                before = self.db.execute(
                    "SELECT state FROM state_segments WHERE machine_id=? AND start_ts < ? AND "
                    "(end_ts IS NULL OR end_ts > ?) ORDER BY start_ts DESC LIMIT 1",
                    (c["machine_id"], c["start_ts"] - 2, c["start_ts"] - 3)).fetchone()
                prev = self.db.execute(
                    "SELECT end_reason, end_ts FROM cycles WHERE machine_id=? AND end_ts <= ? "
                    "ORDER BY end_ts DESC LIMIT 1", (c["machine_id"], c["start_ts"] + 1)).fetchone()
                after_lost = bool(prev and prev["end_reason"] == "CONNECTION_LOST")
                if before is None or before["state"] == "OFFLINE" or after_lost:
                    marked.append((c["machine_id"], c["program"], c["start_ts"]))
                    if not dry_run:
                        self.db.execute("UPDATE cycles SET result='PARTIAL' WHERE id=?", (c["id"],))
            if not dry_run:
                self.db.commit()
        if marked and not dry_run:
            self.invalidate_daily(min(m[2] for m in marked))
        return marked

    # ------------------------------------------------------------------ daily summary
    # One row per machine/local day/state (seconds) and per machine/day/program (counts). Built once a day
    # is complete; month/year views add the partial first/last day live. A cycle belongs to the day it ENDS.
    DAY_MARGIN_S = 900          # a day is summarised 15 min after midnight (late writes have landed)

    @staticmethod
    def day_start(t: float) -> float:
        lt = time.localtime(t)
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))

    @staticmethod
    def next_day(t: float) -> float:
        """Local midnight after the day that starts at t (DST-safe)."""
        lt = time.localtime(t + 36 * 3600)
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))

    @staticmethod
    def day_key(t: float) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(t))

    def _lean_cycles(self, t0: float, t1: float, mid: Optional[str] = None) -> list:
        q = ("SELECT machine_id,program,result,duration_s,run_s,parts,end_ts FROM cycles "
             "WHERE end_ts >= ? AND end_ts < ?")
        args: list = [t0, t1]
        if mid:
            q += " AND machine_id=?"
            args.append(mid)
        with self.lock:
            return self.db.execute(q, args).fetchall()

    def _counts(self, rows) -> dict:
        out: dict = {}
        for r in rows:
            g = out.setdefault((r["machine_id"], r["program"] or "?"),
                               {"cycles": 0, "completed": 0, "aborted": 0, "parts": 0, "last_end": 0.0})
            g["cycles"] += 1
            g["last_end"] = max(g["last_end"], r["end_ts"])
            if r["result"] == "COMPLETED":
                g["completed"] += 1
                g["parts"] += r["parts"] or 0
            elif r["result"] == "PARTIAL":
                g["parts"] += r["parts"] or 0
            elif r["result"] == "ABORTED":
                g["aborted"] += 1
        return out

    def build_day(self, start: float) -> None:
        end = self.next_day(start)
        key = self.day_key(start)
        util = self.utilization(start, end)
        counts = self._counts(self._lean_cycles(start, end))
        with self.lock:
            self.db.execute("DELETE FROM daily_state WHERE day=?", (key,))
            self.db.execute("DELETE FROM daily_prog WHERE day=?", (key,))
            self.db.executemany("INSERT INTO daily_state VALUES (?,?,?,?)",
                                [(m, key, st, sec) for m, u in util.items() for st, sec in u.items() if sec > 0])
            self.db.executemany("INSERT INTO daily_prog VALUES (?,?,?,?,?,?,?,?)",
                                [(m, key, p, g["cycles"], g["completed"], g["aborted"], g["parts"], g["last_end"])
                                 for (m, p), g in counts.items()])
            self.db.execute("INSERT OR REPLACE INTO daily_done VALUES (?,?)", (key, time.time()))
            self.db.commit()

    def refresh_daily(self, max_days: int = 100000) -> int:
        """Summarise every complete day that isn't summarised yet. Returns the number of days built."""
        with self.lock:
            first = self.db.execute("SELECT MIN(start_ts) FROM state_segments").fetchone()[0]
            done = {r[0] for r in self.db.execute("SELECT day FROM daily_done")}
        if first is None:
            return 0
        n, d, limit = 0, self.day_start(first), time.time() - self.DAY_MARGIN_S
        while n < max_days:
            e = self.next_day(d)
            if e > limit:
                break
            if self.day_key(d) not in done:
                self.build_day(d)
                n += 1
            d = e
        return n

    def invalidate_daily(self, since: Optional[float] = None) -> None:
        """History changed (repair, migration): drop the summary (from `since`) so it is rebuilt."""
        with self.lock:
            if since is None:
                for t in ("daily_state", "daily_prog", "daily_done"):
                    self.db.execute(f"DELETE FROM {t}")
            else:
                k = self.day_key(since)
                for t in ("daily_state", "daily_prog", "daily_done"):
                    self.db.execute(f"DELETE FROM {t} WHERE day >= ?", (k,))
            self.db.commit()

    def first_ts(self) -> Optional[float]:
        """Start of the recorded history (cached - it only moves when the database is replaced)."""
        if getattr(self, "_first_ts", None) is None:
            with self.lock:
                self._first_ts = self.db.execute("SELECT MIN(start_ts) FROM state_segments").fetchone()[0]
        return self._first_ts

    def _pieces(self, t0: float, t1: float):
        """Split [t0, t1) into local days: (start, end, key, whole_day_summarised). Days before the first
        recorded data are skipped (nothing to show, and nothing to calculate)."""
        first = self.first_ts()
        if first is None:
            return
        t0 = max(t0, self.day_start(first))
        with self.lock:
            done = {r[0] for r in self.db.execute("SELECT day FROM daily_done WHERE day >= ? AND day <= ?",
                                                  (self.day_key(t0), self.day_key(t1)))}
        d = self.day_start(t0)
        while d < t1:
            e = self.next_day(d)
            a, b = max(d, t0), min(e, t1)
            key = self.day_key(d)
            yield a, b, key, (a == d and b == e and key in done)
            d = e

    def daily(self, t0: float, t1: float, mid: Optional[str] = None) -> dict:
        """{machine: {day: {"states": {state: s}, "parts": n, "completed": n, "aborted": n}}} - summary rows
        for whole summarised days, live calculation for the rest (today, the cut-off first day)."""
        out: dict = {}

        def slot(m, k):
            return out.setdefault(m, {}).setdefault(k, {"states": {}, "parts": 0, "completed": 0, "aborted": 0})
        live = []
        keys = []
        for a, b, k, whole in self._pieces(t0, t1):
            (keys if whole else live).append((a, b, k))
        if keys:
            lo, hi = keys[0][2], keys[-1][2]
            mq, ma = ("", []) if not mid else (" AND machine_id=?", [mid])
            ks = {k for _, _, k in keys}
            with self.lock:
                srows = self.db.execute("SELECT machine_id,day,state,secs FROM daily_state WHERE day>=? AND day<=?" + mq,
                                        [lo, hi] + ma).fetchall()
                prows = self.db.execute("SELECT machine_id,day,SUM(parts),SUM(completed),SUM(aborted) FROM daily_prog "
                                        "WHERE day>=? AND day<=?" + mq + " GROUP BY machine_id,day", [lo, hi] + ma).fetchall()
            for m, k, st, sec in srows:
                if k in ks:
                    slot(m, k)["states"][st] = sec
            for m, k, p, c, ab in prows:
                if k in ks:
                    x = slot(m, k)
                    x["parts"], x["completed"], x["aborted"] = p or 0, c or 0, ab or 0
        for a, b, k in live:
            for seg in self.segments(a, b, mid):
                st = slot(seg["machine_id"], k)["states"]
                st[seg["state"]] = st.get(seg["state"], 0.0) + seg["end"] - seg["start"]
            for (m, _), g in self._counts(self._lean_cycles(a, b, mid)).items():
                x = slot(m, k)
                x["parts"] += g["parts"]
                x["completed"] += g["completed"]
                x["aborted"] += g["aborted"]
        return out

    def summary(self, t0: float, t1: float) -> dict:
        """Per machine: time per state + part counts over [t0, t1), using the daily summary."""
        res: dict = {}
        for m, days in self.daily(t0, t1).items():
            r = res.setdefault(m, {"utilization": {s: 0.0 for s in STATES}, "parts": 0, "completed": 0, "aborted": 0})
            for d in days.values():
                for st, sec in d["states"].items():
                    r["utilization"][st] = r["utilization"].get(st, 0.0) + sec
                r["parts"] += d["parts"]
                r["completed"] += d["completed"]
                r["aborted"] += d["aborted"]
        return res

    @staticmethod
    def week_start(t: float) -> float:
        """Local Monday 00:00 of the ISO week that contains t (DST-safe)."""
        lt = time.localtime(t)
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - lt.tm_wday, 0, 0, 0, 0, 0, -1))

    WEEK_MIN_HISTORY = 2        # earlier weeks needed before a week can count as a record

    def week_record(self, now: Optional[float] = None, not_counted=(), groups: Optional[dict] = None) -> dict:
        """Running hours of the current ISO week (Mon-Sun, local time) against the best earlier week -
        for the whole shop, per machine and per group. Cached 60 s (the page asks every 3 s).
        not_counted: machines left out of the whole shop. groups: {group id: machine ids} -> out["groups"]."""
        now = time.time() if now is None else now
        groups = groups or {}
        sig = (int(now // 60), frozenset(not_counted), tuple((g, frozenset(v)) for g, v in groups.items()))
        hit = getattr(self, "_week_cache", None)
        if hit and hit[0] == sig:
            return hit[1]
        first = self.first_ts()
        cur = self.week_start(now)
        iso = datetime.date.fromtimestamp(now).isocalendar()
        out: dict = {"year": iso[0], "week": iso[1], "hours": 0.0, "best": None, "record": False,
                     "weeks_before": 0, "machines": {}, "groups": {}}
        if first is None:
            return out
        weeks: dict = {}                                   # (year, week) -> {machine: running s}
        for m, days in self.daily(self.week_start(first), now).items():
            for k, d in days.items():
                y, w, _ = datetime.date.fromisoformat(k).isocalendar()
                sec = d["states"].get("RUNNING", 0.0)
                if sec > 0:
                    wk = weeks.setdefault((y, w), {})
                    wk[m] = wk.get(m, 0.0) + sec
        key = (iso[0], iso[1])
        this = weeks.pop(key, {})
        before = {k: v for k, v in weeks.items() if k < key}

        def together(counts) -> dict:
            """The machines for which counts(id) is true, added up. A week in which none of them ran is no week."""
            hours = round(sum(s for m, s in this.items() if counts(m)) / 3600, 1)
            sums = {k: sum(s for m, s in v.items() if counts(m)) for k, v in before.items()}
            sums = {k: s for k, s in sums.items() if s}
            r = {"hours": hours, "best": None, "record": False, "weeks_before": len(sums)}
            if sums:
                (by, bw), bs = max(sums.items(), key=lambda kv: kv[1])
                r["best"] = {"year": by, "week": bw, "hours": round(bs / 3600, 1)}
                r["record"] = len(sums) >= self.WEEK_MIN_HISTORY and hours > r["best"]["hours"]
            return r
        out.update(together(lambda m: m not in sig[1]))
        out["groups"] = {g: together(members.__contains__) for g, members in sig[2]}
        # every machine with running hours this week or in an earlier week (the machine view shows its best
        # week even when it hasn't run yet this week)
        for m in set(this) | {m for v in before.values() for m in v}:
            sec = this.get(m, 0.0)
            mine = [(k, v[m]) for k, v in before.items() if v.get(m)]
            r = {"hours": round(sec / 3600, 1), "best": None, "record": False, "weeks_before": len(mine)}
            if mine:
                (by, bw), bv = max(mine, key=lambda kv: kv[1])
                r["best"] = {"year": by, "week": bw, "hours": round(bv / 3600, 1)}
                r["record"] = len(mine) >= self.WEEK_MIN_HISTORY and r["hours"] > r["best"]["hours"] and r["hours"] >= 1
            out["machines"][m] = r
        self._week_cache = (sig, out)
        return out

    def program_stats(self, t0: float, t1: float, mid: Optional[str] = None) -> list:
        groups: dict = {}
        for c in self._lean_cycles(t0, t1, mid):
            g = groups.setdefault((c["machine_id"], c["program"]), {"all": 0, "aborted": 0, "durs": [], "runs": [],
                                                                    "parts": 0, "last": 0})
            g["all"] += 1
            g["last"] = max(g["last"], c["end_ts"])
            if c["result"] == "COMPLETED":
                g["durs"].append(c["duration_s"])
                g["runs"].append(c["run_s"])
                g["parts"] += c["parts"] or 0
            elif c["result"] == "PARTIAL":          # a real part, but its cycle time is incomplete
                g["parts"] += c["parts"] or 0
            elif c["result"] == "ABORTED":
                g["aborted"] += 1
        out = []
        for (m, p), g in groups.items():
            d = g["durs"]
            out.append({
                "machine_id": m, "program": p, "cycles": g["all"], "completed": len(d),
                "aborted": g["aborted"], "parts": g["parts"], "last_end": g["last"],
                "median_s": statistics.median(d) if d else None,
                "min_s": min(d) if d else None, "max_s": max(d) if d else None,
                "avg_run_s": (sum(g["runs"]) / len(g["runs"])) if g["runs"] else None,
            })
        out.sort(key=lambda x: -x["last_end"])
        return out
