"""機密設定以 <名稱>_FILE 從檔案讀取（Docker secrets）。"""
import pytest
from pydantic import ValidationError

from app.config import SECRET_FIELDS, Settings


@pytest.fixture
def env(monkeypatch, tmp_path):
    for name in SECRET_FIELDS:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(f"{name}_FILE", raising=False)
    # 必填欄位先給值，各測試再覆蓋要測的那一個
    monkeypatch.setenv("SECRET_KEY", "s")
    monkeypatch.setenv("JWT_SECRET_KEY", "j")
    monkeypatch.setenv("DATABASE_WRITE_PASSWORD", "w")
    monkeypatch.setenv("DATABASE_READ_PASSWORD", "r")

    def secret(name, content):
        path = tmp_path / name.lower()
        path.write_text(content)
        monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv(f"{name}_FILE", str(path))
        return path

    return secret


def test_reads_value_from_file_and_strips_only_trailing_newline(env):
    env("DATABASE_WRITE_PASSWORD", "p a ss\n")
    env("JWT_SECRET_KEY", "jwt-key\r\n")
    s = Settings(_env_file=None)
    assert s.DATABASE_WRITE_PASSWORD == "p a ss"
    assert s.JWT_SECRET_KEY == "jwt-key"
    assert ":p a ss@" in s.DATABASE_WRITE_URI   # 組連線字串時用的是檔案內容


def test_redis_username_and_password_file(env, monkeypatch):
    env("REDIS_PASSWORD", "redis-pw\n")
    monkeypatch.setenv("REDIS_USERNAME", "app")
    s = Settings(_env_file=None)
    assert (s.REDIS_USERNAME, s.REDIS_PASSWORD) == ("app", "redis-pw")
    assert s.REDIS_CACHE_PASSWORD is None   # 未設定時 database.py 沿用 REDIS_PASSWORD


def test_missing_file_fails_fast_with_field_name(env, monkeypatch, tmp_path):
    monkeypatch.delenv("SECRET_KEY")
    monkeypatch.setenv("SECRET_KEY_FILE", str(tmp_path / "nope"))
    with pytest.raises(ValidationError, match="SECRET_KEY_FILE=.*無法讀取"):
        Settings(_env_file=None)


def test_empty_file_is_rejected(env):
    env("REDIS_PASSWORD", "\n")
    with pytest.raises(ValidationError, match="REDIS_PASSWORD_FILE=.*空檔案"):
        Settings(_env_file=None)


def test_value_and_file_together_is_an_error(env, monkeypatch):
    path = env("SECRET_KEY", "from-file")
    monkeypatch.setenv("SECRET_KEY", "from-env")
    with pytest.raises(ValidationError, match="只能擇一"):
        Settings(_env_file=None)


def test_plain_env_vars_still_work_without_files(env):
    s = Settings(_env_file=None)
    assert (s.SECRET_KEY, s.DATABASE_READ_PASSWORD) == ("s", "r")
