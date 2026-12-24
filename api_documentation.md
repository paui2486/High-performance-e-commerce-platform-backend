# API 文件

本文件提供給前端工程師開發時使用的 API 說明。

**基礎 URL:** `http://your-domain.com`

**認證方式:** 所有需要認證的 API 端點，都需要在 HTTP Header 中帶入 `Authorization` 欄位，格式為 `Bearer <access_token>`。沒有帶、無效或過期時回 `401`。

**JSON 主體:** 必須帶 `Content-Type: application/json`，否則回 `422`。

### 通用回應行為

**`X-Request-ID`**：每個回應都帶有此 header，500 錯誤的 body 也會附上 `request_id`。回報問題時請提供這個值，後端可以用它對照 nginx 與 app 的 log。

**限流（429 Too Many Requests）**：超過限制時回 429，並帶 `Retry-After` header（秒）。前端應等待該秒數後再重試，不要立即重送。

| 範圍 | 限制 |
|---|---|
| 所有 API（每個 IP） | 100 次 / 秒（可瞬間 200），同時 100 條連線 |
| `/api/v1/auth/*`（每個 IP） | 5 次 / 秒（可瞬間 20） |
| 登入、以臨時密碼設定新密碼（每個 IP，合併計算） | 20 次 / 分鐘（可瞬間 10） |
| 登入失敗（每個帳號，不分 IP） | 15 分鐘內失敗 5 次 → 暫停登入至視窗結束，期間正確密碼也回 429 |
| 註冊（每個 IP） | 10 次 / 小時（可瞬間 5） |
| 刷新 token（每個 IP） | 30 次 / 分鐘（可瞬間 10） |
| 修改密碼（每位使用者，含失敗） | 15 分鐘 5 次 |
| 建立訂單（每位使用者） | 10 次 / 分鐘（可瞬間 5） |
| 訂單付款（每位使用者） | 20 次 / 分鐘（可瞬間 10） |

**503 Service Unavailable**：服務暫時過載（DB 連線池耗盡）、資料庫正在切換主庫，或認證服務暫時無法使用，會帶 `Retry-After`，可稍後重試。

**健康檢查**：`GET /health`（process 存活）、`GET /health/ready`（DB 與 Redis 皆可用才回 200，否則 503）。

---

## 認證 (Auth)

`Tag: 認證`

### 1. 使用者註冊

*   **Endpoint:** `POST /auth/register`
*   **說明:** 建立一個新的使用者帳號。
*   **請求主體 (Request Body):** `application/json`
    ```json
    {
      "email": "user@example.com",
      "username": "newuser",
      "password": "password123",
      "full_name": "New User",
      "phone": "0912345678",
      "address": "User's address",
      "role": "buyer"
    }
    ```
    `role` 只能是 `buyer`（預設）或 `seller`；填 `admin` 會回 `422`。管理員由既有管理員指定，見「管理員」。
*   **成功回應 (Success Response):** `200 OK`
    ```json
    {
      "email": "user@example.com",
      "username": "newuser",
      "full_name": "New User",
      "phone": "0912345678",
      "address": "User's address",
      "role": "buyer",
      "id": 1,
      "is_active": true,
      "is_verified": false
    }
    ```
*   **範例 cURL:**
    ```bash
    curl -X POST "http://your-domain.com/auth/register" \
    -H "Content-Type: application/json" \
    -d '{
      "email": "user@example.com",
      "username": "newuser",
      "password": "password123",
      "full_name": "New User"
    }'
    ```

### 2. 使用者登入

*   **Endpoint:** `POST /auth/login`
*   **說明:** 使用者使用帳號密碼登入，以取得 `access_token` 和 `refresh_token`。
*   **請求主體 (Request Body):** `application/x-www-form-urlencoded`
    *   `username`: (string) 使用者名稱
    *   `password`: (string) 密碼
*   **成功回應 (Success Response):** `200 OK`
    ```json
    {
      "access_token": "your_access_token",
      "refresh_token": "your_refresh_token",
      "token_type": "bearer"
    }
    ```
*   **範例 cURL:**
    ```bash
    curl -X POST "http://your-domain.com/auth/login" \
    -H "Content-Type: application/x-www-form-urlencoded" \
    -d "username=newuser&password=password123"
    ```

*   **錯誤回應:** `403`：密碼正確，但它是管理員重設的臨時密碼
    *   `"Password change required"`：請引導使用者設定新密碼，見「8. 以臨時密碼設定新密碼」
    *   `"Temporary password has expired"`：已過期，需請管理員重新重設

### 3. 刷新 Access Token

*   **Endpoint:** `POST /auth/refresh`
*   **說明:** 使用 `refresh_token` 來取得新的 `access_token` 和 `refresh_token`。
*   **認證:** `Bearer <refresh_token>`
*   **成功回應 (Success Response):** `200 OK`
    ```json
    {
      "access_token": "new_access_token",
      "refresh_token": "new_refresh_token",
      "token_type": "bearer"
    }
    ```
*   **範例 cURL:**
    ```bash
    curl -X POST "http://your-domain.com/auth/refresh" \
    -H "Authorization: Bearer your_refresh_token"
    ```

### 4. 取得當前使用者資訊

*   **Endpoint:** `GET /auth/me`
*   **說明:** 取得當前登入使用者的詳細資訊。
*   **認證:** `Bearer <access_token>`
*   **成功回應 (Success Response):** `200 OK` (同註冊成功後的回應)
*   **範例 cURL:**
    ```bash
    curl -X GET "http://your-domain.com/auth/me" \
    -H "Authorization: Bearer your_access_token"
    ```

