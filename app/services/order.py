from decimal import Decimal
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import HTTPException, status
from app.repositories.order import order_repo
from app.repositories.cart import cart_repo
from app.repositories.product import product_repo
from app.models.order import OrderStatus, PaymentStatus
from app.schemas.order import Order, OrderCreate


class OrderService:
    @staticmethod
    async def create_order_from_cart(
        db: AsyncSession, 
        user_id: int, 
        order_in: OrderCreate
    ) -> Order:
        cart_items = await cart_repo.get_user_cart_items(db, user_id)
        
        if not cart_items:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cart is empty"
            )
        
        total_amount = Decimal('0.00')
        order_items_data = []
        
        for cart_item in cart_items:
            product = cart_item.product
            
            if not product.is_active:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Product '{product.name}' is no longer available"
                )
            
            if product.stock_quantity < cart_item.quantity:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Insufficient stock for product '{product.name}'"
                )
            
            item_total = product.price * cart_item.quantity
            total_amount += item_total
            
            order_items_data.append({
                "product_id": cart_item.product_id,
                "quantity": cart_item.quantity,
                "unit_price": product.price,
                "total_price": item_total
            })
        
        order_data = {
            "buyer_id": user_id,
            "total_amount": total_amount,
            "status": OrderStatus.PENDING,
            "payment_status": PaymentStatus.PENDING,
            "shipping_address": order_in.shipping_address,
            "notes": order_in.notes
        }
        
        # 先扣庫存再建立訂單：上面的檢查只是 fast-fail，真正的把關在 decrease_stock。
        # 依 product_id 排序取得 row lock，避免多商品訂單之間互相 deadlock。
        # 任何一項扣減失敗即拋出例外，get_db 會 rollback 整筆交易（含已扣的其他商品）。
        for cart_item in sorted(cart_items, key=lambda c: c.product_id):
            ok = await product_repo.decrease_stock(db, cart_item.product_id, cart_item.quantity)
            if not ok:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Insufficient stock for product '{cart_item.product.name}'"
                )
        
        order = await order_repo.create_order_with_items(db, order_data, order_items_data)
        
        await cart_repo.clear_cart(db, user_id)
        
        return await order_repo.get_order_with_items(db, order.id)
    
    @staticmethod
    async def simulate_payment(db: AsyncSession, order_id: int, user_id: int) -> Order:
        order = await order_repo.get_order_with_items(db, order_id)
        
        if not order or order.buyer_id != user_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found"
            )
        
        if order.status != OrderStatus.PENDING:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Order cannot be paid"
            )
        
        update_data = {
            "status": OrderStatus.PAID,
            "payment_status": PaymentStatus.COMPLETED
        }
        
        updated_order = await order_repo.update(db, db_obj=order, obj_in=update_data)
        return await order_repo.get_order_with_items(db, updated_order.id)


order_service = OrderService()
