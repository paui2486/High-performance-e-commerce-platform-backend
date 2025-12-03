#!/bin/bash

# ============================================================================
# 自動生成安全的 .env 檔案
# ============================================================================
# 使用方法：bash generate_env.sh
# 此腳本會自動生成隨機密鑰並建立 docker/.env 檔案
# ============================================================================

set -e

# 顏色定義
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m' # No Color

echo -e "${BLUE}🔐 自動生成安全環境變數...${NC}"
echo ""

# 檢查是否有 openssl
if ! command -v openssl &> /dev/null; then
    echo -e "${RED}❌ 錯誤：需要安裝 openssl${NC}"
    echo "請執行："
    echo "  macOS: brew install openssl"
    echo "  Ubuntu/Debian: sudo apt-get install openssl"
    echo "  CentOS/RHEL: sudo yum install openssl"
    exit 1
fi

# 生成隨機密鑰函數
generate_secret() {
    openssl rand -hex 32
}

# 生成隨機密碼函數（16字元，包含大小寫字母、數字、特殊符號）
generate_password() {
    openssl rand -base64 24 | tr -d "=+/" | cut -c1-20
}

# 生成密鑰
echo -e "${YELLOW}⚙️  生成隨機密鑰...${NC}"
SECRET_KEY=$(generate_secret)
JWT_SECRET_KEY=$(generate_secret)
POSTGRES_PASSWORD=$(generate_password)
POSTGRES_REPLICATION_PASSWORD=$(generate_password)
REDIS_PASSWORD=$(generate_password)

echo -e "${GREEN}✓ 密鑰生成完成${NC}"
echo ""

# 建立 .env 檔案
ENV_FILE="docker/.env"

# 檢查是否已存在 .env
if [ -f "$ENV_FILE" ]; then
    echo -e "${YELLOW}⚠️  警告：$ENV_FILE 已存在${NC}"
    read -p "是否覆蓋？(y/N) " -n 1 -r
    echo
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then
        echo -e "${BLUE}ℹ️  已取消，保留原有 .env 檔案${NC}"
        exit 0
    fi
    # 備份舊檔案
    cp "$ENV_FILE" "$ENV_FILE.backup.$(date +%Y%m%d_%H%M%S)"
    echo -e "${GREEN}✓ 已備份原有 .env 檔案${NC}"
fi

# 確保目錄存在
mkdir -p docker

# 寫入 .env 檔案
cat > "$ENV_FILE" << EOF
# ============================================================================
# 自動生成的環境變數配置
# 生成時間：$(date '+%Y-%m-%d %H:%M:%S')
# ============================================================================
# ⚠️  重要：請妥善保管此檔案，不要提交到版本控制系統
# ============================================================================

# ============================================================================
# 應用程式密鑰（已自動生成）
# ============================================================================
SECRET_KEY=$SECRET_KEY
JWT_SECRET_KEY=$JWT_SECRET_KEY

# ============================================================================
# 資料庫配置
# ============================================================================
POSTGRES_PASSWORD=$POSTGRES_PASSWORD
POSTGRES_DB=ecommerce
POSTGRES_USER=postgres
POSTGRES_REPLICATION_PASSWORD=$POSTGRES_REPLICATION_PASSWORD

# ============================================================================
# Redis 配置
# ============================================================================
REDIS_PASSWORD=$REDIS_PASSWORD
REDIS_DB=0

# ============================================================================
# JWT Token 配置
# ============================================================================
JWT_ACCESS_TOKEN_EXPIRE_MINUTES=30
JWT_REFRESH_TOKEN_EXPIRE_DAYS=7
JWT_ALGORITHM=HS256

# ============================================================================
# 速率限制配置
# ============================================================================
RATE_LIMIT_REQUESTS=100
RATE_LIMIT_WINDOW=60

# ============================================================================
# 資料庫連線池配置
# ============================================================================
DB_POOL_SIZE=10
DB_MAX_OVERFLOW=20
DB_POOL_RECYCLE=3600
DB_POOL_PRE_PING=true

# ============================================================================
# 應用程式配置
# ============================================================================
DEBUG=false
APP_NAME=E-commerce Platform
APP_VERSION=1.0.0

# ============================================================================
# 資料庫主機配置（Docker 內部）
# ============================================================================
DATABASE_WRITE_HOST=postgres_master
DATABASE_READ_HOST=postgres_master
DATABASE_WRITE_PORT=5432
DATABASE_READ_PORT=5432

# Redis 主機配置（Docker 內部）
REDIS_HOST=redis
REDIS_PORT=6379

# ============================================================================
# 其他配置
# ============================================================================
TZ=Asia/Taipei
LOG_LEVEL=INFO
EOF

echo ""
echo -e "${GREEN}✅ 環境變數檔案已生成：$ENV_FILE${NC}"
echo ""
echo -e "${BLUE}📋 生成的密鑰資訊：${NC}"
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${GREEN}SECRET_KEY:${NC} $SECRET_KEY"
echo -e "${GREEN}JWT_SECRET_KEY:${NC} $JWT_SECRET_KEY"
echo -e "${GREEN}POSTGRES_PASSWORD:${NC} $POSTGRES_PASSWORD"
echo -e "${GREEN}POSTGRES_REPLICATION_PASSWORD:${NC} $POSTGRES_REPLICATION_PASSWORD"
echo -e "${GREEN}REDIS_PASSWORD:${NC} $REDIS_PASSWORD"
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo ""
echo -e "${YELLOW}⚠️  請妥善保管這些密鑰，並將此輸出保存到安全的地方${NC}"
echo ""
echo -e "${BLUE}🚀 下一步：${NC}"
echo "   cd docker"
echo "   docker-compose up -d"
echo ""
echo -e "${GREEN}✨ 完成！${NC}"