### 5. 使用者登出

*   **Endpoint:** `POST /auth/logout`
*   **說明:** 使用者登出。後端會註銷目前的 access token；若 body 帶 `refresh_token` 也一併註銷（建議帶上，否則該 refresh token 在到期前仍可換發新 token）。
*   **認證:** `Bearer <access_token>`
*   **請求主體 (選填):** `application/json`
    ```json
    { "refresh_token": "..." }
    ```
*   **錯誤回應:** `503`：註銷暫時無法寫入，**token 仍然有效**。請依 `Retry-After` 重試，不要當作已登出。
*   **成功回應 (Success Response):** `200 OK`
    ```json
    {
      "message": "Successfully logged out"
    }
    ```
*   **範例 cURL:**
    ```bash
    curl -X POST "http://your-domain.com/auth/logout" \
    -H "Authorization: Bearer your_access_token"
    ```

### 6. 修改密碼

*   **Endpoint:** `PUT /auth/password`
*   **說明:** 修改密碼，並**立即登出所有裝置**（所有 access / refresh token 失效）。回應是給目前裝置使用的新 token，client 必須換上，原本的 token 也已失效。
*   **認證:** `Bearer <access_token>`
*   **請求主體:** `application/json`。新密碼至少 8 個字元、最多 72 bytes（中文字每字 3 bytes），且不可與目前相同。
    ```json
    { "current_password": "...", "new_password": "..." }
    ```
*   **成功回應:** `200 OK`，格式與登入相同（`access_token`、`refresh_token`、`token_type`）
*   **錯誤回應:**
    *   `400`：目前的密碼錯誤，或新舊密碼相同
    *   `409`：密碼同時被另一個請求修改
    *   `422`：新密碼長度不符
    *   `429`：嘗試太多次
    *   `503`：無法保證立即生效，**密碼沒有變更**，請重試
*   **沒有收到回應時（例如斷線）:** 密碼可能已經改好，請先以新密碼登入確認。

### 7. 登出所有裝置

*   **Endpoint:** `POST /auth/logout-all`
*   **說明:** 立即登出所有裝置，**包括目前這一台**，之後需重新登入。
*   **認證:** `Bearer <access_token>`
*   **成功回應:** `200 OK`
*   **錯誤回應:** `503`：沒有登出任何裝置，請重試
*   **範例 cURL:**
    ```bash
    curl -X POST "http://your-domain.com/auth/logout-all" \
    -H "Authorization: Bearer your_access_token"
    ```

### 8. 以臨時密碼設定新密碼

*   **Endpoint:** `POST /auth/temporary-password/exchange`
*   **說明:** 管理員重設密碼後，使用者以臨時密碼設定自己的新密碼，成功後直接登入。臨時密碼只能使用一次。帳號因登入失敗過多而暫停登入時仍可使用。
*   **認證:** 不需要
*   **請求主體:** `application/json`。新密碼的規則同「6. 修改密碼」。
    ```json
    { "username": "...", "temporary_password": "xxxx-xxxx-xxxx-xxxx", "new_password": "..." }
    ```
*   **成功回應:** `200 OK`，格式與登入相同
*   **錯誤回應:**
    *   `400`：帳號已停用，或新密碼與臨時密碼相同
    *   `401`：帳號或臨時密碼錯誤，或臨時密碼已使用過
    *   `403`：臨時密碼已過期
    *   `409`：密碼同時被另一個請求修改
    *   `503`：密碼沒有變更，請重試

---

## 商品 (Products)

`Tag: 商品`

### 1. 取得商品列表

*   **Endpoint:** `GET /products/`
*   **說明:** 取得所有上架的商品，依 `id` 遞增排序，支援分頁、分類過濾和關鍵字搜尋。
    資料可能落後數秒（快取最多 10 秒，加上唯讀副本最多 5 秒）；剛修改的商品請以 `GET /products/{id}` 或購物車為準。
    資料庫切換期間（通常數秒，最長約 20 多秒）`GET /products/{id}` 也可能由副本回應，此時帶 `X-Cache: STALE`。
*   **查詢參數 (Query Parameters):**
    *   `cursor` (string, optional): **keyset 分頁（建議）**。第一頁不帶；之後帶入上一頁回應的 `X-Next-Cursor`。
        cursor 是不透明字串，請原樣帶回、不要自行解析或組合。不論翻到第幾頁，成本都相同。
    *   `skip` (int, optional, **deprecated**): OFFSET 分頁，預設 0，**上限 10,000**（超過回 `422`）。
        頁越深越慢（資料庫要先掃過並丟棄前面所有列），只為相容保留，新程式請用 `cursor`。
        `cursor` 與 `skip` 不可同時使用（`400`）。
    *   `limit` (int, optional): 回傳的商品數量，預設 20，範圍 1–100。
    *   `category` (string, optional): 分類名稱（最長 100 字元）。
    *   `search` (string, optional): 搜尋關鍵字 (商品名稱或描述，最長 100 字元)。可與 `cursor` 一起使用。
*   **回應標頭 (Response Headers):**
    *   `X-Next-Cursor`: 下一頁的 cursor。**沒有這個標頭表示已是最後一頁。**
    *   `Link`: 同一個下一頁的 RFC 8288 連結，例如 `</api/v1/products/?limit=20&cursor=aWQ6MjA>; rel="next"`（保留原本的查詢條件）。
    *   `X-Cache`: `HIT` / `MISS`（非搜尋查詢會快取最多約 10 秒）或 `BYPASS`（搜尋不快取）。
