from contextlib import asynccontextmanager
import os
import time
import uuid

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.api.v1.endpoints import admin, weather
from app.core.db import close_db, db_manager, ensure_indexes
from app.core.logger import logger


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    FastAPI 应用生命周期钩子：启动时确保索引，关闭时优雅释放数据库与 Redis 连接
    """
    await anyio.to_thread.run_sync(ensure_indexes)
    logger.info("WeatherAggregator Web 服务启动完成")
    try:
        yield
    finally:
        await anyio.to_thread.run_sync(close_db)
        logger.info("WeatherAggregator Web 服务已优雅关闭")


app = FastAPI(title="Weather Aggregator API", lifespan=lifespan)


@app.middleware("http")
async def request_tracing_middleware(request: Request, call_next):
    """
    请求链路追踪中间件：生成/透传 X-Request-ID 并记录接口响应耗时
    """
    request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
    start = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
    response.headers["X-Request-ID"] = request_id
    if not request.url.path.startswith("/static"):
        logger.info(
            f"[{request_id}] {request.method} {request.url.path} -> {response.status_code} ({elapsed_ms}ms)"
        )
    return response


# Mount Static Files
static_dir = os.path.join(os.path.dirname(__file__), "static")
if not os.path.exists(static_dir):
    os.makedirs(static_dir)
app.mount("/static", StaticFiles(directory=static_dir), name="static")

# Templates
templates_dir = os.path.join(os.path.dirname(__file__), "templates")
if not os.path.exists(templates_dir):
    os.makedirs(templates_dir)
templates = Jinja2Templates(directory=templates_dir)

# Register Routers
app.include_router(weather.router, prefix="/api/v1/weather", tags=["weather"])
app.include_router(admin.router, prefix="/api/v1/admin", tags=["admin"])


@app.get("/")
def read_root():
    return {"message": "Welcome to Weather Aggregator API"}


@app.get("/health", tags=["health"])
def health_liveness():
    """
    轻量存活探针 (Liveness)
    """
    return {"status": "ok"}


@app.get("/health/ready", tags=["health"])
async def health_readiness():
    """
    依赖就绪探针 (Readiness)：检查 MongoDB 与 Redis 连通性
    """
    def _check():
        checks = {"mongodb": False, "redis": False}
        try:
            db = db_manager.get_db()
            db.client.admin.command("ping")
            checks["mongodb"] = True
        except Exception as exc:
            logger.warning(f"Readiness MongoDB check failed: {exc}")

        try:
            redis_client = db_manager.get_redis()
            checks["redis"] = bool(redis_client.ping())
        except Exception as exc:
            logger.warning(f"Readiness Redis check failed: {exc}")

        return checks

    checks = await anyio.to_thread.run_sync(_check)
    all_ok = all(checks.values())
    status_code = 200 if all_ok else 503
    return JSONResponse(
        status_code=status_code,
        content={"status": "ready" if all_ok else "degraded", "checks": checks},
    )


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    return templates.TemplateResponse("admin.html", {"request": request})
