# Deployment

Private, single-host deployment. Every step that touches credentials or real accounts is done by the user on the production host; never paste secrets, account numbers or balances into issues, chats or logs. Commands run as root unless shown with `sudo -u`.

## 1. Users, groups and directories

```
useradd --system --home /var/lib/portfolio-monitor --shell /usr/sbin/nologin pem
useradd --system --no-create-home --shell /usr/sbin/nologin -U pem-egress
useradd --system --no-create-home --shell /usr/sbin/nologin -U pem-api
for b in shinhansec miraeasset; do
  groupadd --system pem-$b-sock
  useradd --system --home /var/lib/pem-$b --shell /usr/sbin/nologin -g pem-$b-sock pem-$b
  useradd --system --home /var/lib/pem-egress-$b --shell /usr/sbin/nologin -U pem-egress-$b
  usermod -aG pem-$b-sock pem
  install -d -o pem-$b -g pem-$b-sock -m 0700 /var/lib/pem-$b
  install -d -o pem-egress-$b -g pem-egress-$b -m 0711 /var/lib/pem-egress-$b
done
install -d -o pem -g pem -m 0750 /var/lib/portfolio-monitor
install -d -o pem -g pem -m 0700 /var/lib/portfolio-monitor/backups
install -d -o pem -g pem-api -m 2750 /var/lib/pem-replica
install -d -o root -g root -m 0711 /etc/portfolio-monitor /etc/portfolio-monitor/policy
```

`pem` runs the collector and backups and is the only user that can read broker credentials or the live database. `pem-api` runs the web API: the collector builds a copy of the tables the API needs when it starts (`/var/lib/pem-replica/monitor.db`, mode 0640) and adds what changed once a minute in one transaction. The API opens only that copy, read-only, so it never shares the live WAL database and cannot modify either. The copy leaves out raw broker responses, price batches and revision input lists. The API's unit also hides the collector's data, credentials, bridge sockets and backups, and it cannot use the collector's egress proxy because the proxy requires a token that only the collector holds. `pem-egress` runs that proxy. Both socket groups must exist even if a broker is not used, because the collector unit lists them. Each broker's bridge socket is reachable only by that bridge and the collector; each egress proxy runs under its own user and owns its own state.

## 2. Application

```
git clone https://github.com/holdon1221/portfolio_exposure_monitor /opt/pem/app
UV_PYTHON_INSTALL_DIR=/opt/pem/python uv sync --project /opt/pem/app --locked --no-dev --group scrape
```

The `scrape` group installs mitmproxy for the egress proxy. `UV_PYTHON_INSTALL_DIR` keeps the interpreter outside `/root`, which the units hide with `ProtectHome=yes`. Copy `config.example.toml` to `/etc/portfolio-monitor/config.toml` (owner root, mode 0644; it holds no secrets) and list every account with a new UUID. Keep `nav_confirmed = false` until Gate 0 confirms each provider's NAV rule.

## 3. Secrets and backup key

Create the files as root, then hand them to the service user:

```
install -o pem -g pem -m 0600 /dev/null /etc/portfolio-monitor/secrets.toml
sudo -u pem /opt/pem/app/.venv/bin/pem-passwd          # prints password_hash and session_key
/opt/pem/app/.venv/bin/pem-backup keygen --key /etc/portfolio-monitor/backup.key
chown pem:pem /etc/portfolio-monitor/backup.key
```

`secrets.toml` content (edit with `sudoedit`, keep owner `pem` and mode `0600`):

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

Store an offline copy of `backup.key`; backups cannot be restored without it.

The API gets its own configuration and a secrets file with only the `[app]` section (copy `hash_key`, `password_hash` and `session_key` from `secrets.toml`):

```
install -o pem-api -g pem-api -m 0600 /dev/null /etc/portfolio-monitor/api-secrets.toml
sudoedit /etc/portfolio-monitor/api-secrets.toml      # [app] hash_key, password_hash, session_key only
printf '[service]\ndata_dir = "/var/lib/pem-replica"\nsecrets_file = "/etc/portfolio-monitor/api-secrets.toml"\n' \
  > /etc/portfolio-monitor/api.toml && chmod 0644 /etc/portfolio-monitor/api.toml
```