*   **資料新鮮度:** 列表是快取的，列表上的價格 / 庫存最多落後約 10 秒；以商品詳情與結帳時的檢查為準。
*   **錯誤回應:** `400`（cursor 格式錯誤、cursor 與 skip 同時使用）、`422`（參數超出範圍）。
*   **成功回應 (Success Response):** `200 OK`
    ```json
    [
      {
        "name": "高品質 T-shirt",
        "description": "舒適好穿",
        "price": "500.00",
        "stock_quantity": 100,
        "category": "衣服",
        "image_url": "http://example.com/image.jpg",
        "id": 1,
        "seller_id": 1,
        "is_active": true
      }
    ]
    ```
*   **範例 cURL:**
    ```bash
    # 第一頁：取得前 10 項分類為 "衣服" 的商品
    curl -i "http://your-domain.com/api/v1/products/?limit=10&category=衣服"
    # 回應標頭：X-Next-Cursor: aWQ6NDI

    # 下一頁：帶入上一頁的 X-Next-Cursor（其他條件不變）
    curl -i "http://your-domain.com/api/v1/products/?limit=10&category=衣服&cursor=aWQ6NDI"
    ```
*   **翻完所有頁的範例 (Python):**
    ```python
    import httpx
    cursor, items = None, []
    while True:
        r = httpx.get("http://your-domain.com/api/v1/products/",
                      params={"limit": 100, **({"cursor": cursor} if cursor else {})})
        items += r.json()
        cursor = r.headers.get("X-Next-Cursor")
        if not cursor:
            break
    ```

### 2. 取得單一商品詳情

*   **Endpoint:** `GET /products/{product_id}`
*   **說明:** 根據商品 ID 取得單一商品的詳細資訊。不存在或已下架回 `404`。
*   **路徑參數 (Path Parameters):**
    *   `product_id` (int): 商品的唯一 ID（≥ 1）。
*   **快取:** 回應有 `X-Cache: HIT | MISS` 標頭。賣家修改 / 下架、下單、取消訂單後會立即失效，
    其餘情況最多快取約 30 秒；`404` 會快取約 10 秒（商品建立時會立即失效）。
    加入購物車與結帳一律以資料庫即時檢查為準，不受快取影響。
*   **成功回應 (Success Response):** `200 OK` (同商品列表中的單一商品物件)
*   **範例 cURL:**
    ```bash
    curl -X GET "http://your-domain.com/api/v1/products/1"
    ```

### 3. 建立商品 (需要賣家權限)

*   **Endpoint:** `POST /products/`
*   **說明:** 賣家新增一項新商品。
*   **認證:** `Bearer <access_token>` (使用者角色需為 `SELLER`)
*   **請求主體 (Request Body):** `application/json`
    ```json
    {
      "name": "新商品",
      "description": "商品描述",
      "price": 1000.00,
      "stock_quantity": 50,
      "category": "電子產品",
      "image_url": "http://example.com/new_product.jpg"
    }
    ```
*   **成功回應 (Success Response):** `200 OK` (回傳建立的商品物件)
*   **範例 cURL:**
    ```bash
    curl -X POST "http://your-domain.com/products/" \
    -H "Authorization: Bearer your_seller_access_token" \
    -H "Content-Type: application/json" \
    -d '{"name": "新商品", "price": 1000, "stock_quantity": 50}'
    ```

### 4. 更新商品 (需要賣家權限)

*   **Endpoint:** `PUT /products/{product_id}`
*   **說明:** 賣家更新自己商品的資訊。
*   **認證:** `Bearer <access_token>` (使用者角色需為 `SELLER`)
*   **請求主體 (Request Body):** `application/json` (所有欄位皆為可選)
    ```json
    {
      "name": "更新後的商品名稱",
      "price": 950.00
    }
    ```
*   **只送要修改的欄位**：`name`、`price`、`stock_quantity`、`is_active` 不可為 `null`（不修改請省略），送 `null` 回 `422`。
    `description`、`category`、`image_url` 可以送 `null` 清空。
*   **成功回應 (Success Response):** `200 OK` (回傳更新後的商品物件)
*   **錯誤回應:**
    *   `422 Unprocessable Entity`：價格 ≤ 0、庫存 < 0，或上述欄位送了 `null`
*   **範例 cURL:**
    ```bash
    curl -X PUT "http://your-domain.com/products/1" \
    -H "Authorization: Bearer your_seller_access_token" \
    -H "Content-Type: application/json" \
    -d '{"price": 950.00}'
    ```

### 5. 刪除商品 (需要賣家權限)

*   **Endpoint:** `DELETE /products/{product_id}`
*   **說明:** 賣家將自己的商品下架 (軟刪除)。
*   **認證:** `Bearer <access_token>` (使用者角色需為 `SELLER`)
*   **成功回應 (Success Response):** `200 OK`
    ```json
    {
      "message": "Product deleted successfully"
    }
    ```
*   **範例 cURL:**
    ```bash
    curl -X DELETE "http://your-domain.com/products/1" \
    -H "Authorization: Bearer your_seller_access_token"
    ```

---

## 購物車 (Cart)

`Tag: 購物車`

### 1. 取得購物車內容

*   **Endpoint:** `GET /cart/`
*   **說明:** 取得當前使用者的購物車內容，依加入順序排列。所有項目都會列出，包含目前無法結帳的項目：
    *   `available`：是否可結帳。
    *   `unavailable_reason`：`inactive`（商品已下架，結帳時略過並留在購物車，可自行移除）、
        `insufficient_stock`（數量超過庫存，需調整數量才能結帳）。
    *   `total_amount` 只計入 `available: true` 的項目，等於結帳成功時的訂單金額。
