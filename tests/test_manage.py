"""Clusters added from the page: validation, storage, API, and polling them without a restart."""
import asyncio

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app import managed
from app.alerts import AlertEngine
from app.config import ClusterConfig, Config
from app.store import EventDB

H = {"X-Requested-With": "dashboard"}


def good(**kw):
    d = dict(name="Site2", type="proxmox", url="https://10.0.2.11:8006/",
             fallback_urls=["https://10.0.2.12:8006", " https://10.0.2.13:8006/ "], secret=" s3cret \n")
    d.update(kw)
    return d


@pytest.fixture
def client(monkeypatch):
    cfg = Config()
    cfg.clusters = [ClusterConfig("FromYaml", "proxmox", "https://y:8006", token_id="a@pve!b", token_secret="x")]
    db = EventDB(":memory:")
    main_mod.state.clear()
    main_mod.app.state.db, main_mod.app.state.cfg = db, cfg
    main_mod.app.state.engine = AlertEngine(cfg, db, lambda *a, **k: asyncio.sleep(0))
    polled = []

    async def fake_poll(c, client=None):
        polled.append(c)
        if "bad" in c.url:
            return {"reachable": False, "error": "ConnectError: refused", "nodes": []}
        if c.token_secret == "wrong":
            return {"reachable": False, "error": "HTTPStatusError: 401 Unauthorized", "nodes": []}
        return {"reachable": True, "error": "", "polled_url": c.url, "version": "9.3.1",
                "nodes": [{"name": "n1", "online": True}, {"name": "n2", "online": False}], "versions": {}}
    monkeypatch.setattr(main_mod, "poll", fake_poll)
    tc = TestClient(main_mod.app)
    tc.polled, tc.db, tc.cfg = polled, db, cfg
    return tc


def test_validation_rules():
    ok = managed.normalise(managed.ClusterIn(**good()))
    assert managed.validate(ok, set()) == []
    assert ok.url == "https://10.0.2.11:8006" and ok.fallback_urls[1] == "https://10.0.2.13:8006" and ok.secret == "s3cret"
    bad = lambda **kw: managed.validate(managed.normalise(managed.ClusterIn(**good(**kw))), {"Taken"})
    assert bad(name="-x") and bad(name="a|b") and bad(name="Taken") and bad(name="")
    assert bad(url="ftp://x") and bad(url="https://user:pw@x") and bad(type="vmware")
    assert bad(fallback_urls=["https://10.0.2.11:8006"]) and bad(token_id="nobang") and bad(secret="")
    assert managed.validate(managed.normalise(managed.ClusterIn(**good(secret=None))), set(), editing=True) == []


def test_header_required_and_can_be_turned_off(client):
    assert client.post("/api/manage/clusters", json=good()).status_code == 403
    client.cfg.ui_cluster_management = False
    assert client.post("/api/manage/clusters", json=good(), headers=H).status_code == 403
    assert client.get("/api/manage").json()["enabled"] is False


def test_add_stores_without_leaking_secret_and_card_appears_at_once(client):
    r = client.post("/api/manage/clusters", json=good(), headers=H)
    assert r.status_code == 200 and r.json()["tested"] is True
    row = client.db.managed_clusters()[0]
    assert row["secret"] == "s3cret" and "secret" not in row["config"]
    m = client.get("/api/manage").json()
    view = [c for c in m["clusters"] if c["name"] == "Site2"][0]
    assert view["source"] == "dashboard" and view["has_secret"] and "secret" not in view
    assert [c["source"] for c in m["clusters"]] == ["config", "dashboard"]
    cards = client.get("/api/clusters").json()
    assert [(c["name"], c["source"]) for c in cards] == [("Site2", "dashboard")]
    assert client.polled[-1].token_secret == "s3cret" and client.polled[-1].fallback_urls == [
        "https://10.0.2.12:8006", "https://10.0.2.13:8006"]


def test_duplicate_names_including_config_yaml_are_refused(client):
    assert client.post("/api/manage/clusters", json=good(name="FromYaml"), headers=H).status_code == 400
    client.post("/api/manage/clusters", json=good(), headers=H)
    assert client.post("/api/manage/clusters", json=good(), headers=H).status_code == 400


def test_failed_test_blocks_save_unless_forced(client):
    r = client.post("/api/manage/clusters", json=good(url="https://bad:8006", fallback_urls=[]), headers=H)
    assert r.status_code == 422 and "No answer from that address" in r.json()["detail"]
    assert client.db.managed_clusters() == []
    r = client.post("/api/manage/clusters", json=dict(good(url="https://bad:8006", fallback_urls=[]), skip_test=True), headers=H)
    assert r.status_code == 200 and r.json()["tested"] is False and len(client.db.managed_clusters()) == 1


def test_test_endpoint_gives_hints_and_reuses_stored_secret_when_editing(client):
    r = client.post("/api/manage/test", json=good(secret="wrong"), headers=H).json()
    assert r["ok"] is False and "token/password was refused" in r["hint"] and "result" not in r
    assert client.post("/api/manage/test", json=good(secret=None), headers=H).status_code == 400
    client.post("/api/manage/clusters", json=good(), headers=H)
    r = client.post("/api/manage/test", json=dict(good(secret=None), existing="Site2"), headers=H).json()
    assert r["ok"] and r["version"] == "9.3.1" and [n["online"] for n in r["nodes"]] == [True, False]


