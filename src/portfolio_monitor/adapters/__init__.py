from portfolio_monitor.config import AccountConfig, ConfigError

DISTINCT_KEY_FIELD = {"okx": "api_key"}


def check_distinct_credentials(accounts: list[AccountConfig] | tuple[AccountConfig, ...], secrets: dict) -> None:
    seen: dict[tuple[str, str], AccountConfig] = {}
    for account in accounts:
        field = DISTINCT_KEY_FIELD.get(account.provider)
        if field is None or not account.enabled:
            continue
        value = (secrets.get(account.secret) or {}).get(field)
        if not value:
            raise ConfigError(f"missing {field} for {account.label}")
        owner = seen.setdefault((account.provider, value), account)
        if owner.id != account.id:
            raise ConfigError(f"{account.label} and {owner.label} use the same {account.provider} credentials")


def build_adapter(account: AccountConfig, secrets: dict, transport=None):
    creds = secrets.get(account.secret)
    if not isinstance(creds, dict):
        raise KeyError(f"missing secrets section [{account.secret}] for {account.label}")
    if account.provider == "okx":
        from portfolio_monitor.adapters.okx import OkxAdapter

        return OkxAdapter(account.id, creds, transport=transport, nav_confirmed=account.nav_confirmed)
    raise NotImplementedError(f"provider {account.provider} is not implemented yet")