*   **認證:** `Bearer <access_token>`
*   **成功回應 (Success Response):** `200 OK`
    ```json
    {
      "items": [
        {
          "id": 1,
          "user_id": 1,
          "product_id": 1,
          "quantity": 2,
          "product": {
            "name": "高品質 T-shirt",
            "description": "舒適好穿",
            "price": 500.00,
            "stock_quantity": 100,
            "category": "衣服",
            "image_url": "http://example.com/image.jpg",
            "id": 1,
            "seller_id": 2,
            "is_active": true
          },
          "subtotal": 1000.00,
          "available": true,
          "unavailable_reason": null
        }
      ],
      "total_amount": 1000.00
    }
    ```
*   **範例 cURL:**
    ```bash
    curl -X GET "http://your-domain.com/cart/" \
    -H "Authorization: Bearer your_access_token"
    ```

### 2. 添加商品到購物車

*   **Endpoint:** `POST /cart/items`
*   **說明:** 將指定數量的商品加入購物車。如果商品已存在，則累加數量（並發請求也不會遺失數量）。
*   **錯誤回應:** `404` 商品不存在或已下架；`400 Insufficient stock`：累加後的購物車數量超過庫存（不只檢查這次加入的數量）。
    `400 Cart cannot contain more than 100 different products`：購物車已有 100 種商品（上限由 `CART_MAX_ITEMS` 設定），請先移除再加入新商品；
    已在購物車的商品仍可累加數量。上限是軟上限：同一使用者同時送出多個新增請求時，最多可能超出同時請求數。
*   **認證:** `Bearer <access_token>`
*   **請求主體 (Request Body):** `application/json`
    ```json
    {
      "product_id": 1,
      "quantity": 1
    }
    ```
*   **成功回應 (Success Response):** `200 OK` (回傳新增或更新的購物車項目)
*   **範例 cURL:**
    ```bash
    curl -X POST "http://your-domain.com/cart/items" \
    -H "Authorization: Bearer your_access_token" \
    -H "Content-Type: application/json" \
    -d '{"product_id": 1, "quantity": 1}'
    ```

### 3. 更新購物車項目數量

*   **Endpoint:** `PUT /cart/items/{product_id}`
*   **說明:** 將購物車中某個商品的數量設為指定值（不是累加）。
*   **認證:** `Bearer <access_token>`
*   **請求主體 (Request Body):** `application/json`
    ```json
    {
      "quantity": 3
    }
    ```
*   **成功回應 (Success Response):** `200 OK` (回傳更新後的購物車項目)
*   **錯誤回應:**
    *   `400 Bad Request` `"Insufficient stock"`：數量超過目前庫存（數量不會被修改）
    *   `400 Bad Request` `"Product is no longer available"`：商品已下架，請從購物車移除
    *   `404 Not Found` `"Cart item not found"`：購物車中沒有這個商品
    *   `422 Unprocessable Entity`：`quantity` ≤ 0
*   **注意:** 購物車不保留庫存。結帳時會在鎖定商品後再檢查一次；庫存在加入購物車後減少時，
    `GET /cart/` 會把該項目標示為 `insufficient_stock`，以此 API 把數量調降到庫存內即可結帳。
*   **範例 cURL:**
    ```bash
    curl -X PUT "http://your-domain.com/cart/items/1" \
    -H "Authorization: Bearer your_access_token" \
    -H "Content-Type: application/json" \
    -d '{"quantity": 3}'
    ```

### 4. 從購物車移除商品

*   **Endpoint:** `DELETE /cart/items/{product_id}`
*   **說明:** 從購物車中移除一項商品。
*   **認證:** `Bearer <access_token>`
*   **成功回應 (Success Response):** `200 OK`
    ```json
    {
      "message": "Item removed from cart"
    }
    ```
*   **範例 cURL:**
    ```bash
    curl -X DELETE "http://your-domain.com/cart/items/1" \
    -H "Authorization: Bearer your_access_token"
    ```

### 5. 清空購物車

*   **Endpoint:** `DELETE /cart/`
*   **說明:** 清空當前使用者的整個購物車。
*   **認證:** `Bearer <access_token>`
*   **成功回應 (Success Response):** `200 OK`
    ```json
    {
      "message": "Cart cleared"
    }
    ```
*   **範例 cURL:**
    ```bash
    curl -X DELETE "http://your-domain.com/cart/" \
    -H "Authorization: Bearer your_access_token"
    ```

---

## 訂單 (Orders)

`Tag: 訂單`

> **結帳與拆單（2026-12 起，不相容變更）**
> 一次結帳（checkout）會**依賣家拆成多筆訂單**：購物車中有 3 個賣家的商品，就產生 3 筆訂單，每筆只屬於一個賣家
> （`seller_id`），各自出貨、取消、退款。`POST /orders/` 的回應因此從「一筆訂單」改為「一筆結帳 + 其下的訂單陣列」。
> 舊 client 取訂單 id 請改讀 `orders[*].id`；付款可對整筆結帳付款（`POST /orders/checkouts/{checkout_id}/pay`），
> 或沿用 `POST /orders/{order_id}/pay`（同樣一次付清整筆結帳）。
> 拆單上線前建立的訂單各自對應一筆結帳（`checkout_id` = 訂單 id）；其中少數跨賣家的舊訂單 `seller_id` 為 `null`。

### 1. 建立訂單（結帳）

