"""Load config.yaml. Secrets are referenced by env-var name, never stored in the file."""
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class ClusterConfig:
    name: str
    type: str  # "proxmox" | "scale"
    url: str
    verify_tls: bool = True
    link: str = ""  # SSO / console URL for the "Open" button (defaults to url)
    # proxmox
    token_id: str = ""
    token_secret: str = ""
    # scale
    username: str = ""
    password: str = ""
    ssh_user: str = "root"           # used for the "copy ssh command" buttons (Proxmox)
    stale_days: int | None = None    # per-cluster override of alerts.stale_days (0 = off)
    fallback_urls: list[str] = field(default_factory=list)  # other nodes' API addresses, tried in order if `url` can't be reached


@dataclass
class SmtpConfig:
    host: str = ""
    port: int = 587
    username: str = ""
    password: str = ""
    starttls: bool = True
    sender: str = ""
    to: list[str] = field(default_factory=list)


@dataclass
class UpdatesRoute:
    """Where overdue-update alerts (and their "updated again" follow-ups) go, when `alerts.updates`
    is set. Anything left out falls back to the main alert settings, except teams_mention, which
    defaults to nobody: updates are not an outage, so they shouldn't push to a phone."""
    webhook_url: str = ""
    webhook_format: str = "text"
    teams_mention: list[str] = field(default_factory=list)
    email: bool = True


@dataclass
class Config:
    poll_interval: int = 60
    fail_threshold: int = 2  # consecutive failed polls before alerting
    db_path: str = "data/events.db"
    smtp: SmtpConfig = field(default_factory=SmtpConfig)
    webhook_url: str = ""
    webhook_format: str = "text"     # "text" (Slack/Mattermost style) or "teams" (Workflows adaptive card)
    teams_mention: list[str] = field(default_factory=list)  # Teams: @mention these accounts on DOWN/overdue alerts (push notification)
    stale_days: int = 30             # alert when a Proxmox cluster shows no update for this many days (0 = off)
    stale_reminder_days: int = 7     # repeat the stale alert this often while it stays stale
    repeat_hours: float = 1.0        # re-alert this often while a fault (bad drives) lasts (0 = never repeat)
    offline_repeat_hours: float = 0.0   # the same for a cluster or node being offline (0 = alert once per outage)
    dashboard_url: str = ""          # if set, alert cards/emails also get an "Open dashboard" link
    deadman_url: str = ""            # pinged after every successful poll cycle
    ui_cluster_management: bool = True   # allow adding/editing/removing clusters from the web page
    updates: UpdatesRoute | None = None   # alerts.updates: separate, quieter route for overdue-update alerts
    clusters: list[ClusterConfig] = field(default_factory=list)


def _secret(d: dict, key: str) -> str:
    """Read `<key>_env` (preferred) or a literal `<key>`."""
    env = d.get(f"{key}_env")
    if env:
        return os.environ.get(env, "")
    return d.get(key, "") or ""


def _recipients(value) -> list[str]:
    """`to:` may be a list, or one string holding one or more addresses separated by commas/semicolons."""
    if not value:
        return []
    items = value if isinstance(value, (list, tuple)) else str(value).replace(";", ",").split(",")
    return [str(i).strip() for i in items if str(i).strip()]


def _url_list(value) -> list[str]:
    """`fallback_urls:` may be a list or one string of comma-separated addresses."""
    items = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
    return [str(u).strip().rstrip("/") for u in items if str(u).strip()]


def load_config(path: str | Path) -> Config:
    raw = yaml.safe_load(Path(path).read_text()) or {}
    alerts = raw.get("alerts", {}) or {}
    s = alerts.get("smtp", {}) or {}
    cfg = Config(
        poll_interval=int(raw.get("poll_interval", 60)),
        fail_threshold=int(alerts.get("fail_threshold", 2)),
        db_path=raw.get("db_path", "data/events.db"),
        smtp=SmtpConfig(
            host=s.get("host", ""),
            port=int(s.get("port", 587)),
            username=s.get("username", ""),
            password=_secret(s, "password"),
            starttls=bool(s.get("starttls", True)),
            sender=s.get("from", ""),
            to=_recipients(s.get("to")),
        ),
        webhook_url=_secret(alerts, "webhook_url"),
        webhook_format=str(alerts.get("webhook_format", "text")).lower(),
        teams_mention=_recipients(alerts.get("teams_mention")),
        stale_days=int(alerts.get("stale_days", 30)),
        stale_reminder_days=int(alerts.get("stale_reminder_days", 7)),
        repeat_hours=float(alerts.get("repeat_hours", 1)),
        offline_repeat_hours=float(alerts.get("offline_repeat_hours", 0)),
        dashboard_url=str(alerts.get("dashboard_url", "") or "").strip(),
        deadman_url=_secret(raw, "deadman_url"),
        ui_cluster_management=bool(raw.get("ui_cluster_management", True)),
    )
    if cfg.webhook_format not in ("text", "teams"):
        raise ValueError("alerts.webhook_format must be 'text' or 'teams'")
    u = alerts.get("updates")
    if u is not None:
        u = u or {}
        cfg.updates = UpdatesRoute(
            webhook_url=_secret(u, "webhook_url") if (u.get("webhook_url_env") or u.get("webhook_url")) else cfg.webhook_url,
            webhook_format=str(u.get("webhook_format", cfg.webhook_format)).lower(),
            teams_mention=_recipients(u.get("teams_mention")),
            email=bool(u.get("email", True)),
        )
        if cfg.updates.webhook_format not in ("text", "teams"):
            raise ValueError("alerts.updates.webhook_format must be 'text' or 'teams'")
    for c in raw.get("clusters", []) or []:
        if c["type"] not in ("proxmox", "scale"):
            raise ValueError(f"cluster {c.get('name')}: type must be proxmox or scale")
        cfg.clusters.append(
            ClusterConfig(
                name=c["name"],
                type=c["type"],
                url=c["url"].rstrip("/"),
                verify_tls=bool(c.get("verify_tls", True)),
                link=c.get("link", ""),
                token_id=c.get("token_id", ""),
                token_secret=_secret(c, "token_secret"),
                username=c.get("username", ""),
                password=_secret(c, "password"),
                ssh_user=c.get("ssh_user", "root"),
                stale_days=None if c.get("stale_days") is None else int(c["stale_days"]),
                fallback_urls=_url_list(c.get("fallback_urls")),
            )
        )
    return cfg
