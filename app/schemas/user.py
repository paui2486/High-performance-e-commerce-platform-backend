from pydantic import BaseModel, EmailStr, field_validator
from typing import Optional
from app.models.user import UserRole


MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_BYTES = 72     # bcrypt 只使用前 72 bytes，超過的部分會被默默忽略


def _check_password_length(v: str) -> str:
    if len(v) < MIN_PASSWORD_LENGTH:
        raise ValueError(f'密碼長度至少需要 {MIN_PASSWORD_LENGTH} 個字元')
    return v


class UserBase(BaseModel):
    email: EmailStr
    username: str
    full_name: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    role: UserRole = UserRole.BUYER


class UserCreate(UserBase):
    password: str

    @field_validator('role')
    @classmethod
    def validate_role(cls, v):
        # 註冊是公開 API：不能讓任何人自行註冊成管理員（由管理員或 app/jobs/set_user_role.py 指定）
        if v not in (UserRole.BUYER, UserRole.SELLER):
            raise ValueError('註冊時只能選擇 buyer 或 seller')
        return v

    @field_validator('password')
    @classmethod
    def validate_password(cls, v):
        return _check_password_length(v)


class UserUpdate(BaseModel):
    full_name: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None


class UserInDB(UserBase):
    id: int
    is_active: bool
    is_verified: bool
    
    class Config:
        from_attributes = True


class User(UserInDB):
    pass


class AuthUser(User):
    """
    已登入的使用者（get_current_user 的結果，也是使用者快取的格式）。token_version 只供內部比對，不出現在 API 回應。
    刻意沒有預設值：缺少這個欄位的舊版快取視為未命中，不會把已失效的 token 當成有效。
    """
    token_version: int


class _NewPassword(BaseModel):
    new_password: str

    @field_validator('new_password')
    @classmethod
    def validate_new_password(cls, v):
        if len(v.encode('utf-8')) > MAX_PASSWORD_BYTES:
            raise ValueError(f'密碼不可超過 {MAX_PASSWORD_BYTES} bytes（英數字 1 byte，中文字 3 bytes）')
        return _check_password_length(v)


class PasswordChange(_NewPassword):
    current_password: str


class TemporaryPasswordExchange(_NewPassword):
    username: str
    temporary_password: str

    @field_validator('temporary_password')
    @classmethod
    def strip_temporary_password(cls, v):
        return v.strip()        # 複製貼上常多帶空白；臨時密碼本身不含空白


class Token(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class TokenPayload(BaseModel):
    sub: Optional[int] = None