*   **Endpoint:** `POST /orders/`
*   **說明:** 從當前購物車的內容結帳，**依賣家拆成多筆訂單**（同一個交易：任一賣家的商品庫存不足，整筆結帳失敗、不會只成立一部分）。下單時即扣除庫存。
    已下架的商品不會進入訂單，會留在購物車（與 `GET /cart/` 的 `available: false` 一致）。
*   **付款期限:** 訂單須在建立後 `ORDER_PAYMENT_TIMEOUT_MINUTES`（預設 30 分鐘）內付款，期限見回應的 `payment_deadline`。
    逾時未付款的訂單會被背景 job 自動取消（`status: cancelled`、`payment_status: failed`）並歸還庫存。
*   **認證:** `Bearer <access_token>`
*   **Header（建議）:** `Idempotency-Key: <每次結帳產生的唯一值，例如 UUID>`
    *   1–64 字元，只能包含英數字與 `. _ : -`；格式不符回 `422`。
    *   同一使用者以同一個 key 重送（使用者連點、網路逾時後 client 自動重試）**只會建立一筆訂單**：
        重送會回 `200` 與第一次建立的結帳（各訂單的目前狀態，例如已付款就是 `paid`），並帶 response header `Idempotent-Replayed: true`。
    *   同時送達的重送也安全：後到的請求會等先到者完成後回傳同一筆結帳，不會扣兩次庫存。
    *   同一個 key 搭配不同的 `shipping_address` / `notes` → `422` `"Idempotency-Key was already used with a different request"`。
    *   key 永久對應該筆結帳，不會過期；不同使用者的 key 互不影響。
    *   不帶 header 時行為與先前相同（每次請求都是新的下單）。
    *   client 建議：進入結帳頁時產生 key，**重試沿用同一個 key**；下單成功、或使用者修改購物車後再產生新的 key。
*   **請求主體 (Request Body):** `application/json`
    ```json
    {
      "shipping_address": "123 Example St, City",
      "notes": "請在下午送達"
    }
    ```
*   **成功回應 (Success Response):** `200 OK`（回傳結帳與拆出的訂單；`total_amount` = 各訂單金額總和）
    ```json
    {
      "id": 42,
      "checkout_number": "CHK-1A2B3C4D5E6F",
      "buyer_id": 1,
      "total_amount": 1300.00,
      "shipping_address": "123 Example St, City",
      "notes": "請在下午送達",
      "created_at": "2025-11-14T12:00:00Z",
      "payment_deadline": "2025-11-14T12:30:00Z",
      "orders": [
        {
          "id": 101,
          "order_number": "ORD-9F8E7D6C5B4A",
          "checkout_id": 42,
          "seller_id": 7,
          "total_amount": 1000.00,
          "status": "pending",
          "payment_status": "pending",
          "buyer_id": 1,
          "created_at": "2025-11-14T12:00:00Z",
          "updated_at": "2025-11-14T12:00:00Z",
          "payment_deadline": "2025-11-14T12:30:00Z",
          "shipping_address": "123 Example St, City",
          "notes": "請在下午送達",
          "order_items": [
            {"id": 1, "order_id": 101, "product_id": 1, "quantity": 2, "unit_price": 500.00, "total_price": 1000.00, "product": { ... }}
          ]
        },
        {
          "id": 102,
          "order_number": "ORD-0A1B2C3D4E5F",
          "checkout_id": 42,
          "seller_id": 9,
          "total_amount": 300.00,
          "status": "pending",
          "...": "..."
        }
      ]
    }
    ```
*   **錯誤回應:**
    *   `400 Bad Request` `"Cart is empty"`
    *   `400 Bad Request` `"No available items in cart"`：購物車只剩已下架的商品
    *   `400 Bad Request` `"Product '<name>' is no longer available"`：商品在結帳處理過程中剛好被下架（罕見），重試即可
    *   `400 Bad Request` `"Insufficient stock for product '<name>'"`：庫存不足（在商品列鎖定後判斷，結果即為最終結果）
    *   `409 Conflict` `"Stock changed while placing the order, please retry"`：防禦性檢查，正常不會發生
    *   `422 Unprocessable Entity`：`Idempotency-Key` 格式不符，或同一個 key 搭配了不同的請求內容
    *   任何錯誤都不會修改購物車與庫存（整筆交易 rollback）。下單成功時，購物車中進入訂單的商品會被移除；
        已下架的商品、下單期間並發加入的其他商品會留在購物車。
*   **範例 cURL:**
    ```bash
    curl -X POST "http://your-domain.com/orders/" \
    -H "Authorization: Bearer your_access_token" \
    -H "Idempotency-Key: 550e8400-e29b-41d4-a716-446655440000" \
    -H "Content-Type: application/json" \
    -d '{"shipping_address": "123 Example St, City"}'
    ```

### 1a. 取得結帳

*   **Endpoint:** `GET /orders/checkouts/{checkout_id}`
*   **說明:** 買家查看一次結帳拆出的所有訂單（與建立時的回應格式相同，訂單為目前狀態）。
*   **認證:** `Bearer <access_token>`
*   **錯誤回應:** `404 Not Found`：結帳不存在或不是本人的

### 1b. 結帳付款（模擬）

*   **Endpoint:** `POST /orders/checkouts/{checkout_id}/pay`
*   **說明:** 一次付清整筆結帳的所有待付款訂單（單一 SQL，全部成功或全部不變）。結帳中已被買家取消的訂單不收款。
*   **認證:** `Bearer <access_token>`
*   **成功回應:** `200 OK`（回傳結帳，各訂單 `status: paid`、`payment_status: completed`）
*   **錯誤回應:**
    *   `400 Bad Request` `"Payment deadline has passed"`：已超過付款期限，訂單即將被自動取消
    *   `400 Bad Request` `"Order cannot be paid"`：沒有待付款的訂單（已付款或全部取消）
    *   `404 Not Found`：結帳不存在或不是本人的

