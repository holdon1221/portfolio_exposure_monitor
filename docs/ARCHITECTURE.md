# Architecture and Roadmap

Detailed requirements live in `portfolio_monitor_PRD.md`. This file records only the technical decisions taken while building the product. Status of each work item is tracked in GitHub Issues and PRs.

## 1. Gate 0 findings (desk research, 2026-12-19)

No real account has been connected yet. Everything below comes from official documentation or source code, not from live calls.

| Account | Path | Auth / renewal | Data available | Limits (limiter key) | Open risk |
|---|---|---|---|---|---|
| OKX Main, Sub1, Sub2 | Official V5 REST, one read-only API key per (sub)account, IP allowlist | HMAC-signed requests, no session to renew | `/api/v5/account/balance`, `/account/positions`, `/asset/balances` (funding), `/finance/savings/balance`, `/asset/asset-valuation` (trading+funding+earn+classic total, used as reconciliation anchor), `/public/instruments` (ctVal, ctMult, ctValCcy, ctType) | Private endpoints per user ID (each sub-account is its own user ID); `public/instruments` per IP and instrument type | Earn products not itemized by the savings endpoint |
| Toss | Official Open API 1.2.32, `https://openapi.tossinvest.com` | OAuth2 client credentials; one valid token per client (a new token revokes the old one); IP allowlist | `/api/v1/accounts` (only `BROKERAGE` documented as supported), `/api/v1/holdings` (KR+US quantity, lastPrice, marketValue), `/api/v1/buying-power` (cash buying power, ORDER_INFO group), `/api/v1/prices`, `/api/v1/exchange-rate`, `/api/v1/market-calendar/{KR,US}` | Per client id x API group: ACCOUNT 1 tps, ASSET 5, ORDER_INFO 6 (3 at 09:00-09:10 KST), MARKET_DATA 15, MARKET_INFO 3 | No read-only scope (same key can place orders); no reported total equity, cash or unsettled amount, so account NAV is `holdings + cashBuyingPower`, `indeterminate` until G0a confirms the rule, `proxy` afterwards (section 10.1) |
| Kiwoom | Official REST, `https://api.kiwoom.com` | `POST /oauth2/token` client credentials (appkey, secretkey), returns `expires_dt` | Domestic `/api/dostk/acnt`: ka00001 accounts, kt00018 evaluation balance (per stock, `prsm_dpst_aset_amt` estimated deposit assets), kt00001 deposit detail incl. d+1/d+2 estimated deposit; US `/api/us/acnt`: ust21070 ledger balance, ust21120 deposit and valuation by currency | Token endpoint 5 tps; TR limits per appkey to be measured | Supported account types (ISA/pension) unknown |
| Shinhan | Oh-My-Stock-MCP `shinhansec` (Playwright web scraping) | ID/password login inside the MCP process | Accounts, stock, fund, foreign, retirement holdings | Unknown; each tool call opens a browser | Broker terms for automated web login; login per poll |
| Mirae ISA | Oh-My-Stock-MCP `miraeasset` | Credentials mode: HTTP POST to `/login/tr.do` ("조회용 ID"), session cookies injected into a headless browser; any request whose URL matches the case-insensitive pattern `pluginfree|astx|wizvera|veraport` (anywhere in the URL, not only the host) is answered with a stub | Account list, product assets page (holdings table) | Unknown | Holdings parser marked partial upstream; plugin stubbing needs the user's terms decision |
| Mirae pension savings fund | Same as ISA | Same | Upstream marks pension as unsupported; the product assets page may still list it | Unknown | Needs a real session to inspect; minimal extension only after that |

Oh-My-Stock-MCP: MIT license, TypeScript, MCP stdio server, candidate pin `192756885b2eb8a81a1029744130dc977179ac59` (2026-05-18). Source review at the pin found no order, transfer or withdrawal actions; such words appear only as parsed transaction labels. The product talks to it directly over JSON-RPC stdio; no AI model is involved at runtime.

Market data: Toss `/api/v1/prices` covers KR and US listed prices and `/api/v1/exchange-rate` covers USD/KRW. OKX public tickers cover crypto in USDT. USDT/KRW comes from the Upbit public `KRW-USDT` ticker because no other free source gives a stablecoin-to-KRW rate. USDT and USDC are never assumed equal to USD.

### 1.1 Gate 0 acceptance (run by the user on the production host with the `probe` command)

Gate 0 records provider acceptance. G0a covers account integrations and depends on roadmap items 3-6. G0b covers market data and ETF coverage and depends on items 7-9. The UI shows an integration as `unverified` until its applicable criteria hold. The connected accounts define the scope of each local release.

Prerequisites before any live probe: the user records that each provider's terms permit the automated access used (mandatory for the two scraped brokers, including the security-plugin stubbing), and credentials are installed by the user on the production host. If a login requires MFA, CAPTCHA or another interactive step, the adapter stops with `auth_failed` and raises an alert; it never attempts to bypass it, and the integration is recorded as not fully automated.

