"""JWT 签发与解析:HS256;白名单语义之外的第二道闸(exp)。"""

import time
import uuid

import jwt


def issue_token(secret: str, user_id: str, ttl_secs: int) -> str:
    """签发 {sub, jti, exp};jti 是会话在白名单里的锚点。"""
    payload = {"sub": user_id, "jti": uuid.uuid4().hex, "exp": int(time.time()) + ttl_secs}
    return jwt.encode(payload, secret, algorithm="HS256")


def issue_a2a_token(secret: str, user_id: str, ttl_secs: int = 300) -> str:
    """签发站内 A2A 编排调用专用短时效 Bearer JWT(typ='a2a',含 sub=user_id)。"""
    payload = {"sub": user_id, "typ": "a2a", "jti": uuid.uuid4().hex, "exp": int(time.time()) + ttl_secs}
    return jwt.encode(payload, secret, algorithm="HS256")


def parse_token(secret: str, token: str) -> dict:
    """验签 + 过期校验;坏签名/过期抛 jwt 异常,由调用方转 401。"""
    return jwt.decode(token, secret, algorithms=["HS256"])
