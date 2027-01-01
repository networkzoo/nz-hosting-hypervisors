import json
import os
import sqlite3
import time
from pathlib import Path


class EventDB:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS events(ts REAL, cluster TEXT, kind TEXT, message TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS silences(key TEXT PRIMARY KEY, until REAL, created REAL)"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS versions(cluster TEXT PRIMARY KEY, nodes TEXT, "
            "changed_at REAL, first_seen REAL, last_change TEXT)"
        )
        # Problems already alerted, so a restart neither repeats them nor loses their "recovered" message.
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS alerts(key TEXT PRIMARY KEY, kind TEXT, first REAL, last REAL, sent INTEGER)"
        )
        # Clusters added from the web page (config.yaml clusters are never stored here).
        # `secret` is the API token secret / password, so the file is kept owner-only.
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS managed_clusters(name TEXT PRIMARY KEY, config TEXT, secret TEXT, "
            "created REAL, updated REAL)"
        )
        self.conn.commit()
        if path != ":memory:":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

    # --- clusters added from the dashboard ---
    def managed_clusters(self) -> list[dict]:
        """[{name, config: {...}, secret}] in the order they were added."""
        out = []
        for n, c, s in self.conn.execute("SELECT name, config, secret FROM managed_clusters ORDER BY created"):
            try:
                cfg = json.loads(c)
            except (TypeError, ValueError):
                continue                      # unreadable row: skip it rather than stop all polling
            if isinstance(cfg, dict):
                out.append({"name": n, "config": cfg, "secret": s or ""})
        return out

    def save_managed(self, name: str, config: dict, secret: str | None, now: float | None = None):
        """Insert or update. secret=None keeps the stored one (editing without retyping it)."""
        now = time.time() if now is None else now
        row = self.conn.execute("SELECT secret, created FROM managed_clusters WHERE name=?", (name,)).fetchone()
        if row:
            self.conn.execute("UPDATE managed_clusters SET config=?, secret=?, updated=? WHERE name=?",
                              (json.dumps(config), row[0] if secret is None else secret, now, name))
        else:
            self.conn.execute("INSERT INTO managed_clusters VALUES(?,?,?,?,?)",
                              (name, json.dumps(config), secret or "", now, now))
        self.conn.commit()

    def delete_managed(self, name: str) -> bool:
        cur = self.conn.execute("DELETE FROM managed_clusters WHERE name=?", (name,))
        self.conn.commit()
        return cur.rowcount > 0

    def add_event(self, cluster, kind, message):
        self.conn.execute("INSERT INTO events VALUES(?,?,?,?)", (time.time(), cluster, kind, message))
        self.conn.commit()

    def recent(self, limit=50):
        rows = self.conn.execute(
            "SELECT ts,cluster,kind,message FROM events ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(ts=r[0], cluster=r[1], kind=r[2], message=r[3]) for r in rows]

    # --- silences: pause notifications for one problem (until a time, or until it recovers) ---
    FOREVER = 4102444800.0   # year 2100 = "until it recovers" (the engine clears it on recovery)

    def silence(self, key: str, until: float | None, now: float | None = None):
        now = time.time() if now is None else now
        self.conn.execute("INSERT OR REPLACE INTO silences VALUES(?,?,?)",
                          (key, self.FOREVER if until is None else until, now))
        self.conn.commit()

    def unsilence(self, key: str):
        self.conn.execute("DELETE FROM silences WHERE key=?", (key,))
        self.conn.commit()

    def silences(self, now: float | None = None) -> dict:
        """{key: until} for silences still in force; expired ones are dropped."""
        now = time.time() if now is None else now
        self.conn.execute("DELETE FROM silences WHERE until <= ?", (now,))
        self.conn.commit()
        return {k: u for k, u in self.conn.execute("SELECT key, until FROM silences")}

    def is_silenced(self, key: str, now: float | None = None) -> bool:
        return key in self.silences(now)

    # --- problems we have alerted on and that haven't recovered yet ---
    def alerts(self) -> dict[str, dict]:
        """{key: {kind, first, last, sent}}; sent=False means no channel accepted the message yet."""
        return {k: {"kind": kind, "first": first, "last": last, "sent": bool(sent)}
                for k, kind, first, last, sent in self.conn.execute("SELECT key, kind, first, last, sent FROM alerts")}

    def save_alert(self, key: str, a: dict):
        self.conn.execute("INSERT OR REPLACE INTO alerts VALUES(?,?,?,?,?)",
                          (key, a["kind"], a["first"], a["last"], int(a["sent"])))
        self.conn.commit()

    def delete_alert(self, key: str):
        self.conn.execute("DELETE FROM alerts WHERE key=?", (key,))
        self.conn.commit()

    def observe_version(self, cluster: str, nodes: dict, now: float | None = None) -> dict:
        """Record what each node runs; note when it changes.

        `nodes` is {node: {"pve": "9.1.9", "kernel": "6.14.11-5-pve"}}. Only nodes seen before AND now
        are compared, so a node going offline (or joining) is not mistaken for an update. The first
        observation can't tell us when the cluster was last updated, so changed_at stays None until
        a change is actually seen.
        """
        now = time.time() if now is None else now
        row = self.conn.execute(
            "SELECT nodes, changed_at, first_seen, last_change FROM versions WHERE cluster=?", (cluster,)
        ).fetchone()
        if row is None:
            self.conn.execute("INSERT INTO versions VALUES(?,?,?,?,?)",
                              (cluster, json.dumps(nodes), None, now, ""))
            self.conn.commit()
            return {"changed_at": None, "first_seen": now, "last_change": ""}
        old, changed_at, first_seen, last_change = json.loads(row[0]), row[1], row[2], row[3]
        diffs = []
        for node, new in nodes.items():
            prev = old.get(node)
            if prev is not None and prev != new:
                parts = [f"{k} {prev.get(k, '?')} -> {new.get(k, '?')}" for k in new if prev.get(k) != new.get(k)]
                diffs.append(f"{node}: " + ", ".join(parts))
        if diffs:
            changed_at, last_change = now, "; ".join(diffs)
            self.add_event(cluster, "updated", f"{cluster}: " + last_change)
        merged = {**old, **nodes}
        if diffs or merged != old:
            self.conn.execute("UPDATE versions SET nodes=?, changed_at=?, last_change=? WHERE cluster=?",
                              (json.dumps(merged), changed_at, last_change, cluster))
            self.conn.commit()
        return {"changed_at": changed_at, "first_seen": first_seen, "last_change": last_change}
