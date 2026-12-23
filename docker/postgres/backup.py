"""備份排程與指標。每個 PostgreSQL 節點都執行一份，只有目前是主庫的那個會做備份。

該不該備份由備份庫裡既有的備份決定，不記在節點上：切換主庫後由新主庫接手，錯過的時間也會補做。
  - 還沒有任何備份：立即做完整備份（full）
  - 每天 BACKUP_HOUR_UTC：差異備份（diff）；距上次 full 滿 BACKUP_FULL_INTERVAL_DAYS 天則做 full
  - 主庫切換後：立即做增量備份（incr）。舊主庫突然消失時，最後幾段 WAL 可能來不及歸檔，
    新的備份讓之後的時間點不依賴那一段

  python3 /etc/patroni/backup.py serve              排程 + metrics（start-patroni.sh 啟動）
  python3 /etc/patroni/backup.py run full|diff|incr  立即備份（要在主庫執行）
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STANZA = "ecommerce"
PGDATA = "/var/lib/postgresql/data"
RETRY_SECONDS = 600


def log(msg):
    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S},000 INFO: backup: {msg}", flush=True)


def log_error(msg):
    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S},000 ERROR: backup: {msg}", flush=True)


def pgbackrest(*args, timeout=None):
    p = subprocess.run(["pgbackrest", f"--stanza={STANZA}", *args], capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError((p.stderr or p.stdout).strip()[-1500:] or f"exit code {p.returncode}")
    return p.stdout


def repo_numbers():
    with open(os.environ["PGBACKREST_CONFIG"], encoding="utf-8") as f:
        return sorted({int(line[4]) for line in f if line.startswith("repo")})


def info(repo):
    """(備份清單, stanza 是否已建立)；連不上備份庫時拋出例外。"""
    data = json.loads(pgbackrest("info", "--output=json", f"--repo={repo}", timeout=60))
    stanza = data[0] if data else {}
    code = stanza.get("status", {}).get("code", 1)
    if code not in (0, 1, 2, 3):     # 1–3：沒有 stanza / 沒有備份
        detail = (stanza.get("repo") or [stanza])[0]["status"]["message"]
        raise RuntimeError(" ".join(detail.split())[:300])
    return stanza.get("backup", []), code in (0, 2)


def next_backup(now, backups, timeline, hour, full_days):
    """現在該做哪一種備份；不需要時回傳 None。"""
    fulls = [b for b in backups if b["type"] == "full"]
    if not fulls:
        return "full"
    slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if slot > now:
        slot -= timedelta(days=1)
    last = max(backups, key=lambda b: b["timestamp"]["stop"])
    if last["timestamp"]["start"] < slot.timestamp():
        # 留半天餘裕：上次 full 若晚了幾分鐘才開始，不會因此再延後一天
        age = now.timestamp() - max(b["timestamp"]["start"] for b in fulls)
        return "full" if age >= (full_days - 0.5) * 86400 else "diff"
    if timeline and int(last["archive"]["stop"][:8], 16) < timeline:
        return "incr"
    return None


def pending_wal(status_dir=f"{PGDATA}/pg_wal/archive_status"):
    """(等待歸檔的 WAL 數, 其中最舊的等了幾秒)"""
    ages = []
    try:
        for e in os.scandir(status_dir):
            if e.name.endswith(".ready"):
                try:
                    ages.append(time.time() - e.stat().st_mtime)
                except FileNotFoundError:
                    pass
    except FileNotFoundError:
        pass
    return len(ages), max(ages, default=0)


class Metrics:
    def __init__(self):
        self.lock, self.values = threading.Lock(), {}

    def set(self, name, value, **labels):
        key = name + ("{" + ",".join(f'{k}="{v}"' for k, v in sorted(labels.items())) + "}" if labels else "")
        with self.lock:
            self.values[key] = value

    def inc(self, name, by=1, **labels):
        key = name + ("{" + ",".join(f'{k}="{v}"' for k, v in sorted(labels.items())) + "}" if labels else "")
        with self.lock:
            self.values[key] = self.values.get(key, 0) + by

    def serve(self, port, before=lambda: None):
        metrics = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                before()
                with metrics.lock:
                    body = "".join(f"{k} {v}\n" for k, v in sorted(metrics.values.items())).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass
        server = ThreadingHTTPServer((os.environ.get("LISTEN_HOST", "0.0.0.0"), port), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()


def leader_timeline():
    """這個節點是主庫時回傳目前的 timeline，否則 None。"""
    url = f"http://{os.environ['NODE_HOST']}:{os.environ.get('PATRONI_API_PORT') or 8008}/primary"
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return json.load(r).get("timeline")
    except (OSError, urllib.error.URLError, ValueError):
        return None


def repo_ready(repo):
    try:
        return info(repo)[1]
    except Exception:
        return False


def record_repo(metrics, repo, backups):
    metrics.set("pg_backup_repo_up", 1, repo=repo)
    for kind, chosen in (("any", backups), ("full", [b for b in backups if b["type"] == "full"])):
        if chosen:
            last = max(chosen, key=lambda b: b["timestamp"]["stop"])
            metrics.set("pg_backup_last_success_timestamp_seconds", last["timestamp"]["stop"], repo=repo, type=kind)
            metrics.set("pg_backup_last_duration_seconds",
                        last["timestamp"]["stop"] - last["timestamp"]["start"], repo=repo, type=kind)
            metrics.set("pg_backup_last_stored_bytes", last["info"]["repository"]["delta"], repo=repo, type=kind)
    if backups:
        last = max(backups, key=lambda b: b["timestamp"]["stop"])
        metrics.set("pg_backup_page_errors", int(bool(last.get("error"))), repo=repo)


def backup(repo, kind):
    started = time.time()
    log(f"repo{repo} {kind} 開始")
    pgbackrest("backup", f"--type={kind}", f"--repo={repo}")
    log(f"repo{repo} {kind} 完成，{time.time() - started:.1f} 秒")


def serve():
    env = os.environ
    hour, full_days = int(env.get("BACKUP_HOUR_UTC") or 19), float(env.get("BACKUP_FULL_INTERVAL_DAYS") or 7)
    metrics, repos, retry_at, reported = Metrics(), repo_numbers(), {}, {}
    was_leader = False

    def refresh():
        count, age = pending_wal() if metrics.values.get("pg_backup_leader") else (0, 0)
        metrics.set("pg_backup_wal_pending_files", count)
        metrics.set("pg_backup_wal_pending_seconds", round(age, 1))
        if os.path.ismount("/var/lib/pgbackrest"):
            st = os.statvfs("/var/lib/pgbackrest")
            metrics.set("pg_backup_local_free_ratio", round(st.f_bavail / st.f_blocks, 4))

    def report(key, message):
        """同樣的錯誤只記一次，恢復後再發生才會再記。"""
        if message and reported.get(key) != message:
            log_error(message)
        reported[key] = message
    for r in repos:
        metrics.inc("pg_backup_failures_total", 0, repo=r)
    metrics.serve(int(env.get("BACKUP_METRICS_PORT") or 9854), refresh)

    while True:
        timeline = leader_timeline()
        metrics.set("pg_backup_leader", int(timeline is not None))
        became_leader, was_leader = timeline is not None and not was_leader, timeline is not None
        for repo in repos:
            try:
                backups, ready = info(repo)
            except Exception as exc:
                metrics.set("pg_backup_repo_up", 0, repo=repo)
                report(repo, f"repo{repo} 無法使用：{exc}")
                continue
            record_repo(metrics, repo, backups)
            report(repo, None)
            if timeline is not None and (became_leader or not ready):
                try:
                    pgbackrest("stanza-create", timeout=300)     # 已存在時只檢查是否為同一個資料庫
                    report("stanza", None)
                except Exception as exc:
                    # 任一備份庫故障就會回報失敗，但正常的備份庫已經建立完成
                    report("stanza", f"stanza-create 未全部完成：{exc}")
                became_leader, ready = False, repo_ready(repo)
            if not ready:
                continue
            if timeline is None or time.time() < retry_at.get(repo, 0):
                continue
            kind = next_backup(datetime.now(timezone.utc), backups, timeline, hour, full_days)
            if kind is None:
                continue
            try:
                backup(repo, kind)
                record_repo(metrics, repo, info(repo)[0])
            except Exception as exc:
                metrics.inc("pg_backup_failures_total", repo=repo)
                retry_at[repo] = time.time() + RETRY_SECONDS
                log_error(f"repo{repo} {kind} 失敗，{RETRY_SECONDS // 60} 分鐘後重試：{exc}")
        time.sleep(30)


if __name__ == "__main__":
    if sys.argv[1:] == ["serve"]:
        serve()
    elif len(sys.argv) == 3 and sys.argv[1] == "run" and sys.argv[2] in ("full", "diff", "incr"):
        if leader_timeline() is None:
            sys.exit("這個節點目前不是主庫，請到主庫執行（patronictl list）")
        for n in repo_numbers():
            backup(n, sys.argv[2])
    else:
        sys.exit(__doc__)
