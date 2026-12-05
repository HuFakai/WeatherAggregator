import os
import re
import sys
from loguru import logger
from app.core.config import settings

_LOG_SECRET_RE = re.compile(
    r"((?:key|ak|sk|sn|token|appsecret|appid|secret)=)([^&\s'\"]+)",
    re.IGNORECASE,
)


def _redact_log_record(record: dict) -> None:
    msg = record.get("message")
    if isinstance(msg, str) and msg:
        record["message"] = _LOG_SECRET_RE.sub(lambda m: f"{m.group(1)}***", msg)


# Ensure logs directory exists
os.makedirs("logs", exist_ok=True)

# Configure logger with global secret redaction patcher
logger.remove() # Remove default handler
logger.configure(patcher=_redact_log_record)
logger.add(
    sys.stderr,
    level=settings.LOG_LEVEL,
    format="<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | <level>{level: <8}</level> | <cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>"
)

# Get service name from env, default to 'app'
service_name = os.getenv("SERVICE_NAME", "app")
log_file = f"logs/weather.{service_name}.log"

logger.add(
    log_file,
    rotation="00:00", # Rotate daily at midnight
    retention=settings.LOG_RETENTION, # Keep logs for 3 days
    level=settings.LOG_LEVEL,
    encoding="utf-8",
    # compression="zip"  # 不需要打包
)

__all__ = ["logger"]
