#!/usr/bin/env bash
# Replace a dataset's data from the host, when Koetai runs under Docker.
#
# A thin wrapper: copies the file into the koetai container's data volume and
# runs scripts/replace_dataset.py there, which does the actual load through the
# app's own upload job. Every other option is passed through unchanged.
#
#   scripts/replace-dataset.sh --slug col --file ~/taxa.nt.gz
#   scripts/replace-dataset.sh --slug col --file more.ttl --append
#   scripts/replace-dataset.sh --help
#
# Unlike scripts/bulk_load.sh this works on every backend and keeps the store
# up throughout; for a multi-gigabyte dump on Oxigraph the bulk loader is still
# the faster route.
#
# Which install it acts on: the one this script belongs to, i.e. the directory
# above scripts/, whatever directory you run it from. Set KOETAI_DIR to point
# it at another. Compose then picks the project the usual way, so a `name:` in
# the compose file, or COMPOSE_PROJECT_NAME / COMPOSE_FILE in the environment
# or in that install's .env, are honoured — nothing here assumes a project or
# container name. The project and containers it found are checked, and named,
# before anything is changed.
set -euo pipefail
# Which install, and therefore which Compose project, to act on.
KOETAI_DIR="${KOETAI_DIR:-$(cd "$(dirname "$(realpath -- "$0")")/.." && pwd)}"
[ -f "$KOETAI_DIR/docker-compose.yml" ] || [ -f "$KOETAI_DIR/compose.yaml" ] || [ -n "${COMPOSE_FILE:-}" ] ||
  { echo "no compose file in $KOETAI_DIR (set KOETAI_DIR to the Koetai install)" >&2; exit 1; }

ARGS=(); FILE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --file) FILE="$2"; shift 2 ;;
    *)      ARGS+=("$1"); shift ;;
  esac
done

if [ -n "$FILE" ]; then
  [ -f "$FILE" ] || { echo "no such file: $FILE" >&2; exit 1; }
  FILE="$(realpath -- "$FILE")"
fi

# Run Compose from the install, so it resolves the project exactly as an
# operator's own `docker compose` there would. Paths given on the command line
# were made absolute above, so they still mean what they meant.
cd "$KOETAI_DIR"
COMPOSE=(docker compose)
PROJECT="$("${COMPOSE[@]}" config --format json 2>/dev/null |
  python3 -c 'import json,sys; print(json.load(sys.stdin).get("name",""))' || true)"
APP_CONTAINER="$("${COMPOSE[@]}" ps --quiet koetai 2>/dev/null || true)"
if [ -z "$APP_CONTAINER" ]; then
  echo "no running koetai container in Compose project '${PROJECT:-?}' ($KOETAI_DIR)." >&2
  echo "Start it, or set KOETAI_DIR / COMPOSE_PROJECT_NAME to the install you mean." >&2
  exit 1
fi

if [ -z "$FILE" ]; then
  exec "${COMPOSE[@]}" exec -T koetai python scripts/replace_dataset.py "${ARGS[@]}"
fi
echo "project : ${PROJECT:-?}  ($KOETAI_DIR)"

# Into the data volume, not the container's /tmp: the script then hard-links it
# into the uploads directory instead of copying a large file a second time.
INCOMING="/data/incoming/$(date +%s)-$$-$(basename "$FILE")"
"${COMPOSE[@]}" exec -T koetai mkdir -p /data/incoming
"${COMPOSE[@]}" cp "$FILE" "koetai:$INCOMING"
trap '"${COMPOSE[@]}" exec -T koetai rm -f "$INCOMING"' EXIT

"${COMPOSE[@]}" exec -T koetai python scripts/replace_dataset.py --file "$INCOMING" "${ARGS[@]}"
