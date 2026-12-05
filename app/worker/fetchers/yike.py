from typing import Dict, List
import requests

from app.core.logger import logger
from app.core.security import mask_secret, redact_url_secrets
from app.models.weather import LifestyleIndex, StandardDailyWeather
from app.worker.fetchers.base import BaseFetcher
from app.worker.fetchers.registry import FetcherRegistry


@FetcherRegistry.register("yiketianqi")
class YiKeFetcher(BaseFetcher):
    """
    易客天气 (Yiketianqi) 抓取器实现
    负责调用易客天气 API 获取天气数据并进行标准化
    """

    CHANNEL_NAME = "yiketianqi"
    BASE_URL = "https://v1.yiketianqi.com/api"

    def fetch(self, city_code: str) -> Dict:
        """
        抓取易客天气数据
        """
        city_doc = self.key_manager.db.cities.find_one({"_id": city_code})
        if not city_doc:
            raise Exception(f"City not found for adcode: {city_code}")

        city_name = city_doc.get("name", "")
        search_city_name = city_name
        if len(city_name) >= 3 and search_city_name.endswith(("市", "区", "县")):
            search_city_name = search_city_name[:-1]

        adcode = city_doc.get("adcode")
        mappings = city_doc.get("mappings", {})
        yike_id = (
            mappings.get("yiketianqi", {}).get("id")
            or mappings.get("yike", {}).get("id")
        )

        last_error: Exception | None = None
        for attempt in range(1, self.MAX_KEY_RETRIES + 1):
            key_str = self.acquire_key_or_raise(self.CHANNEL_NAME)

            try:
                appid, appsecret = self.parse_key_pair(self.CHANNEL_NAME, key_str)
            except ValueError as exc:
                logger.error(f"[{self.CHANNEL_NAME}] Key 格式无效: {mask_secret(key_str)}")
                self.key_manager.mark_invalid(self.CHANNEL_NAME, key_str)
                last_error = exc
                continue

            def do_request(params_dict: Dict) -> Dict:
                base_params = {
                    "unescape": 1,
                    "version": "v9",
                    "appid": appid,
                    "appsecret": appsecret,
                }
                base_params.update(params_dict)
                resp = self.session.get(self.BASE_URL, params=base_params, timeout=5)
                resp.raise_for_status()
                return resp.json()

            try:
                logger.info(
                    f"[{self.CHANNEL_NAME}] 正在使用 Adcode {adcode} 抓取 {city_name} "
                    f"(attempt {attempt}/{self.MAX_KEY_RETRIES})..."
                )
                data = do_request({"adcode": adcode}) if adcode else {}

                if "data" not in data:
                    if yike_id:
                        logger.info(f"[{self.CHANNEL_NAME}] Adcode 失败，回退 City ID: {yike_id}")
                        data = do_request({"cityid": yike_id})

                if "data" not in data and search_city_name:
                    logger.info(f"[{self.CHANNEL_NAME}] 回退城市名称查询: {search_city_name}")
                    data = do_request({"city": search_city_name})

                if "data" in data:
                    return data

                errmsg = str(data.get("errmsg", ""))
                lower_msg = errmsg.lower()

                if any(k in lower_msg for k in ("frequency", "limit", "expire", "过期")):
                    logger.warning(f"[{self.CHANNEL_NAME}] Key 限额/频率超限: {errmsg}")
                    self.key_manager.mark_invalid(self.CHANNEL_NAME, key_str, until_midnight=True)
                    last_error = RuntimeError(f"YiKe key limit: {errmsg}")
                    continue

                if any(k in lower_msg for k in ("appid", "secret", "auth", "无效")):
                    logger.warning(f"[{self.CHANNEL_NAME}] Key 鉴权失败: {errmsg}")
                    self.key_manager.mark_invalid(self.CHANNEL_NAME, key_str, duration=86400)
                    last_error = RuntimeError(f"YiKe key auth error: {errmsg}")
                    continue

                if ("city" in lower_msg and "exist" in lower_msg) or "adcode" in lower_msg:
                    raise Exception(
                        f"[{self.CHANNEL_NAME}] 城市未找到 (Adcode, ID & 名称均失败): {city_name}/{city_code}, Err: {errmsg}"
                    )

                logger.error(f"[{self.CHANNEL_NAME}] API 未知错误: {data}")
                raise Exception(f"[{self.CHANNEL_NAME}] API 请求失败: {errmsg}")

            except requests.RequestException as exc:
                logger.error(f"[{self.CHANNEL_NAME}] 网络请求异常: {redact_url_secrets(exc)}")
                last_error = exc
                if attempt >= self.MAX_KEY_RETRIES:
                    raise exc

        raise last_error or RuntimeError(f"[{self.CHANNEL_NAME}] 重试次数耗尽 ({city_code})")

    def normalize(self, raw_data: Dict) -> List[StandardDailyWeather]:
        """
        数据清洗与标准化
        """
        results: List[StandardDailyWeather] = []
        forecasts = raw_data.get("data", [])

        for item in forecasts:
            lifestyle_raw = item.get("index", [])
            lifestyle_list = [
                LifestyleIndex(
                    title=life_item.get("title", ""),
                    level=life_item.get("level", ""),
                    desc=life_item.get("desc", ""),
                )
                for life_item in lifestyle_raw
            ]

            def parse_temp(t_str) -> int:
                if t_str is None or t_str == "":
                    return 0
                return int(float(str(t_str).replace("℃", "").strip()))

            humidity_str = str(item.get("humidity", "0")).replace("%", "").strip()
            try:
                humidity = int(humidity_str)
            except ValueError:
                humidity = 0

            win_list = item.get("win", [])
            wind_direction = win_list[0] if win_list else "无持续风向"
            wind_scale = item.get("win_speed", "")

            aqi_val = item.get("air", 0)
            if aqi_val == "" or aqi_val is None:
                aqi_val = 0
            try:
                aqi = int(aqi_val)
            except (ValueError, TypeError):
                aqi = 0

            weather = StandardDailyWeather(
                date=item.get("date") or "",
                temp_high=parse_temp(item.get("tem1")),
                temp_low=parse_temp(item.get("tem2")),
                weather_day=item.get("wea_day") or "未知",
                weather_night=item.get("wea_night") or "未知",
                humidity=humidity,
                wind_direction=wind_direction,
                wind_scale=wind_scale,
                aqi=aqi,
                aqi_level=item.get("air_level", ""),
                lifestyle=lifestyle_list,
            )
            results.append(weather)

        return results
