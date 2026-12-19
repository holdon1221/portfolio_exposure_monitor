# Architecture and Roadmap

Detailed requirements live in `portfolio_monitor_PRD.md`. This file records only the technical decisions taken while building the product. Status of each work item is tracked in GitHub Issues and PRs.

## 1. Gate 0 findings (desk research, 2026-12-19)

No real account has been connected yet. Everything below comes from official documentation or source code, not from live calls.

| Account | Path | Auth / renewal | Data available | Limits (limiter key) | Open risk |
|---|---|---|---|---|---|
| OKX Main, Sub1, Sub2 | Official V5 REST, one read-only API key per (sub)account, IP allowlist | HMAC-signed requests, no session to renew | `/api/v5/account/balance`, `/account/positions`, `/asset/balances` (funding), `/finance/savings/balance`, `/asset/asset-valuation` (trading+funding+earn+classic total, used as reconciliation anchor), `/public/instruments` (ctVal, ctMult, ctValCcy, ctType) | Per endpoint per user ID; each sub-account is its own user ID | Earn products not itemized by the savings endpoint |
| Toss | Official Open API 1.2.32, `https://openapi.tossinvest.com` | OAuth2 client credentials; one valid token per client (a new token revokes the old one); IP allowlist | `/api/v1/accounts` (only `BROKERAGE` documented as supported), `/api/v1/holdings` (KR+US quantity, lastPrice, marketValue), `/api/v1/buying-power` (cash buying power, ORDER_INFO group), `/api/v1/prices`, `/api/v1/exchange-rate`, `/api/v1/market-calendar/{KR,US}` | Per client id x API group: ACCOUNT 1 tps, ASSET 5, ORDER_INFO 6 (3 at 09:00-09:10 KST), MARKET_DATA 15, MARKET_INFO 3 | No read-only scope (same key can place orders); no reported total equity, cash or unsettled amount, so account NAV is `holdings + cashBuyingPower` with quality `proxy` |
| Kiwoom | Official REST, `https://api.kiwoom.com` | `POST /oauth2/token` client credentials (appkey, secretkey), returns `expires_dt` | Domestic `/api/dostk/acnt`: ka00001 accounts, kt00018 evaluation balance (per stock, `prsm_dpst_aset_amt` estimated deposit assets), kt00001 deposit detail incl. d+1/d+2 estimated deposit; US `/api/us/acnt`: ust21070 ledger balance, ust21120 deposit and valuation by currency | Token endpoint 5 tps; TR limits per appkey to be measured | Supported account types (ISA/pension) unknown |
| Shinhan | Oh-My-Stock-MCP `shinhansec` (Playwright web scraping) | ID/password login inside the MCP process | Accounts, stock, fund, foreign, retirement holdings | Unknown; each tool call opens a browser | Broker terms for automated web login; login per poll |
| Mirae ISA | Oh-My-Stock-MCP `miraeasset` | Credentials mode: HTTP POST to `/login/tr.do` ("조회용 ID"), session cookies injected into a headless browser; requests to client-security plugin hosts (astx, wizvera, veraport) are answered with stubs | Account list, product assets page (holdings table) | Unknown | Holdings parser marked partial upstream; plugin stubbing needs the user's terms decision |
| Mirae pension savings fund | Same as ISA | Same | Upstream marks pension as unsupported; the product assets page may still list it | Unknown | Needs a real session to inspect; minimal extension only after that |

Oh-My-Stock-MCP: MIT license, TypeScript, MCP stdio server, candidate pin `192756885b2eb8a81a1029744130dc977179ac59` (2026-05-18). Source review at the pin found no order, transfer or withdrawal actions; such words appear only as parsed transaction labels. The product talks to it directly over JSON-RPC stdio; no AI model is involved at runtime.

Market data: Toss `/api/v1/prices` covers KR and US listed prices and `/api/v1/exchange-rate` covers USD/KRW. OKX public tickers cover crypto in USDT. USDT/KRW comes from the Upbit public `KRW-USDT` ticker because no other free source gives a stablecoin-to-KRW rate. USDT and USDC are never assumed equal to USD.

### 1.1 Gate 0 acceptance (per integration, run by the user on the production host with the `probe` command)

