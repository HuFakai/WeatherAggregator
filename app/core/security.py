import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import time
from typing import Iterable, Optional, Tuple
from fastapi import Request

from app.core.config import settings
from app.core.redis_keys import (
    admin_login_fail_key,
    admin_revoked_key,
    admin_session_key,
)


_URL_SECRET_QUERY_RE = re.compile(
    r"((?:key|ak|sk|sn|token|appsecret|appid|secret)=)([^&\s'\"]+)",
    re.IGNORECASE,
)
_CAIYUN_PATH_TOKEN_RE = re.compile(r"(/v\d+(?:\.\d+)?/)([^/\s'\"]+)(/[^/\s'\"]+/(?:daily|weather|realtime))")


def mask_secret(value: Optional[str]) -> str:
    """对密钥或敏感凭证进行日志脱敏，避免明文落盘"""
    if not value:
        return "***"
    raw = str(value).strip()
    if len(raw) <= 6:
        return "***"
    return f"{raw[:3]}***{raw[-2:]}"


def redact_url_secrets(text: object) -> str:
    """对文本或异常消息中的 URL 查询/路径密钥段进行脱敏"""
    s = str(text)
    s = _URL_SECRET_QUERY_RE.sub(lambda m: f"{m.group(1)}***", s)
    s = _CAIYUN_PATH_TOKEN_RE.sub(lambda m: f"{m.group(1)}***{m.group(3)}", s)
    return s


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _get_signing_secret() -> bytes:
    secret = settings.ADMIN_TOKEN_SECRET or f"wa-session:{settings.ADMIN_LOGIN_KEY}"
    return hashlib.sha256(secret.encode("utf-8")).digest()


def extract_client_ip(request: Request) -> str:
    """
    安全提取客户端真实 IP：
    仅当直接连接的对端 IP 属于 TRUSTED_PROXIES 时，才信任 X-Forwarded-For / X-Real-IP。
    """
    peer_ip = request.client.host if request.client else "127.0.0.1"
    if not is_ip_in_allowlist(peer_ip, settings.trusted_proxies_list):
        return peer_ip

    xff = request.headers.get("x-forwarded-for")
    if xff:
        # 从右向左跳过受信任代理，取第一个非受信任代理 IP
        candidates = [part.strip() for part in xff.split(",") if part.strip()]
        for candidate in reversed(candidates):
            if not is_ip_in_allowlist(candidate, settings.trusted_proxies_list):
                return candidate
        if candidates:
            return candidates[0]

    x_real_ip = request.headers.get("x-real-ip")
    if x_real_ip:
        return x_real_ip.strip()

    return peer_ip


def is_ip_in_allowlist(client_ip: str, allowlist: Iterable[str]) -> bool:
    """
    检查客户端 IP 是否命中允许列表（同时支持精确 IPv4/IPv6 与 CIDR 网段）
    """
    if not allowlist:
        return False
    try:
        ip_obj = ipaddress.ip_address(client_ip.strip())
    except ValueError:
        return False

    for entry in allowlist:
        rule = (entry or "").strip()
        if not rule:
            continue
        try:
            if "/" in rule:
                if ip_obj in ipaddress.ip_network(rule, strict=False):
                    return True
            else:
                if ip_obj == ipaddress.ip_address(rule):
                    return True
        except ValueError:
            continue
    return False


def validate_ip_whitelist_entries(entries: Iterable[str]) -> list[str]:
    """
    校验并规范化 IP / CIDR 列表，遇到非法项抛出 ValueError
    """
    normalized: list[str] = []
    for raw in entries:
        item = (raw or "").strip()
        if not item:
            continue
        try:
            if "/" in item:
                net = ipaddress.ip_network(item, strict=False)
                normalized.append(str(net))
            else:
                addr = ipaddress.ip_address(item)
                normalized.append(str(addr))
        except ValueError as exc:
            raise ValueError(f"无效的 IP 或 CIDR 格式: '{item}'") from exc
    return normalized


