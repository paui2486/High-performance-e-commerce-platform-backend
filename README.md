# 🛒 高流量電商平台後端系統

## 快速開始

### 方式一：Docker Compose 部署（推薦）

1. 進入 docker 目錄並複製環境變數：
```bash
cd docker
cp .env.example .env
# 編輯 .env 填入你的密鑰
```

2. 啟動所有服務：
```bash
docker-compose up -d
```

3. 建立資料表（首次部署）：
```bash
docker-compose exec app1 alembic upgrade head
```

4. 訪問：
- API 文件: http://localhost/docs
- 健康檢查: http://localhost/health

### 方式二：本地開發

1. 安裝依賴：
```bash
pip install -r requirements.txt
```

2. 確保 PostgreSQL 和 Redis 正在運行

3. 執行資料庫遷移：
```bash
alembic upgrade head
```

4. 啟動開發伺服器：
```bash
uvicorn app.main:app --reload
```

## 測試帳號

部署後可以使用以下測試指令註冊使用者：

```bash
curl -X POST "http://localhost/api/v1/auth/register" \
  -H "Content-Type: application/json" \
  -d '{
    "email": "test@example.com",
    "username": "testuser",
    "password": "test123456",
    "role": "buyer"
  }'
```

## 更多文件

詳細的 API 文件請訪問 http://localhost/docs