1. Account discovery lists every real sub-account the user expects, with type (general, ISA, pension, OKX main/sub); unsupported types are reported, never dropped silently.
2. Reconciliation: computed account NAV matches the broker screen or provider total within tolerance (KRW 1,000 or 0.05 %, whichever is larger, after price-time differences are explained). Each provider's double-counting rule (section 10.1) is confirmed on real data.
3. Verify that token or session renewal and a service restart succeed without user action during integration testing. Force a session expiry when the normal lifetime exceeds the integration test window.
4. For provider acceptance, run a 24-hour polling shakedown and record the success rate, p95 latency and any rate-limit or lockout responses.
5. Read-only: the key or login has no order capability where the provider allows that restriction; otherwise the code allowlist is the control and this is recorded.
6. (G0b) Market data: price and FX coverage for all held instruments and the components of held ETFs, within free quotas.
7. (G0b) Full holdings (`issuer_full` or `pcf`) are obtained for each held ETF.
8. No paid service is enabled without the user's approval.

Local release verification follows PRD section 10 and covers the configured live accounts, the existing database and the local dashboard. Record coverage and outstanding provider acceptance separately.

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
- `requested_at`, `source_at` (provider-stated time of the data, only when the provider documents one), `received_at` (response fully received). `observed_at = source_at` if present, otherwise `received_at`; the request start is never used as the data time, because a response can reflect any state up to its receipt.
- `equity_reported` (provider total, may be absent), `cash` per currency with `cash_quality` (`exact`, `proxy`, `missing`), `unsettled` per currency or `None` when not reported, `liabilities`, `nav_quality` (`exact`, `proxy`, `indeterminate`) decided by the provider rule in section 10.1.
- `positions`: instrument key, `position_key` (provider leg identity: OKX `posId`, with `instId`, `posSide` and `mgnMode` stored alongside; brokers use account + instrument + currency), signed quantity, provider price, provider market value, provider notional, margin, upnl, greeks if given.
- Redacted raw payloads.

A failed fetch never produces positions or zero balances; it produces only a status row.

## 5. Database

SQLite WAL, `foreign_keys=ON`, numbered SQL migrations in `storage/migrations` applied at startup inside a transaction with `user_version`. Tables follow PRD section 7 with these decisions:

- `collection_runs(run_id, account_id, scheduled_minute, attempt, requested_at, source_at, received_at, observed_at, recorded_at, status, error_code)`, unique `(account_id, scheduled_minute, attempt)`.
- `raw_responses(run_id, endpoint, redacted_payload, sha256)`, unique `(run_id, endpoint, sha256)`, purged after 90 days.
- `nav_history(bucket, span_minutes, open, high, low, close, first_at, last_at, samples, quality)`: derived asset-history rows, one per minute from the latest portfolio revision whose NAV is non-zero and not partial (exact, proxy or stale), with that minute's USD/KRW rate so USD candles use each minute's own rate; a later revision replaces or removes the minute. It is the only source of the OHLC chart and is not append-only. Migration 0010 rebuilds the table with key `(bucket, span_minutes)` and USD observation metadata. `pem-backup compact-history` first writes an encrypted backup and test-restores it, aborts if the eligible minute rows differ from the restored copy, then replaces minute rows older than 90 days (whole 5-minute buckets only) with 5-minute rows (`span_minutes = 5`: OHLC, first/last observation, samples, worst quality, USD OHLC from minutes with a rate, and a 5-bit mask of the minutes that contributed, used to count minutes a range edge or the 1m interval leaves out) in one transaction that verifies the new rows before deleting the minute rows; it is idempotent, does nothing when no minute is older than 90 days, and never touches snapshots or exposures. A later revision of a minute inside a compacted bucket rebuilds that 5-minute row from the latest revisions of its minutes in `portfolio_snapshots` (or empties it to a marker row with zero samples when none is usable; readers skip empty rows), so compacted rows stay consistent with the append-only snapshots.
- `account_snapshots(run_id, account_id, ...)` and `position_snapshots(run_id, account_id, position_key, instrument_id, ...)`, unique `(run_id, position_key)`; only successful runs write them. One fetch result (run, account, positions, raw) is written in one transaction.
- `instruments` with unique `(kind, venue, symbol)` and nullable unique `isin`.
- `price_batches(batch_id, source, received_at, recorded_at, payload, sha256)`: one compressed JSON map `key -> (price, quality, quote_time)` per source per fetch; held and component prices together. FX rates are stored the same way. Each quote has its own `observed_at = quote_time` if the source states it, else the batch `received_at`. Price and FX batches are kept for as long as the snapshots that reference them (indefinitely by default; size is measured in G0). Quality values: `live`, `delayed`, `close`, `nav` (fund official NAV), `estimated`.
- `etf_versions(version_id, etf_id, as_of_date, effective_at, effective_basis, published_at, retrieved_at, recorded_at, source_kind, source_url, sha256, completeness, fund_net_assets, supersedes_version_id, is_correction)` with `source_kind` in `issuer_full`, `pcf`, `index_proxy`, `partial`; `etf_holdings(version_id, component_key, component_instrument_id, quantity, weight, market_value, notional, kind, raw_name)` where `kind` is `security`, `derivative`, `cash`, `other`.
- `etf_retrievals(etf_id, retrieved_at, as_of_date, sha256, version_id)`: every download, even when the content hash repeats.
- `rebalance_events(event_id, subject_id, kind, scheduled_at_estimate, status)` and append-only `rebalance_observations(event_id, observed_at, recorded_at, kind, announced_at, effective_at, announced_changes, source_url, evidence)`; event state is derived from observations (section 9.3). `effective_at` in an observation is only ever source-stated.
- `classifications(instrument_id, taxonomy_version, sector, industry_group, industry, sub_industry, themes, source, evidence, confidence, valid_from, recorded_at)`; `reclassification_queue`.
- `portfolio_snapshots(snapshot_id, minute, revision, kind, valuation_at, knowledge_at, computed_at, inputs_sha256, nav_krw, usd_krw, nav_quality, cash, stablecoins, long, short, net, gross, completeness, missing_accounts, stale_sources, calculation_version)`, unique `(minute, revision)`; `kind` is `timely`, `late`, `restatement`. Amounts are KRW; `usd_krw` is the rate used, so the USD reporting option converts with the snapshot's own rate.
- `snapshot_inputs(snapshot_id, input_kind, input_ref)`, unique on all three columns: the exact runs, price batches (and quote keys), FX quotes, ETF versions and classification row ids used.
- `exposure_snapshots(snapshot_id, account_key, payload)`, unique `(snapshot_id, account_key)`, `account_key` NOT NULL and equal to the account UUID or `*` for the whole portfolio (SQLite treats NULLs as distinct in unique keys, so NULL is not used): compressed JSON `dimension -> entity -> {long, short, net, gross, quality}` for asset class, sector, industry group, industry, sub-industry and company. A row per account per minute keeps account- and time-filtered exposure history queryable without millions of rows per day; totals are also columns in `portfolio_snapshots` for fast charts.
- `cash_flows(account_id, external_id, occurred_at, amount, currency, kind, transfer_group)`, unique `(account_id, external_id)`.
- `collection_gaps(from_minute, to_minute, reason)`, unique `(from_minute)`, for minutes with no committed snapshot (process down, host down).
- `alerts(alert_key, first_at, last_at, count, resolved_at)`; `heartbeats(component, at, detail)`.

