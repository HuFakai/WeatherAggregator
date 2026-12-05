import random
from typing import Optional, List, Dict
from pymongo.database import Database
from redis import Redis
from datetime import datetime, timedelta
from app.core.logger import logger
from app.core.security import mask_secret
from app.core.redis_keys import (
    CHANNEL_USAGE_TTL_SECONDS,
    DEFAULT_KEY_INVALID_TTL_SECONDS,
    channel_invalid_key,
    channel_usage_key,
)
from app.core.timezone import get_beijing_now, get_beijing_today_str

class KeyManager: # Renamed from RandomKeyManager to generic KeyManager if preferred, but keeping class name for compatibility
    """
    Key 管理器
    负责管理多渠道 API Key 的负载均衡、限流检查、故障屏蔽及统计
    """
    
    def __init__(self, mongo_db: Database, redis_client: Redis):
        self.db = mongo_db
        self.redis = redis_client

    def get_key(self, channel_name: str) -> Optional[str]:
        """
        获取一个可用的 API Key
        """
        # 1. 从 MongoDB 读取渠道配置
        config = self.db.channel_configs.find_one({"_id": channel_name})
        if not config or "keys_pool" not in config:
            logger.warning(f"[{channel_name}] 未找到配置或 keys_pool")
            return None

        keys_pool: List[Dict] = config["keys_pool"]
        valid_keys = []

        for key_info in keys_pool:
            key = key_info.get("key")
            daily_limit = key_info.get("daily_limit", 0)
            status = key_info.get("status")

            # 2. 过滤掉非 active 状态的 Key
            if status != "active":
                continue

            # 3. 检查 Redis 中是否被标记为 invalid
            invalid_key = channel_invalid_key(channel_name, key)
            if self.redis.exists(invalid_key):
                continue

            # 4. 检查 Redis 中是否超过每日限额 (以北京时间为准)
            today = get_beijing_today_str()
            usage_key = channel_usage_key(channel_name, today)
            current_usage = self.redis.hget(usage_key, key)
            
            if current_usage and int(current_usage) >= daily_limit:
                # logger.debug(f"[{channel_name}] Key {key} 已达今日限额 ({current_usage}/{daily_limit})")
                continue

            valid_keys.append(key)

        if not valid_keys:
            logger.warning(f"[{channel_name}] 无可用 Key")
            return None

        # 5. 随机选择一个 Key
        selected_key = random.choice(valid_keys)
        
        # 6. 记录使用统计 (调用次数)
        self.record_usage(channel_name, selected_key)
        
        return selected_key

    def record_usage(self, channel_name: str, key: str):
        """
        记录 Key 的每日调用次数 (以北京时间切分天)
        保留 3 天数据
        Redis Key: stats:usage:{channel}:{date} -> Hash {key: count}
        """
        today = get_beijing_today_str()
        redis_key = channel_usage_key(channel_name, today)
        
        try:
            pipe = self.redis.pipeline()
            pipe.hincrby(redis_key, key, 1)
            pipe.expire(redis_key, CHANNEL_USAGE_TTL_SECONDS)  # 3 天过期
            pipe.execute()
        except Exception as e:
            logger.error(f"记录统计失败: {e}")

    def mark_invalid(self, channel_name: str, key: str, duration: int = DEFAULT_KEY_INVALID_TTL_SECONDS, until_midnight: bool = False):
        """
        将 Key 标记为失效
        
        参数:
            duration: 失效时长(秒)，默认 24 小时
            until_midnight: 是否失效直到当天午夜 (用于每日限额耗尽的情况，以北京时间计算)
        """
        invalid_key = channel_invalid_key(channel_name, key)
        
        if until_midnight:
            now = get_beijing_now()
            # 计算距离北京时间明天 00:00:00 的秒数
            tomorrow = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            duration = int((tomorrow - now).total_seconds())
            # 至少保留 60 秒，避免边界情况
            duration = max(duration, 60)
            
        try:
            self.redis.setex(invalid_key, duration, "1")
            logger.warning(f"[{channel_name}] Key {mask_secret(key)} 已标记为失效，时长 {duration}s (直到午夜: {until_midnight})")
        except Exception as e:
            logger.error(f"标记 Key 失效失败: {e}")

    def delete_key_stats(self, channel_name: str, key: str):
        """
        清理 Key 的统计数据 (按北京时间清理过去 4 天)
        """
        try:
            today = get_beijing_now()
            pipe = self.redis.pipeline()
            # 统计数据保留3天，清理过去4天以防万一
            for i in range(4):
                date = today - timedelta(days=i)
                date_str = date.strftime("%Y-%m-%d")
                redis_key = channel_usage_key(channel_name, date_str)
                pipe.hdel(redis_key, key)
            
            # 同时清理 invalid 标记
            invalid_key = channel_invalid_key(channel_name, key)
            pipe.delete(invalid_key)
            
            pipe.execute()
            logger.info(f"[{channel_name}] Cleaned up Redis stats for key: {mask_secret(key)}")
        except Exception as e:
            logger.error(f"[{channel_name}] Failed to clean up Redis stats for {mask_secret(key)}: {e}")

# 兼容旧代码引用
RandomKeyManager = KeyManager

