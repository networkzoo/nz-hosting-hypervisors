# Fleet Dashboard (nz-hosting-hypervisors)

One page that shows the health of every **Proxmox VE** and **Scale Computing HyperCore** cluster, and
tells you in **Teams** and/or **email** when something goes wrong.

**What you see**
- A card per cluster: nodes online, VMs running (expand to list them, running first), memory, CPU, version,
  when it was last updated, pending-update counts (Proxmox), unhealthy drives (Scale).
- An **Active problems** list built from live state (cluster unreachable, node offline, unhealthy drive, update
  overdue). Any problem can be **silenced** for 1h/4h/24h/7d or until it is fixed.
- **Recent events** history (new ones bold until your next visit; **Clear** is per person).
- **+ Add cluster** on the page: add, test, edit and remove clusters without touching the VM (see below).
- Per-card buttons: **Open** (console / SSO link), **Embed** (framed console), per-node **Updates** (jumps to that
  node's Updates page), per-node **SSH (copy)** (copies `ssh root@<ip>` for Termius).
- Works on a phone, in light and dark mode.

**What it does for you**
- Polls every cluster read-only (default every 60 s).
- Alerts when a **node goes offline** or a **cluster is unreachable** (after 2 failed checks, so blips don't page you),
  **once per outage**, and says when it recovers. A site that gives no answer at all (power, internet or VPN tunnel) is
  worded differently from a cluster that has a fault. Teams cards can **@mention** you so the phone pushes.
- Alerts if a Proxmox cluster shows **no update for 30 days** (reminder weekly). Scale is tracked but never alerts.
- An optional **dead-man's switch**: it pings an external Healthchecks after every poll cycle, so you hear about it if the
  dashboard itself (or its VM) dies (and sends a *fail* signal at once if a poll cycle crashes).

```
 browser ──https──> Caddy (login + TLS) ──> dashboard app (FastAPI, polls every cluster)
                                              ├─ Proxmox API  (read-only token)
                                              ├─ Scale REST API (read-only user)
                                              ├─ SQLite  data/events.db  (events, alert state, silences, version history)
                                              ├─> Teams webhook / SMTP email   (alerts)
                                              └─> Healthchecks ping            (dead-man's switch)
```

## Quick start
1. Build the VM (Ubuntu cloud image on Proxmox): [`deploy/README.md`](deploy/README.md) (`deploy/proxmox-create-vm.sh`).
2. On the VM: `git clone` this repo to `/opt/dashboard`, then
   ```
   cp config.example.yaml config.yaml && cp .env.example .env
   deploy/set-password.sh admin            # the web login (Caddy basic auth)
   docker compose up -d --build            # https://<vm-address>  (self-signed certificate warning is expected)
   ```
3. Add clusters and alert secrets with the helper (never hand-edit secrets): [`docs/clusters.md`](docs/clusters.md).
4. Set up Teams / email alerts and test them: see **Alerts** below.

## Onboarding a new cluster
The short version (full guide and troubleshooting: [`docs/clusters.md`](docs/clusters.md)):
1. **Check reachability from the dashboard VM** first: `curl -sk -o /dev/null -w "%{http_code}\n" https://<node>:8006`
   for every node. `000` means a route or firewall is missing (NetBird route, site firewall); fix that before going on.
2. **On one node of the cluster, as root:** run `deploy/pve-create-monitor.sh "<Name>" --with-updates` (how to run it from
   a laptop: [`docs/clusters.md`](docs/clusters.md)). It makes the read-only `monitor@pve` user and `dashboard` token
   and prints the secret **once**, plus a ready-made `cluster_config.py add` command that already lists the other
   nodes as `--fallback` addresses.
3. **On the dashboard:** either press **+ Add cluster** on the page (fill in the address, other nodes and the secret,
   **Test connection**, **Save**: it starts polling at once, no restart), or on the VM (`/opt/dashboard`, after
   `git pull`) run the printed command and paste the secret at the hidden prompt. Example, a three-node cluster:
   ```
   python3 deploy/cluster_config.py add proxmox "PVE-Site2" https://10.0.2.11:8006 \
     --fallback https://10.0.2.12:8006,https://10.0.2.13:8006 --apply
   ```
   Scale: create a read-only user in its UI, then `add scale "<Name>" https://<address> --user monitor --apply`.
4. **Confirm:** `python3 deploy/cluster_config.py check` shows `[OK ]`, and within a minute the card appears with every
   node online and the right version. A red card explains itself (see "If a card shows UNREACHABLE" in the guide).

Why fallbacks: every node of a Proxmox cluster serves the same API. With `fallback_urls`, if the first node is down
the dashboard asks the next one, so the card shows "node offline" instead of the whole cluster as UNREACHABLE, and its
Open/Updates buttons point at a node that answered. A login error (401/403) is not retried on the other nodes. While a fallback is
answering, **Active problems** shows a warning (page only, no alert) naming the address that stopped answering, so a
dead node or a changed address (e.g. a NetBird IP) doesn't go unnoticed.

### Adding clusters from the page
**+ Add cluster** (top right) opens a form: type, name, address, other nodes (Proxmox), token id or user, secret, and
optional console link / SSH user / overdue days. The form shows the command to run on the cluster first. **Test
connection** says what's wrong in plain words (wrong secret, no route, certificate); **Save** tests again and only saves a
working cluster, unless you tick "Save even though the test failed". The card appears straight away and alerts work
as for any other cluster. Clusters added this way get an **Edit** button (change settings, leave the secret blank to
keep it, or **Remove**). To rename one, remove it and add it again.

Where they live: the dashboard's database (`data/events.db`, owner-only), not `config.yaml`, so `git pull` and
`cluster_config.py` never touch them; `cluster_config.py list` shows them too (with `sudo`, as the file is root-only).
`config.yaml` clusters are listed as before and can't be edited from the page. Anyone with the dashboard login can add
or remove clusters this way; set `ui_cluster_management: false` in `config.yaml` to turn the button and its API off.

## Day-to-day
| Task | Command (on the VM, in `/opt/dashboard`) |
|---|---|
| Update the dashboard | `git pull && docker compose up -d --build` (code is inside the image, so `--build`) |
| Add / remove / rename a cluster, fix a secret | `python3 deploy/cluster_config.py add\|remove\|rename\|set-secret ...` ([guide](docs/clusters.md)) |
| Change a cluster's address or fallbacks | `python3 deploy/cluster_config.py set-urls "Name" https://<main>:8006 https://<node2>:8006 --apply` |
| Check config and secrets | `python3 deploy/cluster_config.py check` |
| Store any secret (SMTP password, Teams URL) | `python3 deploy/cluster_config.py set-env NAME` |
| Send a test alert | `docker compose exec dashboard python -m app.testalert` (`--delay 30`, `--kind down\|stale`, `--cluster NAME` to test with that cluster's real buttons) |
| Reset the web password | `deploy/set-password.sh admin && docker compose restart caddy` |
| Check the VM matches the repo (read-only) | `bash deploy/compare-live.sh` (add `--patch` to save uncommitted edits for review) |
| See logs | `docker compose logs -f dashboard` |

## Configuration (`config.yaml`)
Secrets are never in this file. A line ending `_env` holds the **name** of a variable in `.env`.

| Key | Meaning | Default |
|---|---|---|
| `poll_interval` | seconds between polls | 60 |
| `alerts.fail_threshold` | consecutive failed polls before alerting | 2 |
| `alerts.offline_repeat_hours` | re-alert this often while a cluster or node is still offline (0 = alert once per outage) | 0 |
| `alerts.repeat_hours` | re-alert this often while drives are still unhealthy (0 = off) | 1 |
| `alerts.stale_days` | Proxmox: alert when no update seen for N days (0 = off); per cluster `stale_days:` overrides | 30 |
| `alerts.stale_reminder_days` | repeat the overdue alert this often | 7 |
| `alerts.webhook_url_env`, `alerts.webhook_format` | Teams (or Slack-style) webhook; `teams` or `text` | `text` |
| `alerts.dashboard_url` | adds an "Open dashboard" button/link to alerts | none |
| `alerts.teams_mention` | account(s) to @mention on DOWN/overdue Teams cards | none |
| `alerts.updates.*` | separate route for overdue-update alerts: `webhook_url_env`, `webhook_format`, `teams_mention`, `email` (true/false). Unset keys reuse the main ones, except `teams_mention` (default nobody) | not set = same as outages |
| `alerts.smtp.*` | `host, port, starttls, username, password_env, from, to` (`to` may be one address or several, comma-separated) | none |
| `ui_cluster_management` | show **+ Add cluster** and allow add/edit/remove from the page (top level) | true |
| `deadman_url_env` | Healthchecks ping URL variable (top level) | none |
| cluster `type` | `proxmox` or `scale` | |
| cluster `url`, `link` | API address; optional console/SSO link for **Open** | link = url |
| cluster `fallback_urls` | other nodes' API addresses, tried in order when `url` doesn't answer | none |
| cluster `token_id` + `token_secret_env` | Proxmox API token | |
| cluster `username` + `password_env` | Scale read-only user | |
| cluster `verify_tls` | verify the cluster's HTTPS certificate | **true** (set `false` for self-signed) |
| cluster `ssh_user` | login used by the SSH (copy) buttons | `root` |

## Alerts
- **What triggers one:** node offline, cluster unreachable, Scale drive unhealthy (each after `fail_threshold` checks); a
  Proxmox cluster with no update seen for `stale_days`.
- **Buttons / links:** every alert carries **Open <cluster>** (the same address as the page's Open button: your SSO `link`, else the
  cluster `url`). Overdue-update alerts for Proxmox also get **Updates page (<node>)**, which jumps to that node's Updates tab.
  Email and text webhooks list the same links. `alerts.dashboard_url` adds an "Open dashboard" link.
- **NO ANSWER or DOWN:** *NO ANSWER* (amber) means none of the cluster's addresses responded, which is what a power cut, an
  internet outage or a VPN tunnel being down looks like (a host that is switched off looks the same from here). *DOWN* (red)
  means the site is answering but something is wrong: a node offline, the connection refused, the login rejected, an
  error page. If the site comes back but the cluster doesn't, the NO ANSWER is followed by one DOWN.
- **Reminders:** a cluster or node being offline alerts once, then stays on **Active problems** until it recovers. Set
  `offline_repeat_hours` to be reminded ("still down after 3h"). Unhealthy drives repeat every `repeat_hours`. Reminders
  are not added to the history list. An alert that no channel accepted is retried every 5 minutes. Overdue-update reminders repeat every `stale_reminder_days`.
- **Outages vs updates:** outages (unreachable, node offline, bad drives) use the main settings. Set `alerts.updates`
  to send overdue-update alerts to their own channel, without the @mention (so no phone push), and optionally without
  email. Example: a "Fleet Updates" channel with its own Workflow, `set-env TEAMS_UPDATES_WEBHOOK`, then under `alerts:`
  `updates: {webhook_url_env: TEAMS_UPDATES_WEBHOOK, email: false}`. Test with `python -m app.testalert --kind stale`.
- **Silence from Teams or email:** with `alerts.dashboard_url` set, cards for problems that repeat carry **Silence 4h** and
  **Silence until fixed** buttons (offline alerts only if `offline_repeat_hours` is set), and overdue cards carry **Silence 7d** and **Silence until updated**. A button opens a confirm page on the
  dashboard (log in, pick how long, Confirm). It does not silence on its own, because link previews and mail scanners open
  links too. Your phone needs to reach the dashboard (NetBird/VPN). Replying in Teams to mute is not possible with a
  Workflow webhook; see [`deploy/README.md`](deploy/README.md) for what that would take.
- **Silence:** on the **Active problems** list choose *Silence…* (1h / 4h / 24h / 7d / until fixed). A silenced problem
  stays visible, sends nothing, resumes reminders when the silence ends, and "until fixed" ends by itself on recovery. If it
  recovered after having alerted, you still get the recovery message. Silences are shared by everyone who can log in.
- **Teams:** create a Workflow in the channel ("Send webhook alerts to a channel" / "Post to a channel when a webhook request
  is received"), save its URL with `set-env TEAMS_WEBHOOK`, set `webhook_url_env`, `webhook_format: teams`, and
  `teams_mention: you@yourdomain` (a mention is what makes Teams push to your phone). Details and fixes: [`deploy/README.md`](deploy/README.md).
- **Email:** the `alerts.smtp` block (the sender address must be verified at your SMTP provider).
- **Restarting the dashboard** does not repeat alerts already sent: alert state, silences and history are all saved.
- **Dead-man's switch:** [`deadman/README.md`](deadman/README.md) (self-hosted Healthchecks on a different machine/site).

## Accounts and permissions (read-only everywhere)
- **Proxmox:** `deploy/pve-create-monitor.sh "<name>"` on one node per cluster makes `monitor@pve` with the `PVEAuditor` role
  and a `dashboard` token. `--with-updates` additionally grants `Sys.Modify` on `/nodes` (a little more than read-only) so
  pending-update counts can be shown. `--rotate` replaces a token.
- **Scale:** create a read-only `monitor` user in the Scale UI.

## Security notes
- **Clusters added from the page keep their token/password in the dashboard's database** (`data/events.db`, owner-only), the same
  trust level as `.env`. Treat `data/` like `.env`: don't copy it into tickets or chat. A saved secret is only ever used against the
  address it was saved with: change the address and you must type the secret again. Turn the feature off with `ui_cluster_management: false`.
- The app has no login of its own: it listens only inside Docker, and **Caddy** provides HTTPS and a basic-auth login.
  Keep the VM's firewall tight (SSH from your admin networks, 443 only).
- Secrets live in `/opt/dashboard/.env` on the VM, and for clusters added from the page in `data/events.db` (both plain
  text, owner-only). Use read-only accounts so a leak is low impact. Secrets are never sent back to the browser.
- Adding clusters from the page lets anyone with the dashboard login make the dashboard connect to an address they
  choose (that's what Test connection does). Turn it off with `ui_cluster_management: false` if that matters.
- Silence requests need a custom header, so another website can't trigger them through your logged-in browser.
- The dashboard can't change anything on your clusters. "Updates" and "Embed" just open the cluster's own console.

## Repository layout
```
app/            FastAPI app: collectors (Proxmox, Scale), alert engine, storage, dead-man ping, static page
deploy/         VM build (cloud-init), Caddy login helper, cluster_config.py, pve-create-monitor.sh, runbook
deadman/        Self-hosted Healthchecks (compose + setup)
docs/           clusters.md (add/remove clusters)
scripts/windows dev-setup.ps1 (move/clone repos out of OneDrive to C:\dev)
tests/          pytest suite (pip install -r requirements.txt && pytest)
Caddyfile, docker-compose.yml, Dockerfile, config.example.yaml, .env.example
```

## Limits worth knowing
- Scale: CPU/memory come from per-node stats; update tracking is display-only and Scale never alerts on staleness.
- "Last updated" starts as "watching since <date>" because the real date of the last update isn't knowable the first time
  a cluster is seen; the 30 days count from then.
- Embedding a console can be blocked by the cluster (frame headers); use **Open in new tab** then.
- Alerts depend on the dashboard VM being up. Use the dead-man's switch for that.
