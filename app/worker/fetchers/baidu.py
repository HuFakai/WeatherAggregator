import hashlib
import urllib.parse
from typing import Dict, List, Tuple
import requests

from app.core.logger import logger
from app.core.security import mask_secret, redact_url_secrets
from app.models.weather import StandardDailyWeather
from app.worker.fetchers.base import BaseFetcher
from app.worker.fetchers.registry import FetcherRegistry


@FetcherRegistry.register("baidu")
class BaiduFetcher(BaseFetcher):
    """
    百度天气抓取器实现
    负责调用百度地图 API 获取天气数据并进行标准化
    """

    CHANNEL_NAME = "baidu"
    BASE_HOST = "https://api.map.baidu.com"
    URI_PATH = "/weather/v1/"

    def build_signed_url(self, params: Dict, sk: str = "") -> Tuple[str, str]:
        """
        构造与百度 SN 签名算法严格一致的已编码 URL。
        返回: (encoded_query_with_uri, sn)
        """
        q_parts = [f"{key}={params[key]}" for key in params]
        query_str = f"{self.URI_PATH}?" + "&".join(q_parts)
        encoded_str = urllib.parse.quote(query_str, safe="/:=&?#+!$,;'@()*[]")
        sn = ""
        if sk:
            raw_str = encoded_str + sk
            sn = hashlib.md5(urllib.parse.quote_plus(raw_str).encode("utf8")).hexdigest()
        return encoded_str, sn

    def calculate_sn(self, params: Dict, sk: str) -> str:
        """
        计算百度 API SN 签名
        """
        _, sn = self.build_signed_url(params, sk)
        return sn

    def fetch(self, city_id: str) -> Dict:
        """
        抓取百度天气数据
        策略:
        1. 优先使用 district_id (6位行政区划代码)
        2. 失败后回退使用 district (城市名称)
        """
        city_doc = self.key_manager.db.cities.find_one({"_id": city_id})
        if not city_doc:
            raise Exception(f"City not found for id: {city_id}")
        city_name = city_doc.get("name", "")

        last_error: Exception | None = None
        for attempt in range(1, self.MAX_KEY_RETRIES + 1):
            key_str = self.acquire_key_or_raise(self.CHANNEL_NAME)

            if "|" in key_str:
                ak, sk = key_str.split("|", 1)
            else:
                ak = key_str
                sk = ""
                logger.warning(f"[{self.CHANNEL_NAME}] Key 缺少 SK，可能导致签名校验失败")

            def do_request(query_params: Dict) -> Dict:
                req_params = query_params.copy()
                req_params["data_type"] = "all"
                req_params["ak"] = ak

                encoded_path, sn = self.build_signed_url(req_params, sk)
                if sn:
                    encoded_path = f"{encoded_path}&sn={sn}"

                final_url = f"{self.BASE_HOST}{encoded_path}"
                resp = self.session.get(final_url, timeout=5)
                resp.raise_for_status()
                return resp.json()

            try:
                logger.info(
                    f"[{self.CHANNEL_NAME}] 正在使用 district_id {city_id} 抓取 {city_name} "
                    f"(attempt {attempt}/{self.MAX_KEY_RETRIES})..."
                )
                data = do_request({"district_id": city_id})

                if data.get("status") != 0:
                    status = data.get("status")
                    msg = data.get("message", "")
                    logger.warning(f"[{self.CHANNEL_NAME}] district_id {city_id} 失败: {status} - {msg}")

                    if status == 302:
                        logger.error(f"[{self.CHANNEL_NAME}] Key {mask_secret(ak)} 配额耗尽")
                        self.key_manager.mark_invalid(self.CHANNEL_NAME, key_str, until_midnight=True)
                        last_error = RuntimeError(f"Baidu quota exceeded: {msg}")
                        continue
                    if status in (200, 210, 211, 220, 240, 250, 251, 252, 301):
                        logger.error(f"[{self.CHANNEL_NAME}] Key {mask_secret(ak)} 权限/认证错误: {status}")
                        self.key_manager.mark_invalid(self.CHANNEL_NAME, key_str, duration=86400)
                        last_error = RuntimeError(f"Baidu auth error {status}: {msg}")
                        continue

                    logger.info(f"[{self.CHANNEL_NAME}] 尝试回退到 district {city_name}...")
                    data = do_request({"district": city_name})

                    if data.get("status") != 0:
                        status = data.get("status")
                        msg = data.get("message", "")
                        logger.warning(f"[{self.CHANNEL_NAME}] district {city_name} 也失败: {status} - {msg}")

                        if status == 302:
                            self.key_manager.mark_invalid(self.CHANNEL_NAME, key_str, until_midnight=True)
                            last_error = RuntimeError(f"Baidu quota exceeded: {msg}")
                            continue
                        if status in (200, 210, 211, 220, 240, 250, 251, 252, 301):
                            self.key_manager.mark_invalid(self.CHANNEL_NAME, key_str, duration=86400)
                            last_error = RuntimeError(f"Baidu auth error {status}: {msg}")
                            continue

                        raise Exception(f"Baidu API failed for {city_name}: {msg}")

                return data

            except requests.RequestException as exc:
                logger.error(f"[{self.CHANNEL_NAME}] 网络请求异常 (Key: {mask_secret(ak)}): {redact_url_secrets(exc)}")
                last_error = exc
                if attempt >= self.MAX_KEY_RETRIES:
                    raise exc

        raise last_error or RuntimeError(f"[{self.CHANNEL_NAME}] 重试次数耗尽 ({city_id})")

    def normalize(self, raw_data: Dict) -> List[StandardDailyWeather]:
        """
        数据清洗与标准化
        """
        results: List[StandardDailyWeather] = []
        forecasts = raw_data.get("result", {}).get("forecasts", [])

        for item in forecasts:
            wc_day = item.get("wc_day") or ""
            wc_night = item.get("wc_night") or wc_day
            wind_scale = wc_day if wc_day == wc_night else f"{wc_day}-{wc_night}"

            wd_day = item.get("wd_day") or "无持续风向"
            wd_night = item.get("wd_night") or wd_day
            wind_direction = wd_day if wd_day == wd_night else f"{wd_day}-{wd_night}"

            weather = StandardDailyWeather(
                date=item.get("date") or "",
                temp_high=int(item.get("high") or 0),
                temp_low=int(item.get("low") or 0),
                weather_day=item.get("text_day") or "未知",
                weather_night=item.get("text_night") or "未知",
                humidity=0,
                wind_direction=wind_direction,
                wind_scale=wind_scale,
                lifestyle=[],
            )
            results.append(weather)

        return results
