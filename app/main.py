import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import managed
from .alerts import AlertEngine
from .collectors import poll
from .deadman import ping as deadman_ping
from .config import ClusterConfig, load_config
from .store import EventDB

STATIC = Path(__file__).parent / "static"
state: dict[str, dict] = {}


log = logging.getLogger("poller")


def annotate_updates(cfg, c, r, db, now):
    """Work out 'last updated' and whether this cluster is overdue. Scale is tracked for display only."""
    info = db.observe_version(c.name, r["versions"], now)
    r["updated_at"], r["tracking_since"], r["last_change"] = info["changed_at"], info["first_seen"], info["last_change"]
    limit = cfg.stale_days if c.stale_days is None else c.stale_days
    if c.type == "proxmox" and limit > 0:
        days = (now - (info["changed_at"] or info["first_seen"])) / 86400
        r["days_since_update"], r["stale_limit"], r["stale"] = days, limit, days >= limit


def all_clusters(cfg, db) -> list[ClusterConfig]:
    """config.yaml clusters, then the ones added from the page. A config.yaml name always wins."""
    out = list(cfg.clusters)
    names = {c.name for c in out}
    if db is None or not getattr(cfg, "ui_cluster_management", True):
        return out
    for row in db.managed_clusters():
        if row["name"] in names:
            continue
        try:
            out.append(managed.to_cluster_config(row["name"], row["config"], row["secret"]))
        except Exception:  # noqa: BLE001 - one bad row must not stop the others being polled
            log.exception("skipping dashboard-added cluster %r: bad stored settings", row["name"])
    return out


async def process_result(cfg, engine, db, c, r, source="config"):
    prev = state.get(c.name, {})
    now = time.time()
    # With fallback_urls, point the page's Open/Updates buttons at whichever node answered.
    live = r.get("polled_url") or c.url
    r["name"], r["type"], r["link"], r["url"] = c.name, c.type, c.link or live, live
    r["ssh_user"] = c.ssh_user
    r["source"] = source
    r["checked_at"] = now
    r["last_ok"] = now if r["reachable"] else prev.get("last_ok")
    if r["reachable"] and r.get("versions"):
        annotate_updates(cfg, c, r, db, now)
    elif prev.get("updated_at") is not None or prev.get("tracking_since"):
        # unreachable right now: keep showing the last known update info, but don't judge staleness
        for k in ("updated_at", "tracking_since", "last_change"):
            r[k] = prev.get(k)
    r["problems"] = engine.problems(c.name, r)
    if r["reachable"] and r.get("failed_urls"):
        # Up through a fallback, so no alert, but say which address went quiet (node down, IP changed).
        dead = ", ".join(f["url"] for f in r["failed_urls"])
        r["problems"].append({"key": f"{c.name}:address", "warn": True,
                              "text": f"{c.name}: answering via {r['polled_url']}; not answering: {dead}"})
    elif r["reachable"]:
        db.unsilence(f"{c.name}:address")     # the main address answers again: "silence until fixed" is done
    state[c.name] = r
    await engine.evaluate(c.name, r)


async def poll_cycle(cfg, engine, db):
    clusters = all_clusters(cfg, db)
    from_config = {c.name for c in cfg.clusters}
    engine.sync_clusters(clusters)
    for gone in set(state) - {c.name for c in clusters}:     # removed from the page since the last cycle
        state.pop(gone, None)
    results = await asyncio.gather(*(poll(c) for c in clusters))
    still = {c.name for c in all_clusters(cfg, db)}           # removed from the page while we were polling?
    for c, r in zip(clusters, results):
        if c.name not in still:
            state.pop(c.name, None)
            continue
        await process_result(cfg, engine, db, c, r, "config" if c.name in from_config else "dashboard")


async def poll_loop(cfg, engine, db):
    while True:
        try:
            await poll_cycle(cfg, engine, db)
        except Exception:  # noqa: BLE001 - keep polling; the watcher hears about it below
            log.exception("poll cycle failed")
            await deadman_ping(cfg.deadman_url, fail=True)   # crashed cycle: alert now, not after the grace time
        else:
            await deadman_ping(cfg.deadman_url)              # only reached when a whole cycle completed
        await asyncio.sleep(cfg.poll_interval)


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = load_config(os.environ.get("CONFIG", "config.yaml"))
    db = EventDB(cfg.db_path)
    engine = AlertEngine(cfg, db)
    app.state.db, app.state.cfg, app.state.engine = db, cfg, engine
    task = asyncio.create_task(poll_loop(cfg, engine, db))
    yield
    task.cancel()


