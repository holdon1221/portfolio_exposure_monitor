# Deployment notes

Reference for the host firewall rule and the ETF holdings formats. Never put secrets, account numbers or balances in issues, chats or logs.

## Collector firewall rule

The collector may reach the network only through its local proxy.

## ETF holdings import

Until automated issuer sources are approved, holdings enter through a normalized UTF-8 CSV with exactly this header:

```
component_key,kind,instrument,quantity,weight,market_value,notional,price,currency,fx_rate,name
```

Numbers are plain decimals (`-12.5`, no exponents, separators or percent signs); fields must not contain commas or double quotes. `kind` is `security`, `derivative`, `cash` or `other`; `instrument` is `kind:VENUE:SYMBOL` (for example `stock:US:AAPL`) or empty when unresolved; `weight` is a fraction (0.05, not 5); `price` is the as-of close in `currency`; `fx_rate` converts `currency` into the fund currency at the as-of date; `market_value` and `notional` are in the fund currency.
