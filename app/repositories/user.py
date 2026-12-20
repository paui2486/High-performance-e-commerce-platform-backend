from typing import List, Optional, Sequence
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.user import User
from app.repositories.base import BaseRepository


class UserRepository(BaseRepository[User]):
    def __init__(self):
        super().__init__(User)
    
    async def get_by_email(self, db: AsyncSession, *, email: str) -> Optional[User]:
        result = await db.execute(select(User).where(User.email == email))
        return result.scalar_one_or_none()
    
    async def get_by_username(self, db: AsyncSession, *, username: str) -> Optional[User]:
        result = await db.execute(select(User).where(User.username == username))
        return result.scalar_one_or_none()

    async def get_active_many(self, db: AsyncSession, ids: Sequence[int]) -> List[User]:
        """多位使用者一次查詢（秒殺開賣前預熱使用者快取）；停用的帳號不回傳。"""
        if not ids:
            return []
        result = await db.execute(select(User).where(User.id.in_(ids), User.is_active.is_(True)))
        return list(result.scalars().all())


user_repo = UserRepository()