An integration is accepted only when all of these hold; until then it is shown as `unverified` in the UI and full automation is not claimed.

1. Account discovery lists every real sub-account the user expects, with type (general, ISA, pension, OKX main/sub); unsupported types are reported, never dropped silently.
2. Reconciliation: computed account NAV matches the broker screen or provider total within tolerance (KRW 1,000 or 0.05 %, whichever is larger, after price-time differences are explained). Each provider's double-counting rule (section 10.1) is confirmed on real data.
3. Unattended renewal: token or session renewal and a service restart succeed without user action; for sessions whose lifetime exceeds 7 days the expiry is forced once.
4. Polling: the configured interval runs for 24 h without rate-limit or lockout responses; the measured success rate and p95 latency are recorded.
5. Read-only: the key or login has no order capability where the provider allows that restriction; otherwise the code allowlist is the control and this is recorded.
6. Terms: the user records acceptance of each provider's terms for automated access (required for the two scraped brokers).
7. Market data: price and FX coverage for all held instruments and the ETF components of held ETFs, within free quotas. Full holdings are obtained for each held ETF or the gap is listed.
8. No paid service is enabled without the user's approval.

After all integrations pass, the 7-day continuous run of PRD section 10 and the release criteria apply.

## 2. System overview

Two long-running processes on a private Linux host, both run by systemd with `Restart=always`:

- `collector`: single writer to SQLite. Runs the minute scheduler, account adapters, price/FX feeds, the daily ETF metadata job, snapshot computation, backups and alerts. A file lock (`fcntl.flock`) guarantees a single instance.
- `api`: read-only FastAPI app serving the JSON API and the PWA static files. Opens SQLite in read-only mode (`mode=ro`).

Access only through Tailscale: the API binds to 127.0.0.1, `tailscale serve` provides HTTPS on the tailnet, and the tailnet ACL allows only the user's own devices (a dedicated tag) to reach port 443 of the host. Application login is still required.

Stack: Python 3.12 (uv-managed), httpx (async), FastAPI + uvicorn, SQLite (stdlib, WAL), openpyxl for issuer xlsx files, cryptography for backup encryption, pytest. Node 22 only for the pinned Oh-My-Stock-MCP subprocess. ECharts is vendored as a static file. No other framework.

## 3. Package layout

```
src/portfolio_monitor/
  config.py            settings + secrets loading (TOML, 0600 check)
  models.py            dataclasses shared by adapters and engine, Decimal only
  adapters/            okx.py, toss.py, kiwoom.py, mcp_bridge.py, shinhan.py, mirae.py
  market/              prices.py, fx.py, calendar.py
  classification/      taxonomy.py, resolver.py, mapping data files
  etf/                 sources/ (one module per issuer or KRX PCF), versions.py, rebalance.py
  exposure/            valuation.py, lookthrough.py, aggregate.py
  storage/             db.py, migrations/*.sql, repo.py, backup.py
  collector.py         scheduler and orchestration
  probe.py             Gate 0 command: redacted discovery/reconciliation report
  api.py               read-only FastAPI
  auth.py              login and session cookies
  web/                 PWA assets
tests/                 unit, fixtures (synthetic only), replay
deploy/                systemd units, backup timer, tailscale notes
```

## 4. Common data model

All amounts are `Decimal` and stored in SQLite as TEXT. All timestamps are UTC ISO-8601 with `Z`. Internal account ids are UUIDs; real account numbers are stored only masked (last 4 digits) plus a keyed hash for matching. Every stored input row has `recorded_at` (time written to the DB), which is the knowledge time used for point-in-time selection.

Adapter output per account fetch (`AccountFetch`):

- `status`: `ok`, `failed`, `auth_failed`, `rate_limited`, `timeout`, `parse_failed`.
- `requested_at`, `source_at` (provider timestamp if given, else `requested_at`), `received_at`.
- `equity_reported` (provider total, may be absent), `cash` per currency with `cash_quality` (`exact`, `proxy`, `missing`), `unsettled` per currency or `None` when not reported, `liabilities`, `nav_quality` (`exact`, `proxy`, `incomplete`) decided by the provider rule in section 10.1.
- `positions`: instrument key, `position_key` (stable provider leg identity, for example OKX `instId + posSide + mgnMode`), signed quantity, provider price, provider market value, provider notional, margin, upnl, greeks if given.
- Redacted raw payloads.

