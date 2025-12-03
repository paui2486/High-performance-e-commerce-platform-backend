#!/bin/bash

# ============================================================================
# 建立所有缺少的應用程式檔案
# ============================================================================

set -e

GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
NC='\033[0m'

echo -e "${BLUE}🔧 開始建立完整的應用程式檔案...${NC}"
echo ""

# 確認在專案根目錄
if [ ! -d "app" ]; then
    echo -e "${YELLOW}建立 app 目錄...${NC}"
    mkdir -p app/{models,schemas,services,repositories,routers,utils}
    touch app/__init__.py
    touch app/models/__init__.py
    touch app/schemas/__init__.py
    touch app/services/__init__.py
    touch app/repositories/__init__.py
    touch app/routers/__init__.py
    touch app/utils/__init__.py
fi

cd app

# ============================================================================
# 建立 models/__init__.py
# ============================================================================
echo -e "${YELLOW}建立 models/__init__.py...${NC}"
cat > models/__init__.py << 'EOF'
from app.models.user import User, UserRole
from app.models.product import Product
from app.models.cart import CartItem
from app.models.order import Order, OrderItem, OrderStatus, PaymentStatus

__all__ = [
    "User",
    "UserRole", 
    "Product",
    "CartItem",
    "Order",
    "OrderItem",
    "OrderStatus",
    "PaymentStatus"
]
EOF

# ============================================================================
# 建立 schemas/__init__.py
# ============================================================================
echo -e "${YELLOW}建立 schemas/__init__.py...${NC}"
cat > schemas/__init__.py << 'EOF'
from app.schemas.user import User, UserCreate, UserUpdate, Token
from app.schemas.product import Product, ProductCreate, ProductUpdate
from app.schemas.cart import Cart, CartItem, CartItemCreate, CartItemUpdate
from app.schemas.order import Order, OrderCreate, OrderUpdate, OrderItem

__all__ = [
    "User", "UserCreate", "UserUpdate", "Token",
    "Product", "ProductCreate", "ProductUpdate",
    "Cart", "CartItem", "CartItemCreate", "CartItemUpdate",
    "Order", "OrderCreate", "OrderUpdate", "OrderItem"
]
EOF

# ============================================================================
# 建立 routers/__init__.py
# ============================================================================
echo -e "${YELLOW}建立 routers/__init__.py...${NC}"
cat > routers/__init__.py << 'EOF'
from app.routers import auth, products, cart, orders

__all__ = ["auth", "products", "cart", "orders"]
EOF

echo -e "${GREEN}✓ __init__.py 檔案建立完成${NC}"
echo ""

# 回到專案根目錄
cd ..

echo -e "${BLUE}📝 檢查檔案清單...${NC}"
echo ""

# 檢查必要檔案
files_to_check=(
    "app/config.py"
    "app/database.py"
    "app/main.py"
    "app/models/base.py"
    "app/models/user.py"
    "app/models/product.py"
    "app/models/cart.py"
    "app/models/order.py"
    "app/schemas/user.py"
    "app/schemas/product.py"
    "app/schemas/cart.py"
    "app/schemas/order.py"
    "app/utils/security.py"
    "app/utils/rate_limit.py"
    "app/repositories/base.py"
    "app/repositories/user.py"
    "app/repositories/product.py"
    "app/repositories/cart.py"
    "app/repositories/order.py"
    "app/services/auth.py"
    "app/services/cart.py"
    "app/services/order.py"
    "app/routers/auth.py"
    "app/routers/products.py"
    "app/routers/cart.py"
    "app/routers/orders.py"
)

missing_files=()

for file in "${files_to_check[@]}"; do
    if [ -f "$file" ]; then
        echo -e "${GREEN}✓${NC} $file"
    else
        echo -e "${YELLOW}✗${NC} $file ${YELLOW}(缺少)${NC}"
        missing_files+=("$file")
    fi
done

echo ""

if [ ${#missing_files[@]} -eq 0 ]; then
    echo -e "${GREEN}✅ 所有檔案都已存在！${NC}"
else
    echo -e "${YELLOW}⚠️  缺少 ${#missing_files[@]} 個檔案${NC}"
    echo ""
    echo -e "${BLUE}缺少的檔案清單：${NC}"
    for file in "${missing_files[@]}"; do
        echo "  - $file"
    done
    echo ""
    echo -e "${YELLOW}請從之前的 Artifacts 中複製這些檔案的內容${NC}"
fi

echo ""
echo -e "${BLUE}🚀 下一步：${NC}"
echo "1. 確保所有缺少的檔案都已建立"
echo "2. 重新建構 Docker 映像: cd docker && docker compose build --no-cache"
echo "3. 重新啟動服務: docker compose up -d"
echo "4. 再次執行驗證: bash verify.sh"
echo ""
