"""Clusters added from the web page ("Add cluster").

They live in the dashboard's SQLite database next to the events, are polled together with the
config.yaml clusters, and start or stop being polled on the next cycle without a restart.
config.yaml clusters stay read-only here: change those with deploy/cluster_config.py.
"""
import re
from urllib.parse import urlsplit

from pydantic import BaseModel

from .config import ClusterConfig

DEFAULT_TOKEN_ID = "monitor@pve!dashboard"
DEFAULT_SCALE_USER = "monitor"
NAME_RE = re.compile(r"^[^\s\-|\x00-\x1f\x7f][^|\x00-\x1f\x7f]{0,59}\Z")    # '|' separates parts of a problem key; '-' looks like a CLI option; no control characters/line breaks


class ClusterIn(BaseModel):
    name: str
    type: str = "proxmox"
    url: str
    fallback_urls: list[str] = []
    token_id: str = DEFAULT_TOKEN_ID      # Proxmox
    username: str = DEFAULT_SCALE_USER    # Scale
    secret: str | None = None             # token secret / password; None or "" when editing = keep the stored one
    verify_tls: bool = False
    link: str = ""
    ssh_user: str = "root"
    stale_days: int | None = None


def _clean_url(u: str) -> str:
    return (u or "").strip().rstrip("/")


def _url_error(label: str, u: str) -> str | None:
    p = urlsplit(u)
    if p.scheme not in ("http", "https") or not p.hostname or " " in u:
        return f"{label} must look like https://<address>[:port] ({u!r})"
    if p.username or p.password:
        return f"{label} must not contain a login; use the token/password field"
    return None


def normalise(body: ClusterIn) -> ClusterIn:
    b = body.model_copy()
    b.name = b.name.strip()
    b.type = b.type.strip().lower()
    b.url = _clean_url(b.url)
    b.fallback_urls = [u for u in (_clean_url(x) for x in b.fallback_urls) if u]
    b.link = _clean_url(b.link)
    b.token_id = b.token_id.strip() or DEFAULT_TOKEN_ID
    b.username = b.username.strip() or DEFAULT_SCALE_USER
    b.ssh_user = b.ssh_user.strip() or "root"
    if b.secret is not None:
        b.secret = b.secret.strip()      # pasted secrets often carry a trailing space/newline
    return b


def validate(b: ClusterIn, taken: set[str], editing: bool = False) -> list[str]:
    errs = []
    if not NAME_RE.match(b.name):
        errs.append("name: 1-60 characters, can't start with '-' or a space, and can't contain '|' or line breaks")
    elif not editing and b.name in taken:
        errs.append(f"a cluster named {b.name!r} already exists")
    if b.type not in ("proxmox", "scale"):
        errs.append("type must be proxmox or scale")
    for label, u in [("address", b.url)] + [("extra node address", u) for u in b.fallback_urls] + \
                    ([("console/SSO link", b.link)] if b.link else []):
        e = _url_error(label, u)
        if e:
            errs.append(e)
    if b.url in b.fallback_urls or len(set(b.fallback_urls)) != len(b.fallback_urls):
        errs.append("extra node addresses must differ from the main address and from each other")
    if len(b.fallback_urls) > 16:
        errs.append("at most 16 extra node addresses")
    if b.type == "proxmox" and "!" not in b.token_id:
        errs.append("token id looks like user@realm!tokenname (default monitor@pve!dashboard)")
    if not editing and not b.secret:
        errs.append("the token secret / password is required")
    if b.secret and ("\n" in b.secret or len(b.secret) > 500):
        errs.append("the secret looks wrong (a line break, or far too long)")
    if b.stale_days is not None and not (0 <= b.stale_days <= 3650):
        errs.append("overdue-update days must be between 0 and 3650")
    if not re.match(r"^[A-Za-z0-9._-]{1,32}$", b.ssh_user):
        errs.append("SSH user: letters, digits, . _ - only")
    return errs


def stored_config(b: ClusterIn) -> dict:
    """What goes in the database's config column (never the secret)."""
    d = {"type": b.type, "url": b.url, "fallback_urls": b.fallback_urls, "verify_tls": b.verify_tls,
         "link": b.link, "ssh_user": b.ssh_user, "stale_days": b.stale_days}
    if b.type == "proxmox":
        d["token_id"] = b.token_id
    else:
        d["username"] = b.username
    return d


def to_cluster_config(name: str, cfg: dict, secret: str) -> ClusterConfig:
    proxmox = cfg.get("type") == "proxmox"
    return ClusterConfig(
        name=name, type=cfg.get("type", "proxmox"), url=_clean_url(cfg.get("url", "")),
        verify_tls=bool(cfg.get("verify_tls", False)), link=cfg.get("link", "") or "",
        token_id=cfg.get("token_id", "") if proxmox else "", token_secret=secret if proxmox else "",
        username="" if proxmox else cfg.get("username", ""), password="" if proxmox else secret,
        ssh_user=cfg.get("ssh_user") or "root", stale_days=cfg.get("stale_days"),
        fallback_urls=list(cfg.get("fallback_urls") or []),
    )


def public_view(c: ClusterConfig, source: str, has_secret: bool = True) -> dict:
    """A cluster's settings for the page: everything except the secret."""
    return {"name": c.name, "type": c.type, "url": c.url, "fallback_urls": c.fallback_urls,
            "token_id": c.token_id, "username": c.username, "verify_tls": c.verify_tls, "link": c.link,
            "ssh_user": c.ssh_user, "stale_days": c.stale_days, "source": source, "has_secret": has_secret}
