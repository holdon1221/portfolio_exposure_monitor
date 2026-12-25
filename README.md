# Portfolio Exposure Monitor

**A portfolio monitoring and risk analysis tool developed for personal use.**

English | [한국어](README.ko.md)

Portfolio Exposure Monitor (PEM) combines the balances and positions of several brokerage and cryptocurrency accounts into one read-only dashboard. It shows what the portfolio is worth, which markets, sectors and indices it is economically exposed to, and which holdings drive its risk. The interface is in Korean; the labels used on screen are given in parentheses below.

## Screenshots

All figures and holdings shown are synthetic.

**Overview, light and dark**

![Overview in light mode](docs/screenshots/overview-light.png)

![Overview in dark mode](docs/screenshots/overview-dark.png)

**Exposure**

![Exposure by industry](docs/screenshots/exposure-dark.png)

**Risk**

![Portfolio risk contributions](docs/screenshots/risk-dark.png)

**Mobile**

<img src="docs/screenshots/overview-mobile.png" alt="Overview on a mobile screen" width="300">

## Dashboard

| Tab | Purpose |
|---|---|
| Overview (개요) | Net asset value and its history, headline exposure and risk figures, the largest industry exposures and the currency mix. Account collection (계좌 수집) is the number of accounts with current data out of all accounts in use. The tab answers how the whole portfolio stands now. |
| Exposure (익스포저) | Long, short, gross and net exposure by industry, asset class, country, index or security, for all accounts or one. Derivative positions are listed with their notional value and leverage. |
| Accounts (계좌) | Status and holdings of each account, with the composition and rebalancing dates of the ETFs held. The coverage of an ETF (커버리지) is the share of the fund's net assets accounted for by its holdings list, including cash and derivatives at market value. Where index constituents stand in for the holdings, it is the share of index weight they represent. |
| Risk (리스크) | Sensitivity to market, sector and industry benchmarks, and the share of portfolio volatility that comes from each holding. |

## Financial metrics

Portfolio amounts are available in USD and KRW, converted at the exchange rate of the same valuation; margin and unrealized profit of a contract stay in its own currency. Long positions are positive and short positions negative. Three amounts are used per holding `i`:

| Symbol | Meaning | Used in |
|---|---|---|
| `V_i` | Market value of an asset, including cash | NAV, asset weight |
| `E_i` | Economic exposure, including ETF leverage or the fund's holdings | Exposure tab |
| `A_i` | Risk base: `V_i` for an asset, signed notional for a derivative | Risk tab |

`E_i` and `A_i` differ for a leveraged ETF. The Exposure tab reflects the leverage; the Risk tab uses plain market value, because the fund's own returns already contain the leverage.

### Valuation and exposure

