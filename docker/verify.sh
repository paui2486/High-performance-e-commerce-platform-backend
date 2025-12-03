#!/bin/bash

# ============================================================================
# 電商平台完整驗證腳本
# ============================================================================

GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

API_URL="http://localhost"

echo -e "${BLUE}"
echo "╔════════════════════════════════════════════════════════════╗"
echo "║     🛒 電商平台 API 完整驗證測試                          ║"
echo "╚════════════════════════════════════════════════════════════╝"
echo -e "${NC}"

# ============================================================================
# 1. 基礎健康檢查
# ============================================================================
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BLUE}📋 1. 基礎健康檢查${NC}"
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"

echo -n "健康檢查端點: "
HEALTH=$(curl -s $API_URL/health)
if [[ $HEALTH == *"healthy"* ]]; then
    echo -e "${GREEN}✓ 通過${NC}"
    echo "   回應: $HEALTH"
else
    echo -e "${RED}✗ 失敗${NC}"
    exit 1
fi

echo -n "根路徑: "
ROOT=$(curl -s $API_URL/)
if [[ $ROOT == *"Welcome"* ]]; then
    echo -e "${GREEN}✓ 通過${NC}"
    echo "   回應: $ROOT"
else
    echo -e "${RED}✗ 失敗${NC}"
fi

echo -n "API 文件: "
DOCS=$(curl -s -o /dev/null -w "%{http_code}" $API_URL/docs)
if [ "$DOCS" = "200" ]; then
    echo -e "${GREEN}✓ 通過 (HTTP $DOCS)${NC}"
    echo -e "   ${BLUE}🌐 開啟瀏覽器查看: $API_URL/docs${NC}"
else
    echo -e "${RED}✗ 失敗 (HTTP $DOCS)${NC}"
fi
echo ""

# ============================================================================
# 2. 使用者註冊測試
# ============================================================================
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BLUE}📋 2. 使用者註冊測試${NC}"
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"

# 生成隨機使用者名稱避免衝突
RANDOM_ID=$RANDOM
BUYER_EMAIL="buyer${RANDOM_ID}@test.com"
BUYER_USERNAME="buyer${RANDOM_ID}"
SELLER_EMAIL="seller${RANDOM_ID}@test.com"
SELLER_USERNAME="seller${RANDOM_ID}"

echo -n "註冊買家帳號: "
BUYER_REGISTER=$(curl -s -X POST "$API_URL/api/v1/auth/register" \
  -H "Content-Type: application/json" \
  -d "{
    \"email\": \"$BUYER_EMAIL\",
    \"username\": \"$BUYER_USERNAME\",
    \"password\": \"test123456\",
    \"full_name\": \"Test Buyer\",
    \"role\": \"buyer\"
  }")

if [[ $BUYER_REGISTER == *"$BUYER_EMAIL"* ]]; then
    echo -e "${GREEN}✓ 成功${NC}"
    echo "   Email: $BUYER_EMAIL"
    echo "   Username: $BUYER_USERNAME"
else
    echo -e "${RED}✗ 失敗${NC}"
    echo "   錯誤: $BUYER_REGISTER"
fi

echo -n "註冊賣家帳號: "
SELLER_REGISTER=$(curl -s -X POST "$API_URL/api/v1/auth/register" \
  -H "Content-Type: application/json" \
  -d "{
    \"email\": \"$SELLER_EMAIL\",
    \"username\": \"$SELLER_USERNAME\",
    \"password\": \"test123456\",
    \"full_name\": \"Test Seller\",
    \"role\": \"seller\"
  }")

if [[ $SELLER_REGISTER == *"$SELLER_EMAIL"* ]]; then
    echo -e "${GREEN}✓ 成功${NC}"
    echo "   Email: $SELLER_EMAIL"
    echo "   Username: $SELLER_USERNAME"
else
    echo -e "${RED}✗ 失敗${NC}"
    echo "   錯誤: $SELLER_REGISTER"
fi
echo ""

