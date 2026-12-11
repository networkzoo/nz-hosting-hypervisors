"""Send a test alert through every configured channel:  docker compose exec dashboard python -m app.testalert"""
import argparse
import asyncio
import os
import sys

from .alerts import AlertEngine
from .collectors import poll
from .config import load_config
from .store import EventDB


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--delay", type=int, default=0, help="wait this many seconds first (lock your phone and watch)")
    ap.add_argument("--cluster", help="send the test as this cluster, so the card carries its real Open/Updates buttons")
    ap.add_argument("--kind", choices=["down", "stale", "both"], default="both", help="which kind of test to send")
    args = ap.parse_args()
    cfg = load_config(os.environ.get("CONFIG", "config.yaml"))
    channels = []
    if cfg.smtp.host and cfg.smtp.to:
        channels.append(f"email -> {', '.join(cfg.smtp.to)}")
    if cfg.webhook_url:
        channels.append(f"webhook ({cfg.webhook_format})")
    if not channels:
        print("No alert channel configured (set alerts.webhook_url_env and/or alerts.smtp in config.yaml).")
        return 1
    if cfg.webhook_format == "teams" and cfg.teams_mention:
        channels.append(f"@mention {', '.join(cfg.teams_mention)}")
    print("Outage alerts go to:", "; ".join(channels))
    if cfg.updates is not None:
        u = cfg.updates
        uch = ([f"email -> {', '.join(cfg.smtp.to)}"] if u.email and cfg.smtp.host and cfg.smtp.to else []) + \
              ([("same webhook" if u.webhook_url == cfg.webhook_url else "separate webhook") + f" ({u.webhook_format})"]
               if u.webhook_url else []) + ([f"@mention {', '.join(u.teams_mention)}"] if u.teams_mention else [])
        print("Update alerts go to:", "; ".join(uch) or "nowhere (alerts.updates has no channel)")
    if args.delay:
        print(f"Sending in {args.delay}s - lock your phone now.")
        await asyncio.sleep(args.delay)
    engine = AlertEngine(cfg, EventDB(":memory:"))
    name = "TEST"
    if args.cluster:
        match = [c for c in cfg.clusters if c.name == args.cluster]
        if not match:
            print(f"No cluster named {args.cluster!r}. Known: " + ", ".join(c.name for c in cfg.clusters))
            return 1
        name = args.cluster
        res = await poll(match[0])    # one real poll, so the Updates button can name an online node
        online = [n["name"] for n in res.get("nodes", []) if n.get("online")]
        if online:
            engine.first_online[name] = online[0]
    try:
        if args.kind in ("down", "both"):
            await engine._send("down", name, "TEST alert from the Fleet Dashboard - if you can read this, alerts work",
                               key=f"{name}|test")
        if args.kind == "stale":
            await engine._send("stale", name, "TEST overdue-update alert from the Fleet Dashboard", key=f"{name}|stale")
        if args.kind == "both":
            await engine._send("recovered", name, "TEST recovery message from the Fleet Dashboard", key=f"{name}|test")
    except Exception as e:  # noqa: BLE001
        print("FAILED:", e)
        return 1
    print("Sent. Check the channel (a Teams Workflow can take a few seconds).")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
