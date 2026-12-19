"""Seeing when a fallback address is in use, and changing an existing cluster's addresses."""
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


def api(dead=()):
    """A Proxmox API where the hosts in `dead` refuse connections."""
    ok = pve_handler()
    def h(req):
        if req.url.host in dead:
            raise httpx.ConnectError("connection refused")
        return ok(req)
    return h


def cluster():
    return ClusterConfig("pfh", "proxmox", "https://a:8006", token_id="u@pve!t", token_secret="s",
                         fallback_urls=["https://b:8006", "https://c:8006"])


async def run(c, handler):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await poll(c, client)


async def test_poll_lists_the_addresses_that_did_not_answer_before_one_did():
    r = await run(cluster(), api(dead={"a", "b"}))
    assert r["reachable"] and r["polled_url"] == "https://c:8006"
    assert [f["url"] for f in r["failed_urls"]] == ["https://a:8006", "https://b:8006"]
    assert r["failed_urls"][0]["error"].startswith("ConnectError")
    r = await run(cluster(), api())
    assert r["failed_urls"] == []


async def test_page_warns_while_a_fallback_answers_and_clears_when_the_main_address_is_back(tmp_path, monkeypatch):
    c = cluster()
    cfg = Config(db_path=str(tmp_path / "e.db"), clusters=[c])
    db = EventDB(cfg.db_path)
    engine = AlertEngine(cfg, db)
    dead = {"a"}
    async def fake_poll(cl):
        return await run(cl, api(dead=dead))
    monkeypatch.setattr(main_mod, "poll", fake_poll)
    monkeypatch.setattr(main_mod, "state", {})

    await main_mod.poll_cycle(cfg, engine, db)
    r = main_mod.state["pfh"]
    warn = [p for p in r["problems"] if p["key"] == "pfh:address"]
    assert warn and warn[0]["warn"]
    assert "via https://b:8006" in warn[0]["text"] and "not answering: https://a:8006" in warn[0]["text"]
    assert not engine.alerted                        # still up: a warning on the page, never a DOWN alert

    db.silence("pfh:address", None)                  # "until fixed"
    dead.clear()
    await main_mod.poll_cycle(cfg, engine, db)
    assert not [p for p in main_mod.state["pfh"]["problems"] if p["key"] == "pfh:address"]
    assert "pfh:address" not in db.silences(0)       # main address is back, so the silence is cleared


async def test_no_warning_for_a_single_address_cluster_that_is_down(tmp_path, monkeypatch):
    c = ClusterConfig("one", "proxmox", "https://a:8006", token_id="u@pve!t", token_secret="s")
    cfg = Config(db_path=str(tmp_path / "e.db"), clusters=[c])
    db = EventDB(cfg.db_path)
    async def fake_poll(cl):
        return await run(cl, api(dead={"a"}))
    monkeypatch.setattr(main_mod, "poll", fake_poll)
    monkeypatch.setattr(main_mod, "state", {})
    await main_mod.poll_cycle(cfg, AlertEngine(cfg, db), db)
    assert not [p for p in main_mod.state["one"]["problems"] if p["key"] == "one:address"]


# ---------- cluster_config.py set-urls ----------
@pytest.fixture
def cli(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("cluster_config", ROOT / "deploy" / "cluster_config.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setattr(mod, "ENVFILE", str(tmp_path / ".env"))

    def run_cli(*argv):
        monkeypatch.setattr(sys, "argv", ["cluster_config.py", *argv])
        mod.main()
    return tmp_path / "config.yaml", run_cli


@pytest.mark.parametrize("before", [
    "    url: https://old:8006\n",
    "    url: https://old:8006\n    fallback_urls: ['https://x:8006']\n",
    "    url: https://old:8006\n    fallback_urls:\n      - https://x:8006\n      - https://y:8006\n",
    "    url: https://old:8006\n    fallback_urls:\n    - https://x:8006\n",
])
def test_set_urls_replaces_addresses_and_keeps_everything_else(cli, before):
    cfgfile, run_cli = cli
    cfgfile.write_text("clusters:\n  - name: PFH\n    type: proxmox\n" + before +
                       "    token_id: \"monitor@pve!dashboard\"\n    verify_tls: false\n"
                       "  - name: Other\n    type: proxmox\n    url: https://other:8006\n")
    run_cli("set-urls", "PFH", "https://100.95.86.33:8006", "https://192.168.125.222:8006/")
    pfh, other = load_config(cfgfile).clusters
    assert (pfh.url, pfh.fallback_urls) == ("https://100.95.86.33:8006", ["https://192.168.125.222:8006"])
    assert (pfh.token_id, pfh.verify_tls) == ("monitor@pve!dashboard", False)
    assert (other.url, other.fallback_urls) == ("https://other:8006", [])
    assert (cfgfile.parent / "config.yaml.bak").exists()

    run_cli("set-urls", "PFH", "https://only:8006")  # back to one address: fallbacks removed
    pfh = load_config(cfgfile).clusters[0]
    assert (pfh.url, pfh.fallback_urls) == ("https://only:8006", [])


def test_set_urls_rejects_bad_input_without_touching_the_file(cli):
    cfgfile, run_cli = cli
    text = "clusters:\n  - name: PFH\n    type: proxmox\n    url: https://a:8006\n"
    cfgfile.write_text(text)
    for argv in (("set-urls", "PFH", "192.168.125.201:8006"),
                 ("set-urls", "PFH", "https://a:8006", "https://a:8006/"),
                 ("set-urls", "Nope", "https://a:8006")):
        with pytest.raises(SystemExit):
            run_cli(*argv)
    assert cfgfile.read_text() == text
