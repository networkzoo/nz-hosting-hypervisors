#!/usr/bin/env bash
# Run as root on ONE node of each Proxmox cluster (users, ACLs and tokens are cluster-wide).
# Creates a read-only monitoring user + API token for the dashboard, then prints the config to paste.
#
#   ./pve-create-monitor.sh [cluster-name] [--rotate] [--with-updates]
#
#   --with-updates  also lets the monitor user read each node's pending package updates.
#                   Proxmox only reveals that to accounts with Sys.Modify, which is MORE than
#                   read-only (it can change node system settings), so it is opt-in. The grant is
#                   a separate role (DashboardUpdates) on /nodes only, and can be removed with:
#                   pveum acl delete /nodes --users monitor@pve --roles DashboardUpdates
#
# Safe to re-run: existing user/permissions are left alone. If the token already exists its secret
# can't be shown again; use --rotate to replace it with a new one.
# Needs only the built-in PVEAuditor role unless --with-updates is given.
set -euo pipefail

USER_ID=${MONITOR_USER:-monitor@pve}
TOKEN=${MONITOR_TOKEN:-dashboard}
ROLE=${MONITOR_ROLE:-PVEAuditor}
ROTATE=0
WITH_UPDATES=0
NAME=""
for a in "$@"; do
  case $a in
    --rotate) ROTATE=1 ;;
    --with-updates) WITH_UPDATES=1 ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    -*) echo "ERROR: unknown option '$a' (this copy of the script may be out of date - fetch the latest)" >&2; exit 2 ;;
    *) NAME=$a ;;
  esac
done

die() { echo "ERROR: $*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "run as root on a Proxmox node"
command -v pveum >/dev/null && command -v pvesh >/dev/null || die "pveum/pvesh not found - is this a Proxmox VE node?"

if [[ -z $NAME ]]; then
  NAME=$(pvecm status 2>/dev/null | awk '/^Name:/{print $2; exit}') || true
  NAME=${NAME:-$(hostname -s)}
fi
ENVVAR="PVE_$(tr -c 'A-Za-z0-9\n' '_' <<<"${NAME^^}")_TOKEN"
TOKEN_ID="$USER_ID!$TOKEN"

echo ">> User $USER_ID"
if pvesh get "/access/users/$USER_ID" >/dev/null 2>&1; then
  echo "   already exists"
else
  pveum user add "$USER_ID" --comment "Read-only monitoring for the fleet dashboard"
  echo "   created (no password; it can't log in)"
fi

echo ">> Permission: $ROLE on / (read-only)"
pveum acl modify / --users "$USER_ID" --roles "$ROLE"

if [[ $WITH_UPDATES -eq 1 ]]; then
  echo ">> Extra permission: Sys.Modify on /nodes (pending-updates counts) - more than read-only"
  pvesh get "/access/roles/DashboardUpdates" >/dev/null 2>&1 || pveum role add DashboardUpdates --privs Sys.Modify
  pveum acl modify /nodes --users "$USER_ID" --roles DashboardUpdates
fi

echo ">> API token $TOKEN_ID"
if pvesh get "/access/users/$USER_ID/token/$TOKEN" >/dev/null 2>&1; then
  if [[ $ROTATE -eq 1 ]]; then
    pveum user token remove "$USER_ID" "$TOKEN"
    echo "   old token removed"
  else
    echo "   already exists - its secret can't be shown again."
    echo "   Re-run with --rotate to replace it with a new one."
    exit 0
  fi
fi
OUT=$(pveum user token add "$USER_ID" "$TOKEN" --privsep 0 --comment "Fleet dashboard" --output-format json)
SECRET=$(grep -oP '"value"\s*:\s*"\K[^"]+' <<<"$OUT" || true)
[[ -n $SECRET ]] || die "token created but secret not found in output; delete it and retry"

echo ">> Testing the token against this node"
if curl -sk -K - https://localhost:8006/api2/json/version <<<"header = \"Authorization: PVEAPIToken=$TOKEN_ID=$SECRET\"" | grep -q '"version"'; then
  echo "   OK"
else
  echo "   WARNING: test request failed (is port 8006 reachable from here?). Token may still be fine." >&2
fi

IP=$(hostname -I | awk '{print $1}')
# Every node's cluster address (from corosync), this node first, so the dashboard can fall back to
# another node when this one is down. A standalone host just gets its own address.
OTHERS=$(pvesh get /cluster/status --output-format json 2>/dev/null | python3 -c '
import json, sys
nodes = [n for n in json.load(sys.stdin) if n.get("type") == "node" and n.get("ip")]
me = [n["ip"] for n in nodes if n.get("local")]
print(" ".join(n["ip"] for n in nodes if n["ip"] not in me))
print(me[0] if me else "")' 2>/dev/null || true)
LOCAL_IP=$(sed -n 2p <<<"$OTHERS"); OTHERS=$(sed -n 1p <<<"$OTHERS")
IP=${LOCAL_IP:-$IP}
FALLBACK_YAML=""; FALLBACK_ARG=""
if [[ -n $OTHERS ]]; then
  FALLBACK_YAML="     fallback_urls: [$(for o in $OTHERS; do printf '"https://%s:8006", ' "$o"; done | sed 's/, $//')]"
  FALLBACK_ARG=" --fallback $(for o in $OTHERS; do printf 'https://%s:8006,' "$o"; done | sed 's/,$//')"
fi
cat <<MSG

=============================================================================
 SAVE THIS NOW - the secret is shown only once. Nothing was written to disk.
=============================================================================
 Easiest: on the dashboard VM, in /opt/dashboard, run this and paste the secret when asked:
   python3 deploy/cluster_config.py add proxmox "$NAME" https://$IP:8006$FALLBACK_ARG --apply

 Token secret ($ENVVAR):
   $SECRET

 Or by hand - .env:  $ENVVAR=<the secret above>
 and config.yaml  (check the addresses are the ones the dashboard VM should use):
   - name: $NAME
     type: proxmox
     url: https://$IP:8006
     token_id: $TOKEN_ID
     token_secret_env: $ENVVAR
     verify_tls: false
${FALLBACK_YAML}
=============================================================================
MSG
