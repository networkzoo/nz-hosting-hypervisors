"""One alert per outage, and "no answer from the site" told apart from a fault on a cluster that answers."""
import socket

import httpx
import pytest

import app.alerts as alerts_mod
from app.alerts import AlertEngine, DeliveryError
from app.collectors import poll
from app.config import ClusterConfig, Config, load_config
from app.store import EventDB

HOUR = 3600
GONE = {"reachable": False, "no_answer": True, "error": "ConnectTimeout", "nodes": []}
FAULT = {"reachable": False, "no_answer": False, "error": "HTTP 502", "nodes": []}
UP = {"reachable": True, "nodes": [{"name": "n1", "online": True}]}


@pytest.fixture
def t(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(alerts_mod.time, "time", lambda: now[0])
    return now


def mk(db=None, **cfg):
    sent = []
    async def notify(kind, cluster, msg, **kw): sent.append((kind, msg))
    return AlertEngine(Config(**{"fail_threshold": 2, **cfg}), db or EventDB(":memory:"), notify), sent


async def run(eng, t, *results, step=60):
    for r in results:
        await eng.evaluate("c", r)
        t[0] += step


async def test_week_long_outage_is_one_alert_and_one_recovery(t):
    eng, sent = mk(repeat_hours=1)
    await run(eng, t, *[GONE] * 168, step=HOUR)
    assert [k for k, _ in sent] == ["unreachable"] and "VPN tunnel" in sent[0][1]
    await run(eng, t, UP)
    assert [k for k, _ in sent] == ["unreachable", "recovered"]
    await run(eng, t, GONE, GONE)                      # a new outage is a new alert
    assert len(sent) == 3


async def test_site_back_but_cluster_not_is_one_more_alert(t):
    eng, sent = mk()
    await run(eng, t, GONE, GONE, FAULT, GONE, FAULT)   # a single odd poll is a blip
    assert [k for k, _ in sent] == ["unreachable"]
    await run(eng, t, FAULT, FAULT, GONE, GONE, FAULT, FAULT)
    assert [k for k, _ in sent] == ["unreachable", "down"]


async def test_alternating_failures_still_reach_the_threshold(t):
    eng, sent = mk()
    await run(eng, t, FAULT, GONE)
    assert len(sent) == 1


async def test_bad_drives_still_repeat(t):
    eng, sent = mk(fail_threshold=1)
    await run(eng, t, *[{**UP, "drives_unhealthy": 1}] * 3, step=HOUR)
    assert len(sent) == 3


async def test_restart_neither_repeats_nor_forgets(t, tmp_path):
    path = str(tmp_path / "e.db")
    eng, _ = mk(EventDB(path))
    await run(eng, t, GONE, GONE)
    eng, sent = mk(EventDB(path))
    await run(eng, t, GONE, GONE, GONE)
    assert sent == []
    await run(eng, t, UP)
    assert [k for k, _ in sent] == ["recovered"] and EventDB(path).alerts() == {}


async def test_removed_cluster_is_forgotten_in_the_db_too(t):
    eng, _ = mk()
    await run(eng, t, GONE, GONE)
    eng.sync_clusters([])
    assert eng.alerted == {} and eng.db.alerts() == {}


@pytest.mark.parametrize("delivered,tries", [(False, 3), (True, 1)])
async def test_undelivered_alert_is_retried_but_a_partly_delivered_one_is_not(t, delivered, tries):
    calls = []
    async def notify(*a, **kw):
        calls.append(a)
        if len(calls) < 3: raise DeliveryError("x", delivered)
    eng = AlertEngine(Config(fail_threshold=1), EventDB(":memory:"), notify)
    await run(eng, t, *[GONE] * 30)
    assert len(calls) == tries and len(eng.db.recent()) == 1


def test_no_answer_card_is_amber_and_still_mentions():
    eng, _ = mk(webhook_format="teams", teams_mention=["a@b.c"])
    card = eng.webhook_payload("unreachable", "m", "c", key="c|cluster")["attachments"][0]["content"]
    assert card["body"][0]["text"].endswith("NO ANSWER") and card["body"][0]["color"] == "Warning" and "msteams" in card


# ---------- which failures count as "no answer" ----------
def px(url, **kw):
    return ClusterConfig("c", "proxmox", url, token_id="x", token_secret="y", **kw)


@pytest.mark.parametrize("exc,expected", [
    (httpx.ConnectTimeout("t"), True), (httpx.ConnectError("no route to host"), True),
    (httpx.ReadTimeout("t"), False), (httpx.RemoteProtocolError("x"), False)])
async def test_no_answer_by_error(exc, expected):
    def h(req): raise exc
    async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as c:
        assert (await poll(px("https://a"), c))["no_answer"] is expected


async def test_one_address_answering_means_the_site_is_up():
    def h(req):
        if req.url.host == "a": raise httpx.ConnectTimeout("t")
        return httpx.Response(502, request=req)
    async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as c:
        assert (await poll(px("https://a", fallback_urls=["https://b"]), c))["no_answer"] is False


async def test_real_refused_connection_is_an_answer():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
    async with httpx.AsyncClient(trust_env=False) as c:
        r = await poll(px(f"https://127.0.0.1:{port}"), c)
    assert r["reachable"] is False and r["no_answer"] is False


def test_config_default_and_override(tmp_path):
    f = tmp_path / "c.yaml"
    f.write_text("alerts: {repeat_hours: 1}\n"); assert load_config(f).offline_repeat_hours == 0
    f.write_text("alerts: {offline_repeat_hours: 6}\n"); assert load_config(f).offline_repeat_hours == 6
