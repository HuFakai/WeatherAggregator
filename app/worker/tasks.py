import random
import uuid
import requests

from app.celery_app import celery_app
from app.core.city_manager import CityManager
from app.core.db import get_db, get_redis_client
from app.core.logger import logger
from app.core.redis_keys import TASK_LOCK_TTL_SECONDS, task_lock_key
from app.services.weather_service import save_weather_data
from app.worker.fetchers import FetcherRegistry


def get_fetcher(channel_name):
    return FetcherRegistry.get_fetcher(channel_name)


@celery_app.task(
    name="update_city_weather",
    acks_late=True,
    autoretry_for=(requests.RequestException,),
    retry_backoff=True,
    retry_backoff_max=60,
    max_retries=3,
)
def update_city_weather(city_identifier: str, channel_name: str):
    """
    Celery 异步任务: 更新指定城市和渠道的天气数据
    使用 Celery countdown 替代同步 sleep，并增加 Redis 任务防重锁与瞬态网络自动重试
    """
    logger.info(f"开始更新城市: {city_identifier}, 渠道: {channel_name}")

    db = get_db()
    redis_client = get_redis_client()

    city_info = CityManager(db).resolve_city(city_identifier)
    if not city_info:
        logger.warning(f"城市未找到: {city_identifier}")
        return

    adcode = city_info["_id"]
    city_name = city_info.get("name", adcode)
    logger.info(f"解析城市: {city_identifier} -> {adcode} ({city_name})")

    fetcher = get_fetcher(channel_name)
    if not fetcher:
        logger.error(f"不支持的渠道: {channel_name}")
        return

    lock_key = task_lock_key(channel_name, adcode)
    lock_token = uuid.uuid4().hex
    lock_acquired = False
    try:
        lock_acquired = bool(redis_client.set(lock_key, lock_token, nx=True, ex=TASK_LOCK_TTL_SECONDS))
    except Exception as exc:
        logger.warning(f"获取 Celery 防重锁失败 ({lock_key}): {exc}")
        lock_acquired = True

    if not lock_acquired:
        logger.info(f"[{channel_name}] 城市 {adcode} 正在被其他 Worker 采集，跳过重复任务")
        return

    try:
        raw_data = fetcher.fetch(adcode)
        standard_weather_list = fetcher.normalize(raw_data)
        save_weather_data(
            city_id=adcode,
            city_name=city_name,
            new_data={channel_name: [w.model_dump() for w in standard_weather_list]},
            db=db,
            adcode=city_info.get("adcode") or adcode,
        )
    except requests.RequestException:
        # 交由 Celery autoretry_for 进行指数退避重试
        raise
    except Exception as exc:
        logger.error(f"任务失败 {adcode} ({channel_name}): {exc}")
    finally:
        if lock_acquired:
            try:
                cur = redis_client.get(lock_key)
                if cur and (cur.decode("utf-8") if isinstance(cur, bytes) else cur) == lock_token:
                    redis_client.delete(lock_key)
            except Exception:
                pass


@celery_app.task(name="trigger_channel_update")
def trigger_channel_update(channel_name: str):
    """
    触发指定渠道的全量更新任务 (通过 countdown 非阻塞分散投递，避免占用 Worker 槽位 sleep)
    """
    logger.info(f"TRIGGER_START: 触发渠道更新: {channel_name}")

    try:
        db = get_db()
        wait_min = 1.0
        wait_max = 3.0
        channel_config = db.channel_configs.find_one({"_id": channel_name})
        if channel_config:
            wait_min = float(channel_config.get("wait_min", 1.0))
            wait_max = float(channel_config.get("wait_max", 3.0))
        if wait_max < wait_min:
            wait_max = wait_min

        cities = list(db.cities.find({"is_active": True}).sort("_id", 1))
        total_cities = len(cities)
        logger.info(f"[{channel_name}] 发现 {total_cities} 个启用城市")

        count = 0
        for city in cities:
            city_id = city["_id"]
            delay = round(random.uniform(wait_min, wait_max), 2)
            update_city_weather.apply_async(args=(city_id, channel_name), countdown=delay)
            count += 1

        logger.info(f"TRIGGER_END: 已触发 {count}/{total_cities} 个任务，渠道: {channel_name}")
    except Exception as exc:
        logger.error(f"TRIGGER_ERROR: 触发渠道更新失败 {channel_name}: {exc}")
        raise exc