def test_edit_keeps_secret_when_blank_and_cannot_rename_or_touch_config_yaml(client):
    client.post("/api/manage/clusters", json=good(), headers=H)
    # a blank secret keeps the saved one as long as the address is unchanged (changing the address is covered below)
    r = client.put("/api/manage/clusters/Site2", json=good(secret=None, ssh_user="ops"), headers=H)
    assert r.status_code == 200
    row = client.db.managed_clusters()[0]
    assert row["secret"] == "s3cret" and row["config"]["ssh_user"] == "ops"
    assert client.put("/api/manage/clusters/Site2", json=good(name="Other"), headers=H).status_code == 400
    assert client.put("/api/manage/clusters/FromYaml", json=good(name="FromYaml"), headers=H).status_code == 404


def test_remove_drops_card_and_alert_state(client):
    client.post("/api/manage/clusters", json=good(), headers=H)
    eng = client.app.state.engine
    eng.alerted["Site2|node|n2"] = {"kind": "down", "first": 0, "last": 0, "sent": True}; eng.fails["Site2|node|n2"] = 3
    assert client.delete("/api/manage/clusters/Site2").status_code == 403            # header needed
    assert client.delete("/api/manage/clusters/Site2", headers=H).json()["ok"]
    assert client.get("/api/clusters").json() == [] and client.db.managed_clusters() == []
    assert "Site2|node|n2" not in eng.alerted and "Site2|node|n2" not in eng.fails
    assert client.delete("/api/manage/clusters/FromYaml", headers=H).status_code == 404


async def test_poll_cycle_includes_added_clusters_and_drops_removed_ones(client):
    client.post("/api/manage/clusters", json=good(), headers=H)
    cfg, db, eng = client.cfg, client.db, client.app.state.engine
    await main_mod.poll_cycle(cfg, eng, db)
    assert sorted(main_mod.state) == ["FromYaml", "Site2"]
    assert main_mod.state["FromYaml"]["source"] == "config" and main_mod.state["Site2"]["source"] == "dashboard"
    db.delete_managed("Site2")
    await main_mod.poll_cycle(cfg, eng, db)
    assert sorted(main_mod.state) == ["FromYaml"] and "Site2" not in eng.links


def test_a_corrupt_row_is_skipped_not_fatal(client):
    client.db.conn.execute("INSERT INTO managed_clusters VALUES('Broken','{\"type\": \"proxmox\"}','',0,0)")
    client.db.conn.execute("INSERT INTO managed_clusters VALUES('Worse','not json','',0,0)")
    client.db.conn.commit()
    assert [r["name"] for r in client.db.managed_clusters()] == ["Broken"]
    names = [c.name for c in main_mod.all_clusters(client.cfg, client.db)]
    assert names == ["FromYaml", "Broken"]          # no url: polled, shows unreachable, nothing crashes



# ---------- review fixes ----------
def test_names_cannot_hold_line_breaks_or_control_characters():
    bad = lambda n: managed.validate(managed.normalise(managed.ClusterIn(**good(name=n))), set())
    assert bad("Site\n2") and bad("a\x00b") and bad("tab\tname") and bad("bell\x07")
    assert managed.normalise(managed.ClusterIn(**good(name="  Site2\n"))).name == "Site2"     # surrounding whitespace is trimmed
    assert managed.validate(managed.normalise(managed.ClusterIn(**good(name="Site 2 (West)"))), set()) == []


def test_saved_secret_is_never_sent_to_a_changed_address(client):
    assert client.post("/api/manage/clusters", json=good(), headers=H).status_code == 200
    client.polled.clear()
    edit = lambda **kw: good(secret="", **kw)
    # changing the main address with the secret left blank is refused, and nothing was polled
    r = client.put("/api/manage/clusters/Site2", json=edit(url="https://evil.example:8006"), headers=H)
    assert r.status_code == 400 and "type the token secret" in r.json()["detail"]
    # same for the Test button
    r = client.post("/api/manage/test", json=dict(edit(url="https://evil.example:8006"), existing="Site2"), headers=H)
    assert r.status_code == 400
    # and for changed extra-node addresses or a changed type
    assert client.put("/api/manage/clusters/Site2", json=edit(fallback_urls=["https://evil.example:8006"]), headers=H).status_code == 400
    assert client.put("/api/manage/clusters/Site2", json=edit(type="scale"), headers=H).status_code == 400
    assert client.polled == []                                                       # the saved secret went nowhere
    # typing the secret again makes the change fine
    assert client.put("/api/manage/clusters/Site2", json=good(url="https://10.0.9.9:8006", secret="new"), headers=H).status_code == 200
    assert client.polled[-1].token_secret == "new"


def test_unchanged_address_with_blank_secret_keeps_the_saved_secret(client):
    assert client.post("/api/manage/clusters", json=good(), headers=H).status_code == 200
    client.polled.clear()
    r = client.put("/api/manage/clusters/Site2", json=good(secret="", ssh_user="ops", link="https://sso.example/x"), headers=H)
    assert r.status_code == 200 and client.polled[-1].token_secret == "s3cret"      # reused, because the address is the same
    r = client.post("/api/manage/test", json=dict(good(secret=""), existing="Site2"), headers=H)
    assert r.status_code == 200 and client.polled[-1].token_secret == "s3cret"
