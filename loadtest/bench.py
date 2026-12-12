"""Per-endpoint saturation benchmark. Select class(es) on CLI."""
import base64, itertools, random, json, os, uuid
from locust import FastHttpUser, task, constant, between

TOKENS = json.load(open(os.environ.get("BENCH_TOKENS", os.path.join(os.path.dirname(__file__), "tokens.json"))))

class Health(FastHttpUser):
    wait_time = constant(0)
    @task
    def t(self): self.client.get("/health")

class ProductList(FastHttpUser):
    wait_time = constant(0)
    @task
    def t(self): self.client.get(f"/api/v1/products/?skip={random.randint(0,200)}&limit=20", name="/products/ list")

def cursor(last_id):
    """與 app/services/product_cache.encode_cursor 相同格式（壓測用；正式 client 應原樣帶回 X-Next-Cursor）。"""
    return base64.urlsafe_b64encode(f"id:{last_id}".encode()).rstrip(b"=").decode()

class ProductDeepPage(FastHttpUser):
    """OFFSET 深分頁。skip 上限 10,000（更深回 422）；舊版 API 測 90,000+ 時設 BENCH_DEEP_SKIP=90000"""
    wait_time = constant(0)
    base = int(os.environ.get("BENCH_DEEP_SKIP", "9000"))
    @task
    def t(self): self.client.get(f"/api/v1/products/?skip={random.randint(self.base, self.base + 900)}&limit=20", name="/products/ deep-offset")

class ProductDeepCursor(FastHttpUser):
    """keyset 深分頁：與 ProductDeepPage(BENCH_DEEP_SKIP=90000) 同樣的頁深，改用 cursor"""
    wait_time = constant(0)
    @task
    def t(self): self.client.get(f"/api/v1/products/?cursor={cursor(random.randint(90000,99900))}&limit=20", name="/products/ deep-cursor")

class ProductWalk(FastHttpUser):
    """依 X-Next-Cursor 一頁一頁往下翻（無限捲動），每位使用者從隨機頁深開始，翻 50 頁後重來"""
    wait_time = constant(0)
    def on_start(self): self.reset()
    def reset(self): self.next, self.pages = cursor(random.randint(0, 99000)), 0
    @task
    def t(self):
        r = self.client.get(f"/api/v1/products/?cursor={self.next}&limit=20", name="/products/ walk")
        self.next, self.pages = r.headers.get("X-Next-Cursor"), self.pages + 1
        if not self.next or self.pages >= 50:
            self.reset()

class ProductSearch(FastHttpUser):
    wait_time = constant(0)
    @task
    def t(self): self.client.get(f"/api/v1/products/?search=abc{random.randint(0,9)}", name="/products/?search")

class ProductDetail(FastHttpUser):
    wait_time = constant(0)
    @task
    def t(self): self.client.get(f"/api/v1/products/{random.randint(1,100000)}", name="/products/{id}")

class ProductDetailHot(FastHttpUser):
    """較接近真實的熱度分布：80% 請求集中在 1,000 個熱門商品，其餘平均分散"""
    wait_time = constant(0)
    @task
    def t(self):
        pid = random.randint(1, 1000) if random.random() < 0.8 else random.randint(1, 100000)
        self.client.get(f"/api/v1/products/{pid}", name="/products/{id} hot")

class CartView(FastHttpUser):
    wait_time = constant(0)
    def on_start(self): self.h = {"Authorization": f"Bearer {random.choice(TOKENS)}"}
    @task
    def t(self): self.client.get("/api/v1/cart/", headers=self.h, name="/cart/")

class AuthMe(FastHttpUser):
    """只有認證（JWT + 黑名單 + 使用者快取）的端點，量測認證本身的成本。"""
    wait_time = constant(0)
    def on_start(self): self.h = {"Authorization": f"Bearer {random.choice(TOKENS)}"}
    @task
    def t(self): self.client.get("/api/v1/auth/me", headers=self.h, name="/auth/me")

class CartAdd(FastHttpUser):
    """加入購物車（寫入路徑：查商品 + upsert）。避開前 1,000 號商品（部分已被其他測試扣光庫存）。"""
    wait_time = constant(0)
    def on_start(self): self.h = {"Authorization": f"Bearer {random.choice(TOKENS)}"}
    @task
    def t(self): self.client.post("/api/v1/cart/items", json={"product_id": random.randint(1000, 100000), "quantity": 1}, headers=self.h, name="/cart/items")

_order_tokens = itertools.count()

class OrderCreate(FastHttpUser):
    """下單路徑：加入 ITEMS 種商品後下單。每個 locust user 固定使用不同帳號
    （同帳號並發下單會互相拿走對方的購物車，變成 400 Cart is empty）。users 數不可超過 token 數。
    逾時取消 job 會在 30 分鐘後歸還這些未付款訂單佔用的庫存。"""
    wait_time = constant(0)
    ITEMS = int(os.environ.get("BENCH_ORDER_ITEMS", "3"))
    IDEMPOTENCY = os.environ.get("BENCH_IDEMPOTENCY", "0") == "1"  # 每次下單帶新的 Idempotency-Key
    def on_start(self):
        self.h = {"Authorization": f"Bearer {TOKENS[next(_order_tokens) % len(TOKENS)]}"}
        self.client.delete("/api/v1/cart/", headers=self.h, name="/cart/ clear")
    @task
    def t(self):
        for pid in random.sample(range(1000, 100001), self.ITEMS):
            self.client.post("/api/v1/cart/items", json={"product_id": pid, "quantity": 1}, headers=self.h, name="/cart/items")
        h = {**self.h, "Idempotency-Key": uuid.uuid4().hex} if self.IDEMPOTENCY else self.h
        self.client.post("/api/v1/orders/", json={"shipping_address": "Taipei"}, headers=h, name="/orders/ create")

class Login(FastHttpUser):
    wait_time = constant(0)
    @task
    def t(self):
        i = random.randint(0, len(TOKENS)-1)
        self.client.post("/api/v1/auth/login", data={"username": f"bench{i}", "password": "benchpass123"}, name="/auth/login")

class Browse(FastHttpUser):
    """Realistic mix for already-logged-in users (no bcrypt in the loop)."""
    wait_time = between(0.5, 1.5)
    def on_start(self): self.h = {"Authorization": f"Bearer {random.choice(TOKENS)}"}
    @task(10)
    def list(self): self.client.get(f"/api/v1/products/?skip={random.randint(0,200)}&limit=20", name="/products/ list")
    @task(8)
    def detail(self): self.client.get(f"/api/v1/products/{random.randint(1,100000)}", name="/products/{id}")
    @task(2)
    def search(self): self.client.get(f"/api/v1/products/?search=abc{random.randint(0,9)}", name="/products/?search")
    @task(4)
    def cart(self): self.client.get("/api/v1/cart/", headers=self.h, name="/cart/")
    @task(1)
    def add(self): self.client.post("/api/v1/cart/items", json={"product_id": random.randint(1,100000), "quantity": 1}, headers=self.h, name="/cart/items")
