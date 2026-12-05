import datetime
import re
from typing import Dict, List, Optional

import anyio
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request
from pydantic import BaseModel

from app.core.client_key_manager import client_key_manager
from app.core.db import db_manager
from app.core.logger import logger
from app.core.redis_keys import channel_invalid_key, channel_usage_key
from app.core.security import (
    check_login_rate_limit,
    clear_login_failures,
    create_admin_token,
    extract_client_ip,
    record_login_failure,
    revoke_admin_token,
    verify_admin_secret,
    verify_admin_token,
)
from app.core.timezone import get_beijing_date
from app.models.channel import VALID_CHANNEL_KEY_STATUSES
from app.models.client_key import ClientKey
from app.services.weather_service import (
    CHANNEL_PRIORITY,
    build_insight_weather_payload,
    fetch_and_aggregate_city,
    resolve_channel_series,
)

router = APIRouter()


class KeyAddRequest(BaseModel):
    key: str
    daily_limit: int = 2000
    desc: str = ""


class KeyUpdateRequest(BaseModel):
    new_key: Optional[str] = None
    ip_whitelist_enabled: Optional[bool] = None
    ip_whitelist: Optional[List[str]] = None
    qpm_limit: Optional[int] = None


class ChannelKeyStatusUpdateRequest(BaseModel):
    key: str
    status: str  # "active" or "disabled"


class ChannelScheduleUpdateRequest(BaseModel):
    cron: Optional[str] = None
    is_active: Optional[bool] = None
    wait_min: Optional[float] = None
    wait_max: Optional[float] = None


def _extract_bearer_token(authorization: Optional[str], x_admin_token: Optional[str]) -> Optional[str]:
    if x_admin_token:
        return x_admin_token.strip()
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


async def verify_admin_access(
    x_admin_key: Optional[str] = Header(default=None, alias="X-Admin-Key"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
):
    token = _extract_bearer_token(authorization, x_admin_token)
    if token:
        try:
            redis_client = db_manager.get_redis()
        except Exception:
            redis_client = None
        payload = await anyio.to_thread.run_sync(verify_admin_token, token, redis_client)
        if payload:
            return payload.get("sub", "admin")
        raise HTTPException(status_code=403, detail="Invalid or expired Admin Token")

    if x_admin_key and verify_admin_secret(x_admin_key):
        return "admin_key"

    raise HTTPException(status_code=403, detail="Invalid Admin Key")


@router.post("/login")
async def admin_login(request: Request, key: str = Body(..., embed=True)):
    """
    验证管理密钥并签发服务端 Session/JWT Token (带常量时间比对与防爆破限流)
    """
    client_ip = extract_client_ip(request)

    def _check_and_issue():
        try:
            redis_client = db_manager.get_redis()
        except Exception:
            redis_client = None

        allowed, retry_after = check_login_rate_limit(redis_client, client_ip)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=f"登录失败次数过多，请 {retry_after} 秒后再试",
                headers={"Retry-After": str(retry_after)},
            )

        if not verify_admin_secret(key):
            record_login_failure(redis_client, client_ip)
            raise HTTPException(status_code=403, detail="Invalid Key")

        clear_login_failures(redis_client, client_ip)
        token, expires_in = create_admin_token(redis_client=redis_client)
        return {"status": "ok", "token": token, "expires_in": expires_in}

    return await anyio.to_thread.run_sync(_check_and_issue)


@router.get("/session")
async def admin_session_status(admin_auth: str = Depends(verify_admin_access)):
    """
    校验当前管理员凭证/会话是否有效
    """
    return {"status": "ok", "subject": admin_auth}


@router.post("/logout")
async def admin_logout(
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
):
    """
    注销管理员会话 Token
    """
    token = _extract_bearer_token(authorization, x_admin_token)
    if token:
        def _revoke():
            try:
                redis_client = db_manager.get_redis()
            except Exception:
                redis_client = None
            revoke_admin_token(token, redis_client=redis_client)

        await anyio.to_thread.run_sync(_revoke)
    return {"status": "logged_out"}


@router.get("/keys", response_model=List[Dict])
async def list_client_keys(admin_auth: str = Depends(verify_admin_access)):
    """
    获取所有客户端密钥及其 7 日调用统计
    """
    def _load():
        keys = client_key_manager.list_keys()
        result = []
        for k in keys:
            stats = client_key_manager.get_stats(k.key)
            key_data = k.model_dump()
            key_data["stats"] = stats
            key_data["total_usage_7d"] = sum(stats.values())
            result.append(key_data)
        return result

    return await anyio.to_thread.run_sync(_load)


