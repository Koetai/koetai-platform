#!/usr/bin/env bash
# Load a large RDF file into an Oxigraph-backed dataset with Oxigraph's bulk
# loader instead of over HTTP.
#
# Why this exists: the app loads through the SPARQL Graph Store Protocol, which
# goes through the store's transactional path. Oxigraph's own loader does not,
# and the difference is not marginal — 2.4M triples measured at 67s over HTTP
# against 4s with the loader, about 17x. On a multi-gigabyte dump that is the
# difference between an afternoon and a coffee.
#
# Why it is a script you run, and not a button: the loader needs exclusive
# access to the database directory, so the Oxigraph server has to stop while it
# runs. The app has no way to stop it — they are separate containers, and giving
# the app control of the Docker socket to arrange that would hand it root on the
# host in exchange for a faster import. You are the operator; you can stop it.
#
#   scripts/bulk_load.sh --slug col --file ~/taxa.nt.gz
#   scripts/bulk_load.sh --slug col --file data.nt --graph-suffix /examples
#
# The dataset must already exist in Koetai — create it in the UI first, so its
# graph URI and platform are recorded. Uncompressed .nt/.ttl and gzipped
# versions of both are accepted; the gzip is streamed, not unpacked to disk.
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

SLUG=""; FILE=""; SUFFIX="/data"; USER_ID="1"; SERVICE="oxigraph"; ASSUME_YES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --slug)          SLUG="$2"; shift 2 ;;
    --file)          FILE="$2"; shift 2 ;;
    --graph-suffix)  SUFFIX="$2"; shift 2 ;;
    --user)          USER_ID="$2"; shift 2 ;;
    --service)       SERVICE="$2"; shift 2 ;;
    -y|--yes)        ASSUME_YES=1; shift ;;
    -h|--help)       sed -n '2,/^[^#]/{/^#/p}' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
[ -n "$SLUG" ] && [ -n "$FILE" ] || { echo "usage: $0 --slug SLUG --file FILE" >&2; exit 2; }
[ -f "$FILE" ] || { echo "no such file: $FILE" >&2; exit 1; }
FILE="$(realpath -- "$FILE")"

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

# The graph URI is the app's, not ours to invent: loading into a graph the app
# does not know about would put the data somewhere nothing ever queries.
read -r PLATFORM GRAPH_BASE <<EOF
$("${COMPOSE[@]}" exec -T koetai python -c "
import sqlite3, config, sys
c = sqlite3.connect(config.DB_PATH); c.row_factory = sqlite3.Row
r = c.execute('SELECT platform, graph_base FROM datasets WHERE slug=? AND user_id=?',
              ('$SLUG', $USER_ID)).fetchone()
if not r:
    sys.exit('no dataset with that slug')
print(r['platform'], r['graph_base'])" < /dev/null | tr -d '\r')
EOF
[ -n "${GRAPH_BASE:-}" ] || { echo "could not read the dataset from the app" >&2; exit 1; }

if [ "$PLATFORM" != "oxigraph" ]; then
  echo "dataset '$SLUG' is on '$PLATFORM'; this loader is Oxigraph's." >&2
  echo "Fuseki has its own (tdb2.tdbloader) and QLever builds an index offline." >&2
  exit 1
fi

GRAPH="${GRAPH_BASE}${SUFFIX}"
# Use the exact container, data volume, and image selected by this project.
STORE_CONTAINER="$("${COMPOSE[@]}" --profile "$SERVICE" ps --all --quiet "$SERVICE")"
if [[ -z "$STORE_CONTAINER" || "$STORE_CONTAINER" == *$'\n'* ]]; then
  echo "expected one existing container for service '$SERVICE' in Compose project '${PROJECT:-?}' ($KOETAI_DIR)" >&2
  exit 1
fi

VOLUME="$(docker inspect --format \
  '{{range .Mounts}}{{if and (eq .Type "volume") (eq .Destination "/data")}}{{.Name}}{{end}}{{end}}' \
  "$STORE_CONTAINER")"
if [ -z "$VOLUME" ] || ! docker volume inspect "$VOLUME" >/dev/null; then
  echo "service '$SERVICE' in Compose project '${PROJECT:-?}' has no named volume mounted at /data" >&2
  exit 1
fi
IMAGE="$(docker inspect --format '{{.Image}}' "$STORE_CONTAINER")"

case "$FILE" in
  *.gz)  READER="gzip -dc"; FORMAT="${FILE%.gz}"  ;;
  *)     READER="cat";      FORMAT="$FILE"        ;;
