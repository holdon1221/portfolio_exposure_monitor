import os

import pytest

from portfolio_monitor.config import ConfigError, load_secrets, load_settings

ACC = "11111111-1111-4111-8111-111111111111"


def write(path, text, mode=0o600):
    path.write_text(text)
    os.chmod(path, mode)
    return path


def settings_text(accounts=""):
    return f"""
[service]
data_dir = "/tmp/pem-test"
secrets_file = "/tmp/pem-test/secrets.toml"

[scheduler]
cutoff_seconds = 50
fetch_timeout_seconds = 40
{accounts}
"""


def test_settings_load(tmp_path):
    p = write(tmp_path / "c.toml", settings_text(f"""
[[accounts]]
id = "{ACC}"
provider = "okx"
type = "main"
label = "OKX Main"
secret = "okx_main"
"""))
    s = load_settings(p)
    assert s.base_currency == "KRW"
    assert s.accounts[0].poll_seconds == 60
    assert s.db_path.name == "monitor.db"


def test_mirae_poll_defaults_to_five_minutes(tmp_path):
    p = write(tmp_path / "c.toml", settings_text(f"""
[[accounts]]
id = "{ACC}"
provider = "mirae"
type = "isa"
label = "ISA"
secret = "mirae_isa"
"""))
    assert load_settings(p).accounts[0].poll_seconds == 300


@pytest.mark.parametrize("account", [
    'id = "not-a-uuid"\nprovider = "okx"\ntype = "m"\nlabel = "x"\nsecret = "s"',
    f'id = "{ACC}"\nprovider = "binance"\ntype = "m"\nlabel = "x"\nsecret = "s"',
    f'id = "{ACC}"\nprovider = "okx"\ntype = "m"\nlabel = "x"\nsecret = "s"\npoll_seconds = 30',
    f'id = "{ACC}"\nprovider = "okx"\ntype = "m"\nlabel = "x"\nsecret = "s"\nparent = "{ACC[:-1]}0"',
    f'id = "{ACC}"\nprovider = "okx"\ntype = "m"\nlabel = "x"\nsecret = "s"\nunknown = 1',
    'id = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"\nprovider = "okx"\ntype = "m"\nlabel = "x"\nsecret = "s"',
])
def test_invalid_accounts_rejected(tmp_path, account):
    with pytest.raises(ConfigError):
        load_settings(write(tmp_path / "c.toml", settings_text("[[accounts]]\n" + account)))


def test_duplicate_account_rejected(tmp_path):
    one = f'[[accounts]]\nid = "{ACC}"\nprovider = "okx"\ntype = "m"\nlabel = "x"\nsecret = "s"\n'
    with pytest.raises(ConfigError):
        load_settings(write(tmp_path / "c.toml", settings_text(one + one)))


def test_invalid_scheduler_rejected(tmp_path):
    text = settings_text().replace("fetch_timeout_seconds = 40", "fetch_timeout_seconds = 55")
    with pytest.raises(ConfigError):
        load_settings(write(tmp_path / "c.toml", text))


def test_secrets_require_owner_only_permissions(tmp_path):
    body = '[app]\nhash_key = "' + "x" * 40 + '"\n'
    with pytest.raises(ConfigError):
        load_secrets(write(tmp_path / "s.toml", body, 0o644))
    with pytest.raises(ConfigError):
        load_secrets(write(tmp_path / "s2.toml", body, 0o640))
    assert load_secrets(write(tmp_path / "s3.toml", body))["app"]["hash_key"] == "x" * 40


def test_secrets_require_hash_key(tmp_path):
    with pytest.raises(ConfigError):
        load_secrets(write(tmp_path / "s.toml", '[app]\nhash_key = "short"\n'))


def test_secrets_fifo_is_rejected_without_blocking(tmp_path):
    fifo = tmp_path / "fifo.toml"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(ConfigError, match="regular file"):
        load_secrets(fifo)


def test_secrets_symlink_is_rejected(tmp_path):
    target = write(tmp_path / "real.toml", '[app]\nhash_key = "' + "x" * 40 + '"\n')
    link = tmp_path / "link.toml"
    link.symlink_to(target)
    with pytest.raises(ConfigError):
        load_secrets(link)


