"""Machine groups: free lists of machines (a machine can be in any number of them), and which machines count in the
numbers of "All machines". Only about what the dashboard shows: the machines and their history don't change.
Stored in data/groups.json, not in config.toml, so a change never reconnects a machine."""
import json
import os
import threading

MAX_GROUPS, MAX_NAME = 30, 40


class Groups:
    def __init__(self, data_dir: str, name: str = "groups.json"):
        self.path = os.path.join(data_dir, name)
        self.lock = threading.Lock()
        self.cfg = {"groups": [], "not_counted": [], "next": 1}
        try:
            with open(self.path, encoding="utf-8") as f:
                self.cfg = {**self.cfg, **json.load(f)}
        except (OSError, ValueError):
            pass

    def get(self) -> dict:
        """{"groups": [{"id", "name", "machines": [id]}], "not_counted": [id]}"""
        with self.lock:
            return {"groups": [dict(g) for g in self.cfg["groups"]], "not_counted": list(self.cfg["not_counted"])}

    def machines(self, gid: str):
        """The machine IDs of a group, or None when there is no such group (any more)."""
        return next((g["machines"] for g in self.get()["groups"] if g["id"] == gid), None)

    def save(self, new: dict) -> dict:
        def ids(x):
            if not isinstance(x, list):
                raise ValueError("a list of machines is needed")
            return list(dict.fromkeys(str(i) for i in x))
        rows = new.get("groups")
        if not isinstance(rows, list) or not all(isinstance(g, dict) for g in rows):
            raise ValueError("a list of groups is needed")
        if len(rows) > MAX_GROUPS:
            raise ValueError(f"at most {MAX_GROUPS} groups")
        with self.lock:
            known, nxt = {g["id"] for g in self.cfg["groups"]}, self.cfg["next"]
            out, names = [], {"all machines"}
            for g in rows:
                name = " ".join(str(g.get("name") or "").split())
                if not name:
                    raise ValueError("give every group a name")
                if len(name) > MAX_NAME:
                    raise ValueError(f"{name[:MAX_NAME]}…: a name can have at most {MAX_NAME} characters")
                if name.lower() in names:
                    raise ValueError(f"there is already a group called {name}")
                names.add(name.lower())
                gid = g.get("id")
                if gid in known:
                    known.discard(gid)
                else:                          # never an ID that was used before: it can be in a bookmark
                    gid, nxt = f"g{nxt}", nxt + 1
                out.append({"id": gid, "name": name, "machines": ids(g.get("machines", []))})
            c = {"groups": out, "not_counted": ids(new.get("not_counted", [])), "next": nxt}
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(c, f, indent=1, ensure_ascii=False)
            os.replace(self.path + ".tmp", self.path)
            self.cfg = c
        return self.get()
