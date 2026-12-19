"""資料庫層關閉 JIT

Revision ID: 0007
Revises: 0006

集中式 log（Loki）上線後發現：3 小時內所有超過 200 ms 的 SQL（56 筆，201–548 ms）
都是 asyncpg 在每條新連線第一次遇到 enum 型別（userrole、orderstatus）時送出的型別查詢（typeinfo_tree）。

原因是 JIT：planner 對這條系統目錄遞迴查詢的成本估計是 910,099，遠超過 jit_above_cost（100,000），
於是每次都把 162 個函式編譯成機器碼。實測 EXPLAIN ANALYZE：
  jit=on  → 執行 631–1,115 ms（幾乎全是 JIT 的 Inlining / Optimization / Emission）
  jit=off → 執行 0.24 ms
app 啟動、重啟、連線池擴張時，每條新連線的第一個請求都要付這個代價。

本專案是 OLTP：查詢都靠索引、毫秒級完成，JIT 只對長時間的分析查詢有幫助。關閉後若有報表類查詢需要，
可在該連線 SET jit = on。與 0006 相同，改在資料庫層設定，之後建立的 server 連線都套用（含經過 PgBouncer 的）。
套用後需重啟 pgbouncer，讓既有的 server 連線重建。
"""
from alembic import op

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DO $$ BEGIN EXECUTE format('ALTER DATABASE %I SET jit = off', current_database()); END $$")


def downgrade() -> None:
    op.execute("DO $$ BEGIN EXECUTE format('ALTER DATABASE %I RESET jit', current_database()); END $$")