The collector reaches the internet only through `pem-egress-connect`. Two layers enforce it: systemd limits the collector unit to loopback, and nftables limits the `pem` user to the proxy port (the collector refuses to start without that rule; Unix sockets to the bridges are unaffected):

This adds one table, `inet pem`, whose rules only match packets from the `pem` (and `pem-<broker>`) users; it does not touch other tables or services. Do not edit `/etc/nftables.conf` and do not enable or restart `nftables.service` on a host that runs other services: on many distributions that file starts with `flush ruleset` and would remove the firewall rules of everything else (for example an existing automated trading system). First look at what is there, read-only:

```
nft list tables; ufw status 2>/dev/null; firewall-cmd --state 2>/dev/null; iptables -S 2>/dev/null | head -20
```

If another tool already owns a table called `inet pem`, stop and rename ours. Then load only our table through its own unit:

```
install -m 0644 /opt/pem/app/deploy/nftables/pem.nft /etc/portfolio-monitor/pem.nft
cp /opt/pem/app/deploy/systemd/pem-nftables.service /etc/systemd/system/ && systemctl daemon-reload
systemctl enable --now pem-nftables
/opt/pem/app/.venv/bin/pem-egress-connect --check-firewall pem --listen 127.0.0.1:3128 && echo firewall ok
```

The check (also run before every collector start) requires an output-hook filter chain in which the `pem` accept rule for loopback port 3128 precedes the `pem` drop rule, with no broader accept, jump, goto or return ahead of them. `pem-nftables.service` reloads the file at boot; the file deletes and recreates only `table inet pem` atomically, so reloading it (`systemctl reload pem-nftables`, never `restart`, which removes the table first) replaces our rules in one transaction without affecting any other table. `systemctl stop pem-nftables` removes our table again.

The proxy allows CONNECT to exact `host:443` pairs (OKX, Toss, Kiwoom, Upbit, SEC, OpenDART, data.go.kr, federalreserve.gov) and never decrypts traffic, so credentials never pass through it in clear text. Point the collector at it in `/etc/portfolio-monitor/collector.env` (create it with `install -o root -g pem -m 0640 /dev/null /etc/portfolio-monitor/collector.env`):

```
NO_PROXY=127.0.0.1,localhost
```

Create the proxy token once; it is written straight into both files and never shown:

```
install -o root -g pem-egress -m 0640 /dev/null /etc/portfolio-monitor/egress-connect.env
t=$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')
printf 'PEM_PROXY_TOKEN=%s\n' "$t" > /etc/portfolio-monitor/egress-connect.env
printf 'HTTPS_PROXY=http://pem:%s@127.0.0.1:3128\n' "$t" >> /etc/portfolio-monitor/collector.env
unset t
```

Also add `replica_dir = "/var/lib/pem-replica"` to the `[service]` section of `/etc/portfolio-monitor/config.toml`.

Broker keys that cannot be limited to read-only (Toss, Kiwoom) are further protected by:

- Toss: register the server's fixed public IP under 설정 > Open API > 허용 IP 관리; calls from other IPs get 403. Reissue the client secret if it may have leaked (the old token is revoked immediately).
- Kiwoom: register the server IP if the app-key settings offer it, and use a key dedicated to this server.
- All: keep keys only in `secrets.toml` (owner `pem`, 0600); never on a laptop or in shell history. The proxy only decides which `host:443` the collector may reach; it cannot see methods or paths inside TLS. Method and path limits come from the collector's own allowlists, so a compromised dependency running inside the collector could still call an order endpoint on an allowed broker host with the key it can read. That residual risk is why the broker-side IP allowlist matters and why keys live only on this host.

## 4. Scraped brokers (only after the terms decision)

