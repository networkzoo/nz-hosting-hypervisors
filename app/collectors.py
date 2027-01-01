"""Poll cluster APIs and normalise to a common shape.

Result dict:
  reachable, error, no_answer (only when not reachable: no address responded at all), version, nodes: [{name, online}], vms_running, vms_total,
  cpu_pct, mem_pct, updates_pending (None = unknown)
"""
import ssl
from dataclasses import replace
from urllib.parse import urlparse

import httpx

from .config import ClusterConfig

# A dead node address fails at connect, so keep that short: with fallback_urls, a dead main
# address then costs a few seconds per poll, not 15.
TIMEOUT = httpx.Timeout(15.0, connect=5.0)


def _pct(used, total):
    return round(100 * used / total, 1) if total else None


def _sort_vms(vms):
    """Running first, then by name."""
    return sorted(vms, key=lambda v: (not v["running"], v["name"].lower()))


async def collect_proxmox(c: ClusterConfig, client: httpx.AsyncClient) -> dict:
    headers = {"Authorization": f"PVEAPIToken={c.token_id}={c.token_secret}"}

    async def get(path):
        r = await client.get(f"{c.url}/api2/json{path}", headers=headers)
        r.raise_for_status()
        return r.json()["data"]

    version = (await get("/version"))["version"]
    resources = await get("/cluster/resources")
    nodes = [
        {"name": r["node"], "online": r.get("status") == "online"}
        for r in resources
        if r["type"] == "node"
    ]
    guests = [r for r in resources if r["type"] in ("qemu", "lxc") and not r.get("template")]
    node_res = [r for r in resources if r["type"] == "node" and r.get("status") == "online"]

    # Pending apt updates: Proxmox only reveals these to an account with Sys.Modify, so this is
    # best-effort. Without that permission the counts simply stay unknown (None).
    pending = 0
    try:
        for n in nodes:
            if n["online"]:
                n["updates"] = len(await get(f"/nodes/{n['name']}/apt/update"))
                pending += n["updates"]
    except (httpx.HTTPError, KeyError, ValueError):
        pending = None
        for n in nodes:
            n.pop("updates", None)

    # Node addresses (for the ssh buttons). A standalone host falls back to the address we poll.
    try:
        for e in await get("/cluster/status"):
            if e.get("type") == "node" and e.get("ip"):
                for n in nodes:
                    if n["name"] == e.get("name"):
                        n["ip"] = e["ip"]
    except (httpx.HTTPError, KeyError, ValueError, TypeError):
        pass
    if len(nodes) == 1 and not nodes[0].get("ip"):
        nodes[0]["ip"] = urlparse(c.url).hostname

    # What each online node is running, so the dashboard can tell when a cluster was last updated.
    versions = {}
    try:
        for n in nodes:
            if n["online"]:
                st = await get(f"/nodes/{n['name']}/status")
                pve = str(st.get("pveversion", ""))
                pve = pve.split("/")[1] if pve.count("/") >= 1 else pve
                kv = str(st.get("kversion", "")).split()          # "Linux 6.14.11-5-pve #1 SMP ..."
                kern = (st.get("current-kernel") or {}).get("release") or (kv[1] if len(kv) > 1 else "")
                versions[n["name"]] = {"pve": pve or "?", "kernel": kern or "?"}
    except (httpx.HTTPError, KeyError, ValueError, TypeError, IndexError):
        versions = {}

    vms = _sort_vms([
        {"name": g.get("name") or f"{g['type']}/{g.get('vmid', '?')}",
         "running": g.get("status") == "running",
         "state": g.get("status", "unknown"),
         "kind": "ct" if g["type"] == "lxc" else "vm"}
        for g in guests
    ])
    return {
        "version": version,
        "nodes": nodes,
        "vms": vms,
        "versions": versions,
        "vms_running": sum(1 for g in guests if g.get("status") == "running"),
        "vms_total": len(guests),
        "cpu_pct": _pct(sum(r.get("cpu", 0) * r.get("maxcpu", 0) for r in node_res),
                        sum(r.get("maxcpu", 0) for r in node_res)),
        "mem_pct": _pct(sum(r.get("mem", 0) for r in node_res),
                        sum(r.get("maxmem", 0) for r in node_res)),
        "updates_pending": pending,
    }


