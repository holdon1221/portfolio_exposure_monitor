from portfolio_monitor.config import AccountConfig, ConfigError

def _identity(account: AccountConfig, section: dict) -> tuple | None:
    if account.provider == "okx":
        key = section.get("api_key")
        if not key:
            raise ConfigError(f"missing api_key for {account.label}")
        return (key,)
    if account.provider == "kiwoom":
        key = section.get("app_key")
        if not key or not section.get("secret_key"):
            raise ConfigError(f"missing app_key or secret_key for {account.label}")
        return (key,)
    if account.provider in ("shinhan", "mirae"):
        number = "".join(c for c in str(section.get("account_number", "")) if c.isdigit())
        if not section.get("socket") or len(number) < 6:
            raise ConfigError(f"missing socket or account_number for {account.label}")
        return (section["socket"], number)
    if account.provider == "toss":
        client = section.get("client_id")
        if not client or not section.get("client_secret"):
            raise ConfigError(f"missing client_id or client_secret for {account.label}")
        seq = section.get("account_seq")
        try:
            return (client, None if seq is None else int(seq))
        except (TypeError, ValueError):
            raise ConfigError(f"account_seq must be an integer for {account.label}") from None
    return None


def check_distinct_credentials(accounts: list[AccountConfig] | tuple[AccountConfig, ...], secrets: dict) -> None:
    seen: dict[tuple, AccountConfig] = {}
    per_client: dict[tuple, list[tuple]] = {}
    client_secrets: dict[str, str] = {}
    for account in accounts:
        section = secrets.get(account.secret) or {}
        identity = _identity(account, section)
        if account.provider == "toss" and client_secrets.setdefault(identity[0], section["client_secret"]) \
                != section["client_secret"]:
            raise ConfigError(f"conflicting client_secret for Toss client used by {account.label}")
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
    if account.provider == "kiwoom":
        from portfolio_monitor.adapters.kiwoom import KiwoomAdapter

        return KiwoomAdapter(account.id, creds, transport=transport, nav_confirmed=account.nav_confirmed)
    if account.provider == "toss":
        from portfolio_monitor.adapters.toss import TossAdapter

        return TossAdapter(account.id, creds, transport=transport, nav_confirmed=account.nav_confirmed)
    if account.provider in ("shinhan", "mirae"):
        from portfolio_monitor.adapters.scraped import ScrapedAdapter

        return ScrapedAdapter(account.id, account.provider, creds, nav_confirmed=account.nav_confirmed,
                              account_type=account.type)
    raise NotImplementedError(f"provider {account.provider} is not implemented yet")
