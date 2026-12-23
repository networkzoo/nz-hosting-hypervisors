#!/usr/bin/env bash
# Read-only report: is what is RUNNING on this VM the same as what is in the repo?
# Run on the dashboard VM:   cd /opt/dashboard && bash deploy/compare-live.sh
#   (or keep a loose copy elsewhere, e.g. /tmp/compare-live.sh, and run it from inside /opt/dashboard)
# It changes nothing. It prints file names, counts and hashes only, never file contents, and never touches .env/config.yaml.
# Add --patch to also save the uncommitted changes of tracked files to a patch file you can send for review.
set -u
ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT" || exit 1
PATCH=0; [[ ${1:-} == "--patch" ]] && PATCH=1
hr() { printf '\n== %s ==\n' "$1"; }

hr "1. The checkout in $(pwd)"
git fetch -q origin 2>/dev/null || echo "(could not fetch origin: the comparison uses what was last fetched)"
echo "branch : $(git branch --show-current)"
echo "commit : $(git log -1 --format='%h  %ad  %s' --date=short)"
MAIN=origin/main; git rev-parse -q --verify "$MAIN" >/dev/null || MAIN=
if [[ -n $MAIN ]]; then
  echo "vs origin/main: $(git rev-list --count "$MAIN"..HEAD) commit(s) here that are not on main, $(git rev-list --count HEAD.."$MAIN") on main that are not here"
  if [[ $(git rev-list --count HEAD.."$MAIN") -gt 0 ]]; then echo "-> this VM is BEHIND main:   git checkout main && git pull   (then docker compose up -d --build)"; fi
fi
UNPUSHED=$(git log --branches --not --remotes --format='  %h %s' 2>/dev/null)
if [[ -n $UNPUSHED ]]; then echo "commits that exist ONLY on this VM (never pushed):"; echo "$UNPUSHED"; else echo "commits only on this VM: none"; fi

hr "2. Files edited on this VM but not committed (tracked files)"
if [[ -z $(git status --porcelain --untracked-files=no) ]]; then echo "none"; else git status --short --untracked-files=no; git diff --stat | tail -15; fi

hr "3. New files on this VM that git doesn't know about (secrets/config are ignored, so not listed)"
NEW=$(git ls-files --others --exclude-standard | grep -v -x 'deploy/compare-live.sh'); [[ -z $NEW ]] && echo "none" || echo "$NEW"

hr "4. What is actually RUNNING in the container vs the checkout"
if ! command -v docker >/dev/null || ! docker compose ps --status running 2>/dev/null | grep -q dashboard; then
  echo "(the dashboard container is not running, or docker isn't available to this user, so nothing to compare)"
else
  IMG=$(docker compose images -q dashboard 2>/dev/null | head -1)
  [[ -n $IMG ]] && echo "image built (UTC): $(docker inspect -f '{{.Created}}' "$IMG" 2>/dev/null | cut -c1-19)   |   checkout last changed (UTC): $(TZ=UTC git log -1 --format=%cd --date=format-local:'%Y-%m-%dT%H:%M:%S')"
  # One command, run in both places, so both sides list exactly the same kinds of files.
  REMOTE='cd /srv && find app -type f \( -name "*.py" -o -name "*.html" -o -name "*.png" \) ! -path "*/__pycache__/*" | sort | xargs sha256sum'
  local_h=$(sh -c "${REMOTE#cd /srv && }" 2>/dev/null)
  live_h=$(docker compose exec -T dashboard sh -c "$REMOTE" 2>/dev/null)
  if [[ -z $local_h ]]; then echo "(could not list the files in this checkout; not comparing)"
  elif [[ -z $live_h ]]; then echo "(could not read the container's files; not comparing)"
  else
    DIFFS=$(join -a1 -a2 -e MISSING -o 0,1.2,2.2 \
              <(echo "$live_h" | awk '{print $2" "$1}' | sort) <(echo "$local_h" | awk '{print $2" "$1}' | sort) |
            awk '$2!=$3 { if ($2=="MISSING") print "  only in the checkout (not in the running app): " $1;
                          else if ($3=="MISSING") print "  only in the running app (not in the checkout): " $1;
                          else print "  different content: " $1 }')
    if [[ -z $DIFFS ]]; then echo "container code == checkout (the running app matches the files in this folder)"
    else
      echo "the running app DIFFERS from this checkout:"; echo "$DIFFS"
      echo "-> if the checkout is the newer side, rebuild:  docker compose up -d --build"
      echo "-> 'only in the running app' or 'different content' with an OLD build date can mean features exist ONLY in the running app: save them before rebuilding."
    fi
  fi
fi

hr "5. Local settings present (names and dates only)"
ls -l --time-style=long-iso config.yaml .env caddy/auth.caddy 2>/dev/null | awk '{print "  " $6, $7, $8}'
ls data 2>/dev/null | sed 's/^/  data\//'

if [[ $PATCH -eq 1 ]]; then
  hr "6. Patch of uncommitted changes"
  OUT=${TMPDIR:-/tmp}/live-changes-$(date +%Y%m%d-%H%M).patch
  git diff > "$OUT"; { git ls-files --others --exclude-standard | while read -r f; do git diff --no-index /dev/null "$f"; done; } >> "$OUT" 2>/dev/null
  echo "saved: $OUT ($(wc -l < "$OUT") lines). Read it before sharing: it contains the code you changed."
fi
echo; echo "Done. Nothing was changed."