@router.post("/keys", response_model=ClientKey)
async def create_client_key(
    name: str = Body(..., embed=True),
    admin_auth: str = Depends(verify_admin_access),
):
    """
    创建新的客户端密钥
    """
    return await anyio.to_thread.run_sync(client_key_manager.create_key, name)


@router.delete("/keys/{key}")
async def delete_client_key(
    key: str,
    admin_auth: str = Depends(verify_admin_access),
):
    """
    删除客户端密钥
    """
    success = await anyio.to_thread.run_sync(client_key_manager.delete_key, key)
    if not success:
        raise HTTPException(status_code=404, detail="Key not found")
    return {"status": "deleted"}


@router.put("/keys/{key}")
async def update_client_key(
    key: str,
    update_data: KeyUpdateRequest,
    admin_auth: str = Depends(verify_admin_access),
):
    """
    更新客户端密钥配置 (支持修改密钥值、CIDR/IP白名单及QPM)
    """
    data = update_data.model_dump(exclude_unset=True)
    if not data:
        raise HTTPException(status_code=400, detail="No data provided")

    new_key = data.pop("new_key", None)
    if new_key is not None:
        new_key = new_key.strip()
        if not new_key:
            raise HTTPException(status_code=400, detail="密钥值不能为空")

    success, err_msg = await anyio.to_thread.run_sync(
        lambda: client_key_manager.update_key(key, data, new_key=new_key)
    )
    if not success:
        status_code = 404 if "原密钥不存在" in err_msg else 400
        raise HTTPException(status_code=status_code, detail=err_msg)
    return {"status": "updated", "key": new_key or key}


@router.get("/channels")
async def list_channels(admin_auth: str = Depends(verify_admin_access)):
    """
    获取所有渠道配置、3日用量统计与 Key 池熔断倒计时状态
    """
    def _load():
        db = db_manager.get_db()
        redis = db_manager.get_redis()
        channels = list(db.channel_configs.find())

        today = get_beijing_date()
        dates = [(today - datetime.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(3)]

        query_meta = []
        pipe = redis.pipeline()
        for channel in channels:
            channel_name = channel["_id"]
            for key_info in channel.get("keys_pool") or []:
                key = key_info.get("key")
                for date_str in dates:
                    pipe.hget(channel_usage_key(channel_name, date_str), key)
                pipe.ttl(channel_invalid_key(channel_name, key))
                query_meta.append((key_info, channel_name, key))

        pipe_results = pipe.execute() if query_meta else []
        stride = len(dates) + 1
        has_valid_pipe = isinstance(pipe_results, (list, tuple)) and len(pipe_results) == len(query_meta) * stride

        for idx, (key_info, channel_name, key) in enumerate(query_meta):
            stats: Dict[str, int] = {}
            total_3d = 0

            if has_valid_pipe:
                offset = idx * stride
                for d_idx, date_str in enumerate(dates):
                    raw_val = pipe_results[offset + d_idx]
                    try:
                        count_int = int(raw_val) if raw_val else 0
                    except (TypeError, ValueError):
                        count_int = 0
                    stats[date_str] = count_int
                    total_3d += count_int
                raw_ttl = pipe_results[offset + len(dates)]
            else:
                for date_str in dates:
                    raw_val = redis.hget(channel_usage_key(channel_name, date_str), key)
                    try:
                        count_int = int(raw_val) if raw_val else 0
                    except (TypeError, ValueError):
                        count_int = 0
                    stats[date_str] = count_int
                    total_3d += count_int
                raw_ttl = redis.ttl(channel_invalid_key(channel_name, key))

            try:
                invalid_ttl = int(raw_ttl) if isinstance(raw_ttl, (int, float, str, bytes)) else 0
            except (TypeError, ValueError):
                invalid_ttl = 0

            key_info["stats"] = stats
            key_info["total_3d"] = total_3d
            key_info["invalid_ttl"] = max(invalid_ttl, 0)
            key_info["is_circuit_open"] = invalid_ttl > 0

        return channels

    return await anyio.to_thread.run_sync(_load)


@router.post("/channels/{channel_name}/keys")
async def add_key(
    channel_name: str,
    request: KeyAddRequest,
    admin_auth: str = Depends(verify_admin_access),
):
    """
    添加 API Key 到 keys_pool
    """
    def _add():
        db = db_manager.get_db()
        new_key = {
            "key": request.key,
            "status": "active",
            "daily_limit": request.daily_limit,
            "desc": request.desc,
        }
        return db.channel_configs.update_one(
            {"_id": channel_name},
            {"$push": {"keys_pool": new_key}},
        )

    result = await anyio.to_thread.run_sync(_add)
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Channel not found")
    return {"status": "added", "key": request.key}


@router.delete("/channels/{channel_name}/keys")
async def remove_key(
    channel_name: str,
    key: str = Body(..., embed=True),
    admin_auth: str = Depends(verify_admin_access),
):
    """
    从 keys_pool 删除 API Key 并同步清理 Redis 统计与熔断状态
    """
    def _remove():
        db = db_manager.get_db()
        result = db.channel_configs.update_one(
            {"_id": channel_name},
            {"$pull": {"keys_pool": {"key": key}}},
        )
        if result.matched_count == 0:
            return False
        try:
            from app.core.key_manager import KeyManager
            redis = db_manager.get_redis()
            KeyManager(db, redis).delete_key_stats(channel_name, key)
        except Exception as exc:
            logger.warning(f"Failed to cleanup redis stats: {exc}")
        return True

    ok = await anyio.to_thread.run_sync(_remove)
    if not ok:
        raise HTTPException(status_code=404, detail="Channel not found")
    return {"status": "removed", "key": key}


@router.delete("/channels/{channel_name}/keys/invalid")
async def unblock_channel_key(
    channel_name: str,
    key: str = Body(..., embed=True),
    admin_auth: str = Depends(verify_admin_access),
):
    """
    手动解除指定渠道 Key 的 Redis 熔断失效状态
    """
    def _unblock():
        redis = db_manager.get_redis()
        deleted = redis.delete(channel_invalid_key(channel_name, key))
        return int(deleted or 0)

    removed = await anyio.to_thread.run_sync(_unblock)
    return {"status": "unblocked", "channel": channel_name, "key": key, "cleared": removed}


@router.put("/channels/{channel_name}/keys/status")
async def update_channel_key_status(
    channel_name: str,
    request: ChannelKeyStatusUpdateRequest,
    admin_auth: str = Depends(verify_admin_access),
):
    """
    切换渠道 API Key 的启用/禁用状态 (active / disabled)
    """
    if request.status not in VALID_CHANNEL_KEY_STATUSES:
        raise HTTPException(status_code=400, detail="状态必须为 active 或 disabled")

    def _update():
        db = db_manager.get_db()
        return db.channel_configs.update_one(
            {"_id": channel_name, "keys_pool.key": request.key},
            {"$set": {"keys_pool.$.status": request.status}},
        )

    result = await anyio.to_thread.run_sync(_update)
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="未找到对应的渠道或 Key")
    return {"status": "updated", "channel": channel_name, "key": request.key, "new_status": request.status}