def test_parent_cycles_rejected_and_parents_first(tmp_path):
    a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    child = f'[[accounts]]\nid = "{b}"\nprovider = "okx"\ntype = "sub"\nlabel = "B"\nsecret = "b"\nparent = "{a}"\n'
    parent = f'[[accounts]]\nid = "{a}"\nprovider = "okx"\ntype = "main"\nlabel = "A"\nsecret = "a"\n'
    s = load_settings(write(tmp_path / "c.toml", settings_text(child + parent)))
    assert [x.id for x in s.accounts] == [a, b]
    cyclic = parent.replace('secret = "a"\n', f'secret = "a"\nparent = "{b}"\n')
    with pytest.raises(ConfigError):
        load_settings(write(tmp_path / "d.toml", settings_text(child + cyclic)))


def test_import_env_writes_private_secrets_without_printing_values(tmp_path, capsys):
    import stat as st

    from portfolio_monitor.config import load_secrets, read_private_toml, secrets_main
    env = tmp_path / "source.env"
    env.write_text("# synthetic\nOKX_BTC_API_KEY=synthetic-key-1\nOKX_BTC_SECRET_KEY='synthetic-secret-1'\n"
                   "OKX_BTC_PASSPHRASE=\"pass phrase\"\nexport TOSS_CLIENT_ID=synthetic-client\n"
                   "TOSS_CLIENT_SECRET=synthetic-client-secret\n")
    target = tmp_path / "private" / "secrets.toml"
    assert secrets_main(["import-env", "--env", str(env), "--secrets", str(target)]) == 0
    out = capsys.readouterr().out
    assert "synthetic" not in out and "pass phrase" not in out
    assert out.splitlines() == ["[okx_btc] api_key, passphrase, secret_key", "[toss] client_id, client_secret"]
    assert st.S_IMODE(target.stat().st_mode) == 0o600 and st.S_IMODE(target.parent.stat().st_mode) == 0o700
    data = load_secrets(target)
    assert data["okx_btc"] == {"api_key": "synthetic-key-1", "secret_key": "synthetic-secret-1",
                               "passphrase": "pass phrase"}
    assert data["toss"]["client_id"] == "synthetic-client" and len(data["app"]["hash_key"]) >= 32
    hash_key = data["app"]["hash_key"]
    env.write_text("OKX_ETH_API_KEY=synthetic-key-2\n")
    assert secrets_main(["import-env", "--env", str(env), "--secrets", str(target)]) == 0
    data = read_private_toml(target)
    assert data["app"]["hash_key"] == hash_key and data["okx_btc"]["api_key"] == "synthetic-key-1"
    assert data["okx_eth"] == {"api_key": "synthetic-key-2"}


@pytest.mark.parametrize("line", ["OKX_BTC_TOKEN=v4lue9", "APP_API_KEY=v4lue9", "lower_api_key=v4lue9", "NOEQUALS",
                                  "OKX_API_KEY="])
def test_import_env_rejects_unmappable_lines(tmp_path, capsys, line):
    from portfolio_monitor.config import secrets_main
    env = tmp_path / "e.env"
    env.write_text(line + "\n")
    assert secrets_main(["import-env", "--env", str(env), "--secrets", str(tmp_path / "s" / "secrets.toml")]) == 2
    assert "v4lue9" not in capsys.readouterr().err
    assert not (tmp_path / "s" / "secrets.toml").exists()


def test_import_env_requires_private_directory(tmp_path):
    import os

    from portfolio_monitor.config import ConfigError, import_env
    env = tmp_path / "e.env"
    env.write_text("TOSS_CLIENT_ID=synthetic\n")
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o755)
    with pytest.raises(ConfigError):
        import_env(env, shared / "secrets.toml")


def test_import_env_handles_unicode_duplicates_types_and_links(tmp_path, capsys):
    import os

    from portfolio_monitor.config import ConfigError, import_env, read_private_toml, secrets_main
    private = tmp_path / "p"
    env = tmp_path / "e.env"
    env.write_text("TOSS_CLIENT_SECRET=sec\U0001F511ret\\\"x\n", encoding="utf-8")
    import_env(env, private / "secrets.toml")
    assert read_private_toml(private / "secrets.toml")["toss"]["client_secret"] == "sec\U0001F511ret\\\"x"
    env.write_text("TOSS_CLIENT_ID=first-v4l\nTOSS_CLIENT_ID=second-v4l\n")
    with pytest.raises(ConfigError, match="lines 1 and 2"):
        import_env(env, private / "secrets.toml")
    (private / "secrets.toml").write_text('[app]\nhash_key = "' + "h" * 40 + '"\nretries = 3\n[feature]\non = true\n')
    os.chmod(private / "secrets.toml", 0o600)
    env.write_text("TOSS_CLIENT_ID=synthetic\n")
    import_env(env, private / "secrets.toml")
    data = read_private_toml(private / "secrets.toml")
    assert data["feature"] == {"on": True} and data["app"]["retries"] == 3
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(ConfigError, match="symbolic"):
        import_env(env, tmp_path / "link" / "secrets.toml")
    env.write_bytes(b"TOSS_CLIENT_ID=\xff\xfe-byte\n")
    assert secrets_main(["import-env", "--env", str(env), "--secrets", str(private / "secrets.toml")]) == 2
    err = capsys.readouterr().err
    assert "valid UTF-8" in err and "xff" not in err and "byte" not in err
    assert not [p for p in private.iterdir() if p.name.startswith(".")]


