"""Dead-man's-switch ping: tell an external watcher (e.g. a self-hosted Healthchecks) that the
poller is alive. If the pings stop, the watcher alerts - covering the case where this whole
dashboard (or its VM) is down and therefore can't alert about itself.

After a poll cycle that crashed, `ping(url, fail=True)` sends Healthchecks' fail signal
(`<ping-url>/fail`) so the watcher alerts straight away instead of after Period + Grace.
"""
import logging
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("deadman")


def _redact(url: str) -> str:
    """The ping URL works as a password (anyone holding it can keep the check green): log only its host."""
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}/..." if p.netloc else "<ping url>"


async def ping(url: str, fail: bool = False) -> bool:
    if not url:
        return False
    target = url.rstrip("/") + "/fail" if fail else url
    try:
        async with httpx.AsyncClient(timeout=10, verify=False) as c:   # internal host, often self-signed
            r = await c.get(target)
            r.raise_for_status()
        return True
    except Exception as e:  # noqa: BLE001 - a failed ping must never stop the poller
        # str(e) of an HTTP status error contains the full URL, so report only the type/status.
        detail = f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
        log.warning("dead-man ping to %s failed: %s", _redact(url), detail)
        return False