@router.post("/channels/{channel_name}/update")
async def trigger_update(
    channel_name: str,
    admin_auth: str = Depends(verify_admin_access),
):
    """
    手动触发渠道全量更新
    """
    from app.worker.tasks import trigger_channel_update

    await anyio.to_thread.run_sync(trigger_channel_update.delay, channel_name)
    return {"status": "triggered", "message": f"Update task for {channel_name} started"}


@router.put("/channels/{channel_name}/schedule")
async def update_channel_schedule(
    channel_name: str,
    request: ChannelScheduleUpdateRequest,
    admin_auth: str = Depends(verify_admin_access),
):
    """
    更新渠道的定时调度配置 (Cron 表达式、启停状态、防抖延时区间)，并触发 Celery Beat 动态重载
    """
    update_payload = request.model_dump(exclude_unset=True)
    if not update_payload:
        raise HTTPException(status_code=400, detail="未提供任何修改数据")

    def _update_schedule():
        db = db_manager.get_db()
        channel = db.channel_configs.find_one({"_id": channel_name})
        if not channel:
            raise HTTPException(status_code=404, detail=f"渠道不存在: {channel_name}")

        wait_min = update_payload.get("wait_min", channel.get("wait_min", 1))
        wait_max = update_payload.get("wait_max", channel.get("wait_max", 3))
        if wait_min is not None and wait_min < 0:
            raise HTTPException(status_code=400, detail="wait_min 不能小于 0")
        if wait_max is not None and wait_max < 0:
            raise HTTPException(status_code=400, detail="wait_max 不能小于 0")
        if wait_min is not None and wait_max is not None and wait_min > wait_max:
            raise HTTPException(status_code=400, detail="wait_min 不能大于 wait_max")

        if "cron" in update_payload and update_payload["cron"]:
            cron_val = update_payload["cron"]
            from app.worker.scheduler import parse_cron_expr

            if isinstance(cron_val, str):
                cron_list = [s.strip() for s in re.split(r"[,\n]+", cron_val) if s.strip()]
            elif isinstance(cron_val, list):
                cron_list = [s.strip() for s in cron_val if isinstance(s, str) and s.strip()]
            else:
                cron_list = []
            for expr in cron_list:
                try:
                    parse_cron_expr(expr)
                except ValueError as ve:
                    raise HTTPException(status_code=400, detail=str(ve))

        db.channel_configs.update_one(
            {"_id": channel_name},
            {"$set": update_payload},
        )

        from app.worker.scheduler import notify_beat_schedule_changed
        notify_beat_schedule_changed()

    await anyio.to_thread.run_sync(_update_schedule)
    return {
        "status": "updated",
        "channel": channel_name,
        "data": update_payload,
    }


