from datetime import datetime, timedelta
from typing import Any, Union, Optional
from jose import jwt, JWTError
import bcrypt
from app.config import get_settings
import secrets

settings = get_settings()


def create_access_token(subject: Union[str, Any], expires_delta: timedelta = None) -> str:
    """建立 access token"""
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES)
    
    # 將 subject 轉換為整數再轉字串（確保格式一致）
    to_encode = {"exp": expire, "sub": str(int(subject)), "type": "access"}
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt


def create_refresh_token(subject: Union[str, Any], expires_delta: timedelta = None) -> str:
    """建立 refresh token"""
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(days=settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS)
    
    jti = secrets.token_urlsafe(32)
    to_encode = {"exp": expire, "sub": str(int(subject)), "type": "refresh", "jti": jti}
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """
    驗證密碼
    使用 bcrypt 直接實作，不使用 passlib
    """
    try:
        password_bytes = plain_password.encode('utf-8')
        hashed_bytes = hashed_password.encode('utf-8')
        return bcrypt.checkpw(password_bytes, hashed_bytes)
    except Exception as e:
        print(f"❌ 密碼驗證錯誤: {e}")
        return False


def get_password_hash(password: str) -> str:
    """
    雜湊密碼
    使用 bcrypt 直接實作，不使用 passlib
    """
    try:
        password_bytes = password.encode('utf-8')
        salt = bcrypt.gensalt(rounds=12)
        hashed = bcrypt.hashpw(password_bytes, salt)
        return hashed.decode('utf-8')
    except Exception as e:
        print(f"❌ 密碼雜湊錯誤: {e}")
        raise


def decode_token(token: str) -> Optional[dict]:
    """
    解碼 JWT token
    自動將 sub 轉換為整數
    """
    try:
        payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
        
        # 將 sub 轉換為整數（如果存在）
        if 'sub' in payload:
            try:
                payload['sub'] = int(payload['sub'])
            except (ValueError, TypeError):
                pass  # 如果無法轉換，保持原樣
        
        return payload
    except JWTError:
        return None
