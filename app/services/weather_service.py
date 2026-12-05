import concurrent.futures
import datetime
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from app.core.city_manager import CityManager
from app.core.config import settings
from app.core.db import db_manager
from app.core.logger import logger
from app.core.redis_keys import singleflight_lock_key
from app.core.timezone import get_beijing_date, get_beijing_now, to_beijing_datetime
from app.worker.fetchers import FetcherRegistry


CHANNEL_PRIORITY = ("hefeng", "yiketianqi", "baidu")
WEEKDAY_MAP = {0: "周一", 1: "周二", 2: "周三", 3: "周四", 4: "周五", 5: "周六", 6: "周日"}
_RELEASE_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


def parse_beijing_datetime(value: Any) -> Optional[datetime.datetime]:
    """
    安全解析字符串或 datetime 为带北京时间时区的 datetime 对象
    """
    if isinstance(value, datetime.datetime):
        return to_beijing_datetime(value)
    if isinstance(value, str) and value:
        try:
            return to_beijing_datetime(datetime.datetime.fromisoformat(value))
        except ValueError:
            return None
    return None


def resolve_channel_series(sources_data: Dict[str, Any], canonical_name: str) -> List[Dict[str, Any]]:
    """
    获取渠道天气列表，向后兼容历史上可能残留在数据库中的别名 (yike / yitian)
    """
    if canonical_name == "yiketianqi":
        for key in ("yiketianqi", "yike", "yitian"):
            val = sources_data.get(key)
            if isinstance(val, list) and val:
                return val
        return []
    val = sources_data.get(canonical_name)
    return val if isinstance(val, list) else []


def save_weather_data(
    city_id: str,
    city_name: str,
    new_data: Dict[str, Any],
    db=None,
    adcode: Optional[str] = None,
) -> str:
    """
    原子化持久化各渠道天气快照及渠道级更新时间
    """
    target_db = db if db is not None else db_manager.get_db()
    current_time_str = get_beijing_now().isoformat()

    resolved_adcode = adcode
    if not resolved_adcode:
        city_info = target_db.cities.find_one({"_id": city_id})
        resolved_adcode = (city_info or {}).get("adcode") or city_id

    set_payload: Dict[str, Any] = {
        "last_updated_at": current_time_str,
        "city_name": city_name,
        "adcode": resolved_adcode,
    }
    for channel, data in new_data.items():
        set_payload[f"sources.{channel}"] = data
        set_payload[f"channel_updated_at.{channel}"] = current_time_str

    target_db.weather_records.update_one(
        {"_id": city_id},
        {"$set": set_payload},
        upsert=True,
    )
    logger.info(f"Weather persisted for {city_name} ({city_id}), channels: {list(new_data.keys())}")
    return current_time_str


def _release_lock(redis_client, lock_key: str, token: str) -> None:
    if redis_client is None:
        return
    try:
        redis_client.eval(_RELEASE_LOCK_LUA, 1, lock_key, token)
    except Exception:
        try:
            current = redis_client.get(lock_key)
            if current and (current.decode("utf-8") if isinstance(current, bytes) else current) == token:
                redis_client.delete(lock_key)
        except Exception as exc:
            logger.warning(f"释放分布式锁失败 ({lock_key}): {exc}")


def _get_stale_channels(
    weather_doc: Optional[Dict[str, Any]],
    active_channel_names: List[str],
    force_refresh: bool = False,
) -> Tuple[List[str], Dict[str, Any], Optional[str]]:
    """
    判定需要重新拉取的渠道列表（渠道级新鲜度校验）
    """
    if not weather_doc:
        return list(active_channel_names), {}, None

    existing_sources = weather_doc.get("sources") or {}
    last_updated_str = weather_doc.get("last_updated_at")
    if isinstance(last_updated_str, datetime.datetime):
        last_updated_str = last_updated_str.isoformat()

    if force_refresh:
        return list(active_channel_names), dict(existing_sources), last_updated_str

    today_bj = get_beijing_date()
    doc_dt = parse_beijing_datetime(weather_doc.get("last_updated_at"))
    channel_updated_map = weather_doc.get("channel_updated_at") or {}

    stale: List[str] = []
    for ch in active_channel_names:
        ch_data = existing_sources.get(ch)
        if not isinstance(ch_data, list) or len(ch_data) == 0:
            stale.append(ch)
            continue

        ch_dt = parse_beijing_datetime(channel_updated_map.get(ch)) or doc_dt
        if not ch_dt or ch_dt.date() != today_bj:
            stale.append(ch)

    return stale, dict(existing_sources), last_updated_str