A failed fetch never produces positions or zero balances; it produces only a status row.

## 5. Database

SQLite WAL, `foreign_keys=ON`, numbered SQL migrations in `storage/migrations` applied at startup inside a transaction with `user_version`. Tables follow PRD section 7 with these decisions:

- `collection_runs(run_id, account_id, scheduled_minute, attempt, requested_at, source_at, received_at, recorded_at, status, error_code)`, unique `(account_id, scheduled_minute, attempt)`.
- `raw_responses(run_id, endpoint, redacted_payload, sha256)`, unique `(run_id, endpoint, sha256)`, purged after 90 days.
- `account_snapshots(run_id, account_id, ...)` and `position_snapshots(run_id, account_id, position_key, instrument_id, ...)`, unique `(run_id, position_key)`; only successful runs write them. One fetch result (run, account, positions, raw) is written in one transaction.
- `instruments` with unique `(kind, venue, symbol)` and nullable unique `isin`.
- `price_batches(batch_id, source, as_of, recorded_at, payload, sha256)`: one compressed JSON map `key -> (price, quality, source_time)` per source per fetch; held and component prices together. FX rates are stored the same way. Quality values: `live`, `delayed`, `close`, `nav` (fund official NAV), `estimated`.
- `etf_versions(version_id, etf_id, as_of_date, effective_at, effective_basis, published_at, retrieved_at, recorded_at, source_kind, source_url, sha256, completeness, fund_net_assets, supersedes_version_id, is_correction)` with `source_kind` in `issuer_full`, `pcf`, `index_proxy`, `partial`; `etf_holdings(version_id, component_key, component_instrument_id, quantity, weight, market_value, notional, kind, raw_name)` where `kind` is `security`, `derivative`, `cash`, `other`.
- `etf_retrievals(etf_id, retrieved_at, as_of_date, sha256, version_id)`: every download, even when the content hash repeats.
- `rebalance_events(event_id, subject_id, kind, scheduled_at, status)` and append-only `rebalance_observations(event_id, observed_at, recorded_at, kind, announced_at, effective_at, effective_basis, source_url, evidence)`; event state is derived from observations.
- `classifications(instrument_id, taxonomy_version, sector, industry_group, industry, sub_industry, themes, source, evidence, confidence, valid_from, recorded_at)`; `reclassification_queue`.
- `portfolio_snapshots(snapshot_id, minute, revision, kind, valuation_at, knowledge_at, computed_at, inputs_sha256, nav, nav_quality, cash, stablecoins, long, short, net, gross, completeness, missing_accounts, stale_sources, calculation_version)`, unique `(minute, revision)`; `kind` is `timely`, `late`, `restatement`.
- `snapshot_inputs(snapshot_id, input_kind, input_ref)`: the exact runs, price batches, ETF versions and taxonomy version used.
- `exposure_snapshots(snapshot_id, account_id, payload)`, unique `(snapshot_id, account_id)` where `account_id` is NULL for the whole portfolio: compressed JSON `dimension -> entity -> {long, short, net, gross, quality}` for asset class, sector, industry group, industry, sub-industry and company. A row per account per minute keeps account- and time-filtered exposure history queryable without millions of rows per day; totals are also columns in `portfolio_snapshots` for fast charts.
- `cash_flows(account_id, external_id, occurred_at, amount, currency, kind, transfer_group)`, unique `(account_id, external_id)`.
- `collection_gaps(from_minute, to_minute, reason)` for minutes with no snapshot (process down, host down).
- `alerts(alert_key, first_at, last_at, count, resolved_at)`; `heartbeats(component, at, detail)`.

Append-only tables (`collection_runs`, `account_snapshots`, `position_snapshots`, `portfolio_snapshots`, `snapshot_inputs`, `exposure_snapshots`, `etf_versions`, `etf_holdings`, `etf_retrievals`, `rebalance_observations`, `classifications`) have triggers rejecting `UPDATE` and `DELETE`; only `raw_responses` and `price_batches` older than the retention period may be deleted, by a dedicated retention job. A portfolio revision with its exposure rows and input list is written in one transaction.