### 2. 取得我的訂單列表

*   **Endpoint:** `GET /orders/`
*   **說明:** 取得當前使用者的所有訂單。
*   **認證:** `Bearer <access_token>`
*   **查詢參數 (Query Parameters):**
    *   `skip` (int, optional): 預設 0。
    *   `limit` (int, optional): 預設 20，最大 100。
*   **成功回應 (Success Response):** `200 OK` (回傳訂單列表)
*   **範例 cURL:**
    ```bash
    curl -X GET "http://your-domain.com/orders/?limit=10" \
    -H "Authorization: Bearer your_access_token"
    ```

### 2a. 賣家的訂單列表

*   **Endpoint:** `GET /orders/sold`
*   **說明:** 賣家查看賣給自己的訂單（`seller_id` 為自己），新到舊。
*   **認證:** `Bearer <access_token>`（角色需為 `SELLER`）
*   **查詢參數:** `skip`（0–10,000）、`limit`（預設 20，最大 100）

### 3. 取得訂單詳情

*   **Endpoint:** `GET /orders/{order_id}`
*   **說明:** 取得特定訂單的詳細資訊。
*   **認證:** `Bearer <access_token>`
*   **權限:**
    *   `BUYER`：只能查看自己的訂單
    *   `SELLER`：只能查看自己的訂單（`seller_id` 為自己）；拆單前的跨賣家舊訂單，包含自己商品的賣家都能查看
    *   `ADMIN`：可查看所有訂單
*   **成功回應 (Success Response):** `200 OK` (同建立訂單成功後的回應)
*   **錯誤回應:** `404 Not Found`：訂單不存在**或**無權限查看（刻意不回 403，避免以訂單 id 探測訂單是否存在）
*   **範例 cURL:**
    ```bash
    curl -X GET "http://your-domain.com/orders/1" \
    -H "Authorization: Bearer your_access_token"
    ```

### 4. 模擬訂單付款

*   **Endpoint:** `POST /orders/{order_id}/pay`
*   **說明:** 模擬付款。只有訂單本人、狀態為 `pending` 且未超過 `payment_deadline` 時可付款。
    **會一次付清這筆訂單所屬結帳的所有待付款訂單**（同一次結帳只收一次款），回傳這筆訂單；
    其他訂單的狀態請查 `GET /orders/checkouts/{checkout_id}`。這筆訂單已取消時回 `400`，不會替其他訂單付款。
*   **認證:** `Bearer <access_token>`
*   **成功回應 (Success Response):** `200 OK`（回傳更新後的訂單詳情：`status: paid`、`payment_status: completed`、`payment_deadline: null`）
*   **錯誤回應:**
    *   `400 Bad Request` `"Payment deadline has passed"`：已超過付款期限（以資料庫時間判斷），訂單即將被自動取消
    *   `400 Bad Request` `"Order cannot be paid"`：訂單已付款、已取消（含逾時自動取消、買家取消）
    *   `404 Not Found`：訂單不存在或不是本人的訂單
*   **範例 cURL:**
    ```bash
    curl -X POST "http://your-domain.com/orders/1/pay" \
    -H "Authorization: Bearer your_access_token"
    ```

### 5. 取消訂單（買家）

*   **Endpoint:** `POST /orders/{order_id}/cancel`
*   **說明:** 買家取消自己的訂單，庫存立即歸還。只影響這一筆（這個賣家的）訂單，同一次結帳的其他訂單不受影響。
    *   `pending`（待付款）→ `cancelled`，`payment_status` 維持 `pending`
    *   `paid`（已付款、賣家尚未開始處理）→ `cancelled`，`payment_status` 變為 `refunded`（模擬退款）
    *   `processing` 之後賣家已開始處理，需聯絡賣家或管理員（`PUT /orders/{order_id}`）
*   **認證:** `Bearer <access_token>`
*   **成功回應 (Success Response):** `200 OK`（回傳更新後的訂單詳情）
*   **錯誤回應:**
    *   `404 Not Found`：訂單不存在或不是本人的訂單（兩者回應相同）
    *   `409 Conflict` `"Order is already cancelled"`：已取消（含逾時自動取消、賣家取消）
    *   `409 Conflict` `"Order cannot be cancelled in status '<status>'; please contact the seller"`：`processing`、`shipped`、`delivered`
    *   `409 Conflict` `"Order was modified concurrently, please retry"`：與付款、逾時取消或賣家操作同時發生且狀態剛好被改變；
        重新讀取訂單後再決定（例如剛付款成功，可再取消一次並退款）
*   **一致性:** 與付款、逾時取消 job、賣家操作同時發生時只有一方成功，庫存只會歸還一次。
*   **範例 cURL:**
    ```bash
    curl -X POST "http://your-domain.com/orders/1/cancel" \
    -H "Authorization: Bearer your_access_token"
    ```

### 6. 更新訂單狀態 (需要賣家或管理員權限)

*   **Endpoint:** `PUT /orders/{order_id}`
*   **說明:** 賣家或管理員推進訂單的出貨流程，或取消訂單。
*   **認證:** `Bearer <access_token>` (使用者角色需為 `SELLER` 或 `ADMIN`)
*   **權限:**
    *   `SELLER`：只能更新自己的訂單（`seller_id` 為自己）；拆單前的跨賣家舊訂單回 `403`，需由管理員處理
    *   `ADMIN`：可更新所有訂單
