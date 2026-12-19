"""A cluster can list several node addresses: url first, then fallback_urls."""
import importlib.util
import pathlib
import sys

import httpx
import pytest

import app.main as main_mod
from app.alerts import AlertEngine
from app.collectors import poll
from app.config import ClusterConfig, Config, load_config
from app.store import EventDB
from tests.test_app import pve_handler

ROOT = pathlib.Path(__file__).resolve().parent.parent


def multi(dead=(), status=None):
    """A Proxmox API where hosts in `dead` refuse connections and `status` maps host -> HTTP error code."""
    ok = pve_handler()
    def h(req):
        if req.url.host in dead:
            raise httpx.ConnectError("connection refused")
        if status and req.url.host in status:
            return httpx.Response(status[req.url.host])
        return ok(req)
    return h


def cluster(*urls):
    return ClusterConfig("pfh", "proxmox", urls[0], token_id="u@pve!t", token_secret="s",
                         fallback_urls=list(urls[1:]))


async def run(c, handler):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await poll(c, client)


async def test_primary_answers_so_fallbacks_are_not_tried():
    seen = []
    def h(req):
        seen.append(req.url.host)
        return pve_handler()(req)
    r = await run(cluster("https://a:8006", "https://b:8006"), h)
    assert r["reachable"] and r["via"] == "https://a:8006" and r["failed_urls"] == []
    assert set(seen) == {"a"}


async def test_dead_primary_falls_back_to_the_next_node():
    r = await run(cluster("https://a:8006", "https://b:8006", "https://c:8006"), multi(dead={"a"}))
    assert r["reachable"] and r["via"] == "https://b:8006"
    assert [f["url"] for f in r["failed_urls"]] == ["https://a:8006"]
    assert "ConnectError" in r["failed_urls"][0]["error"]
    assert r["version"] == "8.2.4" and r["vms_total"] == 3


async def test_a_401_on_one_node_still_tries_the_others():
    r = await run(cluster("https://a:8006", "https://b:8006"), multi(status={"a": 401}))
    assert r["reachable"] and r["via"] == "https://b:8006"


async def test_unreachable_only_when_every_address_fails_and_the_error_names_each():
    r = await run(cluster("https://a:8006", "https://b:8006"), multi(dead={"a"}, status={"b": 401}))
    assert not r["reachable"] and r["nodes"] == []
    assert "https://a:8006: ConnectError" in r["error"] and "https://b:8006: HTTPStatusError" in r["error"]


async def test_single_address_keeps_the_old_error_text():
    r = await run(cluster("https://a:8006"), multi(dead={"a"}))
    assert not r["reachable"] and r["error"].startswith("ConnectError")


async def test_standalone_host_ssh_ip_comes_from_the_address_that_answered():
    def h(req):
        if req.url.host == "10.0.0.9":
            raise httpx.ConnectError("x")
        p = req.url.path
        if p.endswith("/version"): return httpx.Response(200, json={"data": {"version": "9"}})
        if p.endswith("/cluster/resources"):
            return httpx.Response(200, json={"data": [{"type": "node", "node": "solo", "status": "online"}]})
        return httpx.Response(403)
    r = await run(cluster("https://10.0.0.9:8006", "https://100.95.86.33:8006"), h)
    assert r["nodes"][0]["ip"] == "100.95.86.33"


def test_urls_primary_first_without_duplicates():
    assert cluster("https://a", "https://b", "https://a").urls == ["https://a", "https://b"]


def test_config_fallback_urls_list_or_single_string(tmp_path):
    f = tmp_path / "c.yaml"
    f.write_text("clusters:\n"
                 "  - {name: a, type: proxmox, url: 'https://a/', fallback_urls: ['https://b/', 'https://c']}\n"
                 "  - {name: s, type: scale, url: 'https://s', fallback_urls: 'https://t'}\n"
                 "  - {name: old, type: proxmox, url: 'https://o'}\n")
    a, s, old = load_config(f).clusters
    assert a.urls == ["https://a", "https://b", "https://c"]
    assert s.urls == ["https://s", "https://t"] and old.urls == ["https://o"]
    f.write_text("clusters:\n  - {name: a, type: proxmox, url: 'https://a', fallback_urls: ['10.0.0.2:8006']}\n")
    with pytest.raises(ValueError, match="fallback_urls"):
        load_config(f)


