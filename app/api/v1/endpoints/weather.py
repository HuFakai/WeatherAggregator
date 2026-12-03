from typing import Optional
import anyio
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Security
from fastapi.security import APIKeyHeader, APIKeyQuery

from app.core.client_key_manager import client_key_manager
from app.core.security import extract_client_ip
from app.models.weather import WeatherRecord
from app.services.weather_service import fetch_and_aggregate_city, save_weather_data

router = APIRouter()

# 定义 API Key 来源 (Header 或 Query)
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
api_key_query = APIKeyQuery(name="key", auto_error=False)


async def get_api_key(
    request: Request,
    key_header: str = Security(api_key_header),
    key_query: str = Security(api_key_query),
):
    """
    获取并验证 API Key (含代理防伪造 IP 提取、CIDR 白名单与 QPM 限流检查)
    """
    key = key_header or key_query
    if not key:
        raise HTTPException(status_code=401, detail="Missing API Key")

    client_ip = extract_client_ip(request)
    is_valid, error_msg = await anyio.to_thread.run_sync(
        client_key_manager.validate_access, key, client_ip
    )
    if not is_valid:
        status_code = 429 if "Rate limit" in error_msg else 403
        raise HTTPException(status_code=status_code, detail=error_msg)

    return key


async def _get_weather_core(
    city: str,
    background_tasks: BackgroundTasks,
    api_key: str,
) -> dict:
    """
    获取指定城市天气核心逻辑 (通过 anyio.to_thread 封装同步 DB/Redis/HTTP 操作)
    """
    def _run_sync() -> Optional[dict]:
        client_key_manager.track_usage(api_key)
        return fetch_and_aggregate_city(city, force_refresh=False)

    result = await anyio.to_thread.run_sync(_run_sync)
    if not result:
        raise HTTPException(status_code=404, detail=f"City not found: {city}")

    return {
        "city_name": result["city_name"],
        "_id": result["_id"],
        "last_updated_at": result["last_updated_at"],
        "sources": result["sources"],
    }


@router.get("", response_model=WeatherRecord, summary="获取指定城市天气 (Query 参数)")
async def get_weather_by_query(
    background_tasks: BackgroundTasks,
    city: Optional[str] = Query(None, description="城市名称或 ID (如: 北京, 101010100)"),
    api_key: str = Depends(get_api_key),
):
    """
    获取指定城市天气信息 (支持 Query 传参: ?city=北京)
    """
    if not city:
        raise HTTPException(status_code=400, detail="Missing required query parameter: city")
    return await _get_weather_core(city, background_tasks, api_key)


@router.get("/{city}", response_model=WeatherRecord, summary="获取指定城市天气 (Path 参数)")
async def get_weather_by_path(
    city: str,
    background_tasks: BackgroundTasks,
    api_key: str = Depends(get_api_key),
):
    """
    获取指定城市天气信息 (支持 Path 传参: /api/v1/weather/北京)
    """
    return await _get_weather_core(city, background_tasks, api_key)


__all__ = ["router", "get_api_key", "save_weather_data", "_get_weather_core"]
