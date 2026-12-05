from typing import Dict, List
import requests

from app.core.logger import logger
from app.core.security import mask_secret, redact_url_secrets
from app.models.weather import StandardDailyWeather
from app.worker.fetchers.base import BaseFetcher
from app.worker.fetchers.registry import FetcherRegistry


@FetcherRegistry.register("hefeng")
class HeFengFetcher(BaseFetcher):
    """
    和风天气 (QWeather) 抓取器
    """

    CHANNEL_NAME = "hefeng"

    def fetch(self, city_id: str) -> Dict:
        """
        抓取和风天气 7 日预报数据
        """
        city_doc = self.key_manager.db.cities.find_one({"_id": city_id})
        if not city_doc:
            raise Exception(f"City not found: {city_id}")

        location_id = city_doc.get("mappings", {}).get("hefeng", {}).get("id")
        if not location_id:
            raise Exception(f"HeFeng ID not found for city: {city_doc.get('name')} ({city_id})")

        last_error: Exception | None = None
        for attempt in range(1, self.MAX_KEY_RETRIES + 1):
            key_str = self.acquire_key_or_raise(self.CHANNEL_NAME)

            try:
                key_base_url, key = self.parse_key_pair(self.CHANNEL_NAME, key_str)
            except ValueError as exc:
                logger.error(f"[{self.CHANNEL_NAME}] Key 格式无效: {mask_secret(key_str)}")
                self.key_manager.mark_invalid(self.CHANNEL_NAME, key_str)
                last_error = exc
                continue

            if not key_base_url.startswith(("http://", "https://")):
                key_base_url = "https://" + key_base_url

            base_url = key_base_url.rstrip("/") + "/v7/weather/7d"
            logger.info(
                f"[{self.CHANNEL_NAME}] 正在使用 location_id {location_id} 抓取 {city_doc.get('name')} "
                f"(attempt {attempt}/{self.MAX_KEY_RETRIES})..."
            )
            try:
                response = self.session.get(
                    base_url,
                    params={"location": location_id, "key": key},
                    timeout=self.DEFAULT_TIMEOUT,
                )
                response.raise_for_status()
                data = response.json()

                code = str(data.get("code", ""))
                if code != "200":
                    if code in {"301", "302", "402"}:
                        logger.warning(f"[{self.CHANNEL_NAME}] Key 日限额超限 (Code: {code})")
                        self.key_manager.mark_invalid(self.CHANNEL_NAME, key_str, until_midnight=True)
                        last_error = RuntimeError(f"HeFeng quota exceeded: {code}")
                        continue
                    if code == "429":
                        logger.warning(f"[{self.CHANNEL_NAME}] Key QPM 超限 (Code: 429)，短暂冷却")
                        self.key_manager.mark_invalid(self.CHANNEL_NAME, key_str, duration=60)
                        last_error = RuntimeError("HeFeng QPM exceeded: 429")
                        continue
                    if code in {"401", "403"}:
                        logger.warning(f"[{self.CHANNEL_NAME}] Key 认证失败 (Code: {code})")
                        self.key_manager.mark_invalid(self.CHANNEL_NAME, key_str, duration=86400)
                        last_error = RuntimeError(f"HeFeng auth failed: {code}")
                        continue
                    raise Exception(f"HeFeng API Error: {code}")

                return data
            except requests.exceptions.RequestException as exc:
                logger.error(f"[{self.CHANNEL_NAME}] 网络请求失败 ({location_id}): {redact_url_secrets(exc)}")
                last_error = exc
                if attempt >= self.MAX_KEY_RETRIES:
                    raise exc

        raise last_error or RuntimeError(f"[{self.CHANNEL_NAME}] 重试次数耗尽 ({location_id})")

    def normalize(self, raw_data: Dict) -> List[StandardDailyWeather]:
        """
        标准化和风天气预报数据
        """
        results: List[StandardDailyWeather] = []
        daily_list = raw_data.get("daily", [])

        for item in daily_list:
            dir_day = item.get("windDirDay") or "无持续风向"
            dir_night = item.get("windDirNight") or dir_day
            wind_direction = dir_day if dir_day == dir_night else f"{dir_day} 转 {dir_night}"

            scale_day = item.get("windScaleDay") or "0"
            scale_night = item.get("windScaleNight") or scale_day
            wind_scale = (
                f"{scale_day}级"
                if scale_day == scale_night
                else f"{scale_day}级 转 {scale_night}级"
            )

            weather = StandardDailyWeather(
                date=item.get("fxDate") or "",
                temp_high=int(item.get("tempMax") or 0),
                temp_low=int(item.get("tempMin") or 0),
                weather_day=item.get("textDay") or "未知",
                weather_night=item.get("textNight") or "未知",
                humidity=int(item.get("humidity") or 0),
                wind_direction=wind_direction,
                wind_scale=wind_scale,
                lifestyle=[],
            )
            results.append(weather)

        return results
