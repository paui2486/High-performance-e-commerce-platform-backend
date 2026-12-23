"""產生 pgBackRest 設定（stdout）：備份庫位置、加密、保留天數。含密碼，只寫進容器內 0600 的檔案。

repo1 = 本機 volume（BACKUP_LOCAL=false 時不使用），另有設定 BACKUP_S3_BUCKET 時再加一個 S3 備份庫。
WAL 會同時送到所有備份庫，備份則由 backup.py 逐一執行。
"""
import os
import sys


def secret(name):
    try:
        with open(f"/run/secrets/{name}", encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


def build(env, secret):
    key = secret("backup_encryption_key")
    if not key:
        sys.exit("backup_config.py: secret backup_encryption_key 是空的，請先執行 docker/generate_secrets.sh")
    repos = []
    if env.get("BACKUP_LOCAL", "true").lower() == "true":
        repos.append({"path": "/var/lib/pgbackrest"})
    if env.get("BACKUP_S3_BUCKET"):
        s3_key, s3_secret = secret("backup_s3_key"), secret("backup_s3_key_secret")
        if not (s3_key and s3_secret):
            sys.exit("backup_config.py: 設定了 BACKUP_S3_BUCKET，但 secret backup_s3_key / backup_s3_key_secret 是空的")
        region = env.get("BACKUP_S3_REGION") or "us-east-1"
        repos.append({
            "type": "s3", "path": env.get("BACKUP_S3_PATH") or "/ecommerce", "s3-bucket": env["BACKUP_S3_BUCKET"],
            "s3-region": region, "s3-endpoint": env.get("BACKUP_S3_ENDPOINT") or f"s3.{region}.amazonaws.com",
            "s3-key": s3_key, "s3-key-secret": s3_secret, "s3-uri-style": env.get("BACKUP_S3_URI_STYLE") or "host",
            "storage-verify-tls": env.get("BACKUP_S3_VERIFY_TLS") or "y",
        })
    if not repos:
        sys.exit("backup_config.py: 沒有任何備份庫（BACKUP_LOCAL=false 時必須設定 BACKUP_S3_BUCKET）")

    lines = ["[global]"]
    for n, repo in enumerate(repos, 1):
        repo |= {"cipher-type": "aes-256-cbc", "cipher-pass": key, "bundle": "y", "block": "y",
                 # 以天數保留：以份數保留時，手動多跑幾次備份就會刪掉還需要的舊備份
                 "retention-full-type": "time", "retention-full": env.get("BACKUP_RETENTION_DAYS") or "14"}
        lines += [f"repo{n}-{k}={v}" for k, v in repo.items()]
    lines += [
        "compress-type=zst", "process-max=2", "start-fast=y",
        # 備份庫長時間無法寫入時，累積超過 5 GB 就放棄這些 WAL，避免塞滿主庫磁碟而停止服務。
        # 放棄後要等下一次備份才能再還原到之後的時間點；在那之前 WalArchiveStalled 早已告警
        "archive-push-queue-max=5GiB",
        # async：某個備份庫故障時，其他備份庫仍持續收到之後的 WAL（同步模式會卡在送不出去的那一段）
        "archive-async=y", "spool-path=/tmp/pgbackrest/spool",
        # 每段 WAL 同時寫到所有備份庫；S3 沒有回應時（預設等 60 秒）會拖慢本機備份庫
        "io-timeout=10",
        "lock-path=/tmp/pgbackrest", "log-level-file=off", "log-level-console=warn", "log-timestamp=n",
        "", "[ecommerce]", "pg1-path=/var/lib/postgresql/data", "pg1-socket-path=/var/run/postgresql",
        f"pg1-port={env.get('PG_PORT') or '5432'}", "pg1-user=postgres", "",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    sys.stdout.write(build(os.environ, secret))
