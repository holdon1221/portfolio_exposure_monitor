# Methodology

English | [한국어](methodology.ko.md) | [README](../README.md)

This document defines the figures that Portfolio Exposure Monitor (PEM) displays and the rules behind them. It describes calculation version `calc-2026.13`, risk version `risk-2026.3` and benchmark registry `bench-2026.1`. These versions identify calculation rules. They are independent of the release tag `v0.1.0`.

All examples use synthetic numbers. Korean labels in parentheses are the labels shown in the dashboard.

## Contents

1. [Conventions](#1-conventions)
2. [Portfolio valuation](#2-portfolio-valuation)
3. [Exposure](#3-exposure)
4. [Classification and indices](#4-classification-and-indices)
5. [Risk data and estimation](#5-risk-data-and-estimation)
6. [Beta and regression](#6-beta-and-regression)
7. [Volatility and risk contributions](#7-volatility-and-risk-contributions)
8. [Cash, stablecoins, leveraged ETFs and derivatives](#8-cash-stablecoins-leveraged-etfs-and-derivatives)
9. [Overview risk summary](#9-overview-risk-summary)
10. [Benchmark registry](#10-benchmark-registry)
11. [How to read data quality](#11-how-to-read-data-quality)

## 1. Conventions

- **Currency.** Snapshots are valued in KRW. The dashboard can show USD, using the USD/KRW rate stored with each snapshot. Risk returns are USD returns.
- **Sign.** Long positions and assets are positive. Short positions, inverse ETF exposure and liabilities are negative.
- **Time.** Timestamps are UTC. Each minute $M$ is valued at $M + 50$ seconds from data known at that time.
- **Precision.** Money and quantities use decimal arithmetic. Regression and volatility use floating-point numbers.
- **Undefined values.** A figure without sufficient data is shown as unavailable (산출 불가 or —) with a reason. It is not replaced by zero.

Three questions are kept apart throughout:

| Question | Basis | Typical figures |
|---|---|---|
| How much money is it? | Capital value | NAV, capital weight, currency composition |
| What does it follow, and how much? | Economic exposure | Gross, net, exposure by industry or index |
| How has a portfolio with today's weights varied? | Statistical estimate | Beta, volatility, risk contribution |

## 2. Portfolio valuation

### 2.1 Net asset value (총자산 NAV)

The NAV of account $a$ is its assets less its liabilities. Portfolio NAV is the sum over accounts:

```math
\mathrm{NAV} = \sum_a \mathrm{NAV}_a
```

Each provider has its own rule because the available data differ:

| Provider | Account NAV | Best attainable quality |
|---|---|---|
| OKX | Total from the exchange's asset valuation endpoint (trading, funding, earn), converted through USDT/KRW | Exact |
| Kiwoom | Holdings + estimated D+2 deposit and foreign cash − liabilities, reconciled with the broker's totals | Exact |
| Toss | Holdings + KRW and USD cash buying power | Approximate; the API has no account total |

The operator must also confirm each account's rule against the broker screen (`nav_confirmed`). Until then the account is indeterminate.

**Unit.** KRW, or USD at the snapshot's rate. **Interpretation.** NAV is an estimate at one minute, not a statement balance. Fees, taxes and settlement can cause differences.

### 2.2 NAV quality

| Label | Meaning |
|---|---|
| 정확 (exact) | Components reconcile with the provider's total |
| 근사 (proxy) | The rule is confirmed, but there is no provider total to reconcile with |
| 지연 (stale) | An account's last successful reading is more than 3 minutes and at most 24 hours old |
| 부분 (partial) | At least one account is missing (older than 24 hours) or indeterminate |

Portfolio quality is the worst applicable state. With a partial NAV, PEM shows the sum of the known accounts and withholds percentages of NAV, because the denominator is unknown. "Complete" requires every account to be fresh and exact, so an approximate NAV can also carry a 부분 값 marker.

A Kiwoom account with outstanding loans, credit balances or unpaid amounts is indeterminate, because those fields have no verified reconciliation rule.

### 2.3 Prices and conversion

A holding is valued in this order: quote × quantity, FX rate for currency-like assets, price reported by the provider, value reported by the provider. Closed markets use the last close.

- USD/KRW: mid rate from Toss.
- USDT/KRW: Upbit. USDT is not assumed to equal one dollar.
- Other coins: OKX price in USDT × USDT/KRW.

A position's native amount and currency are kept beside the converted amount. The dashboard's currency switch changes presentation only.

### 2.4 Capital weight, cash and currency composition

```math
\text{capital weight}_i = \frac{\text{market value}_i}{\mathrm{NAV}} \times 100
```

Cash and equivalents (현금성 자산) are the sum of account cash, stablecoins and cash-equivalent funds. They belong to NAV but not to risk exposure. Cash held inside an ETF is reported separately because it is not available to the account holder.

Currency composition (통화별 자산 구성) uses the currency in which an asset is held or quoted. It applies no ETF leverage and no contract notional. It is not an analysis of economic currency exposure or hedging: a Korean ETF on US shares appears as KRW.

### 2.5 Unallocated differences

The items of an account may not add up to its NAV, for example because an exchange product is not itemized. PEM checks the difference for accounts whose provider reports a total equity. The tolerance is ₩1,000 or a share of account NAV, whichever is larger: 0.05% if every item has a provider-converted value, and 0.5% if PEM has to revalue items itself. The latter is the normal case for OKX accounts that hold coins or stablecoins. This check does not flag a gap within the tolerance.

Beyond the tolerance, the difference is shown as unknown data and the account is indeterminate. The Risk tab lists the gap as 미배분 차이 and marks results partial when it exceeds 0.05% of an account's NAV.

### 2.6 Unrealized profit, collateral and margin

- Unrealized profit is already in the market value of securities and in OKX equity. It is not added again.
- Margin and collateral are capital. Isolated margin is itemized as an asset of its account; cross margin remains in the balance.
- Contract notional is exposure, not capital. It never enters NAV.
- For each OKX trading currency, PEM checks `equity = cash balance + unrealized profit + isolated margin − liabilities`.
- Identical KRW deposits reported by two Kiwoom endpoints are counted once.

**Example.** An account holds 10,000 USDT, of which 2,000 is margin for a contract with a notional of 6,000 USDT and an unrealized profit of 100 USDT. Equity is 10,100 USDT. Neither the margin nor the notional is added to it.

## 3. Exposure

### 3.1 Economic exposure

Every holding is reduced to one or more signed amounts called leaves. Cash and equivalents are excluded.

| Holding | Exposure of the leaf |
|---|---|
| Share, coin | Market value |
| ETF with a documented product entry | Market value × signed target multiple |
| ETF with stored holdings | Market value split over components, with drift (3.4) |
| ETF known only by its official multiple | Market value × multiple, approximate |
| ETF without a known multiple | Unvalued; +1 is not assumed |
| USDT-margined perpetual swap | Signed contracts × contract value × mark price |

### 3.2 Totals

With leaf exposure $E_k$:

```math
\begin{aligned}
\text{Long} &= \sum_{E_k>0} E_k, & \text{Short} &= \sum_{E_k<0} |E_k| \\
\text{Gross} &= \text{Long} + \text{Short}, & \text{Net} &= \text{Long} - \text{Short}
\end{aligned}
```

Long and short positions in the same asset are not offset in gross exposure.

```math
\text{Effective leverage} = \frac{\text{Gross}}{\mathrm{NAV}}, \qquad
\text{Exposure (\% NAV)} = \frac{E}{\mathrm{NAV}} \times 100
```

```math
\text{Share of gross}_b = \frac{\text{Gross}_b}{\text{Gross}} \times 100
```

Effective leverage (실배율) is a ratio such as 0.73. It is undefined when NAV is partial or not positive. The leverage setting of a contract is displayed but is not used in any calculation. The table's position leverage is |notional| ÷ assigned margin and exists only for isolated margin.

**Example.** NAV is 100,000: a broad-market ETF 40,000, a 2× ETF 10,000, a −1× ETF 5,000, cash 37,000 and USDT 8,000. A perpetual swap is short with a notional of 8,000.

| | Capital | Exposure |
|---|---:|---:|
| Broad-market ETF | 40,000 | +40,000 |
| 2× ETF | 10,000 | +20,000 |
| −1× ETF | 5,000 | −5,000 |
| Cash and USDT | 45,000 | excluded |
| Perpetual swap | 0 | −8,000 |
| **Total** | **100,000** | Long 60,000, Short 13,000 |

Gross is 73,000 (73%), net 47,000 (47%) and effective leverage 0.73.

### 3.3 Why weights do not add up to 100%

- Capital weights describe who holds the money and include cash. Exposure describes market sensitivity and excludes cash.
- Leverage and derivatives add exposure without adding capital, so gross exposure can exceed 100% of NAV.
- Net exposure offsets long and short amounts and can be small or negative while gross is large.
- Only the share of gross (Gross 구성비) is designed to sum to 100%, over valued exposure.

### 3.4 ETF look-through

For an ETF with market value $V$ and component weight $w_c$ at the holdings date:

```math
E_c = V \, w_c \, \frac{R_c}{R_{\text{fund}}}
```

$R_c$ and $R_{\text{fund}}$ are the price relatives of the component and the fund since that date. If share quantities and shares outstanding are known, per-share quantities are used instead. Undisclosed weight stays unknown (데이터 부족); it is not redistributed. Nested funds are expanded to a depth of five. Results are estimates because holdings are published with a delay.

If a holdings file contains derivative notionals, these are used and the fund's multiple is not applied again. If an index-proxy file without derivatives is used for a leveraged fund, component amounts are multiplied by the fund's multiple and marked approximate. A documented product entry takes precedence over look-through.

### 3.5 Coverage

```math
\text{Classification coverage} = \frac{\text{classified exposure}}{\text{total exposure}}
```

Both sides use absolute amounts. Unknown data and equity without a sector count as unclassified. Unvalued positions have no amount, so they are outside the ratio; the result is then marked partial. Coverage of 100% says that known exposure is classified, not that all data are present.

Row quality is exact (정확), estimated (추정) or approximated (근사). The worst leaf determines the row.

## 4. Classification and indices

### 4.1 Dimensions

- **Asset class:** equity, broad index, fixed income, commodities, FX, multi-asset, cryptocurrency, other, unknown.
- **Sector and industry:** an in-house taxonomy (`pem-2026.1`) with 11 sectors and up to four levels. It is not GICS.
- **Country or region:** stated for funds where evidence exists. Directly held shares have no country assignment and appear as 미지정.
- **Index:** the underlying index of a fund, independent of asset class and sector.

Each amount appears once in each dimension. Views of different dimensions show the same exposure and must not be added.

### 4.2 Source precedence

For each security, the highest available tier applies, then the newest record in it:

1. Reviewed override.
2. Listing evidence: fund type, official name and multiple from the broker; class copied from the common share for preferred shares.
3. ETF registry entries and Toss sector membership.
4. Supporting industry codes: SEC SIC, KRX industry, OpenDART KSIC.
5. The common part of conflicting Toss sectors.

Supporting codes can also deepen or withdraw a Toss result under recorded rules. If sources conflict and no rule decides, only the shared levels are used or the security remains unresolved. PEM records source, evidence and confidence and does not guess.

A security without any classification appears as unknown data and is retried. New ETFs are read from their official name, multiple and index name. Every word of a Korean ETF name must be understood; otherwise reviewed evidence is needed or the fund remains unknown.

### 4.3 Three meanings of "index"

| Term | Meaning | Example |
|---|---|---|
| Official benchmark index | The index a fund states that it tracks | KOSPI 200 |
| PEM index group (지수 그룹) | PEM's grouping of indices with the same economic target | Korea, broad market |
| Risk benchmark proxy | An ETF whose prices represent an index in regressions | SPY for the S&P 500 |

They answer different questions. An index group is not an official index, and a proxy is not the index itself.

### 4.4 Identifying a fund's index

An index stated in a product entry takes precedence for any fund. Otherwise, for Korean listings, the first usable source applies: the fund's name, the Financial Services Commission's ETF dataset, a reviewed entry with document and date, then Kiwoom's index field. An index that contradicts the fund's name is not used. For US funds, PEM otherwise uses only the ETF registry, which currently covers SPY and IVV once their holdings are stored. Other US funds appear as 지수 미확인.

Price-return, total-return, currency and hedge variants are combined under one family name. Covered-call or yen-hedged versions of a broad index keep their own row under 개별 지수 and share the group of the broad index.

An active ETF's comparison index is not a tracked index. Such funds and directly held securities appear as 지수 대상 아님. Funds without evidence appear as 지수 미확인.

### 4.5 Index groups

Groups are derived from the index name when a page is requested: equities by region and sector, theme or style; bonds by region, issuer type and maturity; commodities, currencies and mixed products by kind. A group equals the sum of its indices. If a word cannot be interpreted, the index appears under 지수 그룹 미확정 with a reason.

Leveraged and inverse funds remain with their underlying index, with multiple and sign applied to the amount.

### 4.6 Changes over time

- Holdings versions, classifications and snapshots are append-only. A past snapshot retains what was known then.
- Index groups are the exception: past dates are grouped with the current rules.
- A holdings version applies from its effective time and only to minutes after it was recorded.
- Quarterly or semi-annual review dates for the S&P 500, NASDAQ-100 and KOSPI 200 are estimates. An event is confirmed only when a complete holdings version matches an official announcement.
- PEM detects constituent changes between complete versions. It does not detect pure weight changes.

## 5. Risk data and estimation

### 5.1 Returns

PEM uses simple returns in USD:

```math
r_t = \frac{P_t}{P_{t-1}} - 1
```

| Asset | USD price $P_t$ |
|---|---|
| US stock or ETF | Adjusted close |
| Korean stock or ETF | Adjusted close in KRW ÷ USD/KRW |
| Coin or stablecoin | Close in USDT × USD value of USDT |
| KRW cash | 1 ÷ USD/KRW |
| USD cash | Constant, return 0 |

The USD value of USDT is the BTC-USD index divided by the BTC-USDT close at the same time. Perpetual swaps are described in 8.4.

**Example.** A Korean share rises from ₩100,000 to ₩102,000 while USD/KRW rises from 1,400 to 1,428. Both rise by 2%, so its USD return is 0%.

**Price-return basis.** US closes are adjusted for splits and distributions that move the price by more than 5%; ordinary dividends are not included. Korean closes follow the vendor's adjustment, which includes ETF distributions but not stock dividends. Benchmarks and securities are therefore not total-return series.

### 5.2 Sampling windows

| Horizon | Returns | Price points | Annualization factor |
|---|---:|---:|---:|
| 5년 월간 (five years, monthly) | 60 | 61 | 12 |
| 2년 주간 (two years, weekly) | 104 | 105 | 52 |

Only completed months or weeks are used. All returns must be present. A shorter history yields no estimate; missing returns are not filled, and windows are not shortened.

### 5.3 Common clock

Every series is sampled at the last scheduled Korean session of each week or month:

- Korean securities: close of that session. Stocks traded on NXT close at 20:00 KST.
- US securities and all benchmark ETFs: last US session dated before it.
- USD/KRW: the Federal Reserve H.10 rate for that US date, or the previous published rate.
- Crypto: daily close at 00:00 UTC, which is 09:00 KST, on the Korean session date.

A security close may be up to seven days old if trading was halted, but it must be newer than the previous point. Benchmarks and crypto require a close for the exact day.

The prices are not simultaneous. The last US close precedes the Korean close by several hours, so news in between can fall into different periods for the two markets. Results can differ from betas based on US Friday closes.

### 5.4 Sources and updates

Security prices come from Toss, with Kiwoom as fallback for the whole series. Rates come from the Federal Reserve and crypto prices from OKX. PEM checks hourly for missing data. A new window starts for all assets together, once data are complete or after a grace period of five days (weekly) or nine days (monthly). Korean weekly estimates can wait for the H.10 release, normally on Monday.

Estimates are stored with their version, observations and revision. An earlier day is shown with the estimate available then. Estimates expire 35 days (weekly) or 75 days (monthly) after their window ends.

### 5.5 Current weights and historical returns

Portfolio estimates apply **today's** weights to **past** returns:

```math
r_{p,t} = \sum_i w_i \, r_{i,t}, \qquad w_i = \frac{\text{signed value}_i}{\mathrm{NAV}}
```

This answers how the present portfolio would have varied with constant weights. It is not the portfolio's realized performance: trades, deposits, changing weights, fees and taxes are absent. Volatility describes typical variation; it is not a maximum loss or a forecast.

## 6. Beta and regression

### 6.1 Security beta (베타)

Each asset is regressed on **one** benchmark at a time by ordinary least squares with an intercept:

```math
r_{i,t} = \alpha_i + \beta_i r_{b,t} + \varepsilon_{i,t}, \qquad
\beta_i = \frac{\sum_t (r_{b,t}-\bar r_b)(r_{i,t}-\bar r_i)}{\sum_t (r_{b,t}-\bar r_b)^2}, \qquad
\alpha_i = \bar r_i - \beta_i \bar r_b
```

Beta is the average percentage change of the asset associated with a 1% change of the benchmark. It is unitless and may be negative. The intercept is a per-period average and is not annualized; it is not a measure of skill.

```math
R_i^2 = 1 - \frac{\sum_t \hat\varepsilon_{i,t}^2}{\sum_t (r_{i,t}-\bar r_i)^2}, \qquad
\mathrm{SE}(\beta_i) = \sqrt{\frac{\sum_t \hat\varepsilon_{i,t}^2 / (n-2)}{\sum_t (r_{b,t}-\bar r_b)^2}}
```

The standard error (SE) indicates sampling uncertainty under standard OLS assumptions. It is not adjusted for autocorrelation or changing variance.

### 6.2 Beta-adjusted amount and portfolio beta

```math
\text{beta-adjusted amount} = \sum_i V_i \beta_i, \qquad
\beta_p = \frac{\sum_i V_i \beta_i}{\mathrm{NAV}} = \sum_i w_i \beta_i
```

$V_i$ is the signed market value, or signed notional for a supported contract. The beta-adjusted amount (베타 조정 금액) is in the display currency. ETF leverage is not applied, because the ETF's own returns already contain it. The denominator is full NAV, including assets without an estimate.

### 6.3 Benchmark-linked volatility and portfolio R²

```math
\sigma_{\text{linked}} = |\beta_p| \, \sigma_b, \qquad
R_p^2 = \left( \frac{|\beta_p| \, \sigma_b}{\sigma_p} \right)^2
```

$\sigma_b$ is the benchmark's annualized volatility and $\sigma_p$ the modelled portfolio volatility from section 7. Benchmark-linked volatility (지수 연동 변동성) is a percentage of NAV per year. It is the variation of the fitted part, not total volatility or a loss limit.

Portfolio $R^2$ (결정계수) follows from the portfolio's return series. It is **not** an average of security $R^2$ values, because diversification changes the residual variance. It is undefined if the modelled portfolio does not vary.

**Example.** With $\beta_p = 0.80$, $\sigma_b = 15\%$ and $\sigma_p = 16\%$, linked volatility is 12% and $R_p^2 = (12/16)^2 = 0.56$.

### 6.4 Coverage and unavailable results

- **추정 비중:** the share of supported absolute value and notional with an estimate. The accompanying "NAV의 …%" counts estimated capital only.
- **부분 (partial):** something is unsupported, unestimated, unvalued or unallocated. The missing part is not assumed to be riskless.
- **산출 불가 (unavailable):** shown with a reason such as insufficient history, missing prices or missing rate. PEM also withholds a zero that would arise only because no varying asset could be estimated.

Portfolio beta is undefined when NAV is partial or not positive.

### 6.5 Why benchmark results cannot be added

Each regression uses one benchmark and ignores the others. Benchmarks overlap: technology shares also belong to the S&P 500 and the NASDAQ-100. The same movement is therefore explained repeatedly. Betas, adjusted amounts, linked volatilities or $R^2$ values of different benchmarks must not be added, and they do not decompose portfolio risk. Risk contributions (section 7) do that.

### 6.6 Related measures

| Measure | Describes | Does not describe |
|---|---|---|
| Volatility | Size of variation | Direction or cause |
| Correlation (−1 to 1) | Strength and direction of a linear relation | Size of the reaction |
| Beta | Average size of the reaction to a benchmark | How reliably it occurs |
| $R^2$ (0 to 1) | Share of variance explained by the regression | Direction or causality |

For one asset and one benchmark, $\beta = \rho \, \sigma_i / \sigma_b$ and $R^2 = \rho^2$.

## 7. Volatility and risk contributions

### 7.1 Volatility

```math
\sigma = \sqrt{\frac{m}{n-1} \sum_{t=1}^{n} (r_t - \bar r)^2}
```

$m$ is 52 or 12. Annualization assumes that returns are uncorrelated over time, which is an approximation. For the portfolio, with covariance matrix $\Sigma$ of asset returns:

```math
\sigma_p = \sqrt{w^\top \Sigma \, w}
```

$\Sigma$ is annualized and contains the assets with estimates. PEM calculates the same number from the weighted return series without storing the matrix. The dashboard label is 모델 포트폴리오 변동성.

### 7.2 Euler decomposition

```math
\mathrm{MRC}_i = \frac{(\Sigma w)_i}{\sigma_p}, \qquad
\mathrm{RC}_i = w_i \, \mathrm{MRC}_i, \qquad
\mathrm{PRC}_i = \frac{\mathrm{RC}_i}{\sigma_p}
```

| Symbol | Label | Unit |
|---|---|---|
| $\mathrm{MRC}_i$ | Marginal risk contribution (API only) | Volatility per unit of weight |
| $\mathrm{RC}_i$ | 변동성 기여 | Percentage points of annualized volatility |
| $\mathrm{PRC}_i$ | 위험 기여율 | Percent of modelled volatility |

```math
\sum_i \mathrm{RC}_i = \sigma_p, \qquad \sum_i \mathrm{PRC}_i = 100\%
```

The sums run over **modelled assets only**. They equal 100% even if other assets have no estimate, so 100% does not mean that all risk is covered.

**Example.** Weights are 60% and 40%, volatilities 20% and 10%, and the correlation is 0.25.

| | $(\Sigma w)_i$ | RC | PRC |
|---|---:|---:|---:|
| Asset A | 0.0260 | 11.50 pp | 84.8% |
| Asset B | 0.0070 | 2.06 pp | 15.2% |
| Portfolio | | 13.56 pp | 100% |

Asset A has 60% of the capital but contributes 85% of the modelled volatility.

### 7.3 Interpretation

- A **negative contribution** means that the position offsets the rest of the portfolio over the window. It lowers volatility at the margin. A hedge has no guaranteed protection, and a large enough increase can turn it into a source of risk.
- Contributions depend on all other holdings. They are neither standalone risk nor expected loss.
- Identical instruments in different accounts are combined first. An account view uses that account's NAV, so account percentages do not add up to the portfolio's.
- The decomposition is undefined if $\sigma_p$ is zero, and unavailable if NAV is partial.
- Coverage is rounded. A displayed 100.0% can still leave a small asset out. Completeness is decided separately: no missing estimate, no unvalued item and no material unallocated difference.

### 7.4 Correlation matrix

상관계수 shows Pearson correlations of USD returns for up to twelve assets with the largest absolute contributions. It uses the same window.

## 8. Cash, stablecoins, leveraged ETFs and derivatives

### 8.1 Overview

| Holding | Capital | Exposure view | Risk estimate |
|---|---|---|---|
| USD cash | Yes | Excluded | Return 0 |
| KRW cash | Yes | Excluded | USD/KRW variation |
| Other fiat cash | Yes, with a rate or a broker-converted value | Excluded | None |
| USDT, USDC, USDG | Yes | Excluded | Deviation from one dollar |
| Coins (spot) | Yes | Market value | USD returns, with an OKX USDT market |
| Leveraged or inverse ETF | Market value | Value × multiple | The ETF's own returns |
| USDT-settled perpetual swap | Margin and profit only | Signed notional | Contract returns |

Cash is therefore absent from exposure but can contribute to risk. From a USD perspective, KRW cash varies.

### 8.2 Stablecoins

Stablecoin returns come from market prices, not from an assumed peg:

- USDT: BTC-USD index ÷ BTC-USDT.
- USDC and USDG: price in USDT × the USD value of USDT.

These deviations are small and close to measurement error, especially for USDC. A low figure only says that observed prices were stable. It does not cover issuer default, frozen redemption, exchange failure or a future loss of the peg. USDG was listed on OKX in June 2025, so its first full weekly window ends in 2027.

### 8.3 Leveraged and inverse ETFs

The exposure view applies the target multiple once. The risk view applies no multiple, because the ETF's price history already reflects leverage, daily reset, costs and tracking difference. Over longer periods, returns differ from the multiple times the index return.

### 8.4 Derivatives

Notional of a linear perpetual swap with $q$ signed contracts:

```math
N = q \times \mathrm{ctVal} \times \mathrm{ctMult} \times P_{\text{mark}}
```

If the result differs from the exchange's notional by more than 0.5%, the position is marked estimated and has no risk estimate. The USD return per unit of notional is:

```math
r_t = \left( \frac{P_t}{P_{t-1}} - 1 \right) \frac{u_t}{u_{t-1}}
```

$P$ is the mark price in USDT and $u$ the USD value of USDT. Only profit is converted, because notional is not owned capital.

- Risk weight is notional ÷ NAV. The capital weight is shown as not applicable.
- Collateral, isolated margin and unrealized profit are counted once, as USDT balances.
- **Not modelled:** funding payments, liquidation, auto-deleveraging, fees and counterparty risk.
- Coin-margined swaps, and linear swaps settled in a currency other than USDT, can have exposure but have no risk estimate. Dated futures and options are listed as unsupported, without valuation.

## 9. Overview risk summary

Both figures use the weekly horizon and the whole portfolio. They open 리스크 → 포트폴리오.

### 9.1 S&P 500 대비 변동성 (volatility relative to the S&P 500)

```math
\text{ratio} = \frac{\sigma_p}{\sigma_{\mathrm{SPY}}}
```

Both volatilities use the same window. A value of 0.91× means that modelled volatility was 91% of SPY's. It is not beta: a portfolio can be equally volatile without following the S&P 500.

### 9.2 최대 위험 기여 (largest risk contribution)

This is the asset with the largest **positive** $\mathrm{PRC}_i$, shown with its capital weight, or its notional exposure for a contract. It is not necessarily the largest holding or the most volatile asset. Hedges with negative contributions are not candidates.

### 9.3 Partial and unavailable values

부분 추정 means that some assets are outside the estimate. If a value cannot be calculated, the reason is displayed. The ratio can be unavailable while the contribution is available, for example when SPY data are missing.

## 10. Benchmark registry

Registry `bench-2026.1` contains 32 indices: 2 market, 11 sector and 19 industry benchmarks. The source of truth is [`benchmarks.toml`](../src/portfolio_monitor/risk/benchmarks.toml).

### 10.1 Rules

- **Selection.** Each benchmark is represented by one US-listed, unleveraged ETF. All 32 are applied to every eligible asset. The user selects which results to view.
- **Data.** Every proxy uses adjusted daily closes from Toss, then Kiwoom as fallback. The same priority applies to all rows below.
- **Substitution.** Regressions use the ETF, not the index. ETF fees, tracking difference, distributions and trading times affect the result. PEM does not store or redistribute official index data.
- **Alignment.** All proxies are sampled at the US date of the common clock (5.3).
- **Index changes.** "Valid from" is the date from which the ETF has followed the named index. Earlier windows have no estimate (현재 지수 기준 이력 부족). Methodology changes within the same index are not recorded.
- **Missing data.** One missing proxy close makes that benchmark unavailable. No other ETF is substituted automatically.

### 10.2 Market

| Dashboard label | Official index | Proxy | Notes |
|---|---|---|---|
| S&P 500 | S&P 500 | SPY | US large companies |
| 나스닥 100 | NASDAQ-100 | QQQ | Large non-financial companies listed on Nasdaq |

### 10.3 Sectors

The Select Sector indices divide the S&P 500 into sectors and cap large weights. They exclude smaller companies and non-US markets.

| Dashboard label | Official index | Proxy |
|---|---|---|
| 기술 | Technology Select Sector Index | XLK |
| 헬스케어 | Health Care Select Sector Index | XLV |
| 금융 | Financial Select Sector Index | XLF |
| 경기소비재 | Consumer Discretionary Select Sector Index | XLY |
| 필수소비재 | Consumer Staples Select Sector Index | XLP |
| 커뮤니케이션 서비스 | Communication Services Select Sector Index | XLC |
| 산업재 | Industrial Select Sector Index | XLI |
| 소재 | Materials Select Sector Index | XLB |
| 에너지 | Energy Select Sector Index | XLE |
| 유틸리티 | Utilities Select Sector Index | XLU |
| 부동산 | Real Estate Select Sector Index | XLRE |

### 10.4 Industries

| Dashboard label | Official index | Proxy | Valid from | Notes |
|---|---|---|---|---|
| 반도체 | PHLX Semiconductor Sector Index | SOXQ | | ETF history starts in 2021 |
| 소프트웨어 | S&P North American Expanded Technology Software Index | IGV | 2018-12-24 | |
| 제약 | S&P Pharmaceuticals Select Industry Index | XPH | | |
| 바이오테크 | Nasdaq Biotechnology Index | IBBQ | | ETF history starts in 2021 |
| 의료기기 | Dow Jones U.S. Select Medical Equipment Index | IHI | | |
| 의료서비스 | S&P Health Care Services Select Industry Index | XHS | | |
| 대형 은행 | KBW Nasdaq Bank Index | KBWB | | |
| 지역은행 | S&P Regional Banks Select Industry Index | KRE | | Used instead of the KBW regional bank index |
| 보험 | S&P Insurance Select Industry Index | KIE | | |
| 자본시장 | S&P Capital Markets Select Industry Index | KCE | | |
| 항공우주·방산 | S&P Aerospace & Defense Select Industry Index | XAR | | |
| 운송 | S&P Transportation Select Industry FMC Capped Index | IYT | 2021-07-19 | Used instead of the Dow Jones Transportation Average |
| 주택건설 | Dow Jones U.S. Select Home Construction Index | ITB | | Used instead of the PHLX Housing Sector Index |
| 소매 | S&P Retail Select Industry Index | XRT | | |
| 석유·가스 E&P | S&P Oil & Gas Exploration & Production Select Industry Index | XOP | | |
| 유전서비스 | MVIS US Listed Oil Services 25 Index | OIH | | Used instead of the PHLX Oil Service Sector Index |
| 금속·광업 | S&P Metals & Mining Select Industry Index | XME | | |
| 통신장비·통신 | S&P Telecom Select Industry Index | XTL | | |
| 리츠 | Dow Jones U.S. Select REIT Capped Index | RWR | 2024-09-20 | Monthly estimates not before September 2029 |

"Used instead of" marks a deliberate choice of a different index with a suitable ETF. The dashboard shows the index actually used.

### 10.5 Official index documentation

Index rules belong to their providers and are not reproduced here.

- S&P Dow Jones Indices: [S&P U.S. Indices, including Select Sector](https://www.spglobal.com/spdji/en/documents/methodologies/methodology-sp-us-indices.pdf), [S&P Select Industry Indices](https://www.spglobal.com/spdji/en/documents/methodologies/methodology-sp-select-industry-indices.pdf), [S&P North American Sector Indices](https://www.spglobal.com/spdji/en/documents/methodologies/methodology-sp-na-sector-index.pdf), [Dow Jones U.S. Select Sector Specialty Indices](https://www.spglobal.com/spdji/en/documents/methodologies/methodology-dj-us-select-sector-specialty.pdf), [Dow Jones Select Real Estate Securities Indices](https://www.spglobal.com/spdji/en/documents/methodologies/methodology-dj-select-real-estate-securities.pdf)
- Nasdaq: [NASDAQ-100](https://indexes.nasdaqomx.com/Index/Overview/NDX), [PHLX Semiconductor](https://indexes.nasdaqomx.com/Index/Overview/SOX), [Nasdaq Biotechnology](https://indexes.nasdaqomx.com/Index/Overview/NBI), [KBW Nasdaq Bank](https://indexes.nasdaqomx.com/Index/Overview/BKX)
- MarketVector: [MVIS US Listed Oil Services 25](https://www.marketvector.com/indices/hard-asset/mvis-us-listed-oil-services-25)

## 11. How to read data quality

| Distinction | Meaning |
|---|---|
| Collected, classified, estimated, fully covered | An asset can be collected without a classification, and classified without a risk estimate. Full coverage requires every item. |
| Exact and approximate NAV | Exact values reconcile with a provider total. Approximate values follow a confirmed rule without one. |
| Market value and exposure | Capital invested, and the market amount it follows. |
| Gross exposure and risk contribution | An amount without regard to volatility or diversification, and a share of modelled volatility. |
| Modelled risk and realized performance | Current weights on past returns, and the actual result of past holdings. |
| Volatility and maximum loss | Typical variation, and an extreme outcome that PEM does not estimate. |
| Historical stablecoin variation and depeg risk | Observed small deviations, and a rare event or counterparty failure outside the model. |
| Benchmark sensitivity and risk decomposition | Overlapping single regressions, and contributions that sum to modelled volatility. |

`pem-risk-verify --config <file>` recomputes contributions from an explicit covariance matrix using stored data. It reads the database only and prints no amounts.