*   **允許的狀態轉換:**

    | 目前狀態 | 可變更為 |
    |---|---|
    | `paid` | `processing`、`cancelled` |
    | `processing` | `shipped`、`cancelled` |
    | `shipped` | `delivered` |
    | `pending` | `cancelled` |
    | `delivered`、`cancelled` | （終止狀態，不可變更） |

    *   `pending → paid` 只能由買家透過 `POST /orders/{order_id}/pay` 完成。
    *   取消訂單時會歸還庫存；若訂單已付款，`payment_status` 會變為 `refunded`。
*   **請求主體 (Request Body):** `application/json`，**只接受 `status` 欄位**（狀態值為小寫）
    ```json
    {
      "status": "shipped"
    }
    ```
*   **成功回應 (Success Response):** `200 OK` (回傳更新後的訂單詳情)
*   **錯誤回應:**
    *   `404 Not Found`：訂單不存在或無權限
    *   `403 Forbidden`：拆單前的跨賣家舊訂單（`seller_id` 為 `null`）
    *   `409 Conflict`：不允許的狀態轉換，或訂單剛好被同時修改（請重新讀取後再試）
    *   `422 Unprocessable Entity`：帶了 `status` 以外的欄位（例如 `payment_status`、`notes`）
*   **範例 cURL:**
    ```bash
    curl -X PUT "http://your-domain.com/orders/1" \
    -H "Authorization: Bearer your_seller_access_token" \
    -H "Content-Type: application/json" \
    -d '{"status": "shipped"}'
    ```

---

## 秒殺 (Flash Sales)

限量、限時、每人限購一件的搶購。搶購請求只經過 Redis，訂單由背景 worker 批次建立，因此**搶購是非同步的**：
`POST /purchase` 只回傳「是否搶到名額」（`202` + `reservation_id`），訂單建立後以 `GET /reservations/{id}` 查詢結果。
架構與一致性說明見 `app/services/flash_sale.py`、`docs/performance-report.md` §7.24。

### 1. 建立秒殺活動 (需要賣家或管理員權限)

*   **Endpoint:** `POST /flash-sales/`
*   **說明:** 從商品庫存**預留** `quota` 件給這場活動（建立當下就從 `stock_quantity` 扣除）。
    活動結束後，沒賣出的 `quota - sold` 件自動還回商品庫存（`order_expirer` 結算，約在結束 30 秒後）。
*   **認證:** `Bearer <access_token>`（`SELLER` 只能用自己的商品；`ADMIN` 可用任何商品，活動屬於商品的賣家）
*   **請求主體:**
    ```json
    {
      "product_id": 123,
      "price": 199,
      "quota": 1000,
      "starts_at": "2026-12-20T12:00:00+08:00",
      "ends_at": "2026-12-20T12:30:00+08:00"
    }
    ```
    *   `price` > 0，最多兩位小數；`quota` 1 – 100,000（`FLASH_SALE_MAX_QUOTA`）
    *   `starts_at` / `ends_at` 必須帶時區；`ends_at` 必須晚於 `starts_at` 且在未來；最長 168 小時
*   **成功回應:** `200 OK`
    ```json
    {"id": 7, "product_id": 123, "seller_id": 5, "price": "199.00", "quota": 1000, "sold": 0,
     "starts_at": "2026-12-20T04:00:00Z", "ends_at": "2026-12-20T04:30:00Z", "finalized_at": null, "returned_quantity": null}
    ```
*   **錯誤回應:**
    *   `400 Bad Request`：時間 / 數量超出限制；`"Product is not available"`（已下架）；`"Insufficient stock: <n> available, quota <q>"`
    *   `404 Not Found`：商品不存在，或不是自己的商品（賣家）
    *   `503 Service Unavailable`：Redis 暫時無法使用（活動不會建立，可重試）

### 2. 查詢活動狀態（公開）

*   **Endpoint:** `GET /flash-sales/{sale_id}`
*   **說明:** 活動資料加上剩餘名額。`state`：`scheduled`（未開始）/ `active` / `ended`。
    `remaining` 是 Redis 中的即時名額（結束後為 0）；活動資料本身在每個 worker 快取 2 秒。
*   **成功回應:** `200 OK`：上一節的欄位，加上 `"remaining": 312, "state": "active"`
*   **錯誤回應:** `404 Not Found`

### 3. 登記關注（開賣提醒）

*   **Endpoint:** `POST /flash-sales/{sale_id}/subscribe`
*   **認證:** `Bearer <access_token>`
*   **說明:** 在開賣前登記。重複登記沒有副作用，不需要請求主體。登記的買家會在開賣前約 2 分鐘預先載入快取，
    開賣瞬間的搶購不必等資料庫查使用者資料（實測 5,000 人同時搶購，`POST /purchase` p50 從約 4.7 秒降到約 2.3 秒）。
    沒登記也可以搶購，只是開賣瞬間可能較慢。
*   **成功回應:** `200 OK`
    ```json
    {"flash_sale_id": 12, "subscribed": true}
    ```
*   **錯誤回應:**
    *   `410 Gone` `"Flash sale has ended"`
    *   `404 Not Found`：活動不存在
    *   `503 Service Unavailable`（`Retry-After: 1`）：Redis 暫時無法使用

### 4. 搶購

*   **Endpoint:** `POST /flash-sales/{sale_id}/purchase`
*   **認證:** `Bearer <access_token>`
*   **請求主體:**
    ```json
    {"shipping_address": "台北市信義區…", "notes": "可選，最多 500 字"}
    ```
