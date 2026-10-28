"""auth.password 测试:bcrypt 哈希可验证、错误密码拒绝、盐随机。"""

import pytest

from server.auth.password import hash_password, verify_password


# 往返:hash 后能验回原密码
@pytest.mark.parametrize("password", ["password123", "pässwörd-你好"])
def test_hash_verify_roundtrip(password):
    hashed = hash_password(password)
    assert verify_password(password, hashed)


# 错误密码必须验证失败(登录 401 的依据)
def test_wrong_password_rejected():
    hashed = hash_password("password123")
    assert not verify_password("password124", hashed)


# 盐随机:同一密码两次哈希结果不同,库中不存明文也不存可彩虹表对照的固定值
def test_salt_random_per_hash():
    assert hash_password("password123") != hash_password("password123")