## 6. Minute scheduler and point-in-time rules

For each UTC minute `M` the valuation boundary is `B = M + 50 s`.

1. At `M+0s` start one task per enabled account, unless that account's previous task is still running (then record `skipped_inflight`). Each task has its own timeout (default 40 s) and a token bucket keyed as in section 1. Retries: at most 2 within the minute, exponential backoff with jitter, each a new `attempt`.
2. In parallel refresh prices and FX for held instruments and for ETF components needed for drift.
3. Eligibility for every revision of minute `M`: account fetches with `source_at <= B`; price/FX batches with `as_of <= B`; ETF versions with `effective_at <= B`; classifications with `valid_from <= B`. Each revision additionally has a knowledge cutoff `K`: only rows with `recorded_at <= K` are used.
4. Revision 0 (`timely`) is computed at `B` with `K = B`.
5. A fetch eligible for `M` (started before `B`) that is recorded after `B` and before `M + 5 min` triggers one `late` revision with `K` = its `recorded_at`. Because eligibility still uses `B`, a late revision never contains state newer than the boundary.
6. `restatement` revisions are created only by an explicit command (for example after an ETF correction) with `K` = now and are flagged in the API; the default history view uses the highest revision but can request `timely` (as known at the time).
7. A new revision is written only when its `inputs_sha256` differs from the previous revision of the same minute, so retries are idempotent. Revision numbers are allocated inside the write transaction.
8. On startup the collector records a `collection_gaps` row for minutes missed since the last heartbeat. Past balances cannot be fetched retroactively, so gaps are never backfilled with invented data.
9. Account freshness at `B`: fresh if the latest eligible success has `source_at >= B - stale_after` (default 3 min), `stale` if older but within `drop_after` (default 24 h), `missing` otherwise.

NAV display rule: NAV is `complete` only if every enabled account is fresh with `nav_quality=exact`. If any account is stale or `proxy`, NAV is shown with that quality and the reasons. If any account is missing, the API returns the sum of the known accounts as `partial`, never as the total, lists the missing accounts, and percentage ratios against total NAV are `null` (only ratios against the known part are returned, labelled as such). Missing accounts are never filled with zero.

Polling frequency for browser-scraped brokers is configurable per account, default 60 s, to be confirmed by Gate 0. Between successful fetches the positions are carried forward with their real `source_at`, revalued with current prices, and the snapshot reports `positions_age` per account.

## 7. Prices, FX and calendars

- Instrument price at `B`: latest eligible price; if older than its market's expected cadence while the market is open it is `stale`; when the market is closed the last close is used with quality `close`.
- Funds without a market price use the official NAV with quality `nav`; never shown as real time.
- FX: USD/KRW mid rate from Toss; USDT/KRW from Upbit; crypto/USDT from OKX. Cross rates are derived and recorded with both inputs.
- Market sessions and holidays come from Toss market-calendar for KR and US.

## 8. Instruments and classification

- Identification order: ISIN when provided; KR 6-character code on XKRX; US ticker on a US venue; OKX instId. Ambiguous matches are not guessed: the instrument is stored with `resolution=unresolved` and its value goes to `Unknown data`.
- Taxonomy: in-house `pem-2026.1` with the 11 PRD sectors and up to four levels. Not GICS and never labelled GICS. Mapping inputs, in priority order: explicit override file reviewed in Git, SEC EDGAR SIC code (US issuers), KRX/KIND industry (KR issuers), issuer-reported sector in holdings files. Each classification row stores source, evidence and confidence. Themes (semiconductors, pharma, cybersecurity) are tags and never summed at the same level as sectors.
- Non-equity asset classes: Cryptocurrency (per coin), Stablecoins (per token), Cash (per currency; account cash and ETF-internal cash kept apart), Fixed Income (issuer, maturity, credit when available), Commodities (per commodity), Other (identified but unclassifiable), Unknown data (missing account, holding, constituent or price).
- Anything without a classification goes to `reclassification_queue` and is retried daily.

## 9. ETF look-through and rebalancing

### 9.1 Holdings versions

