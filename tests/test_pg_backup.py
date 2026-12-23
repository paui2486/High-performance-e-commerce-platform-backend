"""備份排程、備份庫設定與還原的選擇邏輯（docker/postgres/，不需要 PostgreSQL 或 pgBackRest）。"""
import importlib
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "docker" / "postgres"))
backup = importlib.import_module("backup")
backup_config = importlib.import_module("backup_config")
restore = importlib.import_module("restore")

NOW = datetime(2026, 12, 23, 19, 5, tzinfo=timezone.utc)      # 剛過每日備份時間 19:00


def b(kind, age_hours, timeline=1):
    t = (NOW - timedelta(hours=age_hours)).timestamp()
    return {"type": kind, "timestamp": {"start": t, "stop": t + 60}, "archive": {"stop": f"{timeline:08X}0000000000000001"}}


@pytest.mark.parametrize("backups,timeline,expected", [
    ([], 1, "full"),
    ([b("diff", 1)], 1, "full"),                          # 只有 diff（full 已不在）
    ([b("full", 24)], 1, "diff"),
    ([b("full", 24 * 7)], 1, "full"),
    ([b("full", 24 * 7 - 1), b("diff", 24)], 1, "full"),  # 上次 full 晚了一小時開始，不再多等一天
    ([b("full", 24 * 3), b("diff", 24)], 1, "diff"),
    ([b("full", 24), b("diff", 0.05)], 1, None),          # 今天已做過
    ([b("full", 72)], 1, "diff"),                         # 停機錯過幾天：補做
    ([b("full", 0.05, timeline=1)], 2, "incr"),           # 主庫剛切換
    ([b("full", 0.05, timeline=0x0A)], 0x0A, None),       # timeline 是十六進位
])
def test_next_backup(backups, timeline, expected):
    assert backup.next_backup(NOW, backups, timeline, hour=19, full_days=7) == expected


def test_no_backup_before_the_daily_slot():
    before = NOW.replace(hour=18)
    assert backup.next_backup(before, [b("full", 20)], 1, hour=19, full_days=7) is None


def test_pending_wal(tmp_path):
    assert backup.pending_wal(str(tmp_path)) == (0, 0)
    (tmp_path / "000000010000000000000001.done").touch()
    (tmp_path / "000000010000000000000002.ready").touch()
    count, age = backup.pending_wal(str(tmp_path))
    assert count == 1 and 0 <= age < 60


SECRETS = {"backup_encryption_key": "KEY", "backup_s3_key": "ID", "backup_s3_key_secret": "SECRET"}


def config(env, secrets=SECRETS):
    text = backup_config.build(env, lambda name: secrets.get(name, ""))
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def test_local_only_by_default():
    c = config({})
    assert c["repo1-path"] == "/var/lib/pgbackrest" and not any(k.startswith("repo2") for k in c)
    assert c["repo1-cipher-type"] == "aes-256-cbc" and c["repo1-cipher-pass"] == "KEY"
    # 以天數保留：以份數保留時，手動多跑幾次備份就會刪掉還需要的舊備份
    assert c["repo1-retention-full-type"] == "time" and c["repo1-retention-full"] == "14"


def test_s3_is_added_next_to_the_local_repo_or_replaces_it():
    c = config({"BACKUP_S3_BUCKET": "bk", "BACKUP_S3_REGION": "ap-northeast-1"})
    assert c["repo2-type"] == "s3" and c["repo2-s3-endpoint"] == "s3.ap-northeast-1.amazonaws.com"
    assert c["repo2-cipher-pass"] == "KEY" and c["repo2-storage-verify-tls"] == "y"
    c = config({"BACKUP_S3_BUCKET": "bk", "BACKUP_LOCAL": "false"})
    assert c["repo1-type"] == "s3" and not any(k.startswith("repo2") for k in c)


@pytest.mark.parametrize("env,secrets", [
    ({}, {}),                                                             # 沒有加密金鑰
    ({"BACKUP_LOCAL": "false"}, SECRETS),                                 # 沒有任何備份庫
    ({"BACKUP_S3_BUCKET": "bk"}, {"backup_encryption_key": "KEY"}),       # S3 沒有金鑰
])
def test_misconfiguration_refuses_to_start(env, secrets):
    with pytest.raises(SystemExit):
        config(env, secrets)


@pytest.mark.parametrize("target", ["yesterday", "2026-12-23 14:30:00"])
def test_restore_target_must_be_a_time_with_timezone(target):
    with pytest.raises(SystemExit):
        restore.target_options(target)


def test_restore_target_options():
    assert restore.target_options("latest") == []
    assert "--target=2026-12-23 14:30:00+08:00" in restore.target_options("2026-12-23 14:30:00+08")


def test_choose_repo(monkeypatch):
    repos = {1: [], 2: [b("full", 48), b("diff", 24)]}
    monkeypatch.setattr(restore, "repo_numbers", lambda: sorted(repos))
    monkeypatch.setattr(restore, "info", lambda r: (repos[r], True))
    assert restore.choose_repo("latest") == 2                             # 本機備份庫是空的
    repos[1] = [b("full", 24)]
    assert restore.choose_repo("latest") == 1                             # 一樣新：用本機的
    assert restore.choose_repo((NOW - timedelta(hours=30)).isoformat()) == 2
    with pytest.raises(SystemExit) as e:
        restore.choose_repo((NOW - timedelta(days=30)).isoformat())
    assert "最早只能還原到" in str(e.value)