# --- 气象多源异构同屏比对所专属接口 ---

INSIGHT_PRESET_CITIES = [
    {"name": "北京", "adcode": "110000", "pinyin": "beijing"},
    {"name": "上海", "adcode": "310000", "pinyin": "shanghai"},
    {"name": "广州", "adcode": "440100", "pinyin": "guangzhou"},
    {"name": "深圳", "adcode": "440300", "pinyin": "shenzhen"},
    {"name": "杭州", "adcode": "330100", "pinyin": "hangzhou"},
    {"name": "成都", "adcode": "510100", "pinyin": "chengdu"},
    {"name": "武汉", "adcode": "420100", "pinyin": "wuhan"},
    {"name": "南京", "adcode": "320100", "pinyin": "nanjing"},
    {"name": "重庆", "adcode": "500000", "pinyin": "chongqing"},
    {"name": "西安", "adcode": "610100", "pinyin": "xian"},
    {"name": "天津", "adcode": "120000", "pinyin": "tianjin"},
    {"name": "苏州", "adcode": "320500", "pinyin": "suzhou"},
    {"name": "长沙", "adcode": "430100", "pinyin": "changsha"},
    {"name": "青岛", "adcode": "370200", "pinyin": "qingdao"},
    {"name": "厦门", "adcode": "350200", "pinyin": "xiamen"},
]


@router.get("/insights/cities")
async def get_insight_cities(admin_auth: str = Depends(verify_admin_access)):
    """
    获取多源比对所监控核心城市列表及当前真实缓存摘要
    """
    def _load():
        db = db_manager.get_db()
        adcodes = [c["adcode"] for c in INSIGHT_PRESET_CITIES]
        docs = list(db.weather_records.find({"_id": {"$in": adcodes}}))
        doc_map = {d["_id"]: d for d in docs} if isinstance(docs, list) else {}

        result = []
        for c in INSIGHT_PRESET_CITIES:
            city_doc = doc_map.get(c["adcode"]) or db.weather_records.find_one({"_id": c["adcode"]})
            current_temp = None
            current_text = "未缓存"
            source_count = 0
            is_cached = False

            if city_doc and "sources" in city_doc:
                sources = city_doc["sources"] or {}
                source_count = len(sources)
                is_cached = True
                for ch in (*CHANNEL_PRIORITY, *sources.keys()):
                    src_data = resolve_channel_series(sources, ch) if ch in CHANNEL_PRIORITY else sources.get(ch)
                    if isinstance(src_data, list) and len(src_data) > 0:
                        first = src_data[0]
                        if first.get("temp_high") is not None:
                            current_temp = int(first["temp_high"])
                        txt = first.get("weather_day") or first.get("weather_text")
                        if txt:
                            current_text = txt
                        break

            result.append(
                {
                    "name": c["name"],
                    "display_name": c["name"] + ("市" if not c["name"].endswith("市") else ""),
                    "adcode": c["adcode"],
                    "pinyin": c["pinyin"],
                    "temp": current_temp if current_temp is not None else "--",
                    "text": current_text,
                    "sync_channels": source_count,
                    "cached": is_cached,
                }
            )
        return {"code": 200, "data": result}

    return await anyio.to_thread.run_sync(_load)


@router.get("/insights/weather")
async def get_insight_weather(
    city: str,
    force_refresh: bool = False,
    admin_auth: str = Depends(verify_admin_access),
):
    """
    获取指定城市的多源气象报文，支持 force_refresh 强制唤起多源并行拉取
    """
    weather_result = await anyio.to_thread.run_sync(
        fetch_and_aggregate_city, city, force_refresh
    )
    if not weather_result:
        raise HTTPException(status_code=404, detail=f"未找到该城市信息: {city}")

    payload = build_insight_weather_payload(weather_result)
    return {"code": 200, "data": payload}