Shinhan and Mirae stay disabled until the user records that automated access is permitted. Then, per broker `b` in `shinhansec`, `miraeasset`:

1. Build the pinned upstream once: `/opt/pem/app/deploy/oh-my-stock-mcp/build.sh /opt/pem/oh-my-stock-mcp`; install Chromium: `PLAYWRIGHT_BROWSERS_PATH=/opt/pem/ms-playwright npx --prefix /opt/pem/oh-my-stock-mcp playwright install --with-deps chromium`.
2. `install -m 0644 /opt/pem/app/deploy/oh-my-stock-mcp/policy/$b.json /etc/portfolio-monitor/policy/`.
3. `install -o pem-egress-$b -m 0600 /dev/null /etc/portfolio-monitor/egress-$b.env` with `PROXY_PORT=<free port>`.
4. `install -o pem-$b -m 0600 /dev/null /etc/portfolio-monitor/bridge-$b.toml` with `[bridge]` (`mcp_dir = "/opt/pem/oh-my-stock-mcp"`, `data_dir = "/var/lib/pem-$b"`, `policy = "/etc/portfolio-monitor/policy/$b.json"`, `proxy = "http://127.0.0.1:<port>"`, `proxy_ca = "/var/lib/pem-egress-$b/mitmproxy/mitmproxy-ca-cert.pem"`) and `[credentials]` (`user_id`, `password`, optional `account_password`).
5. In `secrets.toml`, each scraped account gets `socket = "/run/pem-$b/bridge.sock"` and its `account_number`.
6. Restrict the bridge to its own proxy port, default-deny for everything else including UDP (systemd address filters cannot select ports):
   ```
   meta skuid "pem-$b" oif "lo" tcp dport <port> accept
   meta skuid "pem-$b" drop
   ```
   Add these two lines inside `chain out` of `/etc/portfolio-monitor/pem.nft` (with `$b` and `<port>` filled in), then run `systemctl reload pem-nftables`. The bridge refuses to start unless these rules restrict `pem-$b` to its proxy port, checked the same way as the collector's rules.
   `pem-mcp@$b` refuses to start when these rules are not loaded.
7. Install the units (section 5), then start `pem-egress@$b` first: it creates its CA under `/var/lib/pem-egress-$b/mitmproxy`. Make the public certificate readable: `chmod 0755 /var/lib/pem-egress-$b/mitmproxy && chmod 0644 /var/lib/pem-egress-$b/mitmproxy/mitmproxy-ca-cert.pem` (the private key stays owner-only). Then start `pem-mcp@$b`.
8. Denied requests are logged as digit-masked path-only lines; review them before extending the policy file.

## 5. Services

```
cp /opt/pem/app/deploy/systemd/*.service /opt/pem/app/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now pem-egress-connect pem-collector pem-api pem-backup.timer
```

Enable `pem-egress@<b>` and `pem-mcp@<b>` only for brokers set up in section 4.

## 6. Private access with Tailscale

Check the current state first (read-only): `tailscale status`, `tailscale serve status`. If this host already runs Tailscale for other services, do not run `tailscale up` with new flags (it resets flags you do not repeat); and do not tag it either: tagging changes the machine's identity, so existing rules that match it by owner can stop working. Address it in the policy through a `hosts` alias of its Tailscale IP instead (`"hosts": {"pem-host": "100.x.y.z"}` and `"dst": ["pem-host:443"]`). If port 443 is already served, use another HTTPS port such as 8443 everywhere below.

In the admin console, add the two tags and an accept rule for them to the tailnet policy. Do not delete rules other services need. Tailscale policies only grant access, so while an allow-all rule remains, every tailnet device can reach the dashboard (it still requires the password, unless `--tailscale-login` is on); restricting it to `tag:pem-client` requires removing allow-all, which is your decision for the whole tailnet:

```
{"tagOwners": {"tag:pem-host": ["autogroup:admin"], "tag:pem-client": ["autogroup:admin"]},
 "acls": [{"action": "accept", "src": ["tag:pem-client"], "dst": ["tag:pem-host:443"]}]}
```

