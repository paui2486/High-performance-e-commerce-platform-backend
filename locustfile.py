from locust import HttpUser, task, between, events
import random
import string

class ECommerceUser(HttpUser):
    wait_time = between(1, 5)  # Wait 1-5 seconds between tasks

    def on_start(self):
        """Called when a user starts. We'll register and login a unique user."""
        self.username = f"user_{''.join(random.choices(string.ascii_lowercase + string.digits, k=8))}"
        self.password = "testpass123"
        self.email = f"{self.username}@example.com"
        self.token = None

        # Register
        with self.client.post("/api/v1/auth/register", json={
            "email": self.email,
            "username": self.username,
            "password": self.password,
            "role": "buyer"
        }, catch_response=True) as response:
            if response.status_code == 200:
                response.success()
            elif response.status_code == 400 and "already registered" in response.text:
                # User might exist from previous run (less likely with random, but good practice)
                response.success()
            else:
                response.failure(f"Registration failed: {response.text}")

        # Login
        with self.client.post("/api/v1/auth/login", data={
            "username": self.username,
            "password": self.password
        }, catch_response=True) as response:
            if response.status_code == 200:
                self.token = response.json().get("access_token")
            else:
                response.failure(f"Login failed: {response.text}")

    @task(5)
    def view_health(self):
        self.client.get("/health")

    @task(10)
    def view_products(self):
        self.client.get("/api/v1/products/")

    @task(3)
    def view_cart(self):
        if not self.token:
            return

        headers = {"Authorization": f"Bearer {self.token}"}
        self.client.get("/api/v1/cart/", headers=headers)

    @task(1)
    def add_to_cart_and_checkout(self):
        if not self.token:
            return

        headers = {"Authorization": f"Bearer {self.token}"}

        # 1. Get products to find a valid product ID
        products_resp = self.client.get("/api/v1/products/")
        if products_resp.status_code != 200:
            return

        products = products_resp.json()
        if not products:
            return

        product = random.choice(products)
        product_id = product.get("id")

        # 2. Add to cart
        self.client.post("/api/v1/cart/items", json={
            "product_id": product_id,
            "quantity": 1
        }, headers=headers)

        # 3. View Cart
        self.client.get("/api/v1/cart/", headers=headers)

        # 4. Checkout (Create Order)
        # Note: In a real scenario, we might want to be careful about creating too many orders
        # For this test, we will just add to cart mostly, but uncomment below to test full order flow
        # self.client.post("/api/v1/orders/", json={
        #    "shipping_address": "Test Address 123"
        # }, headers=headers)
