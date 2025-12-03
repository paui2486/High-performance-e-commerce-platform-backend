from typing import Optional
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_read_db, redis_client
from app.repositories.user import user_repo
from app.utils.security import decode_token
from app.models.user import User

security = HTTPBearer()


class AuthService:
    @staticmethod
    async def get_current_user(
        credentials: HTTPAuthorizationCredentials = Depends(security),
        db: AsyncSession = Depends(get_read_db)
    ) -> User:
        credentials_exception = HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
        
        token = credentials.credentials
        payload = decode_token(token)
        
        if payload is None or payload.get("type") != "access":
            raise credentials_exception
        
        user_id: int = payload.get("sub")
        if user_id is None:
            raise credentials_exception
        
        blacklisted = await redis_client.get(f"blacklist:{token}")
        if blacklisted:
            raise credentials_exception
        
        user = await user_repo.get(db, id=user_id)
        if user is None:
            raise credentials_exception
        
        return user
    
    @staticmethod
    async def get_current_active_user(
        current_user: User = Depends(get_current_user)
    ) -> User:
        if not current_user.is_active:
            raise HTTPException(status_code=400, detail="Inactive user")
        return current_user
    
    @staticmethod
    def require_role(required_role: str):
        async def role_checker(current_user: User = Depends(get_current_active_user)) -> User:
            if current_user.role != required_role:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Insufficient permissions"
                )
            return current_user
        return role_checker
    
    @staticmethod
    async def revoke_token(token: str):
        payload = decode_token(token)
        if payload:
            exp = payload.get("exp")
            if exp:
                import time
                remaining_time = exp - int(time.time())
                if remaining_time > 0:
                    await redis_client.setex(f"blacklist:{token}", remaining_time, "1")


auth_service = AuthService()