async def test_page_warns_while_a_fallback_is_in_use_and_links_follow_it(tmp_path, monkeypatch):
    c = cluster("https://a:8006", "https://b:8006")
    cfg = Config(db_path=str(tmp_path / "e.db"), clusters=[c])
    db = EventDB(cfg.db_path)
    engine = AlertEngine(cfg, db)
    answer = {"dead": {"a"}}
    async def fake_poll(cl):
        return await run(cl, multi(dead=answer["dead"]))
    monkeypatch.setattr(main_mod, "poll", fake_poll)
    monkeypatch.setattr(main_mod, "state", {})

    await main_mod.poll_cycle(cfg, engine, db)
    r = main_mod.state["pfh"]
    assert r["reachable"] and r["url"] == r["link"] == "https://b:8006"
    warn = [p for p in r["problems"] if p["key"] == "pfh:address"]
    assert warn and warn[0]["warn"] and "https://a:8006" in warn[0]["text"]
    assert not engine.alerted                        # still up: a warning on the page, never a DOWN alert

    db.silence("pfh:address", None)                  # "until fixed"
    answer["dead"] = set()
    await main_mod.poll_cycle(cfg, engine, db)
    r = main_mod.state["pfh"]
    assert r["url"] == "https://a:8006" and not [p for p in r["problems"] if p["key"] == "pfh:address"]
    assert "pfh:address" not in db.silences(0)       # primary is back, so the silence is cleared


# ---------- deploy/cluster_config.py ----------
@pytest.fixture
def helper(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("cluster_config", ROOT / "deploy" / "cluster_config.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setattr(mod, "ENVFILE", str(tmp_path / ".env"))
    monkeypatch.setenv("CLUSTER_SECRET", "sekrit")

    def run_cli(*argv):
        monkeypatch.setattr(sys, "argv", ["cluster_config.py", *argv])
        mod.main()
    return mod, tmp_path / "config.yaml", run_cli


def test_add_with_several_urls_writes_fallbacks(helper):
    mod, cfgfile, cli = helper
    cfgfile.write_text("poll_interval: 60\nclusters:\n")
    cli("add", "proxmox", "PFH", "https://192.168.125.201:8006", "https://100.95.86.33:8006", "https://10.0.0.3:8006")
    c = load_config(cfgfile).clusters[0]
    assert c.urls == ["https://192.168.125.201:8006", "https://100.95.86.33:8006", "https://10.0.0.3:8006"]
    cli("add", "proxmox", "One", "https://h:8006")
    assert load_config(cfgfile).clusters[1].fallback_urls == []


@pytest.mark.parametrize("before", [
    "    url: https://old:8006\n",
    "    url: https://old:8006\n    fallback_urls: ['https://x:8006']\n",
    "    url: https://old:8006\n    fallback_urls:\n      - https://x:8006\n      - https://y:8006\n",
    "    url: https://old:8006\n    fallback_urls:\n    - https://x:8006\n",
])
def test_set_urls_replaces_addresses_and_keeps_everything_else(helper, before):
    mod, cfgfile, cli = helper
    cfgfile.write_text("clusters:\n  - name: PFH\n    type: proxmox\n" + before +
                       "    token_id: \"monitor@pve!dashboard\"\n    verify_tls: false\n"
                       "  - name: Other\n    type: proxmox\n    url: https://other:8006\n")
    cli("set-urls", "PFH", "https://100.95.86.33:8006", "https://192.168.125.222:8006")
    pfh, other = load_config(cfgfile).clusters
    assert pfh.urls == ["https://100.95.86.33:8006", "https://192.168.125.222:8006"]
    assert (pfh.token_id, pfh.verify_tls) == ("monitor@pve!dashboard", False)
    assert other.urls == ["https://other:8006"]
    assert (cfgfile.parent / "config.yaml.bak").exists()

    cli("set-urls", "PFH", "https://only:8006")      # back to one address: fallbacks removed
    assert load_config(cfgfile).clusters[0].urls == ["https://only:8006"]


def test_set_urls_rejects_bad_input_without_touching_the_file(helper):
    mod, cfgfile, cli = helper
    text = "clusters:\n  - name: PFH\n    type: proxmox\n    url: https://a:8006\n"
    cfgfile.write_text(text)
    for argv in (("set-urls", "PFH", "192.168.125.201:8006"),
                 ("set-urls", "PFH", "https://a:8006", "https://a:8006"),
                 ("set-urls", "Nope", "https://a:8006")):
        with pytest.raises(SystemExit):
            cli(*argv)
    assert cfgfile.read_text() == text


def test_check_shows_fallback_count_and_flags_bad_entries(helper, capsys):
    mod, cfgfile, cli = helper
    (cfgfile.parent / ".env").write_text("T='x'\n")
    cfgfile.write_text("clusters:\n"
                       "  - {name: A, type: proxmox, url: 'https://a', token_id: t, token_secret_env: T,"
                       " fallback_urls: ['https://b', 'https://c']}\n"
                       "  - {name: B, type: proxmox, url: 'https://d', token_id: t, token_secret_env: T,"
                       " fallback_urls: ['nope']}\n")
    assert mod.check() == 1
    out = capsys.readouterr().out
    assert "(+2 fallbacks)" in out and "fallback_urls entry 'nope'" in out
