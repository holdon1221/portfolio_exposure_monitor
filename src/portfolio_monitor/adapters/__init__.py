from portfolio_monitor.config import AccountConfig, ConfigError

DISTINCT_KEY_FIELDS = {"okx": ("api_key",), "toss": ("client_id", "account_seq")}


def check_distinct_credentials(accounts: list[AccountConfig] | tuple[AccountConfig, ...], secrets: dict) -> None:
    seen: dict[tuple, AccountConfig] = {}
    for account in accounts:
        fields = DISTINCT_KEY_FIELDS.get(account.provider)
        if fields is None or not account.enabled:
            continue
        section = secrets.get(account.secret) or {}
        if not section.get(fields[0]):
            raise ConfigError(f"missing {fields[0]} for {account.label}")
        value = tuple(str(section.get(f)) for f in fields)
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
    if account.provider == "toss":
        from portfolio_monitor.adapters.toss import TossAdapter

        return TossAdapter(account.id, creds, transport=transport, nav_confirmed=account.nav_confirmed)
    raise NotImplementedError(f"provider {account.provider} is not implemented yet")
