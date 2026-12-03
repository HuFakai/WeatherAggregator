import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

from app.core.city_manager import CityManager
from app.core.config import Settings
from app.core.security import (
    check_login_rate_limit,
    create_admin_token,
    extract_client_ip,
    is_ip_in_allowlist,
    revoke_admin_token,
    validate_ip_whitelist_entries,
    verify_admin_secret,
    verify_admin_token,
)
from app.services.weather_service import build_insight_weather_payload, fetch_and_aggregate_city
from app.worker.fetchers.baidu import BaiduFetcher
from app.worker.fetchers.hefeng import HeFengFetcher
from app.worker.fetchers.yike import YiKeFetcher


class TestSecurityAndNetwork(unittest.TestCase):
    def test_production_rejects_weak_admin_key(self):
        with pytest.raises(ValueError):
            Settings(APP_ENV="production", ADMIN_LOGIN_KEY="admin123")
        with pytest.raises(ValueError):
            Settings(APP_ENV="production", ADMIN_LOGIN_KEY="short")
        ok = Settings(APP_ENV="production", ADMIN_LOGIN_KEY="StrongKey#2026!")
        self.assertEqual(ok.APP_ENV, "production")

    def test_admin_token_lifecycle_and_revocation(self):
        revoked_keys = set()
        mock_redis = MagicMock()
        mock_redis.exists.side_effect = lambda k: 1 if k in revoked_keys else 0
        mock_pipe = MagicMock()
        mock_pipe.setex.side_effect = lambda k, ttl, val: revoked_keys.add(k)
        mock_redis.pipeline.return_value = mock_pipe

        token, ttl = create_admin_token(redis_client=mock_redis)
        self.assertGreater(ttl, 0)
        payload = verify_admin_token(token, redis_client=mock_redis)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["sub"], "admin")

        # 篡改签名必须拒绝
        tampered = token[:-2] + ("AA" if not token.endswith("AA") else "BB")
        self.assertIsNone(verify_admin_token(tampered, redis_client=mock_redis))

        # 注销后必须失效
        self.assertTrue(revoke_admin_token(token, redis_client=mock_redis))
        self.assertIsNone(verify_admin_token(token, redis_client=mock_redis))

    def test_login_rate_limit_and_constant_time_secret(self):
        mock_redis = MagicMock()
        mock_redis.get.return_value = b"10"
        mock_redis.ttl.return_value = 120
        allowed, retry_after = check_login_rate_limit(mock_redis, "1.2.3.4")
        self.assertFalse(allowed)
        self.assertEqual(retry_after, 120)

        self.assertFalse(verify_admin_secret("wrong-key"))

    def test_cidr_allowlist_and_trusted_proxy_extraction(self):
        self.assertTrue(is_ip_in_allowlist("192.168.1.42", ["192.168.1.0/24"]))
        self.assertFalse(is_ip_in_allowlist("192.168.2.42", ["192.168.1.0/24"]))
        self.assertTrue(is_ip_in_allowlist("::1", ["::1"]))
        self.assertEqual(validate_ip_whitelist_entries([" 10.0.0.5/24 "]), ["10.0.0.0/24"])
        with pytest.raises(ValueError):
            validate_ip_whitelist_entries(["999.999.1.1"])

        # 非受信任直连 IP 伪造 X-Forwarded-For 应被忽略
        untrusted_req = SimpleNamespace(
            client=SimpleNamespace(host="203.0.113.9"),
            headers={"x-forwarded-for": "127.0.0.1"},
        )
        self.assertEqual(extract_client_ip(untrusted_req), "203.0.113.9")

        # 受信任代理 (127.0.0.1) 转发的真实客户端 IP 应被正确提取
        trusted_req = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"x-forwarded-for": "198.51.100.25, 127.0.0.1"},
        )
        self.assertEqual(extract_client_ip(trusted_req), "198.51.100.25")


class TestFetcherResilience(unittest.TestCase):
    def _mock_km(self, key_return=None):
        km = MagicMock()
        km.db.cities.find_one.return_value = {
            "_id": "110000",
            "name": "北京市",
            "adcode": "110000",
            "mappings": {"hefeng": {"id": "101010100"}, "yiketianqi": {"id": "101010100"}},
        }
        km.get_key.return_value = key_return
        return km

    def test_hefeng_handles_none_key_and_429_retry_limit(self):
        fetcher = HeFengFetcher(self._mock_km(key_return=None))
        with self.assertRaises(RuntimeError):
            fetcher.fetch("110000")

        km = self._mock_km(key_return="api.qweather.com|secret123")
        fetcher2 = HeFengFetcher(km)
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"code": "429"}
        fetcher2.session.get = MagicMock(return_value=mock_resp)

        with self.assertRaises(RuntimeError):
            fetcher2.fetch("110000")
        self.assertEqual(fetcher2.session.get.call_count, fetcher2.MAX_KEY_RETRIES)
        km.mark_invalid.assert_called()

    def test_yike_no_hardcoded_key_and_case_insensitive_limit(self):
        fetcher = YiKeFetcher(self._mock_km(key_return=None))
        with self.assertRaises(RuntimeError):
            fetcher.fetch("110000")

        km = self._mock_km(key_return="12345|sec")
        fetcher2 = YiKeFetcher(km)
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"errmsg": "FREQUENCY LIMIT EXCEEDED"}
        fetcher2.session.get = MagicMock(return_value=mock_resp)

        with self.assertRaises(RuntimeError):
            fetcher2.fetch("110000")
        self.assertEqual(km.mark_invalid.call_count, fetcher2.MAX_KEY_RETRIES)
        _, kwargs = km.mark_invalid.call_args
        self.assertTrue(kwargs.get("until_midnight"))

    def test_baidu_network_error_does_not_ban_key_and_sn_encoding(self):
        km = self._mock_km(key_return="ak_val|sk_val")
        fetcher = BaiduFetcher(km)
        encoded_path, sn = fetcher.build_signed_url({"district": "北京", "data_type": "all", "ak": "ak_val"}, "sk_val")
        self.assertIn("%E5%8C%97%E4%BA%AC", encoded_path)
        self.assertEqual(len(sn), 32)

        fetcher.session.get = MagicMock(side_effect=requests.Timeout("timeout"))
        with self.assertRaises(requests.Timeout):
            fetcher.fetch("110000")
        km.mark_invalid.assert_not_called()