| Metric | Calculation | Interpretation |
|---|---|---|
| Net asset value (총자산 NAV) | `NAV = sum of account net assets` | Assets and cash minus liabilities. Derivative margin and unrealized profit are included once; derivative notional is not. |
| Asset history (자산 추이) | First (open), highest, lowest and last (close) recorded NAV per interval | Path of total wealth, including deposits and withdrawals. The chart skips times when the full NAV is unavailable; it can include approximate or out-of-date values. The percentage beside the close is `close / open - 1` for the interval, not an investment return. |
| Cash and equivalents (현금성 자산) | `cash + stablecoins + money market funds, repos and ultra-short bonds` | Net of cash and stablecoin debt. Part of NAV, but not of Long, Short, Gross or Net exposure. |
| Asset weight (자산 비중) | `V_i / NAV` | Share of capital in a holding. Not applicable to derivative contracts. |
| Economic exposure, direct holding | `E_i = quantity × price × exchange rate` | Equal to market value. If no price is available, the value reported by the broker or exchange can be used. |
| Economic exposure, ETF | As a product: `E_i = V_i × multiple`. Split into holdings: the investor's share of each component's value or, for a disclosed derivative, its notional | As a product, a 2x fund worth 100 has an exposure of 200 and a -1x fund -100. When a fund is split, component amounts come from its disclosed quantities or, where these are not used, from its component weights. Leverage then comes from the derivatives among the holdings; the multiple is used only when index constituents stand in for the holdings. |
| Derivative notional (선물 명목) | `E_i = ± contracts × contract size × mark price`; for coin-margined contracts, `± contracts × USD face value` | Market amount a perpetual futures position controls. It is not invested capital, and the leverage setting does not multiply it. Gross totals (선물 명목 Gross, 파생 명목금액 총) are `sum(abs(notional))`; the net total keeps the signs. If a swap has no value, the Overview total is not shown; the Risk total adds the contracts that have one, and portfolio volatility is marked as partial. |
| Long and Short | `Long = sum(max(E_i, 0))`, `Short = sum(max(-E_i, 0))` | Amounts that gain from rising and from falling prices. |
| Gross and Net exposure | `Gross = Long + Short`, `Net = Long - Short` | Size of all positions, and the direction left after offsetting. |
| Percentage of NAV (NAV 대비) | `amount / NAV × 100` | Exposure relative to capital. It can exceed 100% with leverage. |
| Gross composition (Gross 구성비) | `category Gross / total Gross × 100` | Structure of the exposure; the denominator is the whole exposure of the selected account or portfolio, not capital. |
| Effective leverage (실배율) | `Gross / NAV` | Exposure carried per unit of net assets. |
| Position leverage (포지션 실배율) | `abs(notional) / assigned margin` | Leverage of one position, defined for isolated margin only. The configured leverage (설정 레버리지) is the setting at the exchange and can differ. Unrealized profit (미실현손익) is the open gain or loss in the settlement currency. The initial margin requirement (개시증거금 요구액) is the margin the provider requires, not the amount assigned. |
| Classification coverage (분류 커버리지) | `classified Gross / total valued Gross × 100` | Share of exposure with a known asset class and, for equities, a sector. Positions without a value and missing accounts are not in the denominator. The method breakdown (분류 방식) separates ETFs valued as products, ETFs split into holdings, and direct holdings. |
| Cash inside ETFs (ETF 내부 현금) | Cash components of the ETFs split into holdings | Already part of the ETF value, so it is not added to cash. |
| Unitemized balance (미항목화 잔액) | Fund's other assets minus other liabilities, scaled to the holding | Receivables, payables and other assets and liabilities that a fund reports only as totals. Also part of the ETF value, and neither cash nor market exposure. |
| Currency mix (통화별 자산 구성) | `value held or quoted in a currency / NAV` | Excludes leverage and derivative notional. It is not an estimate of currency risk. |

Ratios to NAV need a positive NAV and a usable value for every account shown; the view of a single account uses that account's NAV alone. When an account in the total is missing or undetermined, NAV is shown as a partial amount without ratios. When a value is only approximate or out of date, the ratios remain and are marked accordingly. A currency's percentage is not shown if its converted amount is incomplete.

### Classification and index exposure

Each category reports its own Long, Short, Gross and Net, using the formulas above on the exposures assigned to it. Long and short positions in one category are therefore both visible, not only their difference. An inverse ETF valued as a product counts as Short; an ETF split into holdings can add to both Long and Short. Cash and equivalents are excluded.

| View | Exposures in a category | Interpretation |
|---|---|---|
| Sector and industry (산업) | Same line of business in PEM's taxonomy | Assets without a sector, such as bonds or coins, appear under their asset class. |
| Region (국가·지역) | Same country or region of investment | Location of the underlying market, not of the exchange. |
| Individual index (개별 지수) | Funds that track the same index | Shares held directly and active funds have no tracked index. |
| Index group (지수 그룹) | Individual indices with a common market | Standard and covered-call versions of an index, for example, read as one exposure. |

Exposure whose classification is unknown stays in a separate category. A **tracked index** is what a fund is designed to follow, and an **index group** is PEM's own grouping of those indices. A **risk benchmark** is a reference series for the regressions below: a holding can be sensitive to a benchmark it neither tracks nor contains.

### Returns used for risk

Risk is estimated from simple USD returns over completed periods, `r_t = P_t / P_(t-1) - 1`, where `P` is the USD price. Two windows are available: 104 weekly returns (2년 주간) and 60 monthly returns (5년 월간). Volatility is annualized with `√52` and `√12`.

