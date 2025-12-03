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
        
        cart_item = await cart_repo.add_to_cart(db, user_id, product_id, quantity)
        updated_item = await cart_repo.get_cart_item(db, user_id, product_id)
        await db.refresh(updated_item, ["product"])
        
        subtotal = updated_item.product.price * updated_item.quantity
        
        return CartItemSchema(
            id=updated_item.id,
            user_id=updated_item.user_id,
            product_id=updated_item.product_id,
            quantity=updated_item.quantity,
            product=updated_item.product,
            subtotal=subtotal
        )


cart_service = CartService()
