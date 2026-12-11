from decimal import Decimal
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import HTTPException, status
from app.repositories.cart import cart_repo
from app.repositories.product import product_repo
from app.schemas.cart import Cart, CartItem as CartItemSchema


class CartService:
    @staticmethod
    async def get_user_cart(db: AsyncSession, user_id: int) -> Cart:
        cart_items = await cart_repo.get_user_cart_items(db, user_id)
        
        cart_items_with_subtotal = []
        total_amount = Decimal('0.00')
        
        for item in cart_items:
            if not item.product.is_active:
                continue
            
            subtotal = item.product.price * item.quantity
            
            cart_item_schema = CartItemSchema(
                id=item.id,
                user_id=item.user_id,
                product_id=item.product_id,
                quantity=item.quantity,
                product=item.product,
                subtotal=subtotal
            )
            
            cart_items_with_subtotal.append(cart_item_schema)
            total_amount += subtotal
        
        return Cart(items=cart_items_with_subtotal, total_amount=total_amount)
    
    @staticmethod
    async def add_to_cart(
        db: AsyncSession, 
        user_id: int, 
        product_id: int, 
        quantity: int
    ) -> CartItemSchema:
        product = await product_repo.get(db, id=product_id)
        if not product or not product.is_active:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product not found or inactive"
            )
        
        if product.stock_quantity < quantity:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Insufficient stock"
            )
        
        # 共 2 條 SQL：查商品 + 原子 upsert（原本 6 條）
        item = await cart_repo.add_quantity(db, user_id, product_id, quantity)

        # 以累加後的「購物車總數量」檢查庫存（原本只檢查這次加入的數量，可以分多次加超過庫存）。
        # 拋出 4xx 時 CommitBeforeResponseRoute 不會 commit，get_db 會 rollback 這次 upsert。
        if item.quantity > product.stock_quantity:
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