Then, on the server: tag it only if Tailscale is not otherwise used on that host (`tailscale up --advertise-tags=tag:pem-host`), otherwise use the `hosts` alias above, and run `tailscale serve --bg --https=443 http://127.0.0.1:8787` (or `--https=8443`). Do not enable Funnel. Tag the user's phone and computer as `tag:pem-client` in the admin console.

Verify the restriction on the port you configured: from a tailnet device without `tag:pem-client`, `curl -m 5 https://<host>.<tailnet>.ts.net:<port>/` must time out or be refused, while the same command from a tagged device returns the page. Then open the URL on the phone and use "Add to Home Screen".

### Without a password (optional)

Add `--tailscale-login` to the `pem-api` command (in `compose.yaml`: `command: [pem-api, --config, /config/api.toml, --replica, --container-gateway, 172.28.78.1, --tailscale-login]`) to let every tailnet device that the policy admits open the dashboard directly. The API then answers only requests that arrive from the host itself, are addressed to the host's `.ts.net` name and carry a tailnet client address, as `tailscale serve` writes it; connections from the home network, bridged containers and Funnel are refused even with forged headers. Anything that counts as the host can forge these values: programs and host-network containers on it, a reverse proxy pointing at port 8787, and, where Tailscale runs without a kernel interface, admitted tailnet devices. Use this only when all of them, including every tailnet member and shared device the policy admits, may see the data. Without the flag the password stays required.

## 7. Gate 0

Run `sudo -u pem sh -c 'set -a; . /etc/portfolio-monitor/collector.env; exec /opt/pem/app/.venv/bin/pem-probe --config /etc/portfolio-monitor/config.toml'` per account (the `pem` user can only reach the internet through the proxy settings in `collector.env`) (add `--show-values` only to compare against the broker screen yourself). Follow ARCHITECTURE.md section 1.1; set `nav_confirmed = true` per account only after the reconciliation passes.

## 8. Backups and restore drill

The timer runs `pem-backup create` every six hours. All backups from the last day are kept, then the newest backup of each day for 14 days.

```
sudo -u pem /opt/pem/app/.venv/bin/pem-backup restore --config /etc/portfolio-monitor/config.toml \
  --file /var/lib/portfolio-monitor/backups/<name>.enc --target /var/lib/portfolio-monitor/restore-test.db
```

The restore never overwrites an existing file, authenticates every chunk, and checks integrity and schema version. Delete the test copy afterwards.

## 9. Automated ETF holdings (SEC EDGAR)

Registry entries with `source = "sec_nport"` (see `src/portfolio_monitor/etf/registry.toml`) are collected every six hours from the fund's latest public N-PORT filing on SEC EDGAR, whose fair-access policy allows automated clients that identify themselves and stay under 10 requests per second (the collector sends at most 4). SEC asks for a contact in the User-Agent, so collection stays off, with a warning alert, until you set it:

```
echo 'PEM_SEC_USER_AGENT="YourName your-email@example.com"' >> /etc/portfolio-monitor/collector.env
sudo -u pem sh -c 'set -a; . /etc/portfolio-monitor/collector.env; exec /opt/pem/app/.venv/bin/pem-etf sec-check --ticker IVV'
systemctl restart pem-collector
```

`sec-check` prints the series, filing, holdings count and validation result without touching the database. N-PORT holdings lag the reporting date (monthly or quarterly, published weeks later); they are stored as of their reporting date and drifted with prices like any other version. A version becomes effective at the first stored US session after the reporting date, or at midnight New York time after it when no stored calendar covers that day; it is only used for minutes after it was recorded. Versions stored before this release are marked `legacy` and keep their recorded lineage; new SEC and manual versions never link to them. Futures notionals are used when reported in USD with a payoff direction; other derivatives (swaps, forwards, options) enter at their reported market value as `other` until mapped. The fund raises a warning for them only when their reported USD notionals (or market values, if larger) together exceed 0.1% of its net assets, or when any of them states no usable notional; smaller ones are marked `[immaterial]` in the stored name. `sec-check` also accepts trusts without a series, such as SPY, and checks them by registrant. Issuer websites are not used: BlackRock's and Invesco's terms prohibit automated access, and KRX's terms forbid automated collection from its data portal.