def fetch_and_aggregate_city(
    city_identifier: str,
    force_refresh: bool = False,
    db=None,
    redis_client=None,
) -> Optional[Dict[str, Any]]:
    """
    统一的天气查询与并发聚合入口：
    1. 解析城市信息
    2. 按渠道判断今日缓存新鲜度
    3. 对缺失/过期渠道执行带 Redis Singleflight 防击穿锁的多源并发抓取
    """
    target_db = db if db is not None else db_manager.get_db()
    target_redis = redis_client if redis_client is not None else db_manager.get_redis()

    city_info = CityManager(target_db).resolve_city(city_identifier)
    if not city_info:
        return None

    city_id = city_info["_id"]
    city_name = city_info["name"]
    city_adcode = city_info.get("adcode") or city_id

    active_channels = list(target_db.channel_configs.find({"is_active": True}))
    active_channel_names = [c["_id"] for c in active_channels]

    weather_doc = target_db.weather_records.find_one({"_id": city_id})
    stale_channels, current_sources, last_updated_str = _get_stale_channels(
        weather_doc, active_channel_names, force_refresh=force_refresh
    )

    if not stale_channels:
        return {
            "city_name": city_name,
            "_id": city_id,
            "adcode": city_adcode,
            "last_updated_at": last_updated_str or get_beijing_now().isoformat(),
            "sources": current_sources,
            "is_cached": True,
        }

    lock_key = singleflight_lock_key(city_id)
    lock_token = uuid.uuid4().hex
    lock_acquired = False

    if target_redis is not None:
        try:
            lock_acquired = bool(
                target_redis.set(
                    lock_key,
                    lock_token,
                    nx=True,
                    ex=settings.SINGLEFLIGHT_LOCK_TTL_SECONDS,
                )
            )
        except Exception as exc:
            logger.warning(f"获取 Singleflight 锁失败 ({lock_key})，降级直接拉取: {exc}")
            lock_acquired = True
    else:
        lock_acquired = True

    if not lock_acquired:
        # 等待持有锁的请求完成并回写数据库，避免重复穿透上游 API
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            time.sleep(0.15)
            try:
                if not target_redis.exists(lock_key):
                    break
            except Exception:
                break

        refreshed_doc = target_db.weather_records.find_one({"_id": city_id})
        stale_after_wait, refreshed_sources, refreshed_ts = _get_stale_channels(
            refreshed_doc, active_channel_names, force_refresh=False
        )
        if not stale_after_wait or len(refreshed_sources) > len(current_sources):
            return {
                "city_name": city_name,
                "_id": city_id,
                "adcode": city_adcode,
                "last_updated_at": refreshed_ts or get_beijing_now().isoformat(),
                "sources": refreshed_sources,
                "is_cached": True,
            }

    try:
        logger.info(f"Fetching channels {stale_channels} for {city_name} ({city_id})...")
        fetched_updates: Dict[str, Any] = {}

        def fetch_one(ch_name: str):
            fetcher = FetcherRegistry.get_fetcher(ch_name, target_db, target_redis)
            if not fetcher:
                return None
            try:
                raw = fetcher.fetch(city_id)
                normalized = fetcher.normalize(raw)
                return ch_name, [w.model_dump() for w in normalized]
            except Exception as exc:
                logger.error(f"Real-time fetch failed for {ch_name} ({city_id}): {exc}")
                return None

        if stale_channels:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(stale_channels), 6) + 1) as executor:
                futures = [executor.submit(fetch_one, ch) for ch in stale_channels]
                for fut in concurrent.futures.as_completed(futures):
                    res = fut.result()
                    if res:
                        ch_name, data = res
                        fetched_updates[ch_name] = data
                        current_sources[ch_name] = data

        if fetched_updates:
            last_updated_str = save_weather_data(
                city_id=city_id,
                city_name=city_name,
                new_data=fetched_updates,
                db=target_db,
                adcode=city_adcode,
            )
        elif not last_updated_str:
            last_updated_str = get_beijing_now().isoformat()

        return {
            "city_name": city_name,
            "_id": city_id,
            "adcode": city_adcode,
            "last_updated_at": last_updated_str,
            "sources": current_sources,
            "is_cached": False,
        }
    finally:
        if lock_acquired:
            _release_lock(target_redis, lock_key, lock_token)


def _format_weather_cond(item: Dict[str, Any]) -> str:
    day = item.get("weather_day") or item.get("weather_text") or "未知"
    night = item.get("weather_night")
    if night and night != day:
        return f"{day}转{night}"
    return day


