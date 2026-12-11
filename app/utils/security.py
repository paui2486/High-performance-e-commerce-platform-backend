from datetime import datetime, timedelta
from typing import Any, Union, Optional
from jose import jwt, JWTError
import bcrypt
from app.config import get_settings
import secrets
from starlette.concurrency import run_in_threadpool

settings = get_settings()


def create_access_token(subject: Union[str, Any], expires_delta: timedelta = None) -> str:
    """建立 access token"""
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES)
    
    # 將 subject 轉換為整數再轉字串（確保格式一致）
    # jti：token 的唯一識別碼，登出時以它列入黑名單（app/dependencies/auth.py）
    to_encode = {"exp": expire, "sub": str(int(subject)), "type": "access", "jti": secrets.token_urlsafe(16)}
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


async def verify_password_async(plain_password: str, hashed_password: str) -> bool:
    """
    非阻塞版本的密碼驗證。
    bcrypt (cost=12) 每次約 240 ms 的 CPU 運算，若在 async 函式中直接呼叫，
    會卡住整個 worker 的 event loop，連 /health 都會被拖慢。
    丟到 threadpool 執行（bcrypt 運算期間會釋放 GIL）。
    """
    return await run_in_threadpool(verify_password, plain_password, hashed_password)


async def get_password_hash_async(password: str) -> str:
    """非阻塞版本的密碼雜湊，理由同 verify_password_async。"""
    return await run_in_threadpool(get_password_hash, password)