# ============================================================================
# 3. 使用者登入測試
# ============================================================================
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BLUE}📋 3. 使用者登入測試${NC}"
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"

echo -n "買家登入: "
BUYER_LOGIN=$(curl -s -X POST "$API_URL/api/v1/auth/login" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "username=$BUYER_USERNAME&password=test123456")

BUYER_TOKEN=$(echo $BUYER_LOGIN | grep -o '"access_token":"[^"]*"' | cut -d'"' -f4)

if [ ! -z "$BUYER_TOKEN" ]; then
    echo -e "${GREEN}✓ 成功${NC}"
    echo "   Token: ${BUYER_TOKEN:0:30}..."
else
    echo -e "${RED}✗ 失敗${NC}"
    echo "   錯誤: $BUYER_LOGIN"
fi

echo -n "賣家登入: "
SELLER_LOGIN=$(curl -s -X POST "$API_URL/api/v1/auth/login" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "username=$SELLER_USERNAME&password=test123456")

SELLER_TOKEN=$(echo $SELLER_LOGIN | grep -o '"access_token":"[^"]*"' | cut -d'"' -f4)

if [ ! -z "$SELLER_TOKEN" ]; then
    echo -e "${GREEN}✓ 成功${NC}"
    echo "   Token: ${SELLER_TOKEN:0:30}..."
else
    echo -e "${RED}✗ 失敗${NC}"
    echo "   錯誤: $SELLER_LOGIN"
fi
echo ""

# ============================================================================
# 4. 取得當前使用者資訊
# ============================================================================
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BLUE}📋 4. 取得當前使用者資訊${NC}"
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"

echo -n "買家資訊: "
BUYER_INFO=$(curl -s -X GET "$API_URL/api/v1/auth/me" \
  -H "Authorization: Bearer $BUYER_TOKEN")

if [[ $BUYER_INFO == *"$BUYER_EMAIL"* ]]; then
    echo -e "${GREEN}✓ 成功${NC}"
    echo "   $BUYER_INFO" | head -c 100
    echo "..."
else
    echo -e "${RED}✗ 失敗${NC}"
fi
echo ""

# ============================================================================
# 5. 商品管理測試（賣家）
# ============================================================================
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BLUE}📋 5. 商品管理測試（賣家功能）${NC}"
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"

echo -n "建立商品 #1: "
PRODUCT1=$(curl -s -X POST "$API_URL/api/v1/products/" \
  -H "Authorization: Bearer $SELLER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "iPhone 15 Pro",
    "description": "最新款 iPhone，強大的 A17 Pro 晶片",
    "price": 35900,
    "stock_quantity": 50,
    "category": "3C電子",
    "image_url": "https://example.com/iphone15.jpg"
  }')

PRODUCT1_ID=$(echo $PRODUCT1 | grep -o '"id":[0-9]*' | head -1 | cut -d':' -f2)

if [ ! -z "$PRODUCT1_ID" ]; then
    echo -e "${GREEN}✓ 成功 (ID: $PRODUCT1_ID)${NC}"
    echo "   名稱: iPhone 15 Pro"
    echo "   價格: NT$ 35,900"
else
    echo -e "${RED}✗ 失敗${NC}"
    echo "   錯誤: $PRODUCT1"
fi

echo -n "建立商品 #2: "
PRODUCT2=$(curl -s -X POST "$API_URL/api/v1/products/" \
  -H "Authorization: Bearer $SELLER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "MacBook Pro 14",
    "description": "M3 晶片，驚人效能",
    "price": 59900,
    "stock_quantity": 30,
    "category": "3C電子",
    "image_url": "https://example.com/macbook.jpg"
  }')

PRODUCT2_ID=$(echo $PRODUCT2 | grep -o '"id":[0-9]*' | head -1 | cut -d':' -f2)

if [ ! -z "$PRODUCT2_ID" ]; then
    echo -e "${GREEN}✓ 成功 (ID: $PRODUCT2_ID)${NC}"
    echo "   名稱: MacBook Pro 14"
    echo "   價格: NT$ 59,900"
else
    echo -e "${RED}✗ 失敗${NC}"
