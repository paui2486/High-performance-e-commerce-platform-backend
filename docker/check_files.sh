#!/bin/bash

# 檢查容器內的檔案結構

echo "🔍 檢查 app1 容器內的檔案結構..."
echo ""

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "📂 /app 目錄結構："
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
docker compose exec app1 ls -la /app/
echo ""

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "📂 /app/app 目錄結構："
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
docker compose exec app1 ls -la /app/app/
echo ""

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "📂 /app/app/routers 目錄："
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
docker compose exec app1 ls -la /app/app/routers/ 2>&1
echo ""

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "📄 檢查 main.py："
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
docker compose exec app1 cat /app/app/main.py | head -30
echo ""

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "🐍 Python 導入測試："
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
docker compose exec app1 python -c "
import sys
print('Python 路徑:')
for p in sys.path:
    print(f'  {p}')
print()
print('嘗試導入模組:')
try:
    from app.routers import auth
    print('  ✓ app.routers.auth')
except Exception as e:
    print(f'  ✗ app.routers.auth: {e}')

try:
    from app.routers import products
    print('  ✓ app.routers.products')
except Exception as e:
    print(f'  ✗ app.routers.products: {e}')

try:
    from app.routers import cart
    print('  ✓ app.routers.cart')
except Exception as e:
    print(f'  ✗ app.routers.cart: {e}')

try:
    from app.routers import orders
    print('  ✓ app.routers.orders')
except Exception as e:
    print(f'  ✗ app.routers.orders: {e}')
"
echo ""

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "📋 FastAPI 路由列表："
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
docker compose exec app1 python -c "
from app.main import app
print('已註冊的路由:')
for route in app.routes:
    if hasattr(route, 'path'):
        methods = getattr(route, 'methods', ['GET'])
        print(f'  {list(methods)[0]:8} {route.path}')
"
