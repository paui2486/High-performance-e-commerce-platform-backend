"""還原：定期演練、救回誤刪的資料、災難復原。

  python3 /etc/patroni/restore.py serve             每 RESTORE_DRILL_INTERVAL_DAYS 天自動演練 + metrics
  python3 /etc/patroni/restore.py drill             立即演練一次
  python3 /etc/patroni/restore.py at <時間>          還原到某個時間點，留著一個獨立的資料庫供查詢 / pg_dump
                                                    時間要帶時區，例：'2026-12-23 14:30:00+08'；latest = 最新
  python3 /etc/patroni/restore.py stop              停止並刪除上一項的資料庫
  （bootstrap：叢集全毀時由 Patroni 呼叫，見 README「災難復原」）

演練與 at 都在 pg_restore_drill 容器內，使用自己的資料目錄，不連線也不影響正式的資料庫。
"""
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime

from backup import Metrics, PGDATA, info, log, log_error, pgbackrest, repo_numbers

BIN = "/usr/lib/postgresql/15/bin"
WORK = "/var/lib/restore-drill"
STATE = f"{WORK}/state.json"
SOCKET = "/tmp"
AT_PORT, DRILL_PORT = 5432, 5433

# 還原後必須成立的條件；任一查詢回傳非 0 即為失敗
CHECKS = {
    "沒有 migration 版本": "select count(*) = 0 from alembic_version",
    "沒有任何使用者": "select not exists (select 1 from users)",
    "庫存為負": "select count(*) from products where stock_quantity < 0",
    "訂單沒有明細": "select count(*) from orders o where not exists (select 1 from order_items i where i.order_id = o.id)",
    "訂單金額與明細不符": "select count(*) from (select o.id from orders o join order_items i on i.order_id = o.id "
                 "group by o.id having o.total_amount <> sum(i.total_price)) x",
}