- **Timing.** A period ends with the last Korean trading session of the week or month. Korean assets use that session's close, US assets and benchmarks the preceding US close, and crypto assets the 00:00 UTC price of that date. A security without a close on that day uses its latest one from the preceding seven days, provided it falls after the previous period's end; benchmarks and crypto assets need a price for the exact date. For Korean stocks that also trade on NXT, the close includes its evening session when the combined price is available.
- **Currency.** Korean prices are divided by the Federal Reserve USD/KRW rate. Coin prices in USDT are multiplied by the USD value of USDT, taken from Bitcoin's USD and USDT prices. KRW cash therefore has risk in USD terms; USD cash has none.
- **Prices.** Provider-adjusted closes are used. US closes reflect splits and unusually large distributions, and Korean closes reflect splits and ETF distributions. Ordinary stock dividends are not included, so these are not total returns.
- **Leveraged and inverse ETFs.** The fund's own returns are used, without a further multiple.
- **Perpetual futures.** For USDT-settled contracts, `r_t = (P_t / P_(t-1) - 1) × u_t / u_(t-1)`, where `P` is the mark price in USDT and `u` the USD value of USDT. Funding payments are not included.
- **Weights.** `w_i = A_i / NAV`. Current weights are applied to the whole window, so the result describes today's portfolio, not its past performance.

A holding is estimated only when the whole window is available. Otherwise it is left out and the result is marked as partial (부분 추정). The same mark appears when the gap between an account's NAV and its listed items exceeds a small tolerance. A partial result describes the estimated holdings only; the risk of the rest is unknown, not zero. If too little can be estimated, no result is shown.

### Benchmark risk

Each holding is regressed on one benchmark at a time by ordinary least squares, `r_i = α + β_i × r_b + ε`. USD cash is not regressed; its beta is set to zero. Market, sector and industry beta use the same method with a different benchmark `r_b`. `σ_b` and `σ_p` are the annualized volatilities of the benchmark and the portfolio.

| Metric | Calculation | Interpretation |
|---|---|---|
| Beta of a holding (베타) | `β_i = Cov(r_i, r_b) / Var(r_b)` | Average move of the holding for a 1% move of the benchmark. It is a sensitivity, not an expected return. |
| Beta of the portfolio (베타) | `β_p = sum(w_i × β_i)` | The same sensitivity per unit of NAV. |
| Beta-adjusted amount (베타 조정 금액) | `sum(A_i × β_i)` | Benchmark position with the same estimated sensitivity. One holding's term is its beta contribution (베타 기여 금액). The detail view charts the total by day. |
| R-squared of a holding (R²) | `1 - SSE / SST` | Share of return variance explained by the benchmark, from 0 to 1. `SSE` is the sum of squared residuals and `SST` the sum of squared deviations from the mean return. A high beta can have a low R², and the reverse. |
| R-squared of the portfolio (결정계수) | `(β_p × σ_b / σ_p)²`, at most 1 | Squared ratio of benchmark-linked volatility to modeled portfolio volatility. When some holdings lack a beta for the benchmark, it can differ from the R² of a direct regression. |
| Standard error (표준오차) | `√(SSE / (n - 2) / sum((r_b - mean(r_b))²))` | Statistical uncertainty of a holding's beta over `n` returns. |
| Benchmark-linked volatility (지수 연동 변동성) | `abs(β_p) × σ_b` | Annualized volatility implied by the estimated sensitivity to the benchmark, in % of NAV. It is not a part of portfolio volatility and can exceed it when coverage is partial. |
| Estimation coverage (추정 비중) | `estimated sum(abs(A_i)) / supported sum(abs(A_i)) × 100` | Share of the valued, supported amount that has an estimate, including derivative notional. The NAV percentage below it is `estimated sum(abs(V_i)) / NAV × 100`, without derivatives, and the separate count (종목) is the number of estimated out of supported positions. |

Beta is undefined when the benchmark does not vary, and R² when the holding or the portfolio does not. Portfolio beta, R² and volatility also need a positive, complete NAV; the beta-adjusted amount does not and covers the estimated holdings. Benchmarks overlap, so their results must not be added together.

The benchmark is an index; its returns are measured with the unleveraged ETF in parentheses. If that ETF changed its index within the window, no regression is run, and only USD cash keeps its beta of zero.

| Group | Benchmarks |
|---|---|
| Market (2) | S&P 500 (SPY), NASDAQ-100 (QQQ) |
| Sector (11), Select Sector indices | Technology (XLK), Health Care (XLV), Financials (XLF), Consumer Discretionary (XLY), Consumer Staples (XLP), Communication Services (XLC), Industrials (XLI), Materials (XLB), Energy (XLE), Utilities (XLU), Real Estate (XLRE) |
| Industry (19) | Semiconductors (SOXQ), Software (IGV), Pharmaceuticals (XPH), Biotechnology (IBBQ), Medical Equipment (IHI), Health Care Services (XHS), Large Banks (KBWB), Regional Banks (KRE), Insurance (KIE), Capital Markets (KCE), Aerospace & Defense (XAR), Transportation (IYT), Home Construction (ITB), Retail (XRT), Oil & Gas Exploration & Production (XOP), Oil Services (OIH), Metals & Mining (XME), Telecom Equipment & Services (XTL), REITs (RWR) |