- Sources are pluggable per issuer or exchange. `issuer_full` (issuer's complete daily holdings) is preferred; `pcf` (KRX creation basket) is accepted for KR ETFs and labelled as such; `index_proxy` (index constituents) is used only when no fund-level file exists and is always `estimated`; `partial` lists (top-N) are never scaled up and the uncovered weight stays `Unknown data`.
- Daily job (after each market's close plus a configurable delay) downloads the file and logs every download in `etf_retrievals`. A new version is created when the normalized content hash differs from the latest version for the same `as_of_date`, or when a new `as_of_date` appears. Different content for an already stored `as_of_date` is a correction (`is_correction=1`, `supersedes_version_id` set).
- Validation before activation: weight sum within tolerance of 100 % for physical holdings, component count not dropping by more than a threshold versus the previous version, every row parsed; failures keep the version with `completeness=failed` and do not activate it.
- `effective_at`: taken from the source when it states it (`effective_basis=source`); otherwise the open of the first session after `as_of_date` (`effective_basis=rule`). `retrieved_at` is when the system obtained the file; `published_at` is the file's own publish time if stated, else null.

### 9.2 Scaling and recursion

For a parent position with portfolio market value `V` (KRW) and an active version with fund net assets `N` (fund currency):

- Each component `c` has a signed exposure weight `w_c`: `market_value_c / N` for securities and cash, `notional_c / N` for derivatives (sign from long/short), where `market_value_c` is either the stated value or `quantity_c x price_c` in fund currency at the version's as-of close.
- Drift to time `B` when quantities are unavailable or as a check: `w_c(B) = w_c x R_c / sum_j(m_j x R_j)` where `R_c` is the component's price-and-FX return from the as-of close to `B`, and `m_j` are the physical market-value weights (securities + cash + derivative MTM) whose sum is 1. Components without a price use `R = 1` and are marked `estimated`.
- Child exposure in KRW = `V x w_c(B)`. Securities that are themselves ETFs recurse with `V_child = V x w_c(B)`, so every leaf is scaled to the portfolio's actual holding and never to issuer-wide totals.
- ETF-internal cash and collateral become `Cash (ETF-internal)` leaves, excluded from risk exposure. Derivative leaves carry their notional exposure; their MTM is part of the physical residual check only.
- Residual `1 - sum(m_j)` beyond tolerance becomes an `Unknown data` leaf with reason `holdings_incomplete`.
- Recursion keeps a visited set along the current path and a depth limit of 5; a cycle or depth overflow stops expansion and assigns that branch value to `Unknown data` with reason `cycle`.
- Leveraged and inverse ETFs: when the file has derivative notionals, they are used as-is and the target multiple is not applied again. Otherwise the fund is approximated as `underlying index x target daily multiple` using the index's constituents, marked `approximated`.
- Corporate actions: a component whose price moves by more than a configured jump since as-of without a new version is flagged `possible_corporate_action`, its leaf uses the as-of weight (`R = 1`) and is `estimated` until the next version.

### 9.3 Rebalance tracking

- Index rules (for example quarterly reviews effective after the close of the third Friday of March, June, September, December) are stored as data per index and expanded into events with `scheduled_at` from the market calendar. Announcements found on official index or issuer pages are added as observations with `announced_at` and source URL.
- Around a scheduled date the daily job polls more often within provider limits. An event is `confirmed` only with evidence linking the constituent change to the event: within the window from one session before to three sessions after `scheduled_at`, the new version adds or removes constituents, or its weights differ from the drifted previous weights by more than the drift tolerance. The observation records `effective_at` (from source or rule, with basis) and the first knowledge time (`recorded_at`). Hash changes without such evidence are ordinary daily versions.
- If no qualifying version appears by `scheduled_at + 1 session`, the event is `effective_pending_data`, then `stale` after 3 sessions; the previous version stays in use with quality `estimated`. Unscheduled constituent changes on active or passive funds are recorded as `kind=unscheduled`.

## 10. Exposure calculation

Implements PRD section 6. Leaves carry signed KRW exposure, account, path and quality. Per dimension and entity: Long = sum of positive leaves, Short = sum of absolute negative leaves, Net = Long - Short, Gross = Long + Short, ratio = amount / NAV x 100, `null` when NAV <= 0 or when NAV is partial. Cash and stablecoins are excluded from risk Gross/Net and reported separately. Capital allocation (by equity) is reported separately from risk exposure. Classification coverage = classified absolute exposure / total absolute exposure, with the denominator and unknown part shown, and marked partial when any account is missing.

Derivatives (OKX instrument metadata):

- Position sign: net mode uses the signed `pos`; long/short mode uses `posSide` with unsigned `pos`. Applied once per position leg.
- Linear (`ctValCcy` = base coin): base quantity = contracts x ctVal x ctMult; exposure = base quantity x price (quote currency) x fx(quote -> KRW). For OKX swaps and futures `ctMult` is 1; the instrument value is read, not assumed.
- Inverse (`ctValCcy` = USD or other fiat): face value = contracts x ctVal x ctMult in that currency; exposure = face value x fx(that currency -> KRW).
- The computed notional is reconciled with the provider's `notionalUsd` when present; a difference above 0.5 % marks the leg `estimated` and raises a data alert.
- Options: delta-adjusted exposure = provider delta in underlying units x price x fx, kept separate from contract notional; without provider greeks the option value is `Unknown data`.
- Leverage settings and margin are never used as notional.

### 10.1 NAV per provider (no double counting)

- OKX: per key, `asset-valuation` total converted to KRW, which already includes trading equity (with margin and unrealized PnL), funding and earn. Trading, funding and savings components are itemized for exposure; any remainder versus the valuation total (other earn products) is an `Unknown data` leaf. Sub-accounts are read with their own keys; master-level aggregate endpoints are not used, so nothing is counted twice.
- Toss: holdings market value (KRW + USD x fx) + cash buying power (KRW + USD x fx); `nav_quality=proxy` because unsettled and reserved cash are not reported.
- Kiwoom: domestic `prsm_dpst_aset_amt` (estimated deposit assets: stocks + d+2 deposit) and US `aset_evlt_amt` per currency; positions itemized from kt00018 / ust21070; cash = total - holdings evaluation. Confirmed in Gate 0 against the broker screen.
- Shinhan, Mirae: broker-reported account total where present, positions itemized from holdings; if holdings plus cash differ from the total beyond tolerance, the difference is an `Unknown data` leaf and `nav_quality=proxy`.
- Internal transfers: OKX transfer bills and broker cash-flow entries are stored in `cash_flows`. If an internal transfer between monitored accounts has a timestamp inside the window spanned by the two accounts' fetch times used in a snapshot, that snapshot is marked `transfer_ambiguous` and its NAV quality is at best `proxy`. Transfers to unmonitored destinations leave NAV and are listed as cash flows.

## 11. API and PWA

- `GET /v1/portfolio/latest`, `/v1/portfolio/history?from&to&resolution&revision=latest|timely`, `/v1/exposures?level&account&measure&at`, `/v1/exposures/history?entity&level&account&from&to&resolution`, `/v1/accounts`, `/v1/accounts/{id}/positions`, `/v1/etfs`, `/v1/etfs/{id}/holdings`, `/v1/rebalance-events`, `/v1/health`. All responses carry `as_of`, `retrieved_at`, `revision`, `quality`, `missing_accounts`, `stale_sources`. Long ranges are aggregated server-side (last value per bucket). Inputs are validated and paginated. No write endpoints except login/logout.
- Auth: single user, password hashed with `hashlib.scrypt`, HMAC-signed session cookie (`HttpOnly`, `Secure`, `SameSite=Strict`), login rate limiting.
- PWA: vanilla JS + ECharts, manifest and service worker that caches only static assets; API responses are `Cache-Control: no-store` and never cached by the service worker. Offline shows the last rendered values with a stale banner. Polling every 10 s while visible.
- Required views and states (acceptance for the PWA issue): Overview, Exposure drill-down with Long/Short/Net/Gross and account/period filters, Accounts with per-account freshness, auth status and positions age, ETF view with holdings provenance (`source_kind`, as-of, effective basis), estimated/official weights, leverage method and rebalance status, History with gaps shown; banners for partial NAV, stale data, missing accounts and offline mode; install and use checked on Android and iOS.

## 12. Security and operations

- Secrets in a separate TOML file (default `/etc/portfolio-monitor/secrets.toml`, owner-only, startup refuses group/world-readable files) or environment variables. Never in Git, logs, raw payloads or alerts.
- Direct adapters call only read endpoints through one HTTP helper that enforces a per-adapter method + path allowlist; a test fails if any other request is attempted.
- MCP boundary: one MCP server process per broker, started with an environment containing only that broker's credentials and its own data directory (`0700`). The bridge calls only an allowlist of read tools per broker (no `setup_*` tools at runtime). Inside the browser the request policy is the upstream code at the pinned commit, reviewed at each pin change for order/transfer/withdrawal paths; any upstream change requires a new pin and review.
- OKX keys are created with Read permission only. Toss and Kiwoom keys cannot be restricted to read-only by the provider; the allowlist is the control and the user is told so.
- Production data lives outside the repository (`/var/lib/portfolio-monitor`). Development and AI verification use synthetic fixtures only.
- Backups: SQLite online backup API every 6 h and daily, encrypted with a key file (AES-GCM via `cryptography`), retention 14 daily, restore command tested with a synthetic database.
- Alerts: deduplicated rows in `alerts`, shown in the PWA, optional webhook URL (payload has no amounts or account numbers). Triggers: auth failure, account missing, ETF data stale, disk usage above threshold, heartbeat gap.
- Health: `/v1/health` reports per-account last success, error streaks, heartbeat age, disk, DB size, backup age.

## 13. Testing

Synthetic fixtures modelled on documented response schemas. Required cases from the PRD testing list are mapped to tests in the issue that implements each module. Expected values in calculation tests are derived by hand (PRD section 6 example is a mandatory test). Mock tests never count as real-account verification; real-account checks are recorded separately as Gate 0 results.

## 14. Roadmap

| # | Work item | Depends on | Acceptance (in addition to tests and Codex PASS) |
|---|---|---|---|
| 1 | Seed: PRD, rules, architecture, uv skeleton, CI | - | Codex high PASS |
| 2 | Config, secrets loading, models, storage schema, migrations, append-only triggers | 1 | Triggers reject updates; atomic writes |
| 3 | OKX adapter (3 keys), allowlist, `probe` command | 2 | Section 10 derivative and NAV rules on fixtures |
| 4 | Toss adapter | 2 | Proxy NAV quality; token sharing |
| 5 | Kiwoom adapter | 2 | Domestic + US accounts |
| 6 | MCP bridge, pinned Oh-My-Stock-MCP, Shinhan and Mirae adapters | 2 | Tool allowlist; per-broker isolation |
| G0 | Gate 0 real-account runs (user, production host) | 3-6 | Section 1.1; results recorded without sensitive values |
| 7 | Prices, FX, market calendar | 2, 4 | Closed-market and stale handling |
| 8 | Instrument resolution, taxonomy and classification sources | 2 | Unknown vs Other separation; no guessing |
| 9 | ETF versions, holdings sources, look-through valuation | 7, 8 | Section 9.1-9.2 incl. cycles and scaling |
| 10 | Rebalance tracking | 9 | Evidence-based confirmation; no look-ahead |
| 11 | Exposure engine and aggregation | 7, 8, 9 | PRD section 6 example exact |
| 12 | Collector scheduler, revisions, gaps, health, alerts | 3-11 | Section 6 rules; restart tests |
| 13 | Read API + auth | 12 | Contract fields; access control |
| 14 | PWA | 13 | Section 11 views and states |
| 15 | Backup/restore, systemd units, Tailscale deployment guide | 12 | Restore test; ACL documented |
| 16 | Integration replay tests, final integration verification | all | Codex high PASS |
| R | Release: deployment, G0 passed for all accounts, 7-day run, phone checks | all | PRD section 10 and release criteria |

Items 3-6 are independent of each other and are built before market data so that Gate 0 can start as early as possible. Provider-specific NAV rules stay provisional until G0 confirms them on real data. G0, the 7-day run, phone checks and deployment need the user's server, credentials and devices; they are tracked as BLOCKED with exact conditions until then.
