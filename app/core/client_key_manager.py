import json
import uuid
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from app.core.config import settings
from app.core.db import db_manager
from app.core.logger import logger
from app.core.redis_keys import (
    CLIENT_QPM_TTL_SECONDS,
    CLIENT_STATS_RETENTION_DAYS,
    client_cache_key,
    client_qpm_key,
    client_usage_key,
)
from app.core.security import is_ip_in_allowlist, mask_secret, validate_ip_whitelist_entries
from app.core.timezone import get_beijing_now, get_beijing_today_str
from app.models.client_key import ClientKey


class ClientKeyManager:
    """
    客户端密钥管理器
    负责密钥的 CRUD、Redis 短期缓存与调用统计
    """

    COLLECTION = "client_keys"
    STATS_RETENTION_DAYS = CLIENT_STATS_RETENTION_DAYS

    def __init__(self):
        self.db = db_manager.get_db()
        self.redis = db_manager.get_redis()

    def _invalidate_key_cache(self, *keys: str) -> None:
        valid_keys = [client_cache_key(k) for k in keys if k]
        if not valid_keys or self.redis is None:
            return
        try:
            self.redis.delete(*valid_keys)
        except Exception as exc:
            logger.warning(f"清理客户端 Key 缓存失败: {exc}")

    def _get_client_key_doc(self, key: str) -> Optional[dict]:
        cache_key = client_cache_key(key)
        if self.redis is not None:
            try:
                cached = self.redis.get(cache_key)
                if isinstance(cached, bytes):
                    cached = cached.decode("utf-8")
                if isinstance(cached, str) and cached:
                    return json.loads(cached)
            except Exception:
                pass

        doc = self.db[self.COLLECTION].find_one({"key": key})
        if not doc:
            return None

        if self.redis is not None:
            try:
                cache_payload = {k: v for k, v in doc.items() if k != "_id"}
                self.redis.setex(
                    cache_key,
                    settings.KEY_CACHE_TTL_SECONDS,
                    json.dumps(cache_payload, default=str),
                )
            except Exception as exc:
                logger.warning(f"写入客户端 Key 缓存失败: {exc}")
        return doc

    def create_key(self, name: str) -> ClientKey:
        """
        创建新密钥
        """
        key_str = f"ck_{uuid.uuid4().hex[:16]}"
        client_key = ClientKey(
            key=key_str,
            name=name,
            created_at=get_beijing_now(),
        )
        self.db[self.COLLECTION].insert_one(client_key.model_dump())
        logger.info(f"Created new client key: {name} ({mask_secret(key_str)})")
        return client_key

    def delete_key(self, key: str) -> bool:
        """
        删除密钥并清理 Redis 统计与缓存
        """
        result = self.db[self.COLLECTION].delete_one({"key": key})
        if result.deleted_count > 0:
            logger.info(f"Deleted client key: {mask_secret(key)}")
            try:
                today = get_beijing_now()
                pipe = self.redis.pipeline()
                for i in range(self.STATS_RETENTION_DAYS + 1):
                    date = today - timedelta(days=i)
                    date_str = date.strftime("%Y-%m-%d")
                    pipe.delete(client_usage_key(key, date_str))
                pipe.delete(client_cache_key(key))
                pipe.execute()
                logger.info(f"Cleaned up Redis stats for client key: {mask_secret(key)}")
            except Exception as exc:
                logger.error(f"Failed to clean up Redis stats for {mask_secret(key)}: {exc}")
            return True
        return False

    def update_key(self, key: str, data: dict, new_key: Optional[str] = None) -> tuple[bool, str]:
        """
        更新密钥配置，支持修改密钥字符串并迁移 Redis 统计数据
        """
        doc = self.db[self.COLLECTION].find_one({"key": key})
        if not doc:
            return False, "原密钥不存在"

        update_payload = data.copy()
        if "ip_whitelist" in update_payload and update_payload["ip_whitelist"] is not None:
            try:
                update_payload["ip_whitelist"] = validate_ip_whitelist_entries(update_payload["ip_whitelist"])
            except ValueError as exc:
                return False, str(exc)

        if new_key and new_key != key:
            existing = self.db[self.COLLECTION].find_one({"key": new_key})
            if existing:
                return False, f"密钥 '{new_key}' 已存在，请使用其他值"
            update_payload["key"] = new_key

        if not update_payload:
            return True, ""

        result = self.db[self.COLLECTION].update_one(
            {"key": key},
            {"$set": update_payload},
        )
        if result.matched_count == 0:
            return False, "密钥更新失败"

        self._invalidate_key_cache(key, new_key or "")

        if new_key and new_key != key:
            try:
                today = get_beijing_now()
                read_pipe = self.redis.pipeline()
                dates = [
                    (today - timedelta(days=i)).strftime("%Y-%m-%d")
                    for i in range(self.STATS_RETENTION_DAYS + 1)
                ]
                for d in dates:
                    old_k = client_usage_key(key, d)
                    read_pipe.get(old_k)
                    read_pipe.ttl(old_k)
                res = read_pipe.execute()

                write_pipe = self.redis.pipeline()
                for idx, d in enumerate(dates):
                    val = res[idx * 2]
                    ttl = res[idx * 2 + 1]
                    if val is not None:
                        new_k = client_usage_key(new_key, d)
                        old_k = client_usage_key(key, d)
                        exp = ttl if ttl > 0 else 86400 * self.STATS_RETENTION_DAYS
                        write_pipe.setex(new_k, exp, val)
                        write_pipe.delete(old_k)
                write_pipe.execute()
                logger.info(f"成功将客户端密钥调用统计从 {mask_secret(key)} 迁移至 {mask_secret(new_key)}")
            except Exception as exc:
                logger.error(f"迁移 Redis 统计失败 ({mask_secret(key)} -> {mask_secret(new_key)}): {exc}")

        logger.info(f"Updated client key: {mask_secret(key)} -> {mask_secret(new_key or key)}")
        return True, ""

    def validate_access(self, key: str, ip: str) -> tuple[bool, str]:
        """
        验证访问权限 (Key有效性 + IP白名单 + 速率限制)
        """
        doc = self._get_client_key_doc(key)
        if not doc:
            return False, "Invalid API Key"

        client_key = ClientKey(**doc)

        if client_key.ip_whitelist_enabled:
            if not is_ip_in_allowlist(ip, client_key.ip_whitelist):
                logger.warning(f"IP {ip} blocked for key {mask_secret(key)}")
                return False, "IP not allowed"

        if client_key.qpm_limit > 0:
            current_minute = int(get_beijing_now().timestamp() // 60)
            rate_key = client_qpm_key(key, current_minute)

            pipe = self.redis.pipeline()
            pipe.incr(rate_key)
            pipe.expire(rate_key, CLIENT_QPM_TTL_SECONDS)
            results = pipe.execute()
            current_count = results[0]

            if current_count > client_key.qpm_limit:
                logger.warning(
                    f"Rate limit exceeded for key {mask_secret(key)} (Limit: {client_key.qpm_limit}, Current: {current_count})"
                )
                return False, "Rate limit exceeded"

        return True, ""

    def list_keys(self) -> List[ClientKey]:
        """
        列出所有密钥
        """
        cursor = self.db[self.COLLECTION].find().sort("created_at", -1)
        return [ClientKey(**doc) for doc in cursor]

    def track_usage(self, key: str):
        """
        记录调用次数 (Redis，按北京时间天切分)
        """
        today = get_beijing_today_str()
        redis_key = client_usage_key(key, today)

        pipe = self.redis.pipeline()
        pipe.incr(redis_key)
        pipe.expire(redis_key, timedelta(days=self.STATS_RETENTION_DAYS))
        pipe.execute()

    def get_stats(self, key: str) -> Dict[str, int]:
        """
        使用 Redis Pipeline 批量获取最近 7 天统计数据 (按北京时间回溯)
        """
        today = get_beijing_now()
        dates = [(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(self.STATS_RETENTION_DAYS)]

        pipe = self.redis.pipeline()
        for date_str in dates:
            pipe.get(client_usage_key(key, date_str))
        values = pipe.execute()

        stats: Dict[str, int] = {}
        for date_str, raw_val in zip(dates, values):
            try:
                stats[date_str] = int(raw_val) if raw_val else 0
            except (TypeError, ValueError):
                stats[date_str] = 0
        return stats


client_key_manager = ClientKeyManager()
