# Dead-man's switch (self-hosted Healthchecks)

The dashboard pings this after every **complete** poll cycle. If the pings stop for longer than the check's
Period + Grace Time, Healthchecks alerts you. That covers the dashboard VM, its Docker stack, or its network being
down, which the dashboard can't report about itself.

**Where to run it:** a machine at a different site, or at least not on the dashboard VM's Proxmox host or NAS. It needs
Docker + Docker Compose, TCP **8000** reachable from the dashboard VM (and from you), and outbound access for the
alert channel (SMTP and/or Teams).

> Verified against the official Healthchecks Docker docs and sample compose: image `healthchecks/healthchecks`,
> port 8000, SQLite via `DB=sqlite` + `DB_NAME`, the superuser command, the required settings, and the check settings
> named *Period* and *Grace Time*. **Not verified** (not stated in the docs pages I could read): whether the built-in
> Microsoft Teams integration accepts a Teams *Workflows* URL, and the exact placeholder syntax of the generic Webhook.
> Steps below say what to do if either doesn't work.

## 1. Install (fastest: one script)
On the machine that will host it, paste `deadman/setup.sh` from GitHub into a file (`cat > setup.sh`, paste, press Ctrl-D) and run
`bash setup.sh`. It asks for this machine's address and (optionally) the email settings, writes the compose file and `.env`, starts
Healthchecks, and walks you through creating your login. Then continue at step 2. The manual route is below if you prefer it.

### Manual install
Copy this `deadman/` folder to the machine (for example from your laptop: `scp -r C:\dev\hypervisor-web\deadman user@host:~/deadman`), then:
```
cd ~/deadman
cp .env.example .env
nano .env                     # SECRET_KEY, SITE_ROOT, PING_ENDPOINT, ALLOWED_HOSTS (all three use this machine's address), email settings
docker compose up -d
docker compose ps                               # wait until STATUS shows (healthy): the image checks itself
docker compose exec healthchecks /opt/healthchecks/manage.py createsuperuser
```
Open `SITE_ROOT` in a browser and log in with the account you just created. A `400 Bad Request` page means `ALLOWED_HOSTS`
doesn't match the address you typed.

## 2. Create the check
New check, name **Fleet Dashboard poller**, schedule **Simple**, **Period 5 minutes**, **Grace Time 5 minutes**
(the dashboard polls every 60 s, so this tolerates a slow cycle but notices within about 10 minutes).
Copy its **ping URL**: `PING_ENDPOINT` + the check's id. Test it from the dashboard VM:
```
curl -fsS http://<this-machine>:8000/ping/<uuid>      # prints: OK
```

## 3. Tell Healthchecks how to alert you
Integrations, then add one or both, and attach them to the check:
- **Email (recommended, built in):** uses the `EMAIL_*` settings from `.env`. A different channel from Teams is a good thing for a watchdog.
- **Microsoft Teams:** try the built-in *Microsoft Teams* integration with your Fleet channel's Workflow URL. If it rejects the URL, use the
  generic **Webhook** integration instead: method POST, content type `application/json`, URL = the Workflow URL, with this as the body
  for "down" (use the placeholders the form lists for the check name; `$NAME` is what I expect, but check the form):
  ```
  {"type":"message","attachments":[{"contentType":"application/vnd.microsoft.card.adaptive","contentUrl":null,"content":{"type":"AdaptiveCard","version":"1.4","body":[{"type":"TextBlock","text":"WATCHDOG: $NAME is DOWN","weight":"Bolder","color":"Attention","wrap":true},{"type":"TextBlock","text":"No heartbeat from the Fleet Dashboard. The dashboard VM, its Docker stack or its network may be down.","wrap":true}]}}]}
  ```
  and the same with `is back UP` / `"color":"Good"` for "up". Anything you type with a literal `$` that is not a placeholder may need escaping; the form says how.

## 4. Point the dashboard at it
On the dashboard VM (`/opt/dashboard`):
```
python3 deploy/cluster_config.py set-env DEADMAN_URL      # paste the ping URL (hidden prompt)
nano config.yaml                                          # add at the top level (not under alerts):   deadman_url_env: DEADMAN_URL
python3 deploy/cluster_config.py check                    # should show deadman_url_env: DEADMAN_URL is set
docker compose up -d --force-recreate dashboard
```
Within a minute the check in Healthchecks turns green.

If a poll cycle ever crashes (a bug, not a cluster being down: unreachable clusters are normal results), the dashboard
sends Healthchecks' **fail** signal (`<ping URL>/fail`), so you are alerted at once instead of after Period + Grace. The
next good cycle turns it green again. Failed pings are logged with the host only, never the full ping URL (anyone holding
that URL could keep the check green).

## 5. Prove it works
1. On the dashboard VM: `docker compose stop dashboard`.
2. After about 10 minutes (period + grace) you should get the DOWN notice on every channel you attached.
3. `docker compose start dashboard`. The check goes green again and you should get the "up" notice.

## Keeping it healthy
- `restart: unless-stopped` brings it back after a reboot. Update with `docker compose pull && docker compose up -d`.
- The only data is the `hc_data` volume (a small SQLite file). Losing it just means recreating the check and the integrations.
- It has no TLS here: keep port 8000 on your internal/VPN network. If you ever expose it, put a TLS reverse proxy in front (the official docs explain the required `X-Forwarded-*` headers).