### Portfolio risk

`C` is the annualized sample covariance matrix of the returns and `w` the vector of weights `w_i`.

| Metric | Calculation | Interpretation |
|---|---|---|
| Individual volatility (개별 변동성) | `σ_i = stdev(r_i) × √(periods per year)` | Annualized standard deviation of a holding's returns. It is not a forecast of the price change over a year. |
| Covariance | `C_ij = Cov(r_i, r_j) × periods per year` | How two holdings vary together. It enters portfolio volatility and is not displayed. |
| Correlation (상관계수) | `C_ij / (σ_i × σ_j)` | Covariance on a scale from -1 to 1. Lower values between long positions mean more diversification. Shown for up to 12 holdings with the largest absolute risk contributions; holdings without volatility are left out. |
| Portfolio volatility (모델 포트폴리오 변동성) | `σ_p = √(wᵀ C w)` | Annualized standard deviation of returns at current weights. It is not a maximum loss. |
| Volatility contribution (변동성 기여) | `w_i × (C w)_i / σ_p` | Percentage points of `σ_p` allocated to a holding. The contributions add up to `σ_p`. |
| Risk contribution (위험 기여율) | `w_i × (C w)_i / σ_p² × 100` | The same allocation as a share; the shares add up to 100%. It is negative when the position moves against the portfolio as a whole, so that slightly enlarging it would lower modeled volatility. |
| Volatility relative to the S&P 500 (S&P 500 대비 변동성) | `σ_p / σ_SPY` | Above 1, the portfolio is more volatile than SPY over the same 104 weeks. It is not beta. |
| Largest risk contributor (최대 위험 기여) | Holding with the highest positive risk contribution | Not necessarily the holding with the largest weight. |
| Estimated assets (추정된 자산) | `estimated sum(abs(V_i)) / sum(abs(V_i)) × 100` | Share of the recorded asset value in the estimate, before offsetting between accounts. Derivatives have a separate share based on notional. The percentage is rounded to one decimal place. The count beside it is the number of items with usable returns out of all items other than derivatives, with the same asset in several accounts counted once; USD cash is included with zero volatility. Both can look complete while a value or a whole account is missing. The estimate covers the whole portfolio only if there is neither a partial mark (부분 추정) nor an unconfirmed NAV notice (NAV 미확정); with an unconfirmed NAV, volatility and contributions are not shown. |
| Unattributed difference (미배분 차이) | `sum over accounts of (account NAV - sum(V_i))` | Net assets not explained by the listed holdings, cash and liabilities. Accounts without a NAV or with an unvalued item are left out, and gaps of opposite sign offset each other, so zero does not by itself mean a complete estimate. It is unrelated to the unitemized balance inside an ETF. |

Contributions cover the estimated holdings and are undefined when `σ_p` is zero. They allocate modeled risk; they do not identify the cause of a loss.

Three percentages in this view answer different questions:

- **Asset weight:** how much capital is in the holding.
- **Economic exposure (경제적 노출):** how large the position is relative to NAV, `A_i / NAV`, with its sign.
- **Risk contribution:** how much of the portfolio's volatility is allocated to it, given its volatility and its correlation with the other holdings.

A perpetual futures position shows the difference. Its margin is already counted in the account's cash, stablecoins or coins, so the contract itself has no asset weight. Its profit and loss follow the full signed notional, so it still has economic exposure. A risk contribution is shown only for USDT-settled contracts whose notional passes validation and whose return history is complete, and only when modeled portfolio volatility is above zero. Other contracts are listed without one.

## Data sources

Supported account sources are the official APIs of Toss Securities, Kiwoom Securities and OKX. Market prices come from the same providers, exchange rates from Toss Securities, Upbit and the Federal Reserve (H.10), and security, industry and fund information also from SEC EDGAR, OpenDART and the Financial Services Commission of Korea through the Public Data Portal (금융위원회, 공공데이터포털). Asset history charts use [TradingView](https://www.tradingview.com/) Lightweight Charts™.

## License

Copyright (c) 2026 Taeyong Lee. PEM is a personal project with publicly available source code, licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE). Commercial uses outside the permissions granted by the license require separate authorization from the copyright holder. Third-party components remain under their own licenses, which are included next to them, and market data remain subject to their providers' terms.
