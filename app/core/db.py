from contextlib import contextmanager
from urllib.parse import quote_plus
from pymongo import MongoClient
from redis import Redis
from app.core.config import settings
from app.core.logger import logger

_mongo_client = None
_redis_client = None


def get_mongo_uri(host=None, port=None):
    h = host or settings.MONGO_HOST
    p = port or settings.MONGO_PORT
    if settings.MONGO_USER and settings.MONGO_PASS:
        user = quote_plus(settings.MONGO_USER)
        pwd = quote_plus(settings.MONGO_PASS)
        return f"mongodb://{user}:{pwd}@{h}:{p}/{settings.AUTH_DB}?authSource={settings.AUTH_DB}"
    return f"mongodb://{h}:{p}/{settings.MONGO_DB}"


def get_redis_uri_str(host=None, port=None):
    h = host or settings.REDIS_HOST
    p = port or settings.REDIS_PORT
    if settings.REDIS_PASS:
        pwd = quote_plus(settings.REDIS_PASS)
        return f"redis://:{pwd}@{h}:{p}/0"
    return f"redis://{h}:{p}/0"

def get_db_client():
    """
    获取 MongoDB 客户端 (单例模式)
    """
    global _mongo_client
    
    if _mongo_client:
        return _mongo_client

    uri = get_mongo_uri()
    logger.info(f"正在直接连接 MongoDB: {settings.MONGO_HOST}:{settings.MONGO_PORT}/{settings.MONGO_DB}")
    _mongo_client = MongoClient(
        uri,
        minPoolSize=settings.MONGO_MIN_POOL_SIZE,
        maxPoolSize=settings.MONGO_MAX_POOL_SIZE
    )
    return _mongo_client

def get_redis_client():
    """
    获取 Redis 客户端 (单例模式)
    """
    global _redis_client
    
    if _redis_client:
        return _redis_client

    logger.info(f"正在直接连接 Redis: {settings.REDIS_HOST}:{settings.REDIS_PORT}")
    _redis_client = Redis(
        host=settings.REDIS_HOST,
        port=settings.REDIS_PORT,
        password=settings.REDIS_PASS or None,
        db=0,
        max_connections=settings.REDIS_MAX_CONNECTIONS,
        socket_connect_timeout=5,
        socket_timeout=5,
    )
    return _redis_client

def get_redis_uri():
    """
    获取 Redis URI (用于 Celery)
    """
    return get_redis_uri_str()

def get_db():
    """
    获取数据库实例
    """
    client = get_db_client()
    return client[settings.MONGO_DB]

def close_db():
    """
    关闭数据库连接
    """
    global _mongo_client, _redis_client
    
    if _mongo_client:
        _mongo_client.close()
        _mongo_client = None
        logger.info("MongoDB 连接已关闭。")
    
    if _redis_client:
        _redis_client.close()
        _redis_client = None
        logger.info("Redis 连接已关闭。")


def ensure_indexes():
    """
    幂等确保 MongoDB 核心集合索引存在
    """
    try:
        db = get_db()
        db.client_keys.create_index("key", unique=True, background=True)
        db.cities.create_index("name", background=True)
        db.cities.create_index("adcode", background=True)
        db.cities.create_index("is_active", background=True)
        logger.info("MongoDB 核心索引校验完成。")
    except Exception as exc:
        logger.warning(f"MongoDB 索引初始化跳过或失败: {exc}")

@contextmanager
def db_session():
    """
    上下文管理器，用于脚本或临时任务
    """
    try:
        yield get_db()
    finally:
        pass

class DBManager:
    """
    数据库管理器适配器
    """
    def get_db(self):
        return get_db()
        
    def get_redis(self):
        return get_redis_client()

db_manager = DBManager()

