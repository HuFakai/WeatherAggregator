from __future__ import annotations

import pathlib
from unittest.mock import MagicMock

import pytest

from app.celery_app import celery_app
from app.core.key_manager import KeyManager
from app.core.security import mask_secret, redact_url_secrets
from app.core.redis_keys import (
    BEAT_RELOAD_FLAG_KEY,
    CHANNEL_USAGE_TTL_SECONDS,
    CLIENT_QPM_TTL_SECONDS,
    CLIENT_STATS_RETENTION_DAYS,
    channel_invalid_key,
    channel_usage_key,
    client_cache_key,
    client_qpm_key,
    client_usage_key,
)
from app.models.channel import ChannelConfigDocument
from app.models.city import CityDocument
from app.services.weather_service import save_weather_data
from app.worker.fetchers.base import BaseFetcher
from app.worker.fetchers.registry import FetcherRegistry
from scripts.check_invariants import run_all_checks

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_repo_invariants_zero_violations():
    errors = run_all_checks(REPO_ROOT)
    assert errors == [], f"Unexpected invariant violations: {errors}"


def test_fetcher_registry_enforces_subclass_and_channel_name():
    class NotAFetcher:
        CHANNEL_NAME = "bad"

    with pytest.raises(TypeError):
        FetcherRegistry.register("bad")(NotAFetcher)  # type: ignore[arg-type]

    class MismatchedFetcher(BaseFetcher):
        CHANNEL_NAME = "other"

        def fetch(self, city_code: str):
            return {}

        def normalize(self, raw_data):
            return []

    with pytest.raises(ValueError):
        FetcherRegistry.register("expected_name")(MismatchedFetcher)

    with pytest.raises(ValueError):
        FetcherRegistry.register("")

    class DuplicateBaidu(BaseFetcher):
        CHANNEL_NAME = "baidu"

        def fetch(self, city_code: str):
            return {}

        def normalize(self, raw_data):
            return []

    with pytest.raises(ValueError):
        FetcherRegistry.register("baidu")(DuplicateBaidu)


def test_channel_config_document_validation():
    doc = ChannelConfigDocument(
        _id="hefeng",
        name="和风天气",
        cron="0 */3 * * *",
        is_active=True,
        wait_min=1.0,
        wait_max=5.0,
        keys_pool=[{"key": "host|secret", "daily_limit": 2000, "status": "active"}],
    )
    assert doc.id == "hefeng"
    assert doc.keys_pool[0].status == "active"

    with pytest.raises(ValueError):
        ChannelConfigDocument(_id="bad_delay", wait_min=10.0, wait_max=2.0)

    with pytest.raises(ValueError):
        ChannelConfigDocument(_id="bad_cron", cron="invalid cron")

    with pytest.raises(ValueError):
        ChannelConfigDocument(
            _id="bad_status",
            keys_pool=[{"key": "k1", "status": "broken"}],
        )


def test_city_document_validation():
    city = CityDocument(
        _id="110100",
        name="北京",
        adcode="110100",
        mappings={"hefeng": {"id": "101010100"}, "caiyun": {"coords": "116.40,39.90"}},
    )
    assert city.mappings["hefeng"].id == "101010100"
    assert city.mappings["caiyun"].coords == "116.40,39.90"


def test_save_weather_data_isolates_channel_updates():
    mock_db = MagicMock()
    mock_db.cities.find_one.return_value = {"_id": "110100", "adcode": "110100"}

    save_weather_data(
        city_id="110100",
        city_name="北京",
        new_data={"hefeng": [{"date": "2026-12-05", "temp_high": 5}]},
        db=mock_db,
    )

    mock_db.weather_records.update_one.assert_called_once()
    filter_doc, update_doc = mock_db.weather_records.update_one.call_args[0]
    assert filter_doc == {"_id": "110100"}
    set_payload = update_doc["$set"]
    assert "sources.hefeng" in set_payload
    assert "channel_updated_at.hefeng" in set_payload
    assert "sources" not in set_payload


def test_redis_keys_and_ttl_single_source_of_truth():
    assert CHANNEL_USAGE_TTL_SECONDS == 259200
    assert CLIENT_QPM_TTL_SECONDS == 65
    assert CLIENT_STATS_RETENTION_DAYS == 7
    assert BEAT_RELOAD_FLAG_KEY == "weather:beat:reload_flag"
    assert celery_app.conf.task_ignore_result is True

    assert channel_usage_key("hefeng", "2026-12-05") == "stats:usage:hefeng:2026-12-05"
    assert channel_invalid_key("hefeng", "k1") == "weather:invalid:hefeng:k1"
    assert client_usage_key("ck_1", "2026-12-05") == "usage:client:ck_1:2026-12-05"
    assert client_cache_key("ck_1") == "cache:client_key:ck_1"
    assert client_qpm_key("ck_1", 100) == "rate_limit:client:ck_1:100"

    mock_redis = MagicMock()
    mock_pipe = MagicMock()
    mock_redis.pipeline.return_value = mock_pipe
    km = KeyManager(MagicMock(), mock_redis)
    km.record_usage("baidu", "ak|sk")
    mock_pipe.expire.assert_called_once_with(
        mock_pipe.hincrby.call_args[0][0], CHANNEL_USAGE_TTL_SECONDS
    )


def test_secret_redaction_and_unique_fastapi_routes():
    assert mask_secret("ck_1234567890abcdef") == "ck_***ef"
    assert mask_secret("short") == "***"
    redacted = redact_url_secrets(
        "HTTPError for https://api.caiyunapp.com/v2.6/my_secret_tok/116.4,39.9/daily?key=abc123&ak=xyz999"
    )
    assert "my_secret_tok" not in redacted
    assert "abc123" not in redacted
    assert "xyz999" not in redacted

    from app.main import app

    seen: set[tuple[str, str]] = set()
    for route in app.routes:
        path = getattr(route, "path", None)
        for method in getattr(route, "methods", None) or ():
            pair = (method, path)
            assert pair not in seen, f"Duplicate FastAPI route registered: {pair}"
            seen.add(pair)
