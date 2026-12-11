#!/usr/bin/env bash
# One-shot installer for the self-hosted Healthchecks watchdog (the dashboard's dead-man's switch).
# Run it on the machine that will host the watchdog (a different site from the dashboard VM).
# Needs: Docker with the Compose plugin. It is self-contained: it writes its own compose file and .env.
#
#   bash setup.sh [install-folder]        # default folder: ~/healthchecks
set -euo pipefail

DIR=${1:-$HOME/healthchecks}
PORT=8000
die() { echo "ERROR: $*" >&2; exit 1; }

command -v docker >/dev/null || die "docker is not installed"
docker compose version >/dev/null 2>&1 || die "the 'docker compose' plugin is not available"

mkdir -p "$DIR"; cd "$DIR"
[[ ! -f .env ]] || die "$DIR/.env already exists. To start over, remove it (and the old container) first; I won't overwrite it."

DEFAULT_HOST=$(hostname -I 2>/dev/null | awk '{print $1}')
read -rp "Address the dashboard VM (and you) will use to reach this machine [${DEFAULT_HOST}]: " HOST
HOST=${HOST:-$DEFAULT_HOST}
[[ -n $HOST ]] || die "an address is required"
[[ $HOST =~ ^[A-Za-z0-9.-]+$ ]] || die "use just an IP or hostname, no http:// or port"

if command -v openssl >/dev/null; then SECRET=$(openssl rand -hex 32)
else SECRET=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'); fi

{
  echo "# Written by setup.sh. Values with symbols are single-quoted."
  echo "SECRET_KEY='$SECRET'"
  echo "SITE_NAME='NZ Watchdog'"
  echo "SITE_ROOT='http://$HOST:$PORT'"
  echo "PING_ENDPOINT='http://$HOST:$PORT/ping/'"
  echo "ALLOWED_HOSTS='$HOST,localhost'"
} > .env

read -rp "Set up email alerts from the watchdog now? (recommended) [Y/n]: " WANT_MAIL
if [[ ! ${WANT_MAIL:-Y} =~ ^[Nn] ]]; then
  read -rp "  SMTP server [mail.smtp2go.com]: " EH;   EH=${EH:-mail.smtp2go.com}
  read -rp "  SMTP port [2525]: " EP;                 EP=${EP:-2525}
  read -rp "  SMTP username: " EU
  read -rsp "  SMTP password (hidden): " EW; echo
  read -rp "  'From' address [alerts@networkzoo.ca]: " EF; EF=${EF:-alerts@networkzoo.ca}
  [[ $EW != *"'"* ]] || die "the SMTP password can't contain a single quote (') - edit .env by hand instead"
  {
    echo "DEFAULT_FROM_EMAIL='$EF'"
    echo "EMAIL_HOST='$EH'"
    echo "EMAIL_PORT='$EP'"
    echo "EMAIL_USE_TLS='True'"
    echo "EMAIL_HOST_USER='$EU'"
    echo "EMAIL_HOST_PASSWORD='$EW'"
  } >> .env
fi
chmod 600 .env

cat > docker-compose.yml <<'YAML'
services:
  healthchecks:
    image: healthchecks/healthchecks:latest     # official pre-built image; pin a version tag once it works
    restart: unless-stopped
    ports: ["8000:8000"]
    env_file: .env
    environment:
      - DB=sqlite
      - DB_NAME=/data/hc.sqlite
      - DEBUG=False
      - REGISTRATION_OPEN=False
    volumes:
      - hc_data:/data
volumes:
  hc_data:
YAML

echo ">> Starting Healthchecks (first start downloads the image and runs migrations)..."
docker compose up -d
# Wait for the image's own HEALTHCHECK (it fetches /api/v3/status/, which needs the web server up and
# the database migrated). Checking the TCP port is not enough: Docker publishes 8000 the moment the
# container starts, long before uwsgi answers, and createsuperuser then fails on an unmigrated database.
echo -n ">> Waiting for Healthchecks to report healthy"
CID=$(docker compose ps -q healthchecks)
[[ -n $CID ]] || { docker compose logs --tail=30 healthchecks; die "the container did not start; the log above says why"; }
STATUS=starting
for _ in $(seq 1 120); do
  STATUS=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$CID" 2>/dev/null || echo gone)
  [[ $STATUS == healthy || $STATUS == unhealthy || $STATUS == exited || $STATUS == gone ]] && break
  echo -n "."; sleep 2
done
echo " $STATUS"
[[ $STATUS == healthy ]] || { docker compose logs --tail=30 healthchecks; die "Healthchecks did not become healthy (last status: $STATUS); the log above says why"; }

echo ">> Create the login you'll use to sign in to Healthchecks:"
docker compose exec healthchecks /opt/healthchecks/manage.py createsuperuser || \
  die "creating the login failed. Retry with: cd $DIR && docker compose exec healthchecks /opt/healthchecks/manage.py createsuperuser"

cat <<MSG

==============================================================================
 Healthchecks is running:  http://$HOST:$PORT      (installed in $DIR)
==============================================================================
 Next:
  1. Open that address and sign in with the account you just created.
  2. Create a check named "Fleet Dashboard poller": Schedule = Simple, Period = 5 minutes, Grace Time = 5 minutes.
  3. Add an alert channel (Integrations): Email, and/or Microsoft Teams, then attach it to the check.
  4. Copy the check's ping URL (it starts with http://$HOST:$PORT/ping/).
  5. On the dashboard VM:  python3 deploy/cluster_config.py set-env DEADMAN_URL
     then add  deadman_url_env: DEADMAN_URL  at the top level of config.yaml,
     then  docker compose up -d --force-recreate dashboard
 Make sure TCP $PORT is allowed from the dashboard VM to this machine.
MSG
