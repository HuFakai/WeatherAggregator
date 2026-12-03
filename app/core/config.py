from pydantic import ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings


WEAK_ADMIN_KEYS = {"", "admin123", "your_admin_key_here", "your_secure_admin_key", "changeme"}


class Settings(BaseSettings):
    # App
    APP_ENV: str = "local"

    # Server
    WEB_PORT: int = 18050

    # MongoDB
    MONGO_HOST: str = "127.0.0.1"
    MONGO_PORT: int = 27017
    MONGO_USER: str = ""
    MONGO_PASS: str = ""
    MONGO_DB: str = "weather_aggregator"
    AUTH_DB: str = "admin"
    MONGO_MIN_POOL_SIZE: int = 10
    MONGO_MAX_POOL_SIZE: int = 100

    # Redis
    REDIS_HOST: str = "127.0.0.1"
    REDIS_PORT: int = 6379
    REDIS_PASS: str = ""
    REDIS_MAX_CONNECTIONS: int = 100

    # Logging
    LOG_LEVEL: str = "INFO"
    LOG_RETENTION: str = "3 days"

    # Admin Security & Session
    ADMIN_LOGIN_KEY: str = "dev-local-admin-key"
    ADMIN_TOKEN_SECRET: str = ""
    ADMIN_SESSION_TTL_SECONDS: int = 86400
    ADMIN_LOGIN_MAX_ATTEMPTS: int = 10
    ADMIN_LOGIN_WINDOW_SECONDS: int = 300

    # Network & Cache Governance
    TRUSTED_PROXIES: str = "127.0.0.1,::1"
    KEY_CACHE_TTL_SECONDS: int = 60
    SINGLEFLIGHT_LOCK_TTL_SECONDS: int = 15

    model_config = ConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore",
    )

    @property
    def trusted_proxies_list(self) -> list[str]:
        return [item.strip() for item in self.TRUSTED_PROXIES.split(",") if item.strip()]

    @model_validator(mode="after")
    def validate_production_security(self) -> "Settings":
        if self.APP_ENV.lower() == "production":
            if self.ADMIN_LOGIN_KEY.strip() in WEAK_ADMIN_KEYS or len(self.ADMIN_LOGIN_KEY.strip()) < 8:
                raise ValueError("生产环境 (APP_ENV=production) 必须配置长度至少 8 位且非默认值的 ADMIN_LOGIN_KEY")
        return self


settings = Settings()
