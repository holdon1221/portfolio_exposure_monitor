# Deployment

Private, single-host deployment. Every step that touches credentials or real accounts is done by the user on the production host; never paste secrets, account numbers or balances into issues, chats or logs.

## 1. Host and users

```
sudo useradd --system --home /var/lib/portfolio-monitor --shell /usr/sbin/nologin pem
sudo groupadd --system pem-bridge
sudo usermod -aG pem-bridge pem
sudo install -d -o pem -g pem -m 0750 /var/lib/portfolio-monitor
sudo install -d -o root -g pem -m 0750 /etc/portfolio-monitor
```

The API runs as the same user as the collector because SQLite readers of a WAL database need the collector's files, but it is sandboxed separately: read-only data path, loopback-only network and no capabilities. The collector is the single writer.

## 2. Application

```
sudo git clone https://github.com/holdon1221/portfolio_exposure_monitor /opt/pem/app
cd /opt/pem/app && sudo uv sync --locked --no-dev
```

Copy `config.example.toml` to `/etc/portfolio-monitor/config.toml` and list every account with a new UUID. Keep `nav_confirmed = false` until Gate 0 confirms each provider's NAV rule.

## 3. Secrets

`/etc/portfolio-monitor/secrets.toml`, owner `pem`, mode `0600`:

```
[app]
hash_key = "<at least 32 random characters>"
password_hash = "<from pem-passwd>"
session_key = "<from pem-passwd>"
backup_key_file = "/etc/portfolio-monitor/backup.key"

[okx_main]
api_key = "..."      # read-only key, IP allowlist on
secret_key = "..."
passphrase = "..."
```

`pem-passwd` prints `password_hash` and `session_key`. Create the backup key once with `pem-backup keygen --key /etc/portfolio-monitor/backup.key` as user `pem`, and store an offline copy; backups cannot be restored without it.

## 4. Scraped brokers (only after the terms decision)

Shinhan and Mirae stay disabled until the user records that automated access is permitted. Then, per broker (`shinhansec`, `miraeasset`):

1. `sudo useradd --system -g pem-bridge --home /var/lib/pem-<broker> --shell /usr/sbin/nologin pem-<broker>` and `sudo install -d -o pem-<broker> -g pem-bridge -m 0700 /var/lib/pem-<broker>`.
2. Build the pinned upstream: `deploy/oh-my-stock-mcp/build.sh /opt/pem/oh-my-stock-mcp`, then install Chromium with `PLAYWRIGHT_BROWSERS_PATH=/opt/pem/ms-playwright npx playwright install --with-deps chromium`.
3. Copy `deploy/oh-my-stock-mcp/policy/<broker>.json` to `/etc/portfolio-monitor/policy/`.
4. `/etc/portfolio-monitor/egress-<broker>.env` with `PROXY_PORT=<free port>`.
5. `/etc/portfolio-monitor/bridge-<broker>.toml`, owner `pem-<broker>`, mode `0600`, with `[bridge]` (`mcp_dir`, `data_dir`, `policy`, `proxy = "http://127.0.0.1:<port>"`, `proxy_ca = "/var/lib/pem-<broker>/mitmproxy/mitmproxy-ca-cert.pem"`) and `[credentials]` (`user_id`, `password`, optional `account_password`).
6. In `secrets.toml`, each scraped account gets `socket = "/run/pem-<broker>/bridge.sock"` and its `account_number`.
7. Start `pem-egress@<broker>` then `pem-mcp@<broker>`. Denied requests are logged as path-only lines; review them before extending the policy.

## 5. Services

```
sudo cp deploy/systemd/*.service deploy/systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pem-collector pem-api pem-backup.timer
```

## 6. Private access with Tailscale

```
sudo tailscale serve --bg --https=443 http://127.0.0.1:8787
```

Tailnet ACL (only the user's own devices, tagged `tag:pem-client`, may reach the host):

```
{"tagOwners": {"tag:pem-host": ["autogroup:admin"], "tag:pem-client": ["autogroup:admin"]},
 "acls": [{"action": "accept", "src": ["tag:pem-client"], "dst": ["tag:pem-host:443"]}]}
```

Do not enable Funnel. Open the tailnet URL on the phone and use "Add to Home Screen".

## 7. Gate 0

Run `pem-probe --config /etc/portfolio-monitor/config.toml` for each account (add `--show-values` only to compare against the broker screen yourself). Follow ARCHITECTURE.md section 1.1; set `nav_confirmed = true` per account only after the reconciliation passes.

## 8. Restore drill

```
sudo -u pem pem-backup restore --config /etc/portfolio-monitor/config.toml \
  --file /var/lib/portfolio-monitor/backups/<name>.enc --target /var/lib/portfolio-monitor/restore-test.db
```

The command refuses to overwrite, authenticates every chunk, and checks integrity and schema version. Delete the test copy afterwards.
