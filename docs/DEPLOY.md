# Deployment notes

Reference for the host firewall rule in `deploy/nftables/pem.nft` and for the ETF holdings formats. Never put secrets, account numbers or balances in issues, chats or logs.

## 1. Collector firewall rule

The collector may reach the network only through its local proxy, and it refuses to start without the matching nftables rule. This adds one table, `inet pem`, whose rules only match packets from the `pem` (and `pem-<broker>`) users; it does not touch other tables or services. Do not edit `/etc/nftables.conf` and do not enable or restart `nftables.service` on a host that runs other services: on many distributions that file starts with `flush ruleset` and would remove the firewall rules of everything else.

If another tool already owns a table called `inet pem`, stop and rename ours. The rule is loaded through its own unit, `pem-nftables`. It is reloaded with `systemctl reload pem-nftables`, never `restart`, which removes the table first.

The check that runs before every collector start requires an output-hook filter chain in which the accept rule for the proxy port precedes the drop rule, with no broader accept, jump, goto or return ahead of them.

## 2. Automated ETF holdings (SEC EDGAR)

Registry entries with `source = "sec_nport"` (see `src/portfolio_monitor/etf/registry.toml`) are collected from the fund's latest public N-PORT filing on SEC EDGAR. N-PORT holdings lag the reporting date (monthly or quarterly, published weeks later); they are stored as of their reporting date and drifted with prices like any other version. A version becomes effective at the first stored US session after the reporting date, or at midnight New York time after it when no stored calendar covers that day; it is only used for minutes after it was recorded. Versions stored before the origin field was added are marked `legacy` and keep their recorded lineage; new SEC and manual versions never link to them. Futures notionals are used when reported in USD with a payoff direction; other derivatives (swaps, forwards, options) enter at their reported market value as `other` until mapped. The fund raises a warning for them only when their reported USD notionals (or market values, if larger) together exceed 0.1% of its net assets, or when any of them states no usable notional; smaller ones are marked `[immaterial]` in the stored name.

## 3. ETF holdings import

For funds without an automated source, holdings enter through a normalized UTF-8 CSV with exactly this header:

```
component_key,kind,instrument,quantity,weight,market_value,notional,price,currency,fx_rate,name
```

Numbers are plain decimals (`-12.5`, no exponents, separators or percent signs); fields must not contain commas or double quotes. `kind` is `security`, `derivative`, `cash` or `other`; `instrument` is `kind:VENUE:SYMBOL` (for example `stock:US:AAPL`) or empty when unresolved; `weight` is a fraction (0.05, not 5); `price` is the as-of close in `currency`; `fx_rate` converts `currency` into the fund currency at the as-of date; `market_value` and `notional` are in the fund currency.

Without an explicit effective time, the version becomes effective at the first session after the as-of date in the newest stored market calendar that covers that day; if no stored calendar covers it the import is logged as deferred and must be repeated after the calendar has been refreshed. Failed validations are stored but never used.

## 4. Command reference

Run any command with `--help` for its options.

| Command | Purpose |
|---|---|
| `pem-etf import` | Import holdings in the format of section 3 |
| `pem-etf sec-check --ticker <ticker>` | Check the latest SEC filing of a fund without storing it |
| `pem-backup create`, `pem-backup restore` | Create an encrypted backup; restore one to a new file |
| `pem-restate` | Rebuild eligible past minutes as new revisions (dry run unless `--apply`) |

SEC requests require a contact string with an e-mail address in the environment variable `PEM_SEC_USER_AGENT`. OpenDART and data.go.kr are optional sources that stay off without a key.