class TestWeatherServiceAndCelery(unittest.TestCase):
    def test_city_manager_escapes_regex(self):
        mock_db = MagicMock()
        mock_db.cities.find_one.side_effect = [None, None]
        cm = CityManager(mock_db)
        cm.resolve_city("北京(.*)")
        last_query = mock_db.cities.find_one.call_args[0][0]
        self.assertIn(r"\(\.\*\)", last_query["name"]["$regex"])

    def test_singleflight_avoids_duplicate_fetch_when_lock_held(self):
        mock_db = MagicMock()
        mock_db.cities.find_one.return_value = {"_id": "110000", "name": "北京", "adcode": "110000"}
        mock_db.channel_configs.find.return_value = [{"_id": "hefeng", "is_active": True}]

        fresh_doc = {
            "_id": "110000",
            "city_name": "北京",
            "last_updated_at": datetime.datetime.now().isoformat(),
            "channel_updated_at": {"hefeng": datetime.datetime.now().isoformat()},
            "sources": {"hefeng": [{"date": "2026-12-04", "temp_high": 10, "temp_low": 2}]},
        }
        # 初次未命中，等待锁释放后命中
        mock_db.weather_records.find_one.side_effect = [None, fresh_doc]

        mock_redis = MagicMock()
        mock_redis.set.return_value = False  # 锁已被其他并发请求持有
        mock_redis.exists.return_value = 0   # 很快释放

        with patch("app.services.weather_service.FetcherRegistry.get_fetcher") as mock_get_fetcher:
            res = fetch_and_aggregate_city("北京", db=mock_db, redis_client=mock_redis)
            mock_get_fetcher.assert_not_called()
            self.assertTrue(res["is_cached"])
            self.assertIn("hefeng", res["sources"])

    def test_build_insight_payload_uses_real_fields_without_fake_defaults(self):
        weather_res = {
            "_id": "110000",
            "city_name": "北京",
            "last_updated_at": "2026-12-04T08:00:00+08:00",
            "is_cached": True,
            "sources": {
                "hefeng": [
                    {
                        "date": "2026-12-04",
                        "temp_high": 8,
                        "temp_low": -2,
                        "weather_day": "小雪",
                        "weather_night": "多云",
                        "humidity": 65,
                        "wind_direction": "西北风",
                        "wind_scale": "4级",
                    }
                ],
                "yiketianqi": [
                    {
                        "date": "2026-12-04",
                        "temp_high": 12,
                        "temp_low": -1,
                        "weather_day": "阴",
                        "weather_night": "多云",
                        "humidity": 60,
                        "wind_direction": "北风",
                        "wind_scale": "3级",
                        "aqi": None,
                        "lifestyle": [],
                    }
                ],
            },
        }
        payload = build_insight_weather_payload(weather_res)
        self.assertEqual(payload["now"]["text"], "小雪转多云")
        self.assertEqual(payload["now"]["wind_dir"], "西北风")
        self.assertIsNone(payload["now"]["air_quality"])
        self.assertEqual(payload["indices"], [])
        self.assertEqual(payload["channel_temps"]["yiketianqi"], [12])
        self.assertFalse(payload["comparison_table"][0]["is_ok"])  # 差值 4°C > 2°C

    @patch("app.worker.tasks.update_city_weather")
    @patch("app.worker.tasks.get_db")
    def test_trigger_channel_update_uses_countdown_instead_of_sleep(self, mock_get_db, mock_task):
        from app.worker.tasks import trigger_channel_update

        mock_db = MagicMock()
        mock_db.channel_configs.find_one.return_value = {"_id": "hefeng", "wait_min": 2, "wait_max": 5}
        mock_db.cities.find.return_value.sort.return_value = [{"_id": "110000"}, {"_id": "310000"}]
        mock_get_db.return_value = mock_db

        trigger_channel_update("hefeng")
        self.assertEqual(mock_task.apply_async.call_count, 2)
        for call in mock_task.apply_async.call_args_list:
            countdown = call.kwargs["countdown"]
            self.assertGreaterEqual(countdown, 2)
            self.assertLessEqual(countdown, 5)
