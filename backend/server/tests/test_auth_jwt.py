"""auth.jwt 测试:签发 → 解析往返、坏签名拒绝、过期拒绝。"""

import pytest

from server.auth.jwt import issue_token, parse_token

SECRET = "test-secret-0123456789abcdef0123456789"


# 往返:签发的 token 能解析回 sub / jti(jti 每次唯一,登出撤销的锚点)
def test_issue_parse_roundtrip():
    token = issue_token(SECRET, "user-1", 7200)
    payload = parse_token(SECRET, token)
    assert payload["sub"] == "user-1"
    assert payload["jti"]


# 坏签名(换了 secret 的 token)必须拒绝,不能当有效会话
@pytest.mark.parametrize("ttl", [7200, -1])
def test_bad_secret_rejected(ttl):
    token = issue_token("other-secret-0123456789abcdef01234567", "user-1", ttl)
    with pytest.raises(Exception):
        parse_token(SECRET, token)


# 过期(exp 在过去)必须拒绝 —— 纵深防御,白名单之外的第二道闸
def test_expired_token_rejected():
    token = issue_token(SECRET, "user-1", -1)
    with pytest.raises(Exception):
        parse_token(SECRET, token)
