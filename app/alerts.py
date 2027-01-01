"""Alerting: notify when something goes down (after N consecutive failed polls) and when it recovers.
A cluster or node being offline alerts once per outage (`offline_repeat_hours` adds reminders); bad
drives remind you every `repeat_hours` and overdue updates every `stale_reminder_days`.

A cluster that gives no answer at all (power, internet or VPN tunnel down, or the host is off) is
worded and coloured differently from one where the site answers but the cluster has a fault. If the
first turns into the second, that is a new alert.

Any single problem can be silenced from the dashboard (for a while, or until it
recovers); silenced problems stay visible on the page but send nothing.

Two routes: outages (cluster unreachable, node offline, bad drives) use the main alert settings;
overdue updates use `alerts.updates` when it is set (its own Teams channel, no @mention by default,
optionally no email), so an update reminder never looks or buzzes like an outage.

With `alerts.dashboard_url` set, cards also carry Silence buttons. They open a confirm page on
the dashboard (behind its login) rather than silencing straight from the link, because a link
alone can be opened by anyone or anything that sees the message (link previews, scanners)."""
import asyncio
import logging
import smtplib
import time
from email.message import EmailMessage
from urllib.parse import quote, urlencode

import httpx

from .config import Config, UpdatesRoute

log = logging.getLogger("alerts")

# Proxmox console route to a node's Updates tab (same pattern the dashboard page uses; tab ids can
# differ between Proxmox versions).
PVE_UPDATES_HASH = ":4:31::::7::"

RETRY_SECONDS = 300   # how often to retry an alert that no channel accepted

TITLES = {"down": "DOWN", "unreachable": "NO ANSWER", "stale": "UPDATE OVERDUE", "recovered": "OK"}
TEAMS_COLOUR = {"down": "Attention", "unreachable": "Warning", "stale": "Warning", "recovered": "Good"}
# Silence buttons on alert cards: (button title, hours; None = until it recovers)
SILENCE_CHOICES = {"down": [("Silence 4h", 4), ("Silence until fixed", None)],
                   "unreachable": [("Silence 4h", 4), ("Silence until fixed", None)],
                   "stale": [("Silence 7d", 168), ("Silence until updated", None)]}


def is_update_key(key: str | None) -> bool:
    return bool(key) and key.endswith("|stale")


def is_offline_key(key: str | None) -> bool:
    """A cluster or a node being offline (as opposed to a fault on one that's up)."""
    return bool(key) and (key.endswith("|cluster") or "|node|" in key)


class DeliveryError(RuntimeError):
    """At least one channel failed; `delivered` says whether another one got the message out."""
    def __init__(self, message: str, delivered: bool):
        super().__init__(message)
        self.delivered = delivered


def fmt_duration(seconds: float) -> str:
    m = int(seconds // 60)
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m}m" if m else f"{h}h"
    d, h = divmod(h, 24)
    return f"{d}d {h}h" if h else f"{d}d"


