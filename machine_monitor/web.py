"""Dashboard web server (standard library only - no internet/CDN needed on the shop floor)."""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import shutil
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .store import Store

log = logging.getLogger("web")

STATIC = os.path.join(os.path.dirname(__file__), "static")


_CACHE: dict = {}


_CFG_ORDER = [None, []]          # (mtime of config.toml, machine IDs in its order)


def cached(key, fn, span: float):
    """Periods longer than 2 days: reuse a result for up to 60 s (the end of the period is rounded to the
    minute so the 3-second refreshes hit the same entry). Short periods are always calculated fresh."""
    if span <= 2 * 86400:
        return fn()
    key = tuple(round(k / 60) if isinstance(k, float) else k for k in key)
    now = time.time()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < 60:
        return hit[1]
    val = fn()
    if len(_CACHE) > 50:
        _CACHE.clear()
    _CACHE[key] = (now, val)
    return val


def make_handler(store: Store, plc_jobs=None, transfers=None, about=None, settings=None, defaults=None,
                 notifier=None, groups=None, storage=None):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype: str, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _margin(self, mid) -> float:
            """tool_life_margin (%) of a machine, else [defaults]; 0 if not set."""
            val = (defaults or {}).get("tool_life_margin", 0)
            if settings is not None:
                try:
                    import tomllib
                    with open(settings.cfg_path, "rb") as f:
                        for m in tomllib.load(f).get("machine", []):
                            if str(m.get("id")) == str(mid) and "tool_life_margin" in m:
                                val = m["tool_life_margin"]
                except Exception:
                    log.exception("tool_life_margin")
            try:
                return max(0.0, min(100.0, float(val or 0)))
            except (TypeError, ValueError):
                return 0.0

        def _of_group(self, q, fetch, key=None, limit=None) -> list:
            """Rows for ?machine=, for the machines of ?group=, or for all machines. Per machine, so that a limit
            counts the rows of the group and not those of the other machines."""
            mid = q.get("machine") or None
            only = groups.machines(q.get("group", "")) if groups and not mid else None
            if only is None:
                return fetch(mid)
            rows = sorted((r for m in only for r in fetch(m)), key=lambda r: -(r[key] or 0))
            return rows[:limit]

        def _machine_order(self, order: list):
            """Sort key for All machines: the order chosen in Settings, then the order of config.toml (so a new machine
            goes to the end), then the ID with its number as a number (m2 before m10)."""
            pos = {mid: i for i, mid in enumerate(order)}
            cfg = []
            if settings is not None:
                try:
                    mt = os.path.getmtime(settings.cfg_path)
                    if _CFG_ORDER[0] != mt:            # read config.toml again only when it changed
                        _CFG_ORDER[:] = [mt, [m["id"] for m in settings.machines()["machines"]]]
                    cfg = _CFG_ORDER[1]
                except (OSError, ValueError, KeyError):
                    cfg = []
            cpos = {mid: i for i, mid in enumerate(cfg)}
            nat = lambda s: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", str(s))]
            return lambda m: (pos.get(m["id"], len(pos) + cpos.get(m["id"], len(cpos))), nat(m["id"]))

        def _json(self, obj):
            self._send(200, json.dumps(obj, default=str).encode(), "application/json")

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            now = time.time()
            t1 = float(q.get("to", now))
            t0 = float(q.get("from", t1 - 24 * 3600))
            mid = q.get("machine") or None
            try:
                if u.path in ("/", "/index.html"):
                    with open(os.path.join(STATIC, "index.html"), "rb") as f:
                        return self._send(200, f.read(), "text/html; charset=utf-8")
                if u.path == "/api/about":
                    return self._json(about)
                if u.path == "/api/overview":
                    # long periods come from the daily summary; cached briefly (the page asks every 3 s)
                    summ = cached(("summary", t0, t1), lambda: store.summary(t0, t1), t1 - t0)
                    out = []
                    for m in store.machines():
                        sm = summ.get(m["id"], {})
                        m["utilization"] = sm.get("utilization", {})
                        m["parts"] = sm.get("parts", 0)
                        m["completed"] = sm.get("completed", 0)
                        m["aborted"] = sm.get("aborted", 0)
                        m["stale"] = (now - (m["updated_ts"] or 0)) > 30
                        m.update(store.typical(m["id"], (m.get("live") or {}).get("program")))
                        live = m.get("live") or {}
                        m.update(cached(("toolstat", m["id"], live.get("program"), live.get("tool_group"), live.get("tool")),
                                        lambda: store.tool_status(m["id"], live.get("program"), live), 1e9))
                        out.append(m)
                    grp = groups.get() if groups else {"groups": [], "not_counted": [], "order": []}
                    out.sort(key=self._machine_order(grp.get("order") or []))
                    try:
                        week = store.week_record(now, grp["not_counted"], {g["id"]: g["machines"] for g in grp["groups"]})
                    except Exception:
                        log.exception("week record")
                        week = None
                    return self._json({"now": now, "from": t0, "to": t1, "machines": out, "week": week, **grp})
                if u.path == "/api/program-tools":
                    if not mid or not q.get("program"):
                        return self._send(400, b'{"error": "machine and program required"}', "application/json")
                    return self._json({"tools": store.program_tools(mid, q["program"]),
                                       "groups": list(store.tool_life_now(mid).values())})
                if u.path == "/api/plan/programs":
                    if not mid:
                        return self._send(400, b'{"error": "machine required"}', "application/json")
                    return self._json({"programs": store.plan_programs(mid, (q.get("q") or "").strip()[:60]),
                                       "margin_pct": self._margin(mid),
                                       "has_tool_life": bool(store.tool_life_now(mid))})
                if u.path == "/api/plan":
                    if not mid:
                        return self._send(400, b'{"error": "machine required"}', "application/json")
                    try:
                        items = [(str(p), int(n)) for p, n in json.loads(q.get("items") or "[]")][:30]
                    except (ValueError, TypeError):
                        return self._send(400, b'{"error": "items: [[program, parts], ...]"}', "application/json")
                    return self._json(store.plan_run(mid, items, self._margin(mid)))
                if u.path == "/api/daily":
                    return self._json(cached(("daily", t0, t1, mid), lambda: store.daily(t0, t1, mid), t1 - t0))
                if u.path == "/api/timeline":
                    return self._json(store.segments(t0, t1, mid))
                if u.path == "/api/cycles":
                    n = int(q.get("limit", 300))
                    return self._json(self._of_group(q, lambda m: store.cycles(t0, t1, m, q.get("program"), n), "start_ts", n))
                if u.path == "/api/search":
                    return self._json(self._of_group(q, lambda m: store.search_programs(q.get("q", ""), m), "last_ts", 200))
                if u.path == "/api/plc-fetch":
                    if not plc_jobs or not mid:
                        return self._json({"supported": False})
                    return self._json(plc_jobs.status(mid))
                if u.path.startswith("/api/transfer"):
                    return self._transfer_get(u.path, q, mid)
                if u.path == "/api/admin":
                    return self._json({"available": settings is not None,
                                       "password_set": bool(settings and settings.admin.is_set())})
                if u.path == "/api/settings":
                    self._admin()
                    # history: every machine the database knows (also removed ones), so Add machine never suggests their ID
                    return self._json({**settings.machines(),
                                       "history": [{"id": m["id"], "name": m.get("name")} for m in store.machines()]})
                if u.path == "/api/groups":
                    self._admin()
                    if groups is None:
                        return self._json({"available": False})
                    # str: a name in config.toml can also be a number (name = 2600)
                    return self._json({"available": True, **groups.page(), "machines": [
                        {"id": m["id"], "name": str(m["values"].get("name") or m["id"]), "control": m["control"]} for m in settings.machines()["machines"]]})
                if u.path == "/api/storage":
                    self._admin()
                    if storage is None:
                        return self._json({"available": False})
                    return self._json({"available": True, **storage.report(fresh=q.get("fresh") == "1")})
                if u.path == "/api/notify":
                    self._admin()
                    if notifier is None:
                        return self._json({"available": False})
                    return self._json({"available": True, **notifier.settings()})
                if u.path == "/api/alarms":
                    if not mid:
                        return self._send(400, b'{"error": "machine required"}', "application/json")
                    return self._json(store.alarms(mid, t0, t1, int(q.get("limit", 50))))
                if u.path == "/api/programs":
                    rows = cached(("programs", t0, t1, mid), lambda: store.program_stats(t0, t1, mid), t1 - t0)
                    only = groups.machines(q.get("group", "")) if groups and not mid else None
                    return self._json(rows if only is None else [r for r in rows if r["machine_id"] in only])
                if u.path == "/api/cycles.csv":
                    rows = self._of_group(q, lambda m: store.cycles(t0, t1, m, q.get("program"), 100000), "start_ts")
                    buf = io.StringIO()
                    w = csv.writer(buf, delimiter=";")
                    cols = ["machine_id", "program", "start", "end", "cycle_time_s", "run_s", "pause_s",
                            "alarm_s", "wait_s", "result", "end_reason", "parts", "program_source", "subprograms"]
                    w.writerow(cols)
                    for r in rows:
                        w.writerow([r["machine_id"], r["program"],
                                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["start_ts"])),
                                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["end_ts"])),
                                    round(r["duration_s"], 1), round(r["run_s"], 1), round(r["pause_s"], 1),
                                    round(r["alarm_s"], 1), round(r["wait_s"] or 0, 1), r["result"], r["end_reason"],
                                    r["parts"], r["program_source"],
                                    " ".join(f"{k}({round(v)}s)" for k, v in (r["sub_times"] or {}).items())
                                    or " ".join(r["subprograms"])])
                    return self._send(200, buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8",
                                      {"Content-Disposition": "attachment; filename=cycles.csv"})
                self._send(404, b"not found", "text/plain")
            except PermissionError as e:
                self._send(403, json.dumps({"error": str(e)}).encode(), "application/json")
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}).encode(), "application/json")

        # ---------------------------------------------------------------- settings (admin password)
        def _admin(self):
            if settings is None:
                raise PermissionError("settings are not available")
            settings.admin.check(self.headers.get("X-Admin-Token", ""))

        def _settings_post(self, path, body):
            if settings is None:
                raise PermissionError("settings are not available")
            adm = settings.admin
            if path == "/api/admin/setup":
                return self._json({"token": adm.setup(str(body.get("password", "")), self.client_address[0])})
            if path == "/api/admin/login":
                return self._json({"token": adm.login(str(body.get("password", "")), self.client_address[0])})
            if path == "/api/admin/logout":
                adm.logout(self.headers.get("X-Admin-Token", ""))
                return self._json({"ok": True})
            self._admin()
            if path == "/api/settings/machine":
                return self._json(settings.save(body))
            if path == "/api/settings/delete":
                return self._json(settings.delete(str(body.get("id", ""))))
            if path == "/api/settings/test":
                return self._json(settings.test(body, defaults))
            if path == "/api/settings/groups":
                if groups is None:
                    raise PermissionError("machine groups are not available")
                groups.save(body)
                return self._json(groups.page())
            if path in ("/api/settings/notify", "/api/settings/notify-test"):
                if notifier is None:
                    raise PermissionError("notifications are not available")
                if path.endswith("-test"):
                    return self._json(notifier.test(body))
                return self._json(notifier.save(body))
            return self._send(404, b"not found", "text/plain")

        # ---------------------------------------------------------------- program transfer
        def _transfer_get(self, path, q, mid):
            if not transfers:
                return self._json({"supported": False})
            if path == "/api/transfer":
                return self._json(transfers.info(mid))
            if path == "/api/transfer/roots":
                return self._json(transfers.roots(mid))
            if path == "/api/transfer/list":
                return self._json(transfers.list(mid, q.get("path", "")))
            if path == "/api/transfer/source":
                return self._json(transfers.source_list(mid, q.get("path", "")))
            if path == "/api/transfer/history":
                return self._json(transfers.history(mid, int(q.get("limit", 30))))
            if path == "/api/transfer/job":
                return self._json(transfers.job(q.get("id", "")))
            if path == "/api/transfer/download":
                got = transfers.job_file(q.get("id", ""))
                if not got:
                    return self._send(404, b"not ready", "text/plain")
                fp, name = got
                size = os.path.getsize(fp)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                safe = "".join(c if c.isalnum() or c in "._- " else "_" for c in name) or "program"
                self.send_header("Content-Disposition", f'attachment; filename="{safe}"')
                self.end_headers()
                with open(fp, "rb") as f:
                    shutil.copyfileobj(f, self.wfile, 64 * 1024)
                return None
            return self._send(404, b"not found", "text/plain")

        def _transfer_send(self, q):
            """Raw file body (application/octet-stream), streamed to a temp file on the monitor."""
            if not transfers:
                return self._send(400, b'{"error": "not available"}', "application/json")
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                raise ValueError("empty file")
            if n > transfers.max_bytes:
                raise ValueError(f"file is larger than {transfers.max_bytes // 1048576} MB")
            tmp = transfers.new_upload_path()
            left = n
            with open(tmp, "wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(left, 256 * 1024))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            if left:
                os.remove(tmp)
                raise ValueError("upload was interrupted")
            return self._json(transfers.start_send(
                q.get("machine", ""), q.get("folder", ""), q.get("name", ""), tmp,
                q.get("overwrite") in ("1", "true"), self.headers.get("X-Transfer-Pin", ""),
                self.client_address[0]))

        def do_POST(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path == "/api/transfer/send":
                    return self._transfer_send(q)
                n = max(0, int(self.headers.get("Content-Length") or 0))
                if n > (200_000 if u.path == "/api/settings/groups" else 20_000):      # groups: every group with all its machines
                    self.rfile.read(min(n, 1_000_000))         # so the browser gets to see the answer
                    raise ValueError("this is too much to save at once")
                body = json.loads(self.rfile.read(n) or b"{}")
                if u.path.startswith(("/api/admin/", "/api/settings/")):
                    return self._settings_post(u.path, body)
                if u.path == "/api/plc-fetch":
                    if not plc_jobs:
                        return self._send(400, b'{"error": "not available"}', "application/json")
                    # the PLC code number is only used for this one login; it is not stored or logged
                    return self._json(plc_jobs.start(str(body.get("machine", "")), str(body.get("password", ""))))
                if u.path == "/api/transfer/fetch":
                    if not transfers:
                        return self._send(400, b'{"error": "not available"}', "application/json")
                    return self._json(transfers.start_fetch(str(body.get("machine", "")), str(body.get("path", "")),
                                                            self.client_address[0]))
                if u.path == "/api/transfer/send-source":
                    if not transfers:
                        return self._send(400, b'{"error": "not available"}', "application/json")
                    return self._json(transfers.start_send_source(
                        str(body.get("machine", "")), str(body.get("folder", "")), str(body.get("file", "")),
                        bool(body.get("overwrite")), self.headers.get("X-Transfer-Pin", ""), self.client_address[0]))
                if u.path == "/api/transfer/replace":
                    if not transfers:
                        return self._send(400, b'{"error": "not available"}', "application/json")
                    return self._json(transfers.replace(str(body.get("id", "")),
                                                        self.headers.get("X-Transfer-Pin", ""), self.client_address[0]))
                self._send(404, b"not found", "text/plain")
            except PermissionError as e:
                self._send(403, json.dumps({"error": str(e)}).encode(), "application/json")
            except ValueError as e:
                self._send(400, json.dumps({"error": str(e)}).encode(), "application/json")
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}).encode(), "application/json")

    return H


def serve(store: Store, host: str, port: int, plc_jobs=None, transfers=None, source_url=None,
          settings=None, defaults=None, notifier=None, groups=None, storage=None) -> ThreadingHTTPServer:
    from . import __version__, LICENSE, SOURCE_URL
    about = {"version": __version__, "license": LICENSE, "source_url": source_url or SOURCE_URL}
    srv = ThreadingHTTPServer((host, port), make_handler(store, plc_jobs, transfers, about, settings, defaults,
                                                            notifier, groups, storage))
    srv.daemon_threads = True
    return srv