def psql(port, sql, db="ecommerce"):
    p = subprocess.run(["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-h", SOCKET, "-p", str(port), "-U", "postgres",
                        "-d", db, "-c", sql], capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(p.stderr.strip())
    return p.stdout.strip()


def stop(path):
    if os.path.exists(f"{path}/postmaster.pid"):
        subprocess.run([f"{BIN}/pg_ctl", "stop", "-D", path, "-m", "immediate"], capture_output=True)
    shutil.rmtree(path, ignore_errors=True)


def choose_repo(target):
    """選出備份最接近（且早於）目標時間的備份庫。必須明確指定 --repo：本機備份庫是空的、只剩 S3 時，
    pgBackRest 自動選擇會到錯的備份庫讀檔而失敗（實測 2.54）。"""
    limit = float("inf") if target == "latest" else datetime.fromisoformat(target).timestamp()
    found, problems = [], []
    for repo in repo_numbers():
        try:
            stops = [b["timestamp"]["stop"] for b in info(repo)[0]]
        except Exception as exc:
            problems.append(f"repo{repo} 無法使用：{exc}")
            continue
        usable = [t for t in stops if t < limit]
        if usable:
            found.append((max(usable), -repo))
        elif stops:
            problems.append(f"repo{repo} 最早只能還原到 {datetime.fromtimestamp(min(stops)).astimezone().isoformat(sep=' ')}")
        else:
            problems.append(f"repo{repo} 沒有任何備份")
    if not found:
        sys.exit("沒有可用的備份：\n" + "\n".join(problems))
    return -max(found)[1]


def restore_and_start(path, port, target, repo):
    """還原到 path 並啟動，直到 WAL 重播完成。回傳 (還原檔案秒數, 重播秒數)。"""
    stop(path)
    os.makedirs(path, mode=0o700)
    t0 = time.time()
    pgbackrest("restore", f"--pg1-path={path}", "--archive-mode=off", "--process-max=4",
               f"--repo={repo}", *target_options(target))
    t1 = time.time()
    # 正式環境的設定也一起還原回來了：關掉同步複寫（這裡沒有副本，寫入會卡住）、不監聽網路
    overrides = {"synchronous_standby_names": "", "listen_addresses": "", "unix_socket_directories": SOCKET, "port": port,
                 "hba_file": f"{path}/pg_hba.conf", "ident_file": f"{path}/pg_ident.conf", "cluster_name": "restore",
                 "logging_collector": "off", "shared_buffers": "128MB", "archive_mode": "off"}
    with open(f"{path}/pg_hba.conf", "w", encoding="utf-8") as f:
        f.write("local all all trust\n")
    open(f"{path}/pg_ident.conf", "a", encoding="utf-8").close()
    options = " ".join(f"-c {k}='{v}'" for k, v in overrides.items())
    logfile = f"{path}.log"
    p = subprocess.run([f"{BIN}/pg_ctl", "start", "-D", path, "-w", "-t", "7200", "-l", logfile, "-o", options],
                       capture_output=True, text=True)
    try:
        if p.returncode:
            raise RuntimeError("PostgreSQL 無法啟動")
        while psql(port, "select pg_is_in_recovery()", "postgres") == "t":     # 停在這裡直到升級為可寫入
            time.sleep(0.5)
    except RuntimeError:
        with open(logfile, encoding="utf-8", errors="replace") as f:
            raise RuntimeError("還原後無法完成重播：\n" + "".join(f.readlines()[-15:])) from None
    return t1 - t0, time.time() - t1


def target_options(target):
    if target == "latest":
        return []
    try:
        parsed = datetime.fromisoformat(target)
    except ValueError:
        sys.exit(f"無法辨識的時間：{target}")
    if parsed.tzinfo is None:
        sys.exit("時間必須帶時區，例：'2026-12-23 14:30:00+08'")
    return ["--type=time", f"--target={parsed.isoformat(sep=' ')}", "--target-action=promote"]


def drill(repo):
    """從備份庫還原最新的資料並檢查。失敗時拋出例外。"""
    path, started = f"{WORK}/drill", time.time()
    try:
        restore_seconds, replay_seconds = restore_and_start(path, DRILL_PORT, "latest", repo)
        restored_to = float(psql(DRILL_PORT, "select extract(epoch from pg_last_xact_replay_timestamp())", "postgres") or 0)
        if not restored_to:     # 備份之後沒有新的交易，沒有重播任何一筆：資料就是備份當時的內容
            restored_to = max(b["timestamp"]["stop"] for b in info(repo)[0])
        ready = time.time()
        # 讀遍所有資料表與索引，找出毀損的頁與對不上的索引
        p = subprocess.run([f"{BIN}/pg_amcheck", "-h", SOCKET, "-p", str(DRILL_PORT), "-U", "postgres", "-d", "ecommerce",
                            "--install-missing", "--jobs=2"], capture_output=True, text=True)
        if p.returncode:
            raise RuntimeError(f"pg_amcheck 發現資料毀損：{(p.stdout + p.stderr)[-1500:]}")
        failed = {k: v for k, sql in CHECKS.items() if (v := psql(DRILL_PORT, sql)) not in ("0", "f")}
        if failed:
            raise RuntimeError(f"資料檢查未通過：{failed}")
        result = {"restore_seconds": restore_seconds, "replay_seconds": replay_seconds,
                  "check_seconds": time.time() - ready, "restored_to": restored_to,
                  "orders": int(psql(DRILL_PORT, "select count(*) from orders"))}
    finally:
        stop(path)
    log(f"repo{repo} 還原演練成功：還原 {restore_seconds:.1f} 秒、重播 WAL {replay_seconds:.1f} 秒、檢查 {result['check_seconds']:.1f} 秒，"
        f"資料到 {datetime.fromtimestamp(restored_to).astimezone():%Y-%m-%d %H:%M:%S%z}（演練開始前 {max(started - restored_to, 0):.0f} 秒），"
        f"{result['orders']} 筆訂單")
    return result


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def run_drill(repo):
    """執行演練並記錄結果（重啟後指標仍在）。"""
    entry = load_state().get(str(repo), {})
    try:
        entry.update(drill(repo), last_success=time.time(), ok=1)
    except Exception as exc:
        entry["ok"] = 0
        log_error(f"repo{repo} 還原演練失敗：{exc}")
    entry["last_run"] = time.time()
    state = load_state() | {str(repo): entry}
    with open(f"{STATE}.tmp", "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(f"{STATE}.tmp", STATE)
    return entry["ok"]


def serve():
    interval = float(os.environ.get("RESTORE_DRILL_INTERVAL_DAYS") or 7) * 86400
    metrics = Metrics()

    def refresh():
        for repo, e in load_state().items():
            for key, name in (("ok", "ok"), ("last_success", "last_success_timestamp_seconds"),
                              ("restore_seconds", "restore_seconds"), ("replay_seconds", "replay_seconds")):
                if key in e:
                    metrics.set(f"pg_restore_drill_{name}", round(e[key], 1), repo=repo)
    metrics.set("pg_restore_drill_up", 1)
    metrics.serve(9855, refresh)
    while True:
        for repo in repo_numbers():
            e = load_state().get(str(repo), {})
            # 失敗後 1 小時重試
            if time.time() - e.get("last_run", 0) < (interval if e.get("ok") else 3600):
                continue
            try:
                has_backup = bool(info(repo)[0])
            except Exception as exc:
                log_error(f"repo{repo} 無法讀取：{exc}")
                continue
            if has_backup:
                run_drill(repo)
        time.sleep(60)


def main(argv):
    if argv == ["serve"]:
        serve()
    elif argv == ["drill"]:
        sys.exit(0 if all([run_drill(r) for r in repo_numbers()]) else 1)
    elif len(argv) == 2 and argv[0] == "at":
        target_options(argv[1])     # 先檢查時間格式
        restore_and_start(f"{WORK}/at", AT_PORT, argv[1], choose_repo(argv[1]))
        print("已還原。查詢：docker-compose exec pg_restore_drill psql -h /tmp -U postgres ecommerce\n"
              "用完刪除：docker-compose exec -u postgres pg_restore_drill python3 /etc/patroni/restore.py stop")
    elif argv == ["stop"]:
        stop(f"{WORK}/at")
    elif argv and argv[0] == "bootstrap":     # Patroni 會再附加 --scope、--datadir
        target = os.environ["RESTORE_TARGET"]
        options = target_options(target)
        repo = choose_repo(target)
        log(f"從 repo{repo} 的備份建立叢集，目標時間：{target}")
        pgbackrest("restore", f"--pg1-path={PGDATA}", f"--repo={repo}", "--process-max=4", *options)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
