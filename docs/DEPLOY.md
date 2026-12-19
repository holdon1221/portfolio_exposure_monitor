# Deployment notes

Reference for the host firewall rule and the ETF holdings formats. Never put secrets, account numbers or balances in issues, chats or logs.

## Collector firewall rule

The collector may reach the network only through its local proxy.

## Automated ETF holdings (SEC EDGAR)

Registry entries with `source = "sec_nport"` (see `src/portfolio_monitor/etf/registry.toml`) are collected from the fund's latest public N-PORT filing on SEC EDGAR.

N-PORT holdings lag the reporting date (monthly or quarterly, published weeks later); they are stored as of their reporting date and drifted with prices like any other version. A version becomes effective at the first stored US session after the reporting date, or at midnight New York time after it when no stored calendar covers that day; it is only used for minutes after it was recorded. Versions stored before this release are marked `legacy` and keep their recorded lineage; new SEC and manual versions never link to them. Futures notionals are used when reported in USD with a payoff direction; other derivatives (swaps, forwards, options) enter at their reported market value as `other` until mapped. Issuer websites are not used: BlackRock's and Invesco's terms prohibit automated access, and KRX's terms forbid automated collection from its data portal.

## ETF holdings import

For funds without an automated source, holdings enter through a normalized UTF-8 CSV with exactly this header:

```
component_key,kind,instrument,quantity,weight,market_value,notional,price,currency,fx_rate,name
```

Numbers are plain decimals (`-12.5`, no exponents, separators or percent signs); fields must not contain commas or double quotes. `kind` is `security`, `derivative`, `cash` or `other`; `instrument` is `kind:VENUE:SYMBOL` (for example `stock:US:AAPL`) or empty when unresolved; `weight` is a fraction (0.05, not 5); `price` is the as-of close in `currency`; `fx_rate` converts `currency` into the fund currency at the as-of date; `market_value` and `notional` are in the fund currency.