async def collect_scale(c: ClusterConfig, client: httpx.AsyncClient) -> dict:
    auth = (c.username, c.password)

    async def get(path):
        r = await client.get(f"{c.url}/rest/v1/{path}", auth=auth)
        r.raise_for_status()
        return r.json()

    cluster = (await get("Cluster") or [{}])[0]
    nodes_raw = await get("Node")
    nodes = [
        {"name": n.get("lanIP") or n.get("uuid", "?"),
         "online": str(n.get("networkStatus", "")).upper() == "ONLINE"}
        for n in nodes_raw
    ]

    def avg(key):
        vals = [n[key] for n in nodes_raw if isinstance(n.get(key), (int, float))]
        return round(sum(vals) / len(vals), 1) if vals else None

    # VM counts are best-effort: a role without VirDomain access shouldn't blank the card.
    try:
        raw_vms = await get("VirDomain")
        vm_list = _sort_vms([
            {"name": v.get("name") or v.get("uuid", "?"),
             "running": v.get("state") == "RUNNING",
             "state": str(v.get("state", "unknown")).lower(),
             "kind": "vm"}
            for v in raw_vms
        ])
        vms_running = sum(1 for v in vm_list if v["running"])
        vms_total = len(vm_list)
    except (httpx.HTTPError, ValueError):
        vm_list, vms_running, vms_total = None, None, None

    drives = [d for n in nodes_raw for d in n.get("drives", [])]
    return {
        "version": cluster.get("icosVersion", ""),
        "versions": {"cluster": {"version": cluster.get("icosVersion", "?")}},
        "nodes": nodes,
        "vms": vm_list,
        "vms_running": vms_running,
        "vms_total": vms_total,
        "cpu_pct": avg("cpuUsage"),
        "mem_pct": avg("memUsagePercentage"),
        "drives_unhealthy": sum(1 for d in drives if d.get("isHealthy") is False),
        "updates_pending": None,
    }


def is_no_answer(e: BaseException) -> bool:
    """True when nothing at all came back from the address (timeout, no route, DNS): what a power cut, an
    internet outage or a VPN tunnel being down looks like. A refused connection, a certificate error or
    any HTTP status means something at the site did answer, so those are not "no answer"."""
    if not isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
        return False
    todo, seen = [e], set()
    while todo:                        # the reason sits in the exception chain (anyio may group several)
        x = todo.pop()
        if x is None or id(x) in seen:
            continue
        seen.add(id(x))
        if isinstance(x, (ConnectionRefusedError, ssl.SSLError)):
            return False
        todo += [x.__cause__, x.__context__, *getattr(x, "exceptions", ())]
    return True


COLLECTORS = {"proxmox": collect_proxmox, "scale": collect_scale}


async def poll(c: ClusterConfig, client: httpx.AsyncClient | None = None) -> dict:
    """Never raises: failures come back as reachable=False with an error string.

    A multi-node Proxmox cluster answers the same API on every node, so `fallback_urls` lists the
    other nodes. If the main address can't be reached (connection refused, timeout, DNS...), each
    fallback is tried in turn; the card stays up and shows the dead node as offline instead of the
    whole cluster going UNREACHABLE. An HTTP error (401/403/500) is an answer, not an outage, so it
    is reported straight away without trying the other nodes.
    """
    own = client is None
    client = client or httpx.AsyncClient(verify=c.verify_tls, timeout=TIMEOUT)
    urls = [c.url] + [u for u in c.fallback_urls if u != c.url]
    errors = []
    try:
        for url in urls:
            try:
                data = await COLLECTORS[c.type](replace(c, url=url), client)
                failed = [{"url": u, "error": f"{type(e).__name__}: {e}"[:300]} for u, e in errors]
                return {"reachable": True, "error": "", "polled_url": url, "failed_urls": failed, **data}
            except httpx.TransportError as e:      # no answer from this node: try the next one
                errors.append((url, e))
            except Exception as e:  # noqa: BLE001 - any other failure means "can't see cluster"
                errors.append((url, e))
                break
        if len(errors) == 1:
            e = errors[0][1]
            msg = f"{type(e).__name__}: {e}"
        else:
            msg = "; ".join(f"{urlparse(u).hostname}: {type(e).__name__}: {e}" for u, e in errors)
        return {"reachable": False, "error": msg[:300], "nodes": [],
                "no_answer": all(is_no_answer(e) for _, e in errors)}
    finally:
        if own:
            await client.aclose()