*   **成功回應:** `202 Accepted`，`Location: /api/v1/flash-sales/reservations/<reservation_id>`
    ```json
    {"reservation_id": "4f0c…（32 位 hex）", "status": "pending", "order_id": null, "checkout_id": null, "reason": null}
    ```
    拿到 `202` 代表名額已保留給你；訂單通常在 1 秒內建立（可能延後，但不會被別人搶走）。
*   **錯誤回應:**
    *   `410 Gone` `"Sold out"`：售完（之後幾秒可能因他人建單失敗而釋出名額，可稍後再試）
    *   `410 Gone` `"Flash sale has ended"`
    *   `409 Conflict` `"Flash sale has not started"`
    *   `409 Conflict` `"Already purchased in this flash sale"`：每人限購一件
    *   `404 Not Found`：活動不存在
    *   `503 Service Unavailable`（`Retry-After: 1`）：Redis 暫時無法使用
    *   限流同一般 API（`429`）
*   **注意:** 不需要也不支援 `Idempotency-Key`：同一個帳號重送只會得到 `409`（已搶過），不會產生第二筆。

### 5. 查詢搶購結果

*   **Endpoint:** `GET /flash-sales/reservations/{reservation_id}`
*   **認證:** `Bearer <access_token>`（只能查自己的；他人的與不存在的一律 `404`）
*   **成功回應:** `200 OK`
    *   `{"status": "pending"}`：訂單建立中，建議每 0.5–1 秒輪詢
    *   `{"status": "confirmed", "order_id": 9001, "checkout_id": 8001}`：訂單已建立（`pending` 待付款），
        之後與一般訂單相同：`POST /orders/checkouts/8001/pay` 付款、逾時未付款自動取消、`POST /orders/9001/cancel` 取消。
        取消時庫存還回**商品**（不放回活動名額）。
    *   `{"status": "failed", "reason": "sale_closed"}`：建單失敗（極少見，例如活動已結算），名額已釋出
*   **保存期限:** 結果保留 1 小時（`FLASH_RESERVATION_TTL_SECONDS`）；之後以 `GET /orders/` 查詢訂單（`flash_sale_id` 欄位）。
*   **錯誤回應:** `404 Not Found`

---

## 管理員 (Admin)

全部需要 `ADMIN` 角色，否則回 `403`。第一個管理員以主機指令建立，見 README「管理員」。

| 端點 | 說明 |
|---|---|
| `GET /admin/users` | 查詢使用者，新到舊。篩選：`email`、`username`（完全相符）、`role`、`is_active`；分頁：`limit`（最多 100）、`before_id`（帶入上一頁的 `next_before_id`） |
| `GET /admin/users/{user_id}` | 單一使用者 |
| `POST /admin/users/{user_id}/deactivate` | 停用。主體可省略，或帶 `{"reason": "…"}` |
| `POST /admin/users/{user_id}/activate` | 重新啟用。主體同上 |
| `POST /admin/users/{user_id}/reset-password` | 重設密碼，回傳臨時密碼。主體同上 |
| `PUT /admin/users/{user_id}/role` | 調整角色：`{"role": "buyer" \| "seller" \| "admin", "reason": "…"}` |
| `GET /admin/users/{user_id}/audit-logs` | 這個帳號被變更過的紀錄，新到舊；分頁：`limit`、`before_id` |

三個變更端點的回應：

```json
{
  "user": {"id": 12, "username": "shop", "role": "seller", "is_active": false, "...": "..."},
  "changed": true,
  "delisted_products": 3,
  "ended_flash_sales": 2,
  "open_orders_as_seller": 2
}
```

*   **立即生效**：停用後，已登入的裝置（`401`）、refresh token（`401`）與重新登入（`400`）都會被拒絕。
*   **賣家被停用或改成其他角色**：上架中的商品一併下架、未結束的秒殺提前結束（沒賣出的名額還回庫存）。
    `open_orders_as_seller` 是尚未出貨的訂單數，這些訂單不會自動取消，由管理員處理。
*   **重新啟用**：商品不會自動重新上架；被下架的商品 id 記在 `audit-logs` 的 `details`。停用前發出的 token 不會恢復，使用者需重新登入。
*   **重設密碼**：原本的密碼與所有 token 立即失效。`temporary_password` **只在這個回應出現一次**，有效 24 小時（`TEMPORARY_PASSWORD_TTL_HOURS`）；遺失或過期時再重設一次，前一組隨即失效。
    *   臨時密碼不能登入，只能用來設定新密碼。使用者完成前，查詢結果的 `temporary_password_expires_at` 會有值。
    *   停用中的帳號也能重設，但要先啟用，使用者才能設定新密碼。
    *   管理員帳號（包括自己）回 `409`，只能在主機上重設，見 README「帳號被盜的處理」。
*   已經是該狀態時回 `200`、`changed: false`，不寫稽核紀錄。
*   **錯誤**：`404` 使用者不存在、`409` 變更自己的帳號、`503` 無法保證立即生效（沒有做任何變更，請重試）。

---

## 追蹤 (Tracing)

啟用 tracing 時（`TRACING_ENABLED=true`，`docker-compose.observability.yml` 預設開啟），被取樣的請求回應會帶
`X-Trace-Id: <32 位 hex>`，可在 Grafana → Explore → Tempo 直接貼上查詢這個請求的完整時間軸。
請求若帶 W3C `traceparent` header，會接續上游的 trace。未被取樣（預設 90%）的請求沒有這個 header；所有請求都有 `X-Request-ID`。