Append-only tables (`collection_runs`, `account_snapshots`, `position_snapshots`, `portfolio_snapshots`, `snapshot_inputs`, `exposure_snapshots`, `etf_versions`, `etf_holdings`, `etf_retrievals`, `rebalance_observations`, `classifications`) have triggers rejecting `UPDATE` and `DELETE`; only `raw_responses` older than the retention period may be deleted, by a dedicated retention job; `price_batches` are append-only and kept while referenced by snapshots. A portfolio revision with its exposure rows and input list is written in one transaction.

## 6. Minute scheduler and point-in-time rules

For each UTC minute `M` the valuation boundary is `B = M + 50 s`.

1. At `M+0s` start one task per enabled account, unless that account's previous task is still running (then record `skipped_inflight`). Each task has its own timeout (default 40 s) and a token bucket keyed as in section 1. Retries: at most 2 within the minute, exponential backoff with jitter, each a new `attempt`.
2. In parallel refresh prices and FX for held instruments and for ETF components needed for drift.
3. Each input kind has an eligibility time `t`: `observed_at` for account fetches and for each price or FX quote, `effective_at` for ETF versions, `valid_from` for classifications. An input is eligible for minute `M` when `t <= B`. Each revision also has a knowledge cutoff `K`: only rows with `recorded_at <= K` are used. Selection per key (account, quote, FX pair, ETF, instrument classification) is deterministic: first source eligibility and precedence as defined for that kind (section 8 classification order; section 9.1 source kinds, where `index_proxy` is used only if no fund-level source exists; configured priority for quotes and FX), then within the highest-precedence source that has eligible rows the greatest `t`, then the greatest `recorded_at` (so a correction wins in later revisions), then row id. Replaying a revision with the same `K` gives the same result.
4. Revision 0 (`timely`) is computed at `B` with `K = B`.
5. Any eligible input (`t <= B`) of any kind, with or without a provider-stated time, that is recorded after `B` and before `M + 5 min` triggers a `late` revision with `K` = its `recorded_at`; several late inputs are coalesced into one revision. An input received after `B` without a stated time has `t = received_at > B` and belongs to a later minute, so no revision contains state newer than its boundary.
6. `restatement` revisions are created only by an explicit command (for example after an ETF correction) with `K` = now and are flagged in the API; the default history view uses the highest revision but can request `timely` (as known at the time).
7. A new revision is written only when its `inputs_sha256` differs from the previous revision of the same minute, so retries are idempotent. Revision numbers are allocated inside the write transaction.
8. On startup the collector derives gaps from committed data: minutes after the latest committed `portfolio_snapshots.minute` and before the first minute it will compute are recorded in `collection_gaps`. Heartbeats are not used for this, so a crash between heartbeat and commit cannot hide a gap. Past balances cannot be fetched retroactively, so gaps are never backfilled with invented data.
9. Account freshness at `B`: fresh if the latest eligible success has `observed_at >= B - stale_after` (default 3 min), `stale` if older but within `drop_after` (default 24 h), `missing` otherwise.