esac
case "$FORMAT" in
  *.nt) FORMAT=nt ;; *.ttl) FORMAT=ttl ;; *.n3) FORMAT=ttl ;;
  *) echo "cannot tell the RDF format of $FILE — expected .nt or .ttl (optionally .gz)" >&2; exit 1 ;;
esac

echo "project : ${PROJECT:-?}  ($KOETAI_DIR)"
echo "dataset : $SLUG  ($PLATFORM)"
echo "graph   : $GRAPH"
echo "file    : $FILE  ($(du -h "$FILE" | cut -f1), $FORMAT)"
echo "volume  : $VOLUME"
echo
# Stopping the store under a running upload kills it: the load is an open HTTP
# request, and the job dies with "Remote end closed connection without
# response". Easy to do by accident, and the damage lands on someone else's
# import, so refuse rather than warn.
RUNNING="$("${COMPOSE[@]}" exec -T koetai python -c "
import sqlite3, config
c = sqlite3.connect(config.DB_PATH); c.row_factory = sqlite3.Row
rows = c.execute(\"SELECT d.slug, j.phase FROM upload_jobs j \"
                 \"LEFT JOIN datasets d ON d.id = j.dataset_id \"
                 \"WHERE j.status = 'running'\").fetchall()
for r in rows:
    print(f\"{r['slug']} ({r['phase']})\")" < /dev/null | tr -d '\r')"
if [ -n "$RUNNING" ]; then
  echo "There is an upload in progress; stopping the store now would kill it:" >&2
  echo "$RUNNING" | sed 's/^/  /' >&2
  echo "Wait for it to finish, or check the dataset's Upload tab." >&2
  exit 1
fi

echo "Oxigraph will be stopped while this runs — the endpoint is unavailable until it finishes."
if [ "$ASSUME_YES" -eq 0 ]; then
  printf "Continue? [y/N] "
  # from the terminal, not stdin: stdin may be the file being piped in
  # /dev/tty exists but is not usable when there is no controlling terminal
  # (a cron job, a pipeline), so try it and fall back rather than dying.
  reply=""
  # /dev/tty exists but is not usable without a controlling terminal, and the
  # redirect itself is what fails there — so test it before relying on it.
  if { : < /dev/tty; } 2>/dev/null; then
    read -r reply < /dev/tty || reply=""
  else
    read -r reply || reply=""
  fi
  [ -n "$reply" ] || { echo "no answer (use --yes for a non-interactive run); aborted"; exit 0; }
  case "$reply" in [yY]*) ;; *) echo "aborted"; exit 0 ;; esac
fi

echo "==> stopping $SERVICE"
docker stop "$STORE_CONTAINER"

# The loader reads stdin when given no --file, so a gzip is streamed rather than
# unpacked to disk first — which for a multi-gigabyte dump is a copy avoided.
echo "==> loading (this is the fast part)"
set +e
$READER "$FILE" | docker run --rm -i --pull=never -v "$VOLUME":/store --entrypoint /usr/local/bin/oxigraph \
  "$IMAGE" load --location /store --format "$FORMAT" --graph "$GRAPH"
STATUS=$?
set -e

echo "==> restarting $SERVICE"
docker start "$STORE_CONTAINER"

if [ "$STATUS" -ne 0 ]; then
  echo "load failed (exit $STATUS); the store is back up but may not have the new data" >&2
  exit "$STATUS"
fi
echo "==> done. The dataset page will show the new count once it recounts."
