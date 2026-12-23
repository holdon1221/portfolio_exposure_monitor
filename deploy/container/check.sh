#!/bin/bash
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
mkdir "$work/import" "$work/export"
cp "$here/compose.yaml" "$work/"
cd "$work"
compose() { docker compose -p pem-check "$@"; }
finish() { compose logs --tail 20 > "$work/logs.txt" 2>&1 || true; compose down -v --timeout 20 > /dev/null 2>&1 || true; }
trap finish EXIT

docker run --rm -i --network none -u "$(id -u):$(id -g)" -v "$work/import:/import" pem:local python - <<'E'
import secrets
from datetime import datetime, timezone
from pathlib import Path
from portfolio_monitor.auth import hash_password
from portfolio_monitor.storage.backup import create_backup, create_key, load_key
from portfolio_monitor.storage.db import connect, migrate
out, work = Path("/import"), Path("/import/.work")
work.mkdir(mode=0o700)
app = f'hash_key = "{secrets.token_hex(32)}"\nsession_key = "{secrets.token_hex(32)}"\n'
password = f'password_hash = "{hash_password("synthetic password")}"\n'
(out / "config.toml").write_text('[service]\ndata_dir = "/data"\nsecrets_file = "/config/secrets.toml"\n'
                                 'replica_dir = "/replica"\n')
(out / "secrets.toml").write_text(f'[app]\n{app}backup_key_file = "/config/backup.key"\n')
(out / "api.toml").write_text('[service]\ndata_dir = "/replica"\nsecrets_file = "/config/api-secrets.toml"\n')
(out / "api-secrets.toml").write_text(f"[app]\n{app}{password}")
token = secrets.token_hex(32)
(out / "egress.env").write_text(f"PEM_PROXY_TOKEN={token}\n")
(out / "collector.env").write_text(f"HTTPS_PROXY=http://pem:{token}@egress:3128\nNO_PROXY=127.0.0.1,localhost\n")
create_key(out / "backup.key")
conn = connect(work / "monitor.db")
migrate(conn)
conn.execute("INSERT INTO heartbeats (component, at) VALUES ('restored', '2026-12-01T00:00:00.000000Z')")
conn.close()
backup = create_backup(work / "monitor.db", work / "backups", load_key(out / "backup.key"), datetime.now(timezone.utc))
backup.rename(out / "restore.enc")
E
compose up -d --quiet-pull 2> /dev/null || { compose logs setup; exit 1; }

fail=0
ok() { echo "ok: $1"; }
bad() { echo "FAIL: $1"; fail=1; }
expect() { local label=$1; shift; if "$@" > /dev/null 2>&1; then ok "$label"; else bad "$label"; fi; }
refuse() { local label=$1; shift; if "$@" > /dev/null 2>&1; then bad "$label"; else ok "$label"; fi; }
py() { local service=$1; shift; compose exec -T "$service" python -c "$@"; }
connect_to() { echo "import socket; socket.create_connection(('$1', $2), 4)"; }

