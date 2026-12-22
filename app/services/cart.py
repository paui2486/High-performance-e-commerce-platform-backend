from decimal import Decimal
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import HTTPException, status
from app.config import get_settings
from app.models.product import UNAVAILABLE_INACTIVE, UNAVAILABLE_INSUFFICIENT_STOCK
from app.repositories.cart import cart_repo
from app.repositories.product import product_repo
from app.schemas.cart import Cart, CartItem as CartItemSchema


class CartService:
    @staticmethod
    async def get_user_cart(db: AsyncSession, user_id: int) -> Cart:
        cart_items = await cart_repo.get_user_cart_items(db, user_id)
        
        cart_items_with_subtotal = []
        total_amount = Decimal('0.00')
        
        # 不再隱藏下架商品：原本隱藏後，結帳卻會因為它失敗，使用者看不到也無法移除，結帳卡住。
        # 改為全部列出並標示是否可結帳；total_amount 只計入可結帳的項目。
        for item in cart_items:
            product = item.product
            reason = product.unavailable_reason(item.quantity)  # 與結帳共用同一個判斷（Product.can_fulfill）

            subtotal = product.price * item.quantity
            cart_items_with_subtotal.append(CartItemSchema(
                id=item.id,
                user_id=item.user_id,
                product_id=item.product_id,
                quantity=item.quantity,
                product=product,
                subtotal=subtotal,
                available=reason is None,
                unavailable_reason=reason,
            ))
            if reason is None:
                total_amount += subtotal
        
        return Cart(items=cart_items_with_subtotal, total_amount=total_amount)
    
    @staticmethod
    async def add_to_cart(
        db: AsyncSession, 
        user_id: int, 
        product_id: int, 
        quantity: int
    ) -> CartItemSchema:
        product = await product_repo.get_snapshot(db, product_id)
        if not product or not product.is_purchasable:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product not found or inactive"
            )
        
        if not product.can_fulfill(quantity):  # 這次加入的數量就已超過庫存：不必執行 upsert
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Insufficient stock"
            )
        
        # 共 2 條 SQL：查商品 + 原子 upsert（原本 6 條；品項上限也在 upsert 這一條裡）。兩條都以 Core 執行（報告 §7.33）
        max_items = get_settings().CART_MAX_ITEMS
        item = await cart_repo.add_quantity(db, user_id, product_id, quantity, max_items)
        if item is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cart cannot contain more than {max_items} different products",
            )

        # 以累加後的「購物車總數量」檢查庫存（原本只檢查這次加入的數量，可以分多次加超過庫存）。
        # 拋出 4xx 時 CommitBeforeResponseRoute 不會 commit，get_db 會 rollback 這次 upsert。
        if not product.can_fulfill(item.quantity):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Insufficient stock"
            )
        
        return CartItemSchema(
            id=item.id,
            user_id=item.user_id,
            product_id=item.product_id,
            quantity=item.quantity,
            product=product,
            subtotal=product.price * item.quantity
        )


    @staticmethod
    async def update_quantity(
        db: AsyncSession,
        user_id: int,
        product_id: int,
        quantity: int
    ) -> CartItemSchema:
        """
        設定購物車中某商品的數量。共 2 條 SQL：查商品 + UPDATE … RETURNING
        （原本 SELECT 購物車項目 → UPDATE → refresh 商品，3 條，且完全不檢查下架與庫存，
        可把數量設成超過庫存，到結帳時才失敗）。
        先 UPDATE 再檢查，讓「購物車沒有這個商品」優先回 404；檢查失敗拋 4xx，
        CommitBeforeResponseRoute 不會 commit，get_db 會 rollback 這次 UPDATE。
        庫存檢查只是提早告知：購物車不保留庫存，結帳時會在商品列鎖定後再檢查一次。
        """
        product = await product_repo.get_snapshot(db, product_id)
        item = await cart_repo.set_quantity(db, user_id, product_id, quantity)
        if item is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Cart item not found"
            )
        reason = product.unavailable_reason(quantity)
        if reason == UNAVAILABLE_INACTIVE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Product is no longer available"
            )
        if reason == UNAVAILABLE_INSUFFICIENT_STOCK:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Insufficient stock"
            )
        return CartItemSchema(
            id=item.id,
            user_id=item.user_id,
            product_id=item.product_id,
            quantity=item.quantity,
            product=product,
            subtotal=product.price * item.quantity
        )


cart_service = CartService()
