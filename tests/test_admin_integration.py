# -*- coding: utf-8 -*-
"""
End-to-end integration tests for Admin API endpoints, session auth, health probes, and HTML/static rendering.
Uses FastAPI TestClient with mocked MongoDB and Redis.
"""

import datetime
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient
from app.core.config import settings


def test_admin_full_workflow():
    mock_channel_configs = [
        {
            "_id": "hefeng",
            "name": "和风天气",
            "cron": "30 0 * * *,50 4 * * *",
            "is_active": True,
            "wait_min": 1,
            "wait_max": 10,
            "keys_pool": [
                {"key": "hf_test_key_1", "status": "active", "daily_limit": 2000, "desc": "和风主Key"}
            ],
        },
        {
            "_id": "baidu",
            "name": "百度地图气象",
            "cron": "0 5 * * *",
            "is_active": True,
            "wait_min": 2,
            "wait_max": 15,
            "keys_pool": [
                {"key": "bd_test_key_1", "status": "active", "daily_limit": 6000, "desc": "百度Key"}
            ],
        },
    ]

    mock_db = MagicMock()
    mock_db.__getitem__.side_effect = lambda name: getattr(mock_db, name)
    mock_db.channel_configs.find.return_value = mock_channel_configs
    mock_db.channel_configs.find_one.side_effect = lambda q: next(
        (c for c in mock_channel_configs if c["_id"] == q.get("_id")), None
    )
    mock_db.channel_configs.update_one.return_value = MagicMock(matched_count=1, modified_count=1)
    mock_db.client_keys.delete_one.return_value = MagicMock(deleted_count=1)
    mock_db.client_keys.update_one.return_value = MagicMock(matched_count=1, modified_count=1)
    mock_db.client_keys.insert_one.return_value = MagicMock(inserted_id="mock_id")

    mock_redis = MagicMock()
    mock_redis.get.return_value = None
    mock_redis.exists.return_value = 0
    mock_redis.ttl.return_value = 0
    mock_redis.hget.return_value = "42"
    mock_redis.publish.return_value = 1
    mock_redis.ping.return_value = True
    mock_redis.delete.return_value = 1

    with patch("app.core.db.db_manager.get_db", return_value=mock_db), \
         patch("app.core.db.db_manager.get_redis", return_value=mock_redis), \
         patch("app.worker.scheduler.get_db", return_value=mock_db), \
         patch("app.worker.scheduler.get_redis_client", return_value=mock_redis), \
         patch("app.main.ensure_indexes"):

        from app.core.client_key_manager import client_key_manager
        client_key_manager.db = mock_db
        client_key_manager.redis = mock_redis

        from app.core.city_manager import city_manager
        city_manager.db = mock_db
        mock_db.cities.find_one.return_value = {"_id": "110000", "name": "北京", "adcode": "110000"}
        mock_weather_doc = {
            "_id": "110000",
            "city_name": "北京",
            "sources": {
                "hefeng": [
                    {
                        "date": datetime.date.today().isoformat(),
                        "temp_high": 23,
                        "temp_low": 12,
                        "weather_day": "晴",
                        "weather_night": "多云",
                        "wind_direction": "东南风",
                        "wind_scale": "2级",
                        "humidity": 48,
                    }
                ],
                "yiketianqi": [
                    {
                        "date": datetime.date.today().isoformat(),
                        "temp_high": 24,
                        "temp_low": 11,
                        "weather_day": "晴",
                        "weather_night": "晴",
                        "wind_direction": "南风",
                        "wind_scale": "2级",
                        "humidity": 45,
                        "aqi": 41,
                        "aqi_level": "优",
                        "lifestyle": [{"title": "穿衣指数", "level": "舒适", "desc": "建议着薄外套"}],
                    }
                ],
            },
            "last_updated_at": datetime.datetime.now().isoformat(),
        }
        mock_db.weather_records.find.return_value = [mock_weather_doc]
        mock_db.weather_records.find_one.return_value = mock_weather_doc

        from app.main import app
        with TestClient(app) as client:
            # 0. Health probes & X-Request-ID header
            h_resp = client.get("/health")
            assert h_resp.status_code == 200
            assert h_resp.json() == {"status": "ok"}
            assert "X-Request-ID" in h_resp.headers

            r_resp = client.get("/health/ready")
            assert r_resp.status_code == 200
            assert r_resp.json()["status"] == "ready"

            # 1. Test GET /admin HTML & split static assets
            resp = client.get("/admin")
            assert resp.status_code == 200
            assert "WeatherAggregator" in resp.text
            assert "loginModal" in resp.text
            assert "beijingTimeText" in resp.text
            assert "weatherCompareChart" in resp.text
            assert "channelScheduleModal" in resp.text
            assert "/static/css/admin.css" in resp.text
            assert "/static/js/admin.js" in resp.text
            assert "/static/vendor/lucide.min.js" in resp.text

            assert client.get("/static/css/admin.css").status_code == 200
            assert client.get("/static/js/admin.js").status_code == 200
            assert client.get("/static/vendor/lucide.min.js").status_code == 200

            # 2. Test Admin Login & Session Token flow
            login_fail = client.post("/api/v1/admin/login", json={"key": "wrong_key"})
            assert login_fail.status_code == 403

            login_succ = client.post("/api/v1/admin/login", json={"key": settings.ADMIN_LOGIN_KEY})
            assert login_succ.status_code == 200
            login_json = login_succ.json()
            assert login_json["status"] == "ok"
            assert isinstance(login_json.get("token"), str) and len(login_json["token"]) > 20
            assert login_json["expires_in"] == settings.ADMIN_SESSION_TTL_SECONDS

            bearer_headers = {"Authorization": f"Bearer {login_json['token']}"}
            sess_resp = client.get("/api/v1/admin/session", headers=bearer_headers)
            assert sess_resp.status_code == 200
            assert sess_resp.json()["status"] == "ok"

            admin_headers = {"X-Admin-Key": settings.ADMIN_LOGIN_KEY}

            # 3. Test Client Key CRUD + CIDR validation
            list_resp = client.get("/api/v1/admin/keys", headers=bearer_headers)
            assert list_resp.status_code == 200
            assert isinstance(list_resp.json(), list)

            create_resp = client.post("/api/v1/admin/keys", headers=admin_headers, json={"name": "测试集成客户端"})
            assert create_resp.status_code == 200
            created_key = create_resp.json()["key"]
            assert created_key.startswith("ck_")

            update_resp = client.put(
                f"/api/v1/admin/keys/{created_key}",
                headers=admin_headers,
                json={
                    "qpm_limit": 150,
                    "ip_whitelist_enabled": True,
                    "ip_whitelist": ["127.0.0.1", "192.168.1.0/24"],
                },
            )
            assert update_resp.status_code == 200

            bad_ip_resp = client.put(
                f"/api/v1/admin/keys/{created_key}",
                headers=admin_headers,
                json={"ip_whitelist": ["not-an-ip"]},
            )
            assert bad_ip_resp.status_code == 400

            del_resp = client.delete(f"/api/v1/admin/keys/{created_key}", headers=admin_headers)
            assert del_resp.status_code == 200

            # 4. Test Channel Management & Unblock Key
            ch_resp = client.get("/api/v1/admin/channels", headers=bearer_headers)
            assert ch_resp.status_code == 200
            chs = ch_resp.json()
            assert len(chs) >= 2

            unblock_resp = client.request(
                "DELETE",
                "/api/v1/admin/channels/hefeng/keys/invalid",
                headers=bearer_headers,
                json={"key": "hf_test_key_1"},
            )
            assert unblock_resp.status_code == 200
            assert unblock_resp.json()["status"] == "unblocked"

            # 5. Test Channel Key Status Toggle
            status_resp = client.put(
                "/api/v1/admin/channels/hefeng/keys/status",
                headers=admin_headers,
                json={"key": "hf_test_key_1", "status": "disabled"},
            )
            assert status_resp.status_code == 200
            assert status_resp.json()["new_status"] == "disabled"

            # 6. Test Channel Schedule Update & wait_min/wait_max validation
            sched_resp = client.put(
                "/api/v1/admin/channels/hefeng/schedule",
                headers=admin_headers,
                json={
                    "cron": "0 6 * * *,\n0 12 * * *,\n0 18 * * *",
                    "is_active": True,
                    "wait_min": 2,
                    "wait_max": 20,
                },
            )
            assert sched_resp.status_code == 200

            bad_delay_resp = client.put(
                "/api/v1/admin/channels/hefeng/schedule",
                headers=admin_headers,
                json={"wait_min": 25, "wait_max": 10},
            )
            assert bad_delay_resp.status_code == 400

            invalid_sched = client.put(
                "/api/v1/admin/channels/hefeng/schedule",
                headers=admin_headers,
                json={"cron": "bad_cron_expression"},
            )
            assert invalid_sched.status_code == 400

            # 7. Test Add & Delete Channel Key
            add_key_resp = client.post(
                "/api/v1/admin/channels/hefeng/keys",
                headers=admin_headers,
                json={"key": "hf_new_key_999", "daily_limit": 3000, "desc": "备份Key"},
            )
            assert add_key_resp.status_code == 200

            del_key_resp = client.request(
                "DELETE",
                "/api/v1/admin/channels/hefeng/keys",
                headers=admin_headers,
                json={"key": "hf_new_key_999"},
            )
            assert del_key_resp.status_code == 200

            # 8. Test Multi-Source Weather Insights Endpoints with real fields
            cities_resp = client.get("/api/v1/admin/insights/cities", headers=bearer_headers)
            assert cities_resp.status_code == 200
            cities_data = cities_resp.json()
            assert "data" in cities_data
            assert len(cities_data["data"]) >= 10
            beijing_summary = next(c for c in cities_data["data"] if c["name"] == "北京")
            assert beijing_summary["text"] == "晴"

            weather_resp = client.get("/api/v1/admin/insights/weather?city=北京", headers=bearer_headers)
            assert weather_resp.status_code == 200
            w_json = weather_resp.json()["data"]
            assert w_json["city"] == "北京"
            assert w_json["now"]["wind_dir"] == "东南风"
            assert w_json["now"]["air_quality"]["aqi"] == 41
            assert "yiketianqi" in w_json["channel_temps"]
            assert w_json["indices"][0]["name"] == "穿衣指数"

            # 9. Test Logout revokes token
            logout_resp = client.post("/api/v1/admin/logout", headers=bearer_headers)
            assert logout_resp.status_code == 200
            assert logout_resp.json()["status"] == "logged_out"