app = FastAPI(title="Hypervisor Fleet Dashboard", lifespan=lifespan)


def with_silences(c: dict, silenced: dict) -> dict:
    out = dict(c)
    out["problems"] = [dict(p, silenced_until=silenced.get(p["key"])) for p in c.get("problems", [])]
    return out


@app.get("/api/clusters")
def clusters():
    silenced = app.state.db.silences(time.time())
    return [with_silences(c, silenced) for c in sorted(state.values(), key=lambda c: c["name"])]


class SilenceIn(BaseModel):
    key: str
    hours: float | None = None   # None = until the problem recovers


def _require_xhr(x_requested_with: str | None):
    # A custom header can't be sent by a cross-site form, so this blocks drive-by requests that
    # would otherwise ride on the browser's saved login.
    if x_requested_with != "dashboard":
        raise HTTPException(403, "missing X-Requested-With: dashboard")


@app.post("/api/silence")
def silence(body: SilenceIn, x_requested_with: str | None = Header(None)):
    _require_xhr(x_requested_with)
    if not body.key or len(body.key) > 300:
        raise HTTPException(400, "bad key")
    if body.hours is not None and not (0 < body.hours <= 24 * 30):
        raise HTTPException(400, "hours must be between 0 and 720")
    until = None if body.hours is None else time.time() + body.hours * 3600
    app.state.db.silence(body.key, until)
    return {"ok": True, "until": until}


@app.post("/api/unsilence")
def unsilence(body: SilenceIn, x_requested_with: str | None = Header(None)):
    _require_xhr(x_requested_with)
    app.state.db.unsilence(body.key)
    return {"ok": True}


@app.get("/api/events")
def events():
    return app.state.db.recent()


@app.get("/api/clusters/{name}")
def cluster(name: str):
    if name not in state:
        raise HTTPException(404)
    return state[name]


# ---------- clusters added from the page ----------
def _manage_guard(x_requested_with):
    _require_xhr(x_requested_with)
    if not app.state.cfg.ui_cluster_management:
        raise HTTPException(403, "adding clusters from the page is turned off (ui_cluster_management: false)")


def _stored(name):
    return next((r for r in app.state.db.managed_clusters() if r["name"] == name), None)


def _saved_secret(b: managed.ClusterIn, row: dict | None) -> str:
    """The stored secret, but only for the same cluster address(es) it was saved with. Otherwise a blank
    secret field on an edited address would send the saved token to whatever address was typed."""
    if not row:
        return ""
    cfg = row["config"]
    same = (cfg.get("type") == b.type and managed._clean_url(cfg.get("url", "")) == b.url
            and [managed._clean_url(u) for u in cfg.get("fallback_urls") or []] == b.fallback_urls)
    if not same:
        raise HTTPException(400, "the address or type changed: type the token secret / password again, so the saved "
                                 "one is never sent to a different address")
    return row["secret"]


@app.get("/api/manage")
def manage_list():
    cfg, db = app.state.cfg, app.state.db
    out = [managed.public_view(c, "config") for c in cfg.clusters]
    names = {c.name for c in cfg.clusters}
    for r in db.managed_clusters():
        if r["name"] not in names:
            out.append(managed.public_view(managed.to_cluster_config(r["name"], r["config"], ""), "dashboard",
                                           bool(r["secret"])))
    return {"enabled": cfg.ui_cluster_management, "clusters": out}


class TestIn(managed.ClusterIn):
    existing: str | None = None     # editing: use this stored cluster's secret when none is typed