def test_import_env_preserves_floats_and_rejects_hidden_controls(tmp_path, capsys):
    import os

    from portfolio_monitor.config import ConfigError, import_env, read_private_toml, secrets_main
    private = tmp_path / "p"
    private.mkdir(mode=0o700)
    (private / "secrets.toml").write_text('[app]\nhash_key = "' + "h" * 40 + '"\nratio = 1.5\nlist = [1, 2]\n')
    os.chmod(private / "secrets.toml", 0o600)
    env = tmp_path / "e.env"
    env.write_text("TOSS_CLIENT_ID=synthetic\n")
    import_env(env, private / "secrets.toml")
    data = read_private_toml(private / "secrets.toml")
    assert data["app"]["ratio"] == 1.5 and data["app"]["list"] == [1, 2]
    env.write_text("TOSS_CLIENT_ID=abc\x0b# hidden-v4l\n")
    with pytest.raises(ConfigError, match="control characters"):
        import_env(env, private / "secrets.toml")
    (private / "secrets.toml").write_bytes(b'[app]\nhash_key = "\xff\xfe-v4l"\n')
    os.chmod(private / "secrets.toml", 0o600)
    env.write_text("TOSS_CLIENT_ID=synthetic\n")
    assert secrets_main(["import-env", "--env", str(env), "--secrets", str(private / "secrets.toml")]) == 2
    err = capsys.readouterr().err
    assert "not valid UTF-8" in err and "v4l" not in err and "xff" not in err


def test_import_env_rejects_dot_components_keeps_nan_and_vertical_tab(tmp_path):
    import math
    import os

    from portfolio_monitor.config import ConfigError, import_env, read_private_toml
    env = tmp_path / "e.env"
    env.write_text("TOSS_CLIENT_ID=synthetic\n")
    (tmp_path / "a").mkdir(mode=0o700)
    with pytest.raises(ConfigError):
        import_env(env, tmp_path / "a" / ".." / "b" / "secrets.toml")
    private = tmp_path / "p"
    private.mkdir(mode=0o700)
    (private / "secrets.toml").write_text('[app]\nhash_key = "' + "h" * 40 + '"\nratio = nan\n')
    os.chmod(private / "secrets.toml", 0o600)
    import_env(env, private / "secrets.toml")
    assert math.isnan(read_private_toml(private / "secrets.toml")["app"]["ratio"])
    env.write_text("TOSS_CLIENT_ID=abc\x0b\n")
    with pytest.raises(ConfigError, match="control characters"):
        import_env(env, private / "secrets.toml")


def test_currency_settings_default_and_validation(tmp_path):
    from portfolio_monitor.config import load_settings
    base = f'[service]\ndata_dir = "{tmp_path}"\nsecrets_file = "{tmp_path / "s.toml"}"\n'
    f = tmp_path / "c.toml"
    f.write_text(base)
    assert "NZD" in load_settings(f).fiat_currencies and load_settings(f).currency_aliases == {}
    f.write_text(base + '[currencies]\nfiat = ["KRW", "USD", "CNY"]\naliases = { CNH = "CNY" }\n')
    assert load_settings(f).currency_aliases == {"CNH": "CNY"}
    for bad in ('[currencies]\nfiat = ["usd"]\n', '[currencies]\nfiat = ["USD"]\naliases = { CNH = "CNY" }\n',
                '[currencies]\nfiat = ["USD"]\naliases = { usdt = "USD" }\n'):
        f.write_text(base + bad)
        with pytest.raises(ConfigError):
            load_settings(f)
    from portfolio_monitor.models import CURRENCIES
    f.write_text(base + '[currencies]\nfiat = ["KRW", "USD", "CNY"]\naliases = { CNH = "CNY" }\n')
    load_settings(f)
    assert CURRENCIES["fiat"] == {"KRW", "USD", "CNY"} and CURRENCIES["aliases"] == {"CNH": "CNY"}
    f.write_text(base)
    load_settings(f)
    assert "NZD" in CURRENCIES["fiat"] and CURRENCIES["aliases"] == {}
