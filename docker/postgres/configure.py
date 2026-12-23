"""由 patroni.yml 範本 + 環境變數 + Docker secrets 產生 Patroni 設定（stdout）。機密只寫進容器內 0600 的檔案。"""
import os
import sys

import yaml


def secret(name):
    with open(f"/run/secrets/{name}", encoding="utf-8") as f:
        value = f.read().rstrip("\r\n")
    if not value:
        sys.exit(f"configure.py: secret {name} 是空的，請先執行 docker/generate_secrets.sh")
    return value


env = os.environ
host = env["NODE_HOST"]
pg_port, api_port = env.get("PG_PORT", "5432"), env.get("PATRONI_API_PORT", "8008")
listen = env.get("LISTEN_HOST", "0.0.0.0")

with open("/etc/patroni/patroni.yml", encoding="utf-8") as f:
    cfg = yaml.safe_load(f)
cfg["name"] = env["NODE_NAME"]
cfg["restapi"].update(
    listen=f"{listen}:{api_port}", connect_address=f"{host}:{api_port}",
    authentication={"username": "patroni", "password": secret("patroni_api_password")})
cfg["etcd3"] = {"hosts": env["ETCD_HOSTS"]}
cfg["postgresql"].update(
    listen=f"{listen}{'' if listen == '0.0.0.0' else ',127.0.0.1'}:{pg_port}", connect_address=f"{host}:{pg_port}",
    authentication={
        "superuser": {"username": "postgres", "password": secret("postgres_password")},
        "replication": {"username": "replicator", "password": secret("replication_password")},
    })
if env.get("RESTORE_TARGET"):
    # 災難復原：叢集還不存在時，從備份建立而不是 initdb（README「災難復原」）
    cfg["bootstrap"]["method"] = "pgbackrest"
    cfg["bootstrap"]["pgbackrest"] = {"command": "python3 /etc/patroni/restore.py bootstrap",
                                      "keep_existing_recovery_conf": True}
yaml.safe_dump(cfg, sys.stdout, sort_keys=False, allow_unicode=True)