async def _try(b: managed.ClusterIn, secret: str) -> dict:
    c = managed.to_cluster_config(b.name, managed.stored_config(b), secret)
    r = await poll(c)
    hint = ""
    err = (r.get("error", "") or "").split("\n")[0]     # httpx adds a second "for more information" line
    if not r["reachable"]:
        if "401" in err:
            hint = "Reached the cluster, but the token/password was refused. Check the token id and secret."
        elif "403" in err:
            hint = "Logged in, but not allowed to read. Re-run the node script to re-apply the read-only role."
        elif any(w in err for w in ("ConnectError", "Timeout", "timed out")):
            hint = "No answer from that address. Check the address and port, and the route/firewall from the dashboard VM."
        elif "CERTIFICATE" in err.upper() or "SSL" in err.upper():
            hint = "Certificate check failed. Untick 'Verify certificate' for a self-signed cluster."
    return {"ok": r["reachable"], "error": err, "hint": hint, "version": r.get("version", ""),
            "nodes": [{"name": n["name"], "online": n["online"]} for n in r.get("nodes", [])],
            "polled_url": r.get("polled_url", ""), "result": r, "cluster": c}


@app.post("/api/manage/test")
async def manage_test(body: TestIn, x_requested_with: str | None = Header(None)):
    _manage_guard(x_requested_with)
    b = managed.normalise(body)
    errs = [e for e in managed.validate(b, set(), editing=True) if not e.startswith("name")]
    if errs:
        raise HTTPException(400, "; ".join(errs))
    secret = b.secret
    if not secret and body.existing:
        secret = _saved_secret(b, _stored(body.existing))
    if not secret:
        raise HTTPException(400, "type the token secret / password to test")
    t = await _try(b, secret)
    return {k: v for k, v in t.items() if k not in ("result", "cluster")}


class SaveIn(managed.ClusterIn):
    skip_test: bool = False


async def _save(b: managed.ClusterIn, skip_test: bool, editing: bool):
    cfg, db, engine = app.state.cfg, app.state.db, app.state.engine
    taken = {c.name for c in all_clusters(cfg, db)}
    errs = managed.validate(b, taken, editing=editing)
    if errs:
        raise HTTPException(400, "; ".join(errs))
    secret = b.secret or _saved_secret(b, _stored(b.name))
    t = await _try(b, secret)
    if not t["ok"] and not skip_test:
        raise HTTPException(422, "connection test failed: " + (t["hint"] + " (" + t["error"] + ")" if t["hint"] else t["error"]))
    db.save_managed(b.name, managed.stored_config(b), b.secret or None)
    engine.sync_clusters(all_clusters(cfg, db))
    await process_result(cfg, engine, db, t["cluster"], t["result"], "dashboard")   # card shows up straight away
    log.warning("cluster %r %s from the page", b.name, "updated" if editing else "added")
    return {"ok": True, "tested": t["ok"], "error": t["error"]}


@app.post("/api/manage/clusters")
async def manage_add(body: SaveIn, x_requested_with: str | None = Header(None)):
    _manage_guard(x_requested_with)
    return await _save(managed.normalise(body), body.skip_test, editing=False)


@app.put("/api/manage/clusters/{name}")
async def manage_edit(name: str, body: SaveIn, x_requested_with: str | None = Header(None)):
    _manage_guard(x_requested_with)
    if not _stored(name):
        raise HTTPException(404, f"{name!r} wasn't added from the page (config.yaml clusters are changed with cluster_config.py)")
    b = managed.normalise(body)
    if b.name != name:
        raise HTTPException(400, "renaming isn't supported here: remove the cluster and add it again")
    return await _save(b, body.skip_test, editing=True)


@app.delete("/api/manage/clusters/{name}")
def manage_remove(name: str, x_requested_with: str | None = Header(None)):
    _manage_guard(x_requested_with)
    if not app.state.db.delete_managed(name):
        raise HTTPException(404, f"{name!r} wasn't added from the page (config.yaml clusters are changed with cluster_config.py)")
    state.pop(name, None)
    app.state.engine.sync_clusters(all_clusters(app.state.cfg, app.state.db))
    log.warning("cluster %r removed from the page", name)
    return {"ok": True}


@app.get("/mute")
def mute_page():
    """Target of the Silence buttons on alert cards. Only shows a confirm page: the silence itself is
    the usual POST /api/silence (custom header required), sent when you press Confirm."""
    return FileResponse(STATIC / "mute.html")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
