# Changelog

This file records released versions of Portfolio Exposure Monitor. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and version numbers follow [Semantic Versioning](https://semver.org/).

Calculation versions such as `calc-2026.13` and `risk-2026.3` are maintained separately from release versions.

## [0.1.0] - 2026-12-25

First official documented release.

### Added

- Read-only collection of OKX, Toss Securities and Kiwoom Securities accounts once a minute.
- Consolidated NAV with quality states, append-only snapshots and visible collection gaps.
- Exposure by asset class, sector, industry, country, index group, index and security, including ETF look-through, leveraged and inverse ETFs and OKX perpetual swaps (`calc-2026.13`).
- Beta, R² and benchmark-linked volatility for 32 benchmarks (`bench-2026.1`), and portfolio volatility with Euler risk contributions and correlations (`risk-2026.3`).
- Web dashboard in Korean with overview, exposure, account and risk tabs, interactive asset history, light and dark themes, and USD or KRW display.
- Encrypted backups and deployment with systemd or Docker Compose, including Synology Container Manager.
- English and Korean README and methodology with screenshots based on synthetic data.

### Known limitations

- Toss NAV is approximate. Kiwoom accounts with liabilities have an indeterminate NAV.
- Dated futures and options are not valued. Swaps not settled in USDT have no risk estimate.
- Risk estimates need complete price histories and do not include funding, liquidation or stablecoin depeg risk.
- Holdings of Korean ETFs have no automated source.
- Cash-flow-adjusted returns and maximum drawdown are not available.
- Shinhan and Mirae Asset support is experimental and disabled.
- The redesigned dashboard has not been tested in Safari or on physical mobile devices.
- The repository has no software license.

[0.1.0]: https://github.com/holdon1221/portfolio_exposure_monitor/releases/tag/v0.1.0