class AlertEngine:
    def __init__(self, cfg: Config, db, notify=None):
        self.cfg = cfg
        self.db = db
        self.notify = notify or self._send
        self.fails: dict[str, int] = {}     # key -> consecutive failures
        self.faults: dict[str, int] = {}    # key -> the same, counting only polls where the site answered
        self.alerted: dict[str, dict] = db.alerts()   # keys currently in alert state (survives restarts)
        # Where an alert's buttons should go: the same address as the page's "Open" button.
        self.links = {c.name: (c.link or c.url) for c in cfg.clusters}
        self.consoles = {c.name: (c.url, c.type) for c in cfg.clusters}
        self.first_online: dict[str, str] = {}    # cluster -> an online node, for the Updates deep link

    def sync_clusters(self, clusters):
        """Follow clusters added/removed from the page: refresh button links and forget alert state
        for clusters that no longer exist (so a re-added cluster starts clean)."""
        self.links = {c.name: (c.link or c.url) for c in clusters}
        self.consoles = {c.name: (c.url, c.type) for c in clusters}
        prefixes = tuple(f"{n}|" for n in self.links)
        known = lambda k: k.startswith(prefixes)     # noqa: E731 - names may themselves contain '|'
        for d in (self.fails, self.faults):
            for k in [k for k in d if not known(k)]:
                d.pop(k, None)
        for k in [k for k in self.alerted if not known(k)]:
            del self.alerted[k]
            self.db.delete_alert(k)
        names = set(self.links)
        for k in [k for k in self.first_online if k not in names]:
            self.first_online.pop(k, None)

    def checks(self, cluster: str, result: dict) -> dict:
        """key -> (ok, kind when not ok, message when not ok, message on recovery)."""
        error = result.get("error", "")
        if result.get("no_answer"):
            kind, msg = "unreachable", (f"{cluster}: no answer from the site. Its power, internet or VPN tunnel may be "
                                        f"down, or the host itself is off ({error})")
        else:
            kind, msg = "down", f"{cluster}: the site answers but the cluster can't be read: {error}"
        keys = {f"{cluster}|cluster": (result["reachable"], kind, msg, f"{cluster} is back")}
        if result["reachable"]:
            for n in result["nodes"]:
                keys[f"{cluster}|node|{n['name']}"] = (
                    n["online"], "down", f"{cluster}: node {n['name']} is offline",
                    f"{cluster}: node {n['name']} is back online")
            bad = result.get("drives_unhealthy") or 0
            keys[f"{cluster}|drives"] = (bad == 0, "down", f"{cluster}: {bad} drive(s) reported unhealthy",
                                         f"{cluster}: drives healthy again")
            if result.get("stale") is not None:
                days = int(result.get("days_since_update") or 0)
                keys[f"{cluster}|stale"] = (not result["stale"], "stale",
                                            f"{cluster}: no updates detected for {days} days "
                                            f"(limit {result.get('stale_limit')})",
                                            f"{cluster}: updates detected again")
        return keys

    def problems(self, cluster: str, result: dict) -> list[dict]:
        """What's wrong right now, for the page: [{key, text, warn}]. warn = needs attention, not an outage."""
        return [{"key": key, "text": down_msg, "warn": kind == "stale"}
                for key, (ok, kind, down_msg, _) in self.checks(cluster, result).items() if not ok]

    def route(self, key: str | None) -> UpdatesRoute:
        """Delivery settings for this problem: the updates route for overdue updates when configured,
        otherwise the main alert settings."""
        if is_update_key(key) and self.cfg.updates is not None:
            return self.cfg.updates
        return UpdatesRoute(webhook_url=self.cfg.webhook_url, webhook_format=self.cfg.webhook_format,
                            teams_mention=self.cfg.teams_mention, email=True)

    def reminder_interval(self, key: str | None) -> float:
        """Seconds between reminders while this problem lasts; 0 = alert once."""
        if is_update_key(key):
            return self.cfg.stale_reminder_days * 86400
        return (self.cfg.offline_repeat_hours if is_offline_key(key) else self.cfg.repeat_hours) * 3600

    def silence_links(self, kind: str, key: str | None) -> list[tuple[str, str]]:
        base = self.cfg.dashboard_url.rstrip("/")
        # Nothing to silence on a problem that only alerts once.
        if not (base and key and kind in SILENCE_CHOICES and self.reminder_interval(key) > 0):
            return []
        return [(title, f"{base}/mute?" + urlencode({"key": key, "hours": "fixed" if h is None else h}))
                for title, h in SILENCE_CHOICES[kind]]

    def actions(self, kind: str, cluster: str | None, key: str | None = None) -> list[tuple[str, str]]:
        """[(button title, url)] for an alert card/email: open the cluster, and for overdue updates the
        node's Updates page, then Silence buttons when the problem and dashboard_url are known.
        Cluster buttons are left out when the cluster isn't one we know (e.g. a TEST alert)."""
        out = []
        link = self.links.get(cluster or "")
        if link:
            out.append((f"Open {cluster}", link))
        url, ctype = self.consoles.get(cluster or "", ("", ""))
        node = self.first_online.get(cluster or "")
        if kind == "stale" and ctype == "proxmox" and url and node:
            out.append((f"Updates page ({node})", f"{url}/#v1:0:=node%2F{quote(node, safe='')}{PVE_UPDATES_HASH}"))
        if link and self.cfg.dashboard_url:
            out.append(("Open dashboard", self.cfg.dashboard_url))
        return out + self.silence_links(kind, key)

    async def evaluate(self, cluster: str, result: dict):
        now = time.time()
        online = [n["name"] for n in result.get("nodes", []) if n.get("online")]
        if online:
            self.first_online[cluster] = online[0]
        for key, (ok, kind, down_msg, up_msg) in self.checks(cluster, result).items():
            if ok:
                self.fails[key] = self.faults[key] = 0
                self.db.unsilence(key)               # recovered: a "silence until fixed" has done its job
                if key in self.alerted:              # only say "recovered" if we ever said "down"
                    del self.alerted[key]
                    self.db.delete_alert(key)
                    await self._emit("recovered", cluster, up_msg, key=key)
                continue
            self.fails[key] = self.fails.get(key, 0) + 1
            # Polls in a row where the site answered but the cluster is still not right (see below).
            self.faults[key] = self.faults.get(key, 0) + 1 if kind == "down" else 0
            if self.db.is_silenced(key, now):
                continue
            a = self.alerted.get(key)
            if a is None:
                if self.fails[key] >= self.cfg.fail_threshold:
                    await self._alert(key, kind, cluster, down_msg, now, first=now)
            elif a["kind"] == "unreachable" and self.faults[key] >= self.cfg.fail_threshold:
                # Power or the tunnel came back but the cluster didn't: news, so say it (once).
                await self._alert(key, kind, cluster, down_msg, now, first=a["first"])
            elif not a["sent"]:
                # No channel took the message. With one alert per outage there is no reminder to fall
                # back on, so keep trying.
                if now - a["last"] >= RETRY_SECONDS:
                    await self._alert(key, kind, cluster, down_msg, now, first=a["first"], record=False)
            else:
                interval = self.reminder_interval(key)
                if interval > 0 and now - a["last"] >= interval:
                    note = " (reminder)" if kind == "stale" else \
                        f" (reminder: still down after {fmt_duration(now - a['first'])})"
                    await self._alert(key, kind, cluster, down_msg + note, now, first=a["first"], record=False)

    async def _alert(self, key: str, kind: str, cluster: str, message: str, now: float, first: float,
                     record: bool = True):
        sent = await self._emit(kind, cluster, message, record=record, key=key)
        self.alerted[key] = {"kind": kind, "first": first, "last": now, "sent": sent}
        self.db.save_alert(key, self.alerted[key])

    async def _emit(self, kind: str, cluster: str, message: str, record: bool = True, key: str | None = None) -> bool:
        """Returns False when no channel accepted the message."""
        log.warning("%s: %s", kind, message)
        if record:   # reminders notify but don't pile up in the history list
            self.db.add_event(cluster, kind, message)
        try:
            await self.notify(kind, cluster, message, key=key)
        except Exception as e:  # noqa: BLE001 - alert delivery must not kill the poller
            log.exception("alert delivery failed")
            return getattr(e, "delivered", False)
        return True

    def webhook_payload(self, kind: str, message: str, cluster: str | None = None, key: str | None = None) -> dict:
        title = f"[{TITLES.get(kind, kind.upper())}] {message}"
        actions = self.actions(kind, cluster, key)
        route = self.route(key)
        if route.webhook_format == "teams":
            # Teams "Workflows" webhooks expect a message wrapping an Adaptive Card.
            body = [
                {"type": "TextBlock", "text": f"Fleet Dashboard - {TITLES.get(kind, kind.upper())}",
                 "weight": "Bolder", "size": "Medium", "color": TEAMS_COLOUR.get(kind, "Default"), "wrap": True},
                {"type": "TextBlock", "text": message, "wrap": True},
            ]
            card_extra = {}
            if route.teams_mention and kind in ("down", "unreachable", "stale"):   # an @mention is what triggers a phone push
                entities, tags = [], []
                for who in route.teams_mention:
                    name = who.split("@")[0].split(".")[0].capitalize() or who
                    tags.append(f"<at>{name}</at>")
                    entities.append({"type": "mention", "text": f"<at>{name}</at>",
                                     "mentioned": {"id": who, "name": name}})
                body.append({"type": "TextBlock", "text": " ".join(tags), "wrap": True})
                card_extra = {"msteams": {"entities": entities}}
            return {"type": "message", "attachments": [{
                "contentType": "application/vnd.microsoft.card.adaptive",
                "contentUrl": None,
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard", "version": "1.4",
                    "body": body, **card_extra,
                    **({"actions": [{"type": "Action.OpenUrl", "title": t, "url": u} for t, u in actions]}
                       if actions else {}),
                },
            }]}
        return {"text": title + "".join(f"\n{t}: {u}" for t, u in actions)}   # Slack / Mattermost style

    async def _send(self, kind: str, cluster: str, message: str, key: str | None = None):
        subject = f"[{TITLES.get(kind, kind.upper())}] {message}"
        s = self.cfg.smtp
        route = self.route(key)
        errors, delivered = [], False
        links = "".join(f"\n{t}: {u}" for t, u in self.actions(kind, cluster, key))
        if s.host and s.to and route.email:
            try:
                await asyncio.to_thread(self._smtp, subject, message + ("\n" + links if links else ""))
                delivered = True
            except Exception as e:  # noqa: BLE001
                errors.append(f"email: {e}")
        if route.webhook_url:
            try:
                async with httpx.AsyncClient(timeout=10) as c:
                    r = await c.post(route.webhook_url, json=self.webhook_payload(kind, message, cluster, key))
                    r.raise_for_status()
                delivered = True
            except Exception as e:  # noqa: BLE001
                errors.append(f"webhook: {e}")
        if errors:   # one channel failing must not hide the other; report everything that went wrong
            raise DeliveryError("; ".join(errors), delivered)

    def _smtp(self, subject: str, body: str):
        s = self.cfg.smtp
        m = EmailMessage()
        m["Subject"], m["From"], m["To"] = subject, s.sender or s.username, ", ".join(s.to)
        m.set_content(body)
        with smtplib.SMTP(s.host, s.port, timeout=20) as srv:
            if s.starttls:
                srv.starttls()
            if s.username:
                srv.login(s.username, s.password)
            srv.send_message(m)