signed_in_read() {
  local cookie
  cookie=$(curl -fsS -D - -o /dev/null -H 'content-type: application/json' -d '{"password": "synthetic password"}' \
    http://127.0.0.1:8787/v1/login | sed -nE 's/^set-cookie: ([^=]+=[^;"]+);.*/\1/Ip' | head -n 1)
  curl -fsS -H "cookie: $cookie" http://127.0.0.1:8787/v1/health | grep -q '"heartbeat_age_seconds":[0-9]'
}

for _ in $(seq 40); do
  curl -fsS -o /dev/null http://127.0.0.1:8787/v1/session 2> /dev/null \
    && py api "import os; assert os.path.exists('/replica/monitor.db')" 2> /dev/null && break
  sleep 1
done
expect "dashboard answers on the host loopback address" curl -fsS http://127.0.0.1:8787/v1/session
published=$(docker port "$(compose ps -q api)")
[ "$published" = "8787/tcp -> 127.0.0.1:8787" ] && ok "only the loopback port is published" || bad "published: $published"
expect "api reads data from its copy" signed_in_read
expect "restored history is in the live database" py collector "
import sqlite3; c = sqlite3.connect('file:/data/monitor.db?mode=ro', uri=True)
assert c.execute(\"SELECT 1 FROM heartbeats WHERE component = 'restored'\").fetchone()"
expect "uploads were removed" test -z "$(find import -maxdepth 1 -type f)"

attached=$(docker inspect -f '{{len .NetworkSettings.Networks}}' "$(compose ps -q egress)")
[ "$attached" = 2 ] && ok "egress has both networks" || bad "egress networks: $attached"
for service in egress collector api backup; do
  id=$(compose ps -q $service)
  settings=$(docker inspect -f '{{.HostConfig.Privileged}} {{.HostConfig.ReadonlyRootfs}} {{.HostConfig.CapDrop}} {{.HostConfig.RestartPolicy.Name}}' "$id")
  [ "$settings" = "false true [ALL] always" ] && ok "$service is unprivileged, read-only and restarts" || bad "$service: $settings"
  refuse "$service has no Docker socket" compose exec -T $service test -e /var/run/docker.sock
  refuse "$service settings hold no secret" sh -c "docker inspect $id | grep -qE 'PEM_PROXY_TOKEN=|HTTPS_PROXY=|hash_key'  || exit 1"
done
for name in collector egress; do refuse "api cannot see $name files" compose exec -T api test -e /data -o -e /config/$name.env; done
refuse "api cannot write its database copy" compose exec -T api sh -c 'touch /replica/x'
refuse "api has no broker secrets file" compose exec -T api test -e /config/secrets.toml
refuse "egress sees no database" compose exec -T egress test -e /data

refuse "collector cannot connect out directly" py collector "$(connect_to 1.1.1.1 443)"
refuse "collector cannot resolve outside names" py collector "import socket; socket.getaddrinfo('www.okx.com', 443)"
refuse "api cannot connect out" py api "$(connect_to 1.1.1.1 443)"
refuse "api cannot resolve outside names" py api "import socket; socket.getaddrinfo('www.okx.com', 443)"
proxy=$(docker inspect -f '{{(index .NetworkSettings.Networks "pem-check_collector").IPAddress}}' "$(compose ps -q egress)")
expect "collector reaches the proxy address" py collector "$(connect_to "$proxy" 3128)"
refuse "api cannot reach the proxy" py api "$(connect_to "$proxy" 3128)"
refuse "backup has no network" py backup "$(connect_to 1.1.1.1 443)"
if out=$(compose exec -T collector sh -c '
  set -a; . /config/collector.env; python -c "import httpx; httpx.get(\"https://www.okx.com/api/v5/public/time\", timeout=15)"' 2>&1)
then ok "collector reaches an allowed host through the proxy"
else bad "collector reaches an allowed host through the proxy: $(printf '%s' "$out" | tail -n 1)"; fi
refuse "proxy refuses other hosts" compose exec -T collector sh -c '
  set -a; . /config/collector.env; python -c "import httpx; httpx.get(\"https://example.com\", timeout=15)"'
refuse "proxy refuses callers without the token" py collector "
import httpx; httpx.Client(proxy='http://egress:3128').get('https://www.okx.com', timeout=15)"

copy() { compose exec -T api stat -c %i /replica/monitor.db; }
old_copy=$(copy)
before=$(docker inspect -f '{{.RestartCount}}' "$(compose ps -q collector)")
compose exec -T collector sh -c 'kill -9 1; kill 1' > /dev/null 2>&1 || true
for _ in $(seq 30); do
  [ "$(docker inspect -f '{{.RestartCount}}' "$(compose ps -q collector)")" -gt "$before" ] && break
  sleep 1
done
[ "$(docker inspect -f '{{.RestartCount}}' "$(compose ps -q collector)")" -gt "$before" ] \
  && ok "collector restarts after it stops" || bad "collector did not restart"
for _ in $(seq 30); do [ "$(copy)" != "$old_copy" ] && break; sleep 1; done
[ "$(copy)" != "$old_copy" ] && ok "collector rebuilt the api copy" || bad "the api copy was not rebuilt"
expect "api reads data after a collector restart" signed_in_read
expect "a second start keeps the configuration" compose up -d
printf '# changed\n' > import/products.toml
compose stop > /dev/null 2>&1
expect "a start with one changed file succeeds" compose up -d
expect "the changed file was imported" compose exec -T collector grep -q changed /config/products.toml
expect "the changed upload was removed" test ! -e import/products.toml

sed -i 's/172.28.78.1\]/172.28.78.1, --tailscale-login]/' compose.yaml
compose up -d api > /dev/null 2>&1
health() { curl -s -m 5 -o /dev/null -w '%{http_code}' -H "host: ${ask_host-nas.example.ts.net}" "$@" http://127.0.0.1:8787/v1/health; }
for _ in $(seq 30); do [ "$(health)" = 401 ] && break; sleep 1; done
answers() { local label=$1 want=$2; shift 2; local got; got=$("$@"); [ "$got" = "$want" ] && ok "$label" || bad "$label: $got"; }
answers "tailscale login accepts a tailnet client" 200 health -H 'x-forwarded-for: 100.64.0.9'
answers "tailscale login refuses a request without a client address" 401 health
answers "tailscale login refuses a home network client" 401 health -H 'x-forwarded-for: 192.168.1.5'
ask_host=evil.example:8787 answers "tailscale login refuses a rebound host name" 401 health -H 'x-forwarded-for: 100.64.0.9'
answers "tailscale login refuses a direct connection with a forged header" 401 docker run --rm --network pem-check_dashboard pem:local python -c "
import httpx; print(httpx.get('http://api:8787/v1/health', headers={'x-forwarded-for': '100.64.0.9', 'host': 'nas.example.ts.net'}).status_code)"
docker stats --no-stream --format '{{.Name}} {{.MemUsage}} {{.CPUPerc}}' $(compose ps -q)
[ $fail = 0 ] || compose logs --tail 15
exit $fail
