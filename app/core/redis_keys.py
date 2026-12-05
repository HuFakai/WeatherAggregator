from __future__ import annotations

# Redis TTL 与保留策略常量 (单一事实源)
CHANNEL_USAGE_TTL_SECONDS = 259200  # 渠道每日统计保留 3 天
DEFAULT_KEY_INVALID_TTL_SECONDS = 86400  # 渠道 Key 默认熔断时长 24 小时
CLIENT_QPM_TTL_SECONDS = 65  # 客户端 QPM 滑动分钟窗口 TTL
CLIENT_STATS_RETENTION_DAYS = 7  # 客户端统计保留 7 天
TASK_LOCK_TTL_SECONDS = 60  # Celery 任务防重锁 TTL

# 固定 Redis Key
BEAT_RELOAD_FLAG_KEY = "weather:beat:reload_flag"


def channel_usage_key(channel: str, date_str: str) -> str:
    return f"stats:usage:{channel}:{date_str}"


def channel_invalid_key(channel: str, key: str) -> str:
    return f"weather:invalid:{channel}:{key}"


def client_usage_key(key: str, date_str: str) -> str:
    return f"usage:client:{key}:{date_str}"


def client_cache_key(key: str) -> str:
    return f"cache:client_key:{key}"


def client_qpm_key(key: str, minute_bucket: int) -> str:
    return f"rate_limit:client:{key}:{minute_bucket}"


def singleflight_lock_key(city_id: str) -> str:
    return f"weather:lock:fetch:{city_id}"


def task_lock_key(channel: str, adcode: str) -> str:
    return f"weather:task:lock:{channel}:{adcode}"


def admin_session_key(jti: str) -> str:
    return f"admin:session:{jti}"


def admin_revoked_key(jti: str) -> str:
    return f"admin:session:revoked:{jti}"


def admin_login_fail_key(client_ip: str) -> str:
    return f"admin:login:fail:{client_ip}"
