import pytest
from app.utils.security import (
    verify_password, get_password_hash, verify_password_async, get_password_hash_async,
)

def test_password_hashing():
    password = "secret_password"
    hashed = get_password_hash(password)

    assert hashed != password
    assert verify_password(password, hashed) is True
    assert verify_password("wrong_password", hashed) is False

def test_password_hashing_randomness():
    password = "secret_password"
    hashed1 = get_password_hash(password)
    hashed2 = get_password_hash(password)

    assert hashed1 != hashed2


@pytest.mark.asyncio
async def test_password_hashing_async():
    hashed = await get_password_hash_async("secret_password")
    assert await verify_password_async("secret_password", hashed) is True
    assert await verify_password_async("wrong_password", hashed) is False
    # interoperable with the sync version
    assert verify_password("secret_password", hashed) is True