def create_admin_token(redis_client=None) -> Tuple[str, int]:
    """
    签发管理员服务端 Session/JWT Token (HS256)
    若 Redis 可用，同时写入活跃会话标记以支持主动注销。
    """
    now = int(time.time())
    ttl = settings.ADMIN_SESSION_TTL_SECONDS
    jti = secrets.token_hex(16)

    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": "admin",
        "iat": now,
        "exp": now + ttl,
        "jti": jti,
    }

    signing_input = (
        f"{_b64url_encode(json.dumps(header, separators=(',', ':')).encode('utf-8'))}."
        f"{_b64url_encode(json.dumps(payload, separators=(',', ':')).encode('utf-8'))}"
    )
    signature = hmac.new(
        _get_signing_secret(),
        signing_input.encode("ascii"),
        hashlib.sha256,
    ).digest()
    token = f"{signing_input}.{_b64url_encode(signature)}"

    if redis_client is not None:
        try:
            redis_client.setex(admin_session_key(jti), ttl, "1")
        except Exception as exc:
            from app.core.logger import logger

            logger.warning(f"写入管理员会话至 Redis 失败，降级为无状态验签: {exc}")

    return token, ttl


def verify_admin_token(token: str, redis_client=None) -> Optional[dict]:
    """
    校验管理员 JWT Token 签名、过期时间及注销状态
    """
    parts = token.split(".")
    if len(parts) != 3:
        return None

    header_b64, payload_b64, sig_b64 = parts
    signing_input = f"{header_b64}.{payload_b64}"
    expected_sig = hmac.new(
        _get_signing_secret(),
        signing_input.encode("ascii"),
        hashlib.sha256,
    ).digest()

    try:
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        return None

    if payload.get("sub") != "admin":
        return None

    exp = payload.get("exp")
    if not isinstance(exp, int) or exp < int(time.time()):
        return None

    jti = payload.get("jti")
    if redis_client is not None and jti:
        try:
            if redis_client.exists(admin_revoked_key(jti)):
                return None
        except Exception as exc:
            from app.core.logger import logger

            logger.warning(f"检查管理员会话吊销状态失败: {exc}")

    return payload


def revoke_admin_token(token: str, redis_client=None) -> bool:
    """
    注销管理员 Token，将其 jti 加入 Redis 吊销列表直至自然过期
    """
    payload = verify_admin_token(token, redis_client=None)
    if not payload or redis_client is None:
        return False

    jti = payload.get("jti")
    exp = payload.get("exp", 0)
    remaining = max(int(exp - time.time()), 60)
    if not jti:
        return False

    try:
        pipe = redis_client.pipeline()
        pipe.delete(admin_session_key(jti))
        pipe.setex(admin_revoked_key(jti), remaining, "1")
        pipe.execute()
        return True
    except Exception as exc:
        from app.core.logger import logger

        logger.warning(f"注销管理员会话失败: {exc}")
        return False


def verify_admin_secret(candidate: str) -> bool:
    """
    使用常量时间比较验证管理员密钥，防止时序侧信道攻击
    """
    expected = settings.ADMIN_LOGIN_KEY or ""
    if not expected or not candidate:
        return False
    return secrets.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def check_login_rate_limit(redis_client, client_ip: str) -> Tuple[bool, int]:
    """
    检查管理后台登录失败频率限制
    返回: (是否允许继续尝试, 剩余锁定秒数)
    """
    if redis_client is None:
        return True, 0
    key = admin_login_fail_key(client_ip)
    try:
        raw_count = redis_client.get(key)
        count = int(raw_count) if raw_count else 0
        if count >= settings.ADMIN_LOGIN_MAX_ATTEMPTS:
            ttl = redis_client.ttl(key)
            return False, max(int(ttl or settings.ADMIN_LOGIN_WINDOW_SECONDS), 1)
    except Exception as exc:
        from app.core.logger import logger

        logger.warning(f"读取登录限流状态失败: {exc}")
    return True, 0


def record_login_failure(redis_client, client_ip: str) -> None:
    if redis_client is None:
        return
    key = admin_login_fail_key(client_ip)
    try:
        pipe = redis_client.pipeline()
        pipe.incr(key)
        pipe.expire(key, settings.ADMIN_LOGIN_WINDOW_SECONDS)
        pipe.execute()
    except Exception as exc:
        from app.core.logger import logger

        logger.warning(f"记录登录失败次数失败: {exc}")


def clear_login_failures(redis_client, client_ip: str) -> None:
    if redis_client is None:
        return
    try:
        redis_client.delete(admin_login_fail_key(client_ip))
    except Exception as exc:
        from app.core.logger import logger

        logger.warning(f"清理登录失败计数失败: {exc}")
