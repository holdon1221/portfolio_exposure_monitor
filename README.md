# Portfolio Exposure Monitor

English | [한국어](README.ko.md)

Portfolio Exposure Monitor (PEM) is a self-hosted application developed for personal portfolio monitoring, exposure analysis, and risk assessment across multiple brokerage and cryptocurrency accounts.

PEM reads account data once a minute, stores every snapshot, and presents net asset value, economic exposure and statistical risk in a private web dashboard. It only reads data. It does not place orders, transfer assets or change account settings.

![Dashboard overview in the dark theme](docs/screenshots/overview-dark.png)

*All values in the screenshots are demonstration data. Accounts, balances, positions and prices are synthetic.*

**Documentation:** [Methodology](docs/methodology.md) · [Deployment guide](docs/DEPLOY.md) · [Architecture](docs/ARCHITECTURE.md) · [Changelog](CHANGELOG.md)

## Contents

- [Main features](#main-features)
- [Dashboard guide](#dashboard-guide)
- [Supported accounts and instruments](#supported-accounts-and-instruments)
- [Data sources](#data-sources)
- [Architecture](#architecture)
- [Installation and operation](#installation-and-operation)
- [Security and privacy](#security-and-privacy)
- [Known limitations](#known-limitations)
- [Licensing and third-party components](#licensing-and-third-party-components)

## Main features

- **Consolidated value.** One net asset value (NAV) across accounts, with a quality state and no double counting of margin or unrealized profit.
- **Economic exposure.** Gross, net, long and short exposure by asset class, sector, industry, country, index and security. Leveraged and inverse ETFs and perpetual swaps are valued by the exposure they create.
- **Benchmark risk.** Beta, R² and benchmark-linked volatility against 32 market, sector and industry benchmarks.
- **Portfolio risk.** Modelled volatility and the contribution of each asset (Euler decomposition).
- **History.** Interactive candles from minute-level snapshots. Gaps in collection stay visible.
- **Data quality.** Missing, stale, estimated and unclassified data are labelled instead of being replaced by assumptions.

## Dashboard guide

The interface is in Korean. It has four tabs, a light and a dark theme, and a display currency switch (USD or KRW). The page refreshes every 10 seconds while it is visible. It can be installed as a web app; without a connection it shows no stored portfolio data after a reload.

### 개요 (Overview)

**Purpose.** The current state of the whole portfolio.

- **Key figures.** NAV, gross and net exposure as a percentage of NAV, effective leverage, and cash and equivalents.
- **S&P 500 대비 변동성.** Modelled portfolio volatility divided by that of SPY. 1.0× means equal volatility. It is not beta.
- **최대 위험 기여.** The asset with the largest positive contribution to modelled volatility. This need not be the largest holding.
- **자산 추이 (asset history).** Candles for 1 day, 7 days, 30 days or 1 year, with intervals from 3 minutes to 1 year. Drag to move and use the wheel or pinch to zoom. Older candles load at the edge. "최신 ›" returns to the latest candle.
- **Composition.** The twelve largest industries by exposure, and assets by currency.

Both risk figures use two years of weekly returns and open the corresponding view of the Risk tab. 부분 추정 means that part of the portfolio has no estimate; the reason is shown when a figure is unavailable.

History limits:

- A chart holds at most 10,000 candles; the far end is released beyond that. One API request covers at most 3,660 days.
- Minutes with a partial NAV have no candle. Approximate and stale values are included and labelled. Collection gaps are shaded and not interpolated. An unfinished candle is hollow.
- Minute snapshots are kept unless the operator runs the manual compaction command. Compaction reduces NAV history older than 90 days to 5-minute records, which 3-minute candles then omit.

| Light theme | Dark theme |
|---|---|
| ![Overview in the light theme](docs/screenshots/overview-light.png) | ![Exposure in the dark theme](docs/screenshots/exposure-dark.png) |

### 익스포저 (Exposure)

**Purpose.** What the portfolio follows economically, which differs from where the money is held.

- **Filters.** Industry, asset class, country, index group, individual index or security; gross, net, long or short; account; past date and time.
- **Interaction.** Selecting an item opens its components; 7일 추이 opens its history.
- **Columns.** Gross % NAV compares exposure with capital and can exceed 100% in total. Gross 구성비 is the share of total gross exposure and sums to 100% of valued exposure.
- **Derivatives.** A separate table lists contracts, notional, margin and leverage.

Cash, stablecoins and cash-equivalent funds are excluded from risk exposure. Check the classification coverage and the unknown (데이터 부족) row before comparing industries.

### 계좌 (Accounts)

**Purpose.** Verification of the underlying data.

The tab shows the collection state and last reading of each account, its holdings with quantity, price and value in the original currency, and ETF holdings with source, date and rebalancing status. An account marked 근사 (approximate) has no provider total for comparison. A missing or indeterminate account makes the portfolio NAV partial.

![Accounts tab with demonstration accounts](docs/screenshots/accounts-light.png)

### 리스크 (Risk)

**Purpose.** Statistical behaviour of the current holdings, based on past returns.

- **Filters.** Market, sector, industry or portfolio view; five years of monthly or two years of weekly returns; account.
- **Benchmark views.** One row per benchmark with beta, R², benchmark-linked volatility, beta-adjusted amount and coverage. Select a row for contributions by security and history.
- **Portfolio view.** Total modelled volatility, risk contribution by asset, and correlations. A negative contribution means that the asset offset other risks in the period.

![Portfolio risk in the light theme](docs/screenshots/risk-portfolio-light.png)

Benchmarks overlap, so their results must not be added together. Risk figures apply today's weights to past returns. They are neither realized performance nor a loss limit. See the [methodology](docs/methodology.md#5-risk-data-and-estimation).

![Sector benchmark risk in the dark theme](docs/screenshots/risk-benchmark-dark.png)

### Mobile layout

The layout adapts to narrow screens. It was checked with browser emulation, not on physical phones.

<p>
  <img src="docs/screenshots/mobile-overview-dark.png" width="280" alt="Overview on a narrow screen, dark theme">
  <img src="docs/screenshots/mobile-risk-light.png" width="280" alt="Risk on a narrow screen, light theme">
</p>

## Supported accounts and instruments

Three capabilities are separate. An asset can be collected and valued without being classified, or classified without a risk estimate.

### Accounts

| Provider | Status | Scope |
|---|---|---|
| OKX | Supported | Trading, funding and savings balances; margin; perpetual swaps. Sub-accounts need their own keys. |
| Toss Securities | Supported | Korean and US holdings; KRW and USD buying power. NAV is approximate. |
| Kiwoom Securities | Supported | Korean and US holdings, cash. ISA and pension accounts are collected through the same interface. Accounts with liabilities have an indeterminate NAV. |
| Shinhan, Mirae Asset | Experimental, disabled | A separately isolated bridge exists in the code. It has not been verified with real accounts, and permission under the brokers' terms has not been established. |

### Instruments

| Instrument | Collected and valued | Exposure classification | Risk estimate |
|---|---|---|---|
| US and Korean stocks | Yes | Sector and industry, where evidence exists | Yes, with full history |
| ETFs | Yes | By product, holdings or official multiple | Yes, with full history |
| Leveraged and inverse ETFs | Yes | Value × target multiple | Yes, from the ETF's own returns |
| Coins | OKX | Cryptocurrency | Yes, with an OKX USDT market |
| USDT, USDC, USDG | OKX | Cash and equivalents | Deviation from one dollar |
| KRW, USD | Yes | Cash and equivalents | Yes; USD has no variation |
| Other fiat cash | Kiwoom, at the broker's converted value. At OKX it is not valued and the account becomes indeterminate. | Cash and equivalents | No |
| USDT-settled linear perpetual swaps | OKX | Signed notional | Yes, without funding or liquidation |
| Coin-margined swaps, linear swaps settled in other currencies | OKX, with an available rate | Signed notional | No |
| Dated futures, options | Listed as unsupported | Not valued | No |

**Insufficient history.** A risk estimate needs 105 weekly or 61 monthly prices. Assets with a shorter history show 상장 이력 부족 and are excluded from the estimate, not assumed to be riskless.

## Data sources

| Data | Source | Frequency | Authentication |
|---|---|---|---|
| Accounts and positions | OKX, Toss, Kiwoom APIs | Every minute | User's API keys |
| Quotes, USD/KRW, market calendar | Toss; provider quotes where needed | Every minute; calendar hourly | Toss key |
| Coin prices | OKX public API | Every minute | None |
| USDT/KRW | Upbit public API | Every minute | None |
| Security price history | Toss; Kiwoom as fallback | Checked hourly, new closes only | Broker keys |
| Historical USD/KRW | Federal Reserve H.10 | Weekly release | None |
| Crypto price history | OKX public API | Checked hourly, new closes only | None |
| US fund holdings | SEC EDGAR, Form N-PORT | Checked every 6 hours | Contact in User-Agent |
| Other ETF holdings | Manual CSV import | On demand | None |
| Industry classification | Toss, Kiwoom (KRX), SEC SIC, OpenDART | Daily; OpenDART weekly | OpenDART key (optional) |
| Korean ETF index names | Listed name; Financial Services Commission via data.go.kr; Kiwoom | Daily | data.go.kr key (optional) |

**Missing data.** A failed account request is retried within the minute. The last reading is then used as stale for up to 24 hours; after that the account is missing. Missing prices, rates and classifications are reported and never filled with assumed values. A risk series switches to its fallback as a whole, so two sources are not mixed in one series.

**Limits.** N-PORT holdings are published weeks after their reporting date. No permitted automated source with complete Korean ETF holdings was found. All providers apply rate limits and may change their interfaces.

**Terms of use.** Data are retrieved with the user's own access and remain subject to the terms of each provider. In particular, OKX limits its API to personal, non-commercial account management and restricts redistribution. The Korean ETF index dataset requires attribution to 금융위원회 (공공데이터포털). This repository contains no market datasets. Users should review the current terms before use.

## Architecture

```mermaid
flowchart LR
    P["Brokers, exchanges and public data"] --> E["Egress proxy<br/>host allowlist"]
    E --> C["Collector<br/>read-only adapters, valuation, risk"]
    C --> D[("SQLite database")]
    C --> R[("Read-only copy")]
    D --> B["Encrypted backups"]
    R --> A["API and web app<br/>loopback only"]
    A --> T["Tailscale<br/>private HTTPS"]
    T --> U["Browser"]
```

- **Collector.** Fetches all accounts, values them at one common time per minute and appends a snapshot. Late data create a revision; earlier records are not overwritten.
- **Storage.** SQLite. Credentials stay in a separate file. The API reads a reduced copy without raw broker responses.
- **API and web app.** FastAPI and plain JavaScript. There are no endpoints for changing portfolio data.
- **Isolation.** Under Docker Compose, the egress proxy, collector, API and backup run in separate containers.

Technical decisions are described in [ARCHITECTURE.md](docs/ARCHITECTURE.md). The original requirements are in the [PRD](portfolio_monitor_PRD.md) (Korean).

## Installation and operation

PEM is designed for one user on a private host. Installation requires familiarity with a command line, API keys and private networking.

### Prerequisites

- API keys for the accounts to be monitored. Use read-only OKX keys. Restrict keys to the host's IP address where the broker supports this.
- For development: Git, Python 3.12 and [uv](https://docs.astral.sh/uv/).
- For container use: Docker with Compose, or Synology Container Manager.
- For remote access: a [Tailscale](https://tailscale.com/) network. Do not expose the dashboard to the public internet.

### Local development

Run on a development computer:

```bash
git clone https://github.com/holdon1221/portfolio_exposure_monitor.git
cd portfolio_exposure_monitor
uv sync --locked
uv run pytest
```

The tests use synthetic fixtures and need no credentials.

### Configuration and credentials

Copy [`config.example.toml`](config.example.toml) outside the repository and set the paths and accounts. Each account needs its own UUID and the name of its credential section:

```toml
[[accounts]]
id = "00000000-0000-4000-8000-000000000001"
provider = "okx"
type = "main"
label = "OKX Main"
secret = "okx_main"
nav_confirmed = false
```

Credentials belong in a separate file with mode `0600`. All values below are placeholders:

```toml
[app]
hash_key = "REPLACE_WITH_AT_LEAST_32_RANDOM_CHARACTERS"
password_hash = "REPLACE_WITH_OUTPUT_OF_PEM_PASSWD"
session_key = "REPLACE_WITH_OUTPUT_OF_PEM_PASSWD"
backup_key_file = "/path/to/backup.key"

[okx_main]
api_key = "REPLACE_ME"
secret_key = "REPLACE_ME"
passphrase = "REPLACE_ME"
```

Toss sections use `client_id` and `client_secret`; Kiwoom sections use `app_key` and `secret_key`.

```bash
uv run pem-passwd                                   # create the login hash and session key
uv run pem-backup keygen --key /path/to/backup.key  # create the backup key
uv run pem-probe --config /path/to/config.toml      # read each account once
uv run pem-collector --config /path/to/config.toml  # collect continuously
uv run pem-api --config /path/to/config.toml        # dashboard on 127.0.0.1:8787
```

Set `nav_confirmed = true` only after comparing the account with the broker's own screen. Toss allows one valid token per client: a second instance with the same Toss credentials interrupts the first.

A Linux server installation with systemd is described in [DEPLOY.md, sections 1–11](docs/DEPLOY.md).

### Docker and Synology

On the computer that builds the image:

```bash
docker build -f deploy/container/Dockerfile --build-arg PEM_BUILD=$(git rev-parse HEAD) -t pem:local .
docker save pem:local | gzip > pem-image.tar.gz
```

On the Synology NAS:

1. Create the folder `docker/pem` with [`compose.yaml`](deploy/container/compose.yaml) and empty `import` and `export` folders.
2. Place the configuration files in `import`. They are moved into private volumes at the first start.
3. Import `pem-image.tar.gz` in Container Manager and create a project named `pem` from the folder.
4. Publish the dashboard to the tailnet: `tailscale serve --bg --https=8443 http://127.0.0.1:8787`.

The required files, container paths and proxy settings are listed in [DEPLOY.md, section 12](docs/DEPLOY.md#12-synology-container-manager).

### Updating and build verification

1. Build and transfer the new image.
2. On the NAS, stop the project, import the image and **build** the project. A plain start keeps the old containers.
3. Compare 빌드 (build) at the bottom of the Overview with the intended commit.

The build identifier is the Git commit of the image. It is separate from the release tag and the calculation version. Documentation-only commits do not require a new image.

### Backup, restore and rollback

- The backup service writes an encrypted backup every six hours. It keeps all backups of the last day and the newest of each day for 14 days. On the NAS, the newest is also written to `export/latest.enc`.
- Copy backups to another device and keep the backup key separately. A backup cannot be restored without its key.
- Restore into a new file. Existing files are never overwritten:

```bash
uv run pem-backup restore --config /path/to/config.toml --file /path/to/backup.enc --target /path/to/restored.db
```

- **Rollback.** Stop the project, import the previous image and build the project. This is suitable if both versions use the same database schema. Otherwise, also restore a backup from before the update.
- Do not delete the project's volumes. They contain the database.

## Security and privacy

### What the application enforces

- Account adapters accept only listed combinations of host, method and path. Order, transfer and withdrawal requests are not listed.
- Credentials are kept outside Git, in files readable only by the service user. Known account identifiers and credential fields are removed from stored broker responses.
- In the container and systemd setups, outgoing connections of the collector pass through a proxy that permits listed hosts on port 443 only.
- The API is published on the loopback address. Access needs a password login or, if configured, a tailnet identity established by Tailscale.
- Backups are encrypted with AES-256-GCM.
- Long-running Synology containers run without Linux capabilities and with a read-only root file system.
- PEM contains no telemetry and does not send portfolio data to its developer.

### What depends on the operator

- Toss and Kiwoom keys cannot be limited to reading by the provider. The adapter allowlist is an application control. Compromised code inside the collector could bypass it.
- The proxy sees host names, not methods or paths inside TLS connections.
- The live database is not encrypted by PEM. Protect the host, its administrator accounts and its disks.
- Keep Tailscale access restricted and Funnel disabled. Keep the system, the images and the dependencies up to date.

The software has not undergone a professional security audit.

## Known limitations

**Data**

- Approximate NAV cannot be reconciled with a provider total. Missing or indeterminate accounts make the portfolio NAV partial and the percentages that depend on it unavailable.
- ETF holdings are delayed, and Korean ETFs mostly rely on product information or manual files. Classification can be incomplete.
- Fees, taxes, deposits and withdrawals are not evaluated. PEM therefore shows no cash-flow-adjusted return and no maximum drawdown.
- History is limited to what PEM has recorded. It cannot be reconstructed for earlier periods.

**Risk estimates**

- Returns are price-based for US securities and vendor-adjusted for Korean securities. They are not total returns.
- Korean, US and crypto prices are recorded at different hours. Exchange rates follow US dates and are published weekly.
- Short histories and unsupported assets make an estimate partial. A rounded coverage of 100.0% does not prove completeness.
- Stablecoin estimates are close to measurement error and exclude depeg and counterparty risk.
- Funding, liquidation and extreme losses are not modelled.

**Operation**

- The dashboard interface is available in Korean only.
- The redesigned dashboard was tested in desktop Chromium with synthetic data. Safari and physical mobile devices have not been tested. Tests with synthetic data do not verify real accounts.
- Exchange calendars are included through 2027 and need to be extended for later years.
- On Synology, an interrupted backup can leave a temporary unencrypted copy in the private volume, and the setup container can report "already configured" although `config.toml` was not uploaded again. The API network blocks replies from outside but not every outgoing packet. See [issue 128](https://github.com/holdon1221/portfolio_exposure_monitor/issues/128).

PEM provides information for personal use. It does not provide investment advice.

## Licensing and third-party components

**This repository currently has no software license.** Public visibility alone does not grant permission to use, modify or redistribute the code beyond what applicable law and GitHub's terms allow.

| Component | Use | License |
|---|---|---|
| [Apache ECharts](https://echarts.apache.org/) | Charts, included in the repository | [Apache-2.0](src/portfolio_monitor/web/vendor/ECHARTS_LICENSE), [notice](src/portfolio_monitor/web/vendor/ECHARTS_NOTICE); contains BSD-3-Clause parts of d3 |
| [TradingView Lightweight Charts](https://www.tradingview.com/lightweight-charts/) | Asset history, included in the repository | [Apache-2.0](src/portfolio_monitor/web/vendor/LIGHTWEIGHT_CHARTS_LICENSE), [notice](src/portfolio_monitor/web/vendor/LIGHTWEIGHT_CHARTS_NOTICE) |
| Oh-My-Stock-MCP | Optional experimental bridge; only a patch, build and policy files are included | [MIT](deploy/oh-my-stock-mcp/UPSTREAM_LICENSE) |
| cryptography, FastAPI, HTTPX, Uvicorn, mitmproxy (optional) | Python dependencies, installed separately | See each project |

Index names and trademarks belong to their owners. PEM is not affiliated with or endorsed by the brokers, exchanges, index providers or fund issuers named here. Market data, index data, holdings and account data are not part of this repository.
