from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from pathlib import Path

from portfolio_monitor.adapters import build_adapter, check_distinct_credentials
from portfolio_monitor.adapters.common import guarded_fetch
from portfolio_monitor.config import ConfigError, load_secrets, load_settings
from portfolio_monitor.models import AccountFetch, dumps, iso


def summarize(fetch: AccountFetch, show_values: bool) -> dict:
    out = {
        "account_id": fetch.account_id,
        "status": fetch.status.value,
        "error_code": fetch.error_code,
        "requested_at": iso(fetch.requested_at),
        "observed_at": iso(fetch.observed_at) if fetch.observed_at else None,
        "nav_quality": fetch.nav_quality.value,
        "cash_quality": fetch.cash_quality.value,
        "cash_currencies": sorted(fetch.cash),
        "position_count": len(fetch.positions),
        "positions_by_kind": dict(Counter(p.instrument.kind for p in fetch.positions)),
        "unsettled_reported": fetch.unsettled is not None,
        "equity_reported_currencies": sorted(fetch.equity_reported or {}),
        "nav_rule": fetch.detail.get("nav_rule"),
    }
    if show_values:
        out["cash"] = fetch.cash
        out["equity_reported"] = fetch.equity_reported
        out["liabilities"] = fetch.liabilities
        out["unsettled"] = fetch.unsettled
        out["positions"] = [
            {"key": p.position_key, "instrument": p.instrument.symbol, "kind": p.instrument.kind,
             "quantity": p.quantity, "price": p.price, "market_value": p.market_value, "notional": p.notional}
            for p in fetch.positions
        ]
        out["detail"] = fetch.detail
    return out


def select_accounts(accounts, account_ids: list[str]) -> list:
    if account_ids:
        return [a for a in accounts if a.id in account_ids]
    return [a for a in accounts if a.enabled]


async def probe(config: Path, account_ids: list[str], show_values: bool) -> int:
    settings = load_settings(config)
    secrets = load_secrets(settings.secrets_file)
    accounts = select_accounts(settings.accounts, account_ids)
    if not accounts:
        print("no matching accounts", file=sys.stderr)
        return 2
    check_distinct_credentials(accounts, secrets)
    failures = 0
    for account in accounts:
        adapter = build_adapter(account, secrets)
        try:
            fetch = await guarded_fetch(account.id, settings.scheduler.fetch_timeout_seconds, adapter.fetch)
        finally:
            await adapter.aclose()
        failures += fetch.status.value != "ok"
        print(dumps({"label": account.label, "provider": account.provider, **summarize(fetch, show_values)}))
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pem-probe", description="Run one read-only fetch per account (Gate 0).")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--account", action="append", default=[], help="account UUID; repeatable; default all")
    parser.add_argument("--show-values", action="store_true",
                        help="print balances and positions to this terminal only; never paste them elsewhere")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(probe(args.config, args.account, args.show_values))
    except (ConfigError, KeyError, NotImplementedError, OSError) as exc:
        print(f"probe error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