def build_insight_weather_payload(weather_result: Dict[str, Any]) -> Dict[str, Any]:
    """
    将聚合结果转换为管理后台多源异构同屏比对所结构，全部读取标准模型真实字段
    """
    sources_data: Dict[str, Any] = weather_result.get("sources") or {}
    city_name = weather_result["city_name"]
    city_id = weather_result["_id"]
    last_updated_str = weather_result.get("last_updated_at")
    is_cached = bool(weather_result.get("is_cached", False))

    # 统一归一化视图，确保兼容历史 yike/yitian 文档并标准输出 yiketianqi
    normalized_sources: Dict[str, List[Dict[str, Any]]] = {}
    for ch in CHANNEL_PRIORITY:
        series = resolve_channel_series(sources_data, ch)
        if series:
            normalized_sources[ch] = series
    for ch, series in sources_data.items():
        if ch not in ("yike", "yitian") and ch not in normalized_sources and isinstance(series, list):
            normalized_sources[ch] = series

    # 1. 提取首日实况摘要 + AQI + 生活指数（来自真实字段，不再使用写死假数据）
    current_temp: Optional[float] = None
    current_text = "暂无数据"
    current_wind_dir = "-"
    current_wind_scale = "-"
    current_humidity: Optional[int] = None
    main_source = next(iter(normalized_sources.keys()), "-")
    air_quality: Optional[Dict[str, Any]] = None
    indices: List[Dict[str, str]] = []

    for ch in (*CHANNEL_PRIORITY, *normalized_sources.keys()):
        src_list = normalized_sources.get(ch)
        if not src_list:
            continue
        first = src_list[0]
        if current_temp is None and first.get("temp_high") is not None:
            current_temp = float(first["temp_high"])
            current_text = _format_weather_cond(first)
            current_wind_dir = first.get("wind_direction") or first.get("wind_dir") or "-"
            current_wind_scale = first.get("wind_scale") or "-"
            current_humidity = int(first["humidity"]) if first.get("humidity") is not None else None
            main_source = ch

        if air_quality is None and first.get("aqi") is not None:
            aqi_val = int(first["aqi"])
            if aqi_val > 0 or first.get("aqi_level"):
                air_quality = {
                    "aqi": aqi_val,
                    "category": first.get("aqi_level") or "-",
                }

        if not indices and isinstance(first.get("lifestyle"), list) and first["lifestyle"]:
            indices = [
                {
                    "name": item.get("title", "生活指数"),
                    "level": item.get("level", "-"),
                    "desc": item.get("desc", "-"),
                }
                for item in first["lifestyle"][:4]
            ]

    # 2. 提取 7 日日期标签与各渠道最高温曲线
    days_labels: List[str] = []
    reference_series = (
        normalized_sources.get("hefeng")
        or normalized_sources.get("yiketianqi")
        or normalized_sources.get("baidu")
        or next(iter(normalized_sources.values()), [])
    )
    for i, item in enumerate(reference_series[:7]):
        dt_str = item.get("date", "")
        label = f"第{i + 1}天"
        if dt_str:
            try:
                d = datetime.date.fromisoformat(dt_str)
                wk = "今天" if i == 0 else WEEKDAY_MAP.get(d.weekday(), "")
                label = f"{wk} ({d.strftime('%m-%d')})"
            except ValueError:
                label = dt_str
        days_labels.append(label)

    channel_temps: Dict[str, List[Optional[int]]] = {}
    for ch in CHANNEL_PRIORITY:
        src_list = normalized_sources.get(ch, [])
        channel_temps[ch] = [
            int(item["temp_high"]) if item.get("temp_high") is not None else None
            for item in src_list[:7]
        ]

    # 3. 逐日多源预报明细与温差一致性核验
    comparison_table = []
    hf_list = normalized_sources.get("hefeng", [])
    bd_list = normalized_sources.get("baidu", [])
    yk_list = normalized_sources.get("yiketianqi", [])

    for i, d_label in enumerate(days_labels):
        def format_ch_day(lst: List[Dict[str, Any]], idx: int) -> Tuple[str, Optional[int]]:
            if idx < len(lst):
                item = lst[idx]
                th = item.get("temp_high")
                tl = item.get("temp_low")
                txt = _format_weather_cond(item)
                if th is not None and tl is not None:
                    return f"{th}° / {tl}° · {txt}", int(th)
            return "-", None

        hf_str, hf_t = format_ch_day(hf_list, i)
        bd_str, bd_t = format_ch_day(bd_list, i)
        yk_str, yk_t = format_ch_day(yk_list, i)

        valid_temps = [t for t in (hf_t, bd_t, yk_t) if t is not None]
        if len(valid_temps) >= 2:
            max_diff = max(valid_temps) - min(valid_temps)
            is_ok = max_diff <= 2
            diff_text = (
                "高度一致"
                if max_diff == 0
                else f"一致 (差 {max_diff}°C)"
                if is_ok
                else f"温差分歧 {max_diff}°C · 建议核验"
            )
        elif len(valid_temps) == 1:
            is_ok = True
            diff_text = "单源数据"
        else:
            is_ok = False
            diff_text = "暂无数据"

        comparison_table.append(
            {
                "date": d_label,
                "hefeng": hf_str,
                "baidu": bd_str,
                "yiketianqi": yk_str,
                "diff_text": diff_text,
                "is_ok": is_ok,
            }
        )

    return {
        "city": city_name,
        "adcode": city_id,
        "now": {
            "temperature": current_temp,
            "text": current_text,
            "wind_dir": current_wind_dir,
            "wind_scale": current_wind_scale,
            "humidity": current_humidity,
            "source": main_source,
            "air_quality": air_quality,
        },
        "days": days_labels,
        "channels": list(normalized_sources.keys()),
        "channel_temps": channel_temps,
        "comparison_table": comparison_table,
        "indices": indices,
        "last_updated_at": last_updated_str,
        "is_cached": is_cached,
        "sources": normalized_sources,
    }