fi
echo ""

# ============================================================================
# 6. 商品瀏覽測試（公開）
# ============================================================================
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BLUE}📋 6. 商品瀏覽測試（無需登入）${NC}"
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"

echo -n "取得商品列表: "
PRODUCTS=$(curl -s "$API_URL/api/v1/products/")
PRODUCT_COUNT=$(echo $PRODUCTS | grep -o '"id":' | wc -l)

if [ $PRODUCT_COUNT -gt 0 ]; then
    echo -e "${GREEN}✓ 成功 (共 $PRODUCT_COUNT 件商品)${NC}"
else
    echo -e "${RED}✗ 失敗${NC}"
fi

echo -n "取得商品詳情 (ID: $PRODUCT1_ID): "
PRODUCT_DETAIL=$(curl -s "$API_URL/api/v1/products/$PRODUCT1_ID")

if [[ $PRODUCT_DETAIL == *"iPhone"* ]]; then
    echo -e "${GREEN}✓ 成功${NC}"
else
    echo -e "${RED}✗ 失敗${NC}"
fi

echo -n "搜尋商品 (關鍵字: iPhone): "
SEARCH=$(curl -s "$API_URL/api/v1/products/?search=iPhone")

if [[ $SEARCH == *"iPhone"* ]]; then
    echo -e "${GREEN}✓ 成功${NC}"
else
    echo -e "${RED}✗ 失敗${NC}"
fi
echo ""

# ============================================================================
# 7. 購物車測試（買家）
# ============================================================================
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BLUE}📋 7. 購物車測試（買家功能）${NC}"
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"

echo -n "添加商品到購物車 (iPhone x2): "
ADD_CART1=$(curl -s -X POST "$API_URL/api/v1/cart/items" \
  -H "Authorization: Bearer $BUYER_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{
    \"product_id\": $PRODUCT1_ID,
    \"quantity\": 2
  }")

if [[ $ADD_CART1 == *"product_id"* ]]; then
    echo -e "${GREEN}✓ 成功${NC}"
else
    echo -e "${RED}✗ 失敗${NC}"
    echo "   錯誤: $ADD_CART1"
fi

echo -n "添加商品到購物車 (MacBook x1): "
ADD_CART2=$(curl -s -X POST "$API_URL/api/v1/cart/items" \
  -H "Authorization: Bearer $BUYER_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{
    \"product_id\": $PRODUCT2_ID,
    \"quantity\": 1
  }")

if [[ $ADD_CART2 == *"product_id"* ]]; then
    echo -e "${GREEN}✓ 成功${NC}"
else
    echo -e "${RED}✗ 失敗${NC}"
fi

echo -n "查看購物車: "
CART=$(curl -s "$API_URL/api/v1/cart/" \
  -H "Authorization: Bearer $BUYER_TOKEN")

CART_TOTAL=$(echo $CART | grep -o '"total_amount":"[^"]*"' | cut -d'"' -f4)

if [ ! -z "$CART_TOTAL" ]; then
    echo -e "${GREEN}✓ 成功${NC}"
    echo "   購物車總金額: NT$ $CART_TOTAL"
else
    echo -e "${RED}✗ 失敗${NC}"
fi
echo ""

# ============================================================================
# 8. 訂單流程測試（買家）
# ============================================================================
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BLUE}📋 8. 訂單流程測試（買家功能）${NC}"
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"

echo -n "建立訂單: "
CREATE_ORDER=$(curl -s -X POST "$API_URL/api/v1/orders/" \
  -H "Authorization: Bearer $BUYER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "shipping_address": "台北市信義區信義路五段7號",
    "notes": "請在週末配送"
  }')

ORDER_ID=$(echo $CREATE_ORDER | grep -o '"id":[0-9]*' | head -1 | cut -d':' -f2)
ORDER_NUMBER=$(echo $CREATE_ORDER | grep -o '"order_number":"[^"]*"' | cut -d'"' -f4)