NAV display rule: NAV is `complete` only if every enabled account is fresh with `nav_quality=exact`. If any account is stale or `proxy`, NAV is shown with that quality and the reasons. If any account is missing or `indeterminate` (section 10.1), the API returns the sum of the known accounts as `partial`, never as the total, lists the missing accounts, and percentage ratios against total NAV are `null` (only ratios against the known part are returned, labelled as such). Missing accounts are never filled with zero.

Polling frequency for browser-scraped brokers is configurable per account, default 60 s, to be confirmed by Gate 0. Between successful fetches the positions are carried forward with their real `source_at`, revalued with current prices, and the snapshot reports `positions_age` per account.

## 7. Prices, FX and calendars

- Instrument price at `B`: latest eligible price; if older than its market's expected cadence while the market is open it is `stale`; when the market is closed the last close is used with quality `close`.
- Funds without a market price use the official NAV with quality `nav`; never shown as real time.
- FX: USD/KRW mid rate from Toss; USDT/KRW from Upbit; crypto/USDT from OKX. Cross rates are derived and recorded with both inputs.
- Market sessions and holidays come from Toss market-calendar for KR and US.

## 8. Instruments and classification

- Identification order: ISIN when provided; KR 6-character code on XKRX; US ticker on a US venue; OKX instId. Ambiguous matches are not guessed: the instrument is stored with `resolution=unresolved` and its value goes to `Unknown data`.
- Taxonomy: in-house `pem-2026.1` with the 11 PRD sectors and up to four levels. Mapping inputs include reviewed overrides, issuer records, KRX industries and Toss sectors. Every Toss sector is read, including parents, because some stocks are listed only there. `toss_sectors.toml` maps each path to the deepest level it supports; a `KR:` entry applies only to Korean stocks. Each independent Toss path uses its most specific mapped ancestor, and paths on one branch use the deepest. Conflicting paths fall back to their common taxonomy level. For Korean stocks, the KRX industry (Kiwoom `ka10099`, two read-only calls per daily refresh) is mapped in `krx_industries.toml` by the scope of the industry: a `prefix` when the industry lies within one taxonomy branch, otherwise the list of possible `sectors`. A prefix fills a stock without a Toss classification and overrules nothing: when it contradicts the Toss sector the stock stays unresolved. Both forms drop competing Toss candidates outside the industry (`krx_industry` rows, evidence keeps both inputs). The industry of holding companies (금융) and other mixed industries map to nothing. Kiwoom also marks REITs, SPACs and infrastructure funds. A share that is not common stock copies the class and company of the only common share with the same ISIN issuer (`share_class` rows), and its own rows are closed; where the issuer has several or no listed common shares, the share uses its own evidence. ETNs follow the fund rules. OpenDART `company.json` returns an industry code per company but needs an operator key; it is not used yet. For US stocks without a Toss classification, SEC EDGAR SIC can supply a supported taxonomy level or resolve competing Toss candidates when it supports exactly one. Each classification row stores source, evidence and confidence. Themes such as semiconductors, pharma and cybersecurity remain tags.
- Non-equity asset classes: Cryptocurrency (per coin), Stablecoins (per token), Cash (per currency; account cash and ETF-internal cash kept apart), Fixed Income (issuer, maturity, credit when available), Commodities (per commodity), Other (identified but unclassifiable), Unknown data (missing account, holding, constituent or price).
- Brokers share listed security evidence by market and symbol. The Toss listing's security type identifies ETFs before stock industry lookup. For ETFs, `GET /api/v1/stocks` supplies the official name and signed `leverageFactor`, stored as evidence on the `toss_listing` classification row. For Korean listings, `classification/etf_names.py` reads the whole name with one vocabulary and yields asset class, sector path, country, index, bond term and issuer, each only when stated; one unknown token or a contradiction with the factor leaves the fund in `Unknown data` with its signed factor. Themes, dividend styles and company groups are Equity without a sector, and mixed funds are `Multi-Asset` without a split. Kiwoom `ka40002` (read-only, one call per held Korean ETF at each refresh) adds the tracked index, used only when the name states no market because some of its index names are outdated, and the tax type: `비과세` applies only to domestic equity ETFs and settles otherwise unresolved names as Korean equity. The type is one-way evidence: on 2026-12-22 all 253 such ETFs that the name also resolves were Korean equity, while 41 Korean equity ETFs (active, total return, leveraged) are taxed. A fund without a usable factor is unvalued instead of +1x; stored evidence survives an outage. A held security without a classification is looked up on the next market refresh and then every 5 minutes, without the sector crawl, and new stocks are classified from the last downloaded sector and industry lists; the full refresh runs daily, and at most hourly while a held security has not been covered by a complete refresh. Evaluated sources (2026-12-22): the KRX Open API stops issuing keys on 2026-12-25 and closes on 2027-01-29; its successor on data.go.kr (dataset 15094806) filters by underlying index name but needs an operator service key and does not list its response fields; issuer sites refuse automated fetches. No permitted source with complete Korean ETF holdings was found. A documented ETF product can match the broker's listed-stock key for the same market and symbol, with product exposure applied once. The [SEC industry list](https://www.sec.gov/search-filings/standard-industrial-classification-sic-code-list) identifies SIC 1311 as crude petroleum and natural gas, which maps to the Oil, Gas & Fuels industry.
- Anything without a classification goes to `reclassification_queue` and is retried daily.

## 9. ETF look-through and rebalancing

### 9.1 Holdings versions

- Sources are pluggable per issuer or exchange. `issuer_full` (issuer's complete daily holdings) is preferred; `pcf` (KRX creation basket) is accepted for KR ETFs and labelled as such; `index_proxy` (index constituents) is used only when no fund-level file exists and is always `estimated`; `partial` lists (top-N) are never scaled up and the uncovered weight stays `Unknown data`.
- Daily job (after each market's close plus a configurable delay) downloads the file and logs every download in `etf_retrievals`. A new version is created when the normalized content hash differs from the latest version for the same `as_of_date`, or when a new `as_of_date` appears. Different content for an already stored `as_of_date` is a correction (`is_correction=1`, `supersedes_version_id` set).
- Validation before activation depends on `source_kind`. `issuer_full` and `pcf`: every row parsed, physical market-value weights (securities + cash + derivative MTM) sum to 100 % within tolerance, component count not dropping by more than a threshold versus the previous version. `partial` and `index_proxy`: every row parsed and disclosed weights sum to at most 100 % plus tolerance; the disclosed sum is stored as `coverage` and is never rescaled. Failures keep the version with `completeness=failed` and do not activate it.
- `effective_at` of a holdings version: taken from the source when it states it (`effective_basis=source`); otherwise the open of the first session after `as_of_date` (`effective_basis=rule`, an estimate of when the snapshot applies). This is a property of the holdings file only and is never used as a rebalance event's effective time. `retrieved_at` is when the system obtained the file; `published_at` is the file's own publish time if stated, else null.

### 9.2 Scaling and recursion

For a parent position with portfolio market value `V` (KRW) and an active version with fund net assets `N` (fund currency):

- Each component `c` has a signed as-of exposure weight `w_c`: `market_value_c / N` for securities and cash, `notional_c / N` for derivatives (sign from long/short), where `market_value_c` is the stated value or, for quantity-only files, `quantity_c x close_c x fx_c` at the version's as-of close. Weight-only files use the stated weights. `N` is the stated fund net assets; if a file has weights only, `N` is not needed.
- Drift to time `B` uses the fund's own return instead of renormalizing over components: `w_c(B) = w_c x R_c / R_fund`, where `R_c` is the component's price-and-FX return and `R_fund` is the held ETF's own price return from the as-of close to `B`. Because no denominator sums over disclosed components, a `partial` file keeps its uncovered weight uncovered. Components without a price use `R_c = 1` and are marked `estimated`.
- Quantity-based files with stated shares outstanding `S` use per-share look-through instead of drift: child exposure = `held_shares x quantity_c / S x price_c(B) x fx_c(B)` (derivatives: notional per share likewise), which is exact up to fund trading after the as-of date.
- Child exposure in KRW = `V x w_c(B)` (or the per-share formula above). Securities that are themselves ETFs recurse with `V_child` equal to that child exposure, so every leaf is scaled to the portfolio's actual holding and never to issuer-wide totals.
- ETF-internal cash and collateral become `Cash (ETF-internal)` leaves, excluded from risk exposure. Derivative leaves carry their notional exposure; their MTM is part of the physical residual only.
- Uncovered holdings: for `partial` and `index_proxy` sources the undisclosed part `V x max(0, 1 - coverage)` is an `Unknown data` leaf with reason `holdings_incomplete` and the sign of the parent position. It is real but unidentified exposure, so it counts in Long/Short/Gross like the PRD section 6 example, and it is never redistributed to components.
- Valuation residual: `V - sum(physical child values) - uncovered` (premium/discount, fees, unpriced drift) is not exposure. It is stored per position as `valuation_residual`, shown in the ETF view and health, never added to any Long/Short/Net/Gross figure, and raises a data alert when above tolerance. Nothing is normalized to 100 %.
- Dividends and distributions: component returns are raw price returns, so an ex-dividend drop lowers that component's weight until the next version shows the receivable or cash; values derived by drift are always `estimated`, and daily versions bound this error to one day.
- Recursion keeps a visited set along the current path and a depth limit of 5; a cycle or depth overflow stops expansion and assigns that branch value to `Unknown data` with reason `cycle`.
- Leveraged and inverse ETFs: when the file has derivative notionals, they are used as-is and the target multiple is not applied again. Otherwise the fund is approximated as `underlying index x target daily multiple` using the index's constituents, marked `approximated`.
- Corporate actions: a component whose price moves by more than a configured jump since as-of without a new version is flagged `possible_corporate_action`. In both valuation paths (drift and per-share quantity) that component then uses its as-of weight, `V x w_c / R_fund` with `R_c = 1`, never as-of quantity times the new price, and is `estimated` until the next version.

### 9.3 Rebalance tracking

- Index rules (for example quarterly reviews after the close of the third Friday of March, June, September, December) are stored as data per index and expanded into events with `scheduled_at_estimate` from the market calendar and status `scheduled_estimate`. A rule-derived date is only an estimate; the event's actual effective time stays unknown until a source states it.
- Official index or issuer announcements are added as observations with `announced_at`, the source-stated `effective_at`, the announced additions/deletions (and weight changes when published) and the source URL; status becomes `announced`, and `effective_announced` once the stated effective time passes.
- Confirmation requires linkage: an event is `confirmed` only when a holdings version with `as_of` on or after the announced `effective_at` matches the announcement with observable evidence: every resolvable announced addition is present, every resolvable deletion is absent (absence counts only from an `issuer_full` or `pcf` version, or an official index constituent list; a `partial` or `index_proxy` file cannot prove absence, so such deletions stay unverified), every published target weight is matched within tolerance, and at least one announced change is resolvable and matched. If no announced change can be resolved or matched (for example all names unresolved, or weight changes that were not published), the event is `effective_unverifiable`, never `confirmed`, and the unresolved items are listed. `recorded_at` of that observation is the first time the system knew. Without an announcement, a constituent change or a weight deviation beyond drift tolerance near the estimate is stored as `observed_change` with the evidence and never upgrades the event to `confirmed`; it does not claim to be the rebalance.
- Implementation status: index rules live in `etf/rebalance_rules.toml`, announcements enter through `pem-etf announce` (JSON with `subject`, `announced_at`, `effective_at`, `source_url`, `additions`, `deletions`, `weights`), and the collector runs rule expansion, change observation and evaluation hourly. Unannounced detection currently covers constituent changes between complete versions; weight-deviation detection beyond drift tolerance is not implemented yet because it needs as-of prices for both versions.
- If an announced event has no matching version by its `effective_at + 1 session`, the event is `pending_data`, then `stale` after 3 sessions; the previous version stays in use with quality `estimated`. Constituent changes on any fund with no matching event are recorded as `kind=unscheduled` observations.

## 10. Exposure calculation

Since calc-2026.2 (PRD §13): ETFs listed in the operator product file (`service.products`, outside Git) are valued at product level, signed value times signed target multiple, classified by their documented sector, index, country, bond maturity or cash-equivalent kind (`classification/products.py`); their internal holdings are not added. Other ETFs keep the look-through below. Since calc-2026.5, an ETF with neither a product entry nor holdings uses its provider factor once: value times factor, in its asset class (`approximated`) when identified, otherwise in `Unknown data` (`estimated`) with that sign. Since calc-2026.6 it is unvalued when no factor is known, and coverage reports product-level, look-through and direct exposure separately. Aggregates carry `method = product-exposure-v2` and add `index` and `country` dimensions; cash equivalents are non-risk.

Implements PRD section 6. Leaves carry signed KRW exposure, account, path and quality. Per dimension and entity: Long = sum of positive leaves, Short = sum of absolute negative leaves, Net = Long - Short, Gross = Long + Short, ratio = amount / NAV x 100, `null` when NAV <= 0 or when NAV is partial. Cash (account cash and ETF-internal cash) is excluded from risk Gross/Net and reported separately. Stablecoins are an asset class of their own (one entity per token), never merged into fiat Cash; since calc-2026.2 they are cash equivalents excluded from risk Gross/Net and shown as their own total in the Overview. Capital allocation (by equity) is reported separately from risk exposure. Classification coverage = classified absolute exposure / total absolute exposure, with the denominator and unknown part shown, and marked partial when any account is missing.

Derivatives (OKX instrument metadata):

- Position sign: net mode uses the signed `pos`; long/short mode uses `posSide` with unsigned `pos`. Applied once per position leg.
- Linear (`ctValCcy` = base coin): base quantity = contracts x ctVal x ctMult; exposure = base quantity x price (quote currency) x fx(quote -> KRW). For OKX swaps and futures `ctMult` is 1; the instrument value is read, not assumed.
- Inverse (`ctValCcy` = USD or other fiat): face value = contracts x ctVal x ctMult in that currency; exposure = face value x fx(that currency -> KRW).
- The computed notional is reconciled with the provider's `notionalUsd` when present; a difference above 0.5 % marks the leg `estimated` and raises a data alert.
- Only OKX perpetual swaps are supported. Options and dated futures get no contract lookup or valuation; each such position is listed as unsupported and unvalued while the rest of the account is collected. A swap with a missing or invalid contract spec is unvalued on its own.
- Leverage settings and margin are never used as notional.

### 10.1 NAV per provider (no double counting)

- OKX: per key, `asset-valuation` total converted to KRW, which already includes trading equity (with margin and unrealized PnL), funding and earn. Trading, funding and savings components are itemized for exposure; any remainder versus the valuation total (other earn products) is an `Unknown data` leaf. Sub-accounts are read with their own keys; master-level aggregate endpoints are not used, so nothing is counted twice.
Account `nav_quality` values: `exact` (components reconcile with a provider total within tolerance), `proxy` (no provider total exists to reconcile against, and the proxy rule has been confirmed against the broker screen in G0), `indeterminate` (a material component is unknown, the components disagree with the provider total beyond tolerance, or a proxy rule is not yet confirmed). Material means above the section 1.1 tolerance. An `indeterminate` account is treated like a missing account in the NAV display rule of section 6: its value is shown, but total NAV is `partial` and ratios against total NAV are `null`.

- Toss: holdings market value (KRW + USD x fx) + cash buying power per currency (KRW + USD x fx). The documented API gives no guarantee that the two buying-power amounts are disjoint cash balances or that they exclude unsettled and reserved amounts, so the account is `indeterminate` until G0 confirms the rule against the broker screen (including a day with an unsettled trade), and `proxy` afterwards.
- Kiwoom: cash, liabilities and holdings come from separate fields. Domestic holdings come from kt00018, d+2 estimated cash (`d2_entra`) from kt00001, and liabilities from `tot_loan_amt`, `tot_crd_loan_amt`, `tot_crd_ls_amt`, `ch_uncla_tot`, `crd_int_npay` and `etc_loan_tot`. Reconcile these against `prsm_dpst_aset_amt`. US holdings from ust21070 reconcile against its own ledger total. Reconcile the ust21120 statement by adding its non-KRW converted cash (`chg_entr`) and securities (`chg_evlt_amt`) to `won_entr` and comparing the sum with `aset_evlt_amt` within one won. Native foreign cash comes from `fx_entr`, and the overlap check compares `won_entr` with kt00001 `entr` so the KRW deposit is counted once.
- Shinhan, Mirae: broker-reported account total where present, positions and cash itemized; if components differ from the total beyond tolerance the account is `indeterminate` and the difference is an `Unknown data` leaf; without a reported total the account is `indeterminate` until G0 confirms the itemization, `proxy` afterwards.
- Internal transfers: OKX transfer bills and broker cash-flow entries are stored in `cash_flows`, and the two legs of a transfer between monitored accounts are matched by currency, amount (after fees) and time window into one `transfer_group`. A leg is reflected in an account's state when its `occurred_at <= observed_at` of the fetch used for that account. For the fetches used in a snapshot, if exactly one of the two legs is reflected (out-leg only: funds missing; in-leg only: funds counted twice), or a leg is still unmatched within the matching timeout, both accounts are `indeterminate` for that snapshot. Transfers to unmonitored destinations leave NAV and are listed as cash flows.

## 11. API and PWA

- `GET /v1/portfolio/latest`, `/v1/portfolio/history?from&to&resolution&revision=latest|timely`, `/v1/portfolio/ohlc?from&to&interval=1m|5m|15m|1h|4h|1d|1w|1M|1y` (UTC buckets `[start, end)`, 4h from 00:00, Monday weeks, calendar months and years; observations and the axis follow the requested minute range, so the first and last candles can cover only part of their bucket; no gap filling; at most 1500 bars, so 1m covers one day; each bar has samples, first/last observation, worst quality and `closed`; the response also gives the first recorded bucket and the number of snapshot minutes in the range left out because their NAV was partial or zero, and the recorded collection gaps, all from one read snapshot), `/v1/exposures?level&account&measure&at`, `/v1/exposures/history?entity&level&account&from&to&resolution`, `/v1/accounts`, `/v1/accounts/{id}/positions`, `/v1/etfs`, `/v1/etfs/{id}/holdings`, `/v1/rebalance-events`, `/v1/health`, and `/v1/session` (login state only, no data, so the PWA shows either the login screen or the dashboard, never both). All responses carry `as_of`, `retrieved_at`, `revision`, `quality`, `missing_accounts`, `stale_sources`. Long ranges are aggregated server-side (last value per bucket). Inputs are validated and paginated. No write endpoints except login/logout.
- Auth: single user, password hashed with `hashlib.scrypt`, HMAC-signed session cookie (`HttpOnly`, `Secure`, `SameSite=Strict`), login rate limiting. Logout sets a client-side `pem_logout` marker cookie before calling the server, and the server refuses any request carrying it, so a logout made while the server is unreachable still ends the session; a successful login clears the marker, and the logout endpoint only deletes the session cookie.
- PWA: vanilla JS + ECharts, manifest and service worker that caches only static assets; API responses are `Cache-Control: no-store` and never cached by the service worker. Offline shows the last rendered values with a stale banner. Polling every 10 s while visible.
- Required views and states (acceptance for the PWA issue): Overview (KPIs, one cash item, the OHLC asset-history chart with separate range and interval, and the industry exposure summary), Exposure drill-down with Long/Short/Net/Gross and account/period filters, Accounts with per-account freshness, auth status and positions age, ETF view with holdings provenance (`source_kind`, as-of, effective basis), estimated/official weights, leverage method and rebalance status, History with gaps shown; banners for partial NAV, stale data, missing accounts and offline mode; install and use checked on Android and iOS. Reporting currency KRW by default, switchable to USD using each snapshot's stored `usd_krw`. History shows time-weighted (cash-flow-adjusted) return and maximum drawdown for a range only when every account has complete cash-flow data for it and every NAV point used is `complete` or `proxy` (never `partial`); otherwise both metrics are hidden with the reason. Maximum drawdown is computed on the cash-flow-adjusted (time-weighted) index series, not on raw NAV. Each sub-period return is `(NAV_end - net_flows) / NAV_start - 1` and is valid only when both NAV points are usable and `NAV_start > 0`; if any sub-period in the range is invalid, both metrics are also hidden for that range with the reason.

## 12. Security and operations

- Secrets in a separate TOML file (default `/etc/portfolio-monitor/secrets.toml`, owner-only, startup refuses group/world-readable files) or environment variables. Never in Git, logs, raw payloads or alerts.
- Direct adapters call only read endpoints through one HTTP helper that enforces a per-adapter allowlist of method + path, plus the `api-id` header for Kiwoom (for example `POST /api/dostk/acnt` only with `kt00001` and `kt00018`); a test fails if any other request is attempted.
- MCP boundary, enforced at three layers and fail-closed:
  1. OS isolation: each scraped broker runs as its own systemd service under a dedicated system user (`pem-shinhan`, `pem-mirae`) that alone can read that broker's credential file and session directory (`0700`). The service runs a small bridge that spawns the pinned MCP server over stdio and exposes a Unix socket readable only by the collector's group. Hardening: `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, `ReadWritePaths` limited to its data directory.
  2. Tool allowlist: the bridge forwards only an allowlist of read tools per broker; `setup_*` and any unlisted tool are rejected.
  3. Egress request policy: every request leaving the MCP process goes through a local policy proxy (a mitmproxy addon in `adapters/egress_proxy.py`, upstream TLS verified) that allows a CONNECT only to listed broker origins and every HTTP request only when its origin, method and path match an explicit rule, refuses upgrades and WebSockets, and denies everything when no policy is loaded. Each redirect hop is a separate proxied request and is checked the same way. A minimal patch on the pinned upstream makes the browser use that proxy (mandatory `STOCK_MCP_EGRESS_PROXY`, no bypass list, service workers blocked, the proxy's key pinned by SPKI from the mandatory `STOCK_MCP_PROXY_CA`; raw TCP/UDP flows are killed and any addon error denies), keeps a Playwright route check with the same rules plus resource types as defense in depth, and sends the Mirae Node HTTP login helper through the same proxy with an in-process check. The MCP service is denied all non-loopback network access by systemd, so the proxy is its only egress. The initial rules come from URLs in the pinned source and are extended only after the user reviews denied-request logs from G0. Each pin change requires a new source review and patch check.
- MFA, CAPTCHA and other access controls are never bypassed (see section 1.1).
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
| 6 | MCP bridge, pinned Oh-My-Stock-MCP with request-policy patch, Shinhan and Mirae adapters | 2 | Section 12 three-layer boundary |
| G0a | Gate 0 account runs (user, production host) | 3-6 | Section 1.1 items 1-5, 8; results recorded without sensitive values |
| 7 | Prices, FX, market calendar | 2, 4 | Closed-market and stale handling |
| 8 | Instrument resolution, taxonomy and classification sources | 2 | Unknown vs Other separation; no guessing |
| 9 | ETF versions, holdings sources, look-through valuation | 7, 8 | Section 9.1-9.2 incl. partial files, cycles and scaling |
| G0b | Gate 0 market data and ETF coverage (user, production host) | 7-9 | Section 1.1 items 6-7 |
| 10 | Rebalance tracking | 9 | Evidence-based confirmation; no look-ahead |
| 11 | Exposure engine and aggregation | 7, 8, 9 | PRD section 6 example exact |
| 12 | Collector scheduler, revisions, gaps, health, alerts | 3-11 | Section 6 rules; restart tests |
| 13 | Read API + auth | 12 | Contract fields; access control |
| 14 | PWA | 13 | Section 11 views, states, USD option, flow-adjusted return/MDD rule |
| 15 | Backup/restore, systemd units, Tailscale deployment guide | 12 | Restore test; ACL documented |
| 16 | Integration replay tests, final integration verification | all | Codex high PASS |
| R | Local release of verified `main` for the connected accounts | Local runtime and connected integrations | PRD section 10, preserved data, minute collection and browser checks |

Items 3-6 are independent of each other and are built before market data so that G0a can start as early as possible. Provider-specific NAV rules stay provisional (`indeterminate`) until G0a confirms them on real data. Track provider acceptance and device coverage with the conditions needed for verification.
