# Deploying the dashboard VM (Proxmox)

## Prereqs on the Proxmox host
- Datacenter > Storage > (your `local`) > Content: tick **Snippets**.
- A root SSH public key (or point `SSH_KEY_FILE` at the key you'll use to log in).

## Create the VM
```
IP_CIDR=192.0.2.10/24 GATEWAY=192.0.2.1 ADMIN_CIDR=192.0.2.0/24,198.51.100.0/24 VLAN=20 BRIDGE=vmbr0 \
  ./deploy/proxmox-create-vm.sh
```
Defaults: bridge vmbr0 (set `BRIDGE=` to the one your network uses), VMID 9100, 2 vCPU, 2 GB RAM, 20 GB disk, auto-start on boot, UEFI. Override with env vars (see script header).
The VM boots, installs Docker/ufw/etc., reboots once, then is ready. Login: `ssh ops@<ip>` (key only).

Installed by hand from the ISO instead? Run `deploy/bootstrap.sh` as root in the VM.

## Deploy the app (on the VM)
```
ssh ops@<ip>
ssh-keygen -t ed25519 -f ~/.ssh/deploy -N ""      # then add ~/.ssh/deploy.pub as a read-only Deploy key
                                                  # (GitHub repo > Settings > Deploy keys)
GIT_SSH_COMMAND="ssh -i ~/.ssh/deploy" git clone -b main git@github.com:networkzoo/nz-hosting-hypervisors.git /opt/dashboard
cd /opt/dashboard
cp config.example.yaml config.yaml && cp .env.example .env    # edit both
deploy/set-password.sh admin                                  # dashboard login (do this BEFORE docker compose up)
docker compose up -d --build
```
Set `DASH_HOSTS` in `.env` to every address you browse to (comma-separated), then `docker compose up -d`. Browse to `https://<ip>` (accept the self-signed cert warning). Only port 443 is exposed, behind the login.

## Adding Proxmox clusters
On **one node of each cluster**, as root: `deploy/pve-create-monitor.sh "<cluster name>"`.
It creates a read-only `monitor@pve` user and a `dashboard` API token, tests it, and prints the
`.env` and `config.yaml` lines to paste. Re-run with `--rotate` to replace a token.

## Adding clusters to the dashboard (no hand-editing YAML)
On the VM, from `/opt/dashboard`:
```
python3 deploy/cluster_config.py add proxmox "Site-A" https://198.51.100.30:8006 --apply
python3 deploy/cluster_config.py add scale   "Site-B"   https://203.0.113.10 --user monitor --apply
python3 deploy/cluster_config.py check      # validates config.yaml and that every secret is in .env
python3 deploy/cluster_config.py list
python3 deploy/cluster_config.py set-secret Site-A --apply   # replace a wrong/rotated secret
python3 deploy/cluster_config.py set-env SMTP_PASSWORD --apply   # store ANY secret in .env (hidden prompt)
python3 deploy/cluster_config.py rename OLD NEW --apply      # rename:  rename -- "--odd-name" NEW
python3 deploy/cluster_config.py remove NAME --drop-secret --apply
```
It prompts for the secret (hidden), writes it to `.env`, appends a correctly indented entry, keeps a
`config.yaml.bak`, and with `--apply` recreates the dashboard container. Defaults: Proxmox token id
`monitor@pve!dashboard`, TLS verification off (`--verify-tls` to turn on).

### Pending-updates counts (optional, Proxmox)
`deploy/pve-create-monitor.sh "<name>" --with-updates` also grants `Sys.Modify` on `/nodes` (a separate
`DashboardUpdates` role) so the dashboard can show per-node pending updates. That is more than read-only,
so it is opt-in per cluster. Re-running it on an existing cluster adds the grant without touching the token.
Revoke with `pveum acl delete /nodes --users monitor@pve --roles DashboardUpdates`.

## Teams alerts
1. In Teams, create the channel (e.g. "Fleet Alerts").
2. In that channel: **... > Workflows > "Post to a channel when a webhook request is received"**, name it,
   confirm the team/channel, and copy the **URL** it gives you. (Teams' older "Incoming Webhook" connector
   is being retired; Workflows replaces it. Menu names shift between Teams versions.) Treat the URL as a
   secret: anyone with it can post to the channel.
3. On the dashboard VM: add `TEAMS_WEBHOOK=<url>` to `/opt/dashboard/.env` (edit with nano), and in
   `config.yaml` under `alerts:` add `webhook_url_env: TEAMS_WEBHOOK` and `webhook_format: teams`.
4. `docker compose up -d --force-recreate dashboard`, then test:
   `docker compose exec dashboard python -m app.testalert`
   A DOWN-style and an OK-style card should appear in the channel within a few seconds.
If it fails, the command prints the error (a 4xx usually means a wrong or expired URL, or the Workflow is turned off).

## Separate channel for update alerts
Overdue-update alerts are reminders, not outages. To keep them out of the outage channel and off your phone:
1. Create a second channel (e.g. "Fleet Updates") and a Workflow in it, the same way as above. Copy its URL.
2. `python3 deploy/cluster_config.py set-env TEAMS_UPDATES_WEBHOOK` and paste the URL.
3. In `config.yaml`, under `alerts:` add
   ```
   updates:
     webhook_url_env: TEAMS_UPDATES_WEBHOOK
     email: false          # leave out to keep emailing them too
   ```
   Update cards then never @mention anyone unless you add `teams_mention:` inside `updates:`. Only want no phone push,
   same channel? Use `updates: {}`.
4. `python3 deploy/cluster_config.py check`, `docker compose up -d --force-recreate dashboard`,
   then `docker compose exec dashboard python -m app.testalert --kind stale` (should land in the new channel).

## Muting an alert from Teams
Set `alerts.dashboard_url` (e.g. `https://dashboard.example.lan`). Cards for alerts that repeat then get Silence buttons (a
cluster or node being offline alerts only once unless `alerts.offline_repeat_hours` is set) that open a confirm page
on the dashboard; one tap on Confirm silences that one problem (same as the page's Silence menu). It works from the
Teams phone app when the phone can reach the dashboard (NetBird/VPN), and it sits behind the dashboard login.

**Why not "reply to the message to mute"?** A Workflow webhook can only post; Teams doesn't send replies or card button
presses back to it (Action.Submit buttons need a bot). A true reply-to-mute would need one of:
- **A Teams bot:** an Entra app registration + Azure Bot resource, a Teams app package uploaded to your tenant and added
  to the channel, and a public HTTPS endpoint Microsoft can call (the dashboard is internal, so a small relay or tunnel
  for just that endpoint). The bot would read "mute 4h" replies and call the dashboard's silence API.
- **Power Automate:** the alert Workflow posts the card with "post adaptive card and wait for a response" (or a second
  flow watches channel replies), then calls the dashboard's silence API over HTTP. That needs the HTTP action (a premium
  licence) and the dashboard reachable from Microsoft's cloud, or an on-premises data gateway with a custom connector.
  A waiting flow also holds one run open per alert.
Both add an internet-facing path into the dashboard, so the confirm page is the default.

## Update tracking and the 30-day rule
Proxmox clusters: the dashboard remembers each node's pve-manager and kernel version and notes when they
change ("Last updated"). If none change for `alerts.stale_days` (30), it alerts in Teams and again every
7 days until an update is seen. Scale shows the same row but never alerts. When tracking starts, the real date of the
last update is unknown, so it shows "watching since <date>" and the 30 days count from then.

## Putting alert secrets in place (SMTP password, Teams URL)
Config files hold only the **name** of a secret; the value lives in `.env`. Example for email + Teams:
```
python3 deploy/cluster_config.py set-env SMTP_PASSWORD      # hidden prompt
python3 deploy/cluster_config.py set-env TEAMS_WEBHOOK      # paste the Workflow URL
```
and in `config.yaml`: `password_env: SMTP_PASSWORD`, `webhook_url_env: TEAMS_WEBHOOK`, `webhook_format: teams`,
`to: you@example.com` (one address, or several separated by commas). `python3 deploy/cluster_config.py check`
flags a real password typed into a `*_env` line. Then `docker compose exec dashboard python -m app.testalert`.

## Teams doesn't push-notify my phone
Messages a workflow posts into a channel don't notify by default. Either (a) add `teams_mention: you@yourdomain.com`
under `alerts:` in `config.yaml` (use your Teams sign-in address) so DOWN and overdue cards @mention you, or
(b) in Teams set the channel's notifications to "All new posts", or (c) point the Workflow at a group chat.
Test with the phone locked: `docker compose exec dashboard python -m app.testalert --delay 30`.
Other test options: `--kind down|stale|both`. A real end-to-end test: add a throw-away cluster with a bad address
(`cluster_config.py add proxmox "ZZ Test" https://127.0.0.1:1 --apply`, Enter at the secret prompt), wait ~2 minutes for
the alert, then `cluster_config.py remove "ZZ Test" --apply`.