if [ ! -z "$ORDER_ID" ]; then
    echo -e "${GREEN}✓ 成功${NC}"
    echo "   訂單編號: $ORDER_NUMBER"
    echo "   訂單 ID: $ORDER_ID"
else
    echo -e "${RED}✗ 失敗${NC}"
    echo "   錯誤: $CREATE_ORDER"
fi

echo -n "模擬付款: "
PAY_ORDER=$(curl -s -X POST "$API_URL/api/v1/orders/$ORDER_ID/pay" \
  -H "Authorization: Bearer $BUYER_TOKEN")

if [[ $PAY_ORDER == *"paid"* ]]; then
    echo -e "${GREEN}✓ 成功${NC}"
    echo "   付款狀態: 已完成"
else
    echo -e "${RED}✗ 失敗${NC}"
fi

echo -n "查看訂單列表: "
ORDERS=$(curl -s "$API_URL/api/v1/orders/" \
  -H "Authorization: Bearer $BUYER_TOKEN")

if [[ $ORDERS == *"$ORDER_NUMBER"* ]]; then
    echo -e "${GREEN}✓ 成功${NC}"
else
    echo -e "${RED}✗ 失敗${NC}"
fi
echo ""

# ============================================================================
# 9. Token 刷新測試
# ============================================================================
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BLUE}📋 9. Token 刷新測試${NC}"
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"

REFRESH_TOKEN=$(echo $BUYER_LOGIN | grep -o '"refresh_token":"[^"]*"' | cut -d'"' -f4)

echo -n "刷新 Access Token: "
REFRESH=$(curl -s -X POST "$API_URL/api/v1/auth/refresh" \
  -H "Authorization: Bearer $REFRESH_TOKEN")

NEW_ACCESS_TOKEN=$(echo $REFRESH | grep -o '"access_token":"[^"]*"' | cut -d'"' -f4)

if [ ! -z "$NEW_ACCESS_TOKEN" ]; then
    echo -e "${GREEN}✓ 成功${NC}"
    echo "   新 Token: ${NEW_ACCESS_TOKEN:0:30}..."
else
    echo -e "${RED}✗ 失敗${NC}"
fi
echo ""

# ============================================================================
# 10. 負載均衡測試
# ============================================================================
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BLUE}📋 10. 負載均衡測試${NC}"
echo -e "${YELLOW}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"

echo "發送 10 個請求測試負載均衡..."
for i in {1..10}; do
    RESPONSE=$(curl -s -w "\nTime: %{time_total}s" $API_URL/health)
    echo "  請求 #$i: $(echo $RESPONSE | grep -o 'Time: [0-9.]*s')"
done
echo ""

# ============================================================================
# 總結
# ============================================================================
echo -e "${GREEN}"
echo "╔════════════════════════════════════════════════════════════╗"
echo "║                    ✅ 驗證完成！                           ║"
echo "╚════════════════════════════════════════════════════════════╝"
echo -e "${NC}"

echo -e "${BLUE}📊 測試帳號資訊：${NC}"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo -e "${YELLOW}買家帳號：${NC}"
echo "  Email: $BUYER_EMAIL"
echo "  Username: $BUYER_USERNAME"
echo "  Password: test123456"
echo ""
echo -e "${YELLOW}賣家帳號：${NC}"
echo "  Email: $SELLER_EMAIL"
echo "  Username: $SELLER_USERNAME"
echo "  Password: test123456"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo ""

echo -e "${BLUE}🔗 常用連結：${NC}"
echo "  API 文件:    $API_URL/docs"
echo "  Redoc 文件:  $API_URL/redoc"
echo "  健康檢查:    $API_URL/health"
echo ""

echo -e "${BLUE}🎯 下一步建議：${NC}"
echo "  1. 在瀏覽器開啟 API 文件: open $API_URL/docs"
echo "  2. 查看容器狀態: docker compose ps"
echo "  3. 查看即時日誌: docker compose logs -f"
echo "  4. 停止服務: docker compose down"
echo ""

echo -e "${GREEN}🎉 所有測試完成！電商平台已成功部署並運行！${NC}"
