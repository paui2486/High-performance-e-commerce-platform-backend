from app.utils.security import verify_password, get_password_hash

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
