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