### OpenDART industry codes (optional)

Korean stocks are classified more completely with a free key from https://opendart.fss.or.kr. Keep it in its own file, readable only by the collector's user, and name the file in `secrets.toml`; without the section OpenDART stays off:

```
install -o pem -g pem -m 0600 /dev/null /etc/portfolio-monitor/opendart_api_key
sudoedit /etc/portfolio-monitor/opendart_api_key       # the 40-character key only
```

```
[opendart]
api_key_file = "/etc/portfolio-monitor/opendart_api_key"
```

The unit runs with `ProtectHome=yes`, so a file under a home directory works only for a collector started by that user. Restart `pem-egress-connect` first, because `opendart.fss.or.kr:443` is a new allowed host, then `pem-collector`. The first run downloads the company list (about 4 MB, up to 20 minutes) in the background and then asks one industry code per held common share, and again weekly. An unreadable key raises the alert `opendart:key`; a failed lookup raises `classification:opendart`, keeps the stored codes and is retried hourly for that company alone. A rejected key, the request limit, a failed company list or three different companies failing in a row pause all lookups for an hour. Account collection does not depend on either.

### Official ETF index names (optional)

The underlying index of Korean ETFs comes from 금융위원회_증권상품시세정보 (https://www.data.go.kr/data/15094806/openapi.do, free, automatic approval, source attribution required: 금융위원회, 공공데이터포털). Save the decoded service key as `data_go_kr_api_key` next to `secrets.toml`, with the same owner and mode 600; no other setting is needed. Restart the egress proxy first, because `apis.data.go.kr:443` is a new allowed host, then the collector. The names are read once per daily refresh. An unusable key file raises the alert `etf_index:key`; a failed request raises `classification:etf_index`, keeps the stored names and is retried hourly.

## 10. ETF holdings import (fallback)

For funds without an automated source, holdings enter through a normalized UTF-8 CSV with exactly this header:

```
component_key,kind,instrument,quantity,weight,market_value,notional,price,currency,fx_rate,name
```

Numbers are plain decimals (`-12.5`, no exponents, separators or percent signs); fields must not contain commas or double quotes. `kind` is `security`, `derivative`, `cash` or `other`; `instrument` is `kind:VENUE:SYMBOL` (for example `stock:US:AAPL`) or empty when unresolved; `weight` is a fraction (0.05, not 5); `price` is the as-of close in `currency`; `fx_rate` converts `currency` into the fund currency at the as-of date; `market_value` and `notional` are in the fund currency. Import with:

```
sudo -u pem /opt/pem/app/.venv/bin/pem-etf import --config /etc/portfolio-monitor/config.toml \
  --etf stock:US:IVV --file holdings.csv --as-of 2026-12-01 --source-kind issuer_full \
  --net-assets 500000000000 --fund-close 600.25 --currency USD
```

The example values are synthetic. Without `--effective-at`, the version becomes effective at the first session after the as-of date in the newest stored market calendar that covers that day; if no stored calendar covers it the import is logged as deferred and must be repeated after the collector has refreshed the calendar. Failed validations are stored but never used.

## 11. Separation check after deployment

Run as root on the server; every line must print the expected result:

```
sudo -u pem-api cat /etc/portfolio-monitor/secrets.toml >/dev/null 2>&1 && echo FAIL || echo "ok: api cannot read secrets"
sudo -u pem-api test -r /var/lib/portfolio-monitor/monitor.db && echo FAIL || echo "ok: api cannot read live db"
sudo -u pem-api test -w /var/lib/pem-replica/monitor.db && echo FAIL || echo "ok: api cannot write replica"
sudo -u pem-api touch /var/lib/pem-replica/x 2>/dev/null && echo FAIL || echo "ok: api cannot create files"
sudo -u pem-api curl -s -o /dev/null -w '%{http_connect}\n' -x http://127.0.0.1:3128 https://www.okx.com   # expect 407
sudo -u pem curl -s -m 5 --noproxy '*' https://www.okx.com >/dev/null && echo FAIL || echo "ok: collector user has no direct egress"
systemd-analyze security pem-api.service pem-collector.service | tail -3
```

## 12. Synology Container Manager

On a Synology NAS the monitor runs as one Compose project instead of systemd units; sections 1, 2, 5 and 11 do not apply. One image provides four long-running containers and a setup step that runs once per project start:

| Service | User | Network | Can read |
|---|---|---|---|
| `egress` | 20003 | `collector` and `internet` | the proxy token |
| `collector` | 20001 | `collector` (internal, no route out, no outside DNS) | broker credentials, live database |
| `api` | 20002 | `dashboard` (no address translation, no outside DNS), published on `127.0.0.1:8787` | its login secrets and the read-only database copy |
| `backup` | 20001 | none | live database, backup key |

All of them run without capabilities, with a read-only root file system and with a restart policy that also covers a reboot. Configuration, credentials and databases live in named volumes, which are not visible in File Station and are not synchronized. The networks limit what a container can reach outside the NAS; services that DSM itself offers on all interfaces remain reachable from a container at its network's gateway address, as they are from the home network. The `api` network has no address translation, so nothing outside the NAS can answer the API, but single packets can still leave it. On Linux hosts with systemd the units of section 5 stay the stricter choice.

1. Build and save the image on a computer: `docker build -f deploy/container/Dockerfile --build-arg PEM_BUILD=$(git rev-parse HEAD) -t pem:local .`, then `docker save pem:local | gzip > pem-image.tar.gz`. `deploy/container/check.sh` verifies the isolation with synthetic data.
2. In File Station create the folder `docker/pem`, readable by administrators only, with `compose.yaml` and the empty folders `import` and `export`. Upload to `import`: `config.toml`, `secrets.toml`, `collector.env`, `egress.env`, `backup.key`, `api.toml`, `api-secrets.toml`, optionally `products.toml`, `opendart_api_key` and `data_go_kr_api_key`, and for a migration an encrypted backup named `restore.enc`. Paths inside the files are `/data`, `/replica` and `/config/<file>`; the proxy address is `http://pem:<token>@egress:3128`.
3. In Container Manager import `pem-image.tar.gz` under Image, then create a project named `pem` from the folder `docker/pem`. The `setup` container copies the uploads into the volumes, restores the backup, deletes the uploads and stops with exit code 0. It refuses to restore over an existing database.
4. To change configuration later, stop the project, upload only the changed files to `import` and start it again. To replace `compose.yaml`, stop the project first as well: a running collector keeps updating the database copy it already has. A new image needs a build of the project, because a plain start keeps the old containers.
5. Publish the dashboard with the Tailscale package as in section 6, using `tailscale serve --bg --https=8443 http://127.0.0.1:8787` in a one-time Task Scheduler script, because DSM uses port 443.
6. After an update, compare "빌드" at the bottom of the dashboard overview with the installed commit; `PEM_BUILD` in the container's environment shows the same commit. An old or missing value means that the containers still run the previous image: stop the project, confirm the creation time of `pem:local` under Image, and build the project again.

The `backup` container writes an encrypted backup 15 minutes after it starts and then every six hours, with the retention of section 8, and keeps the newest one as `export/latest.enc` for copying to another device. Do not delete the project's volumes: they hold the database.

`pem-restate --config <config.toml>` reports how many minutes that excluded an OKX account because of its isolated swap margin can be corrected from stored responses. With `--apply` it first writes an encrypted backup and then adds the corrected revisions; existing revisions are never changed. It may run while the collector is running, as the collector's user, because it skips the last 15 minutes. In the container: `docker exec <collector> pem-restate --config /config/config.toml`.
