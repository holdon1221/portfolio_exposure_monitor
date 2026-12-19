from portfolio_monitor.config import AccountConfig, ConfigError

def _identity(account: AccountConfig, section: dict) -> tuple | None:
    if account.provider == "okx":
        key = section.get("api_key")
        if not key:
            raise ConfigError(f"missing api_key for {account.label}")
        return (key,)
    if account.provider == "toss":
        client = section.get("client_id")
        if not client:
            raise ConfigError(f"missing client_id for {account.label}")
        seq = section.get("account_seq")
        try:
            return (client, None if seq is None else int(seq))
        except (TypeError, ValueError):
            raise ConfigError(f"account_seq must be an integer for {account.label}") from None
    return None


def check_distinct_credentials(accounts: list[AccountConfig] | tuple[AccountConfig, ...], secrets: dict) -> None:
    seen: dict[tuple, AccountConfig] = {}
    per_client: dict[tuple, list[tuple]] = {}
    for account in accounts:
        if not account.enabled:
            continue
        identity = _identity(account, secrets.get(account.secret) or {})
        if identity is None:
            continue
        owner = seen.setdefault((account.provider, identity), account)
        if owner.id != account.id:
            raise ConfigError(f"{account.label} and {owner.label} use the same {account.provider} credentials")
        per_client.setdefault((account.provider, identity[0]), []).append(identity)
    for (provider, _), identities in per_client.items():
        if provider == "toss" and len(identities) > 1 and any(i[1] is None for i in identities):
            raise ConfigError("Toss accounts sharing a client need an explicit account_seq each")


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
