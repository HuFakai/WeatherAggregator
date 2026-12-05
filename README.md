# WeatherAggregator - 高性能多源天气数据聚合服务

[![Python](https://img.shields.io/badge/Python-3.11+-blue.svg)](https://www.python.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.104+-green.svg)](https://fastapi.tiangolo.com)
[![Pydantic](https://img.shields.io/badge/Pydantic-V2-orange.svg)](https://docs.pydantic.dev/)
[![Celery](https://img.shields.io/badge/Celery-5.3+-red.svg)](https://docs.celeryproject.org/)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

一个高可用、高性能的多渠道天气数据聚合与分发系统。支持多数据源可插拔工厂架构、智能 Key 轮询与精细化故障容灾、Redis 全生命周期治理、Celery Beat 动态调度热重载、双向参数兼容的 RESTful API 以及 Aetherial Studio 深色现代管理后台。

---

## ✨ 核心特性

- 🌤️ **多渠道多源聚合**: 预置集成 **和风天气 (`hefeng`)**、**易客天气 (`yiketianqi`)**、**百度地图天气 (`baidu`)**，支持并发按需聚合（Singleflight 防击穿）与渠道隔离原子更新。
- 🧩 **工厂化插件架构**: 采用 `FetcherRegistry` 单例注册工厂（运行期校验 `BaseFetcher` 继承与 `CHANNEL_NAME` 一致性），新增三方数据源仅需继承并添加 `@FetcherRegistry.register("channel_name")` 装饰器。
- ⚡ **Redis 内存与生命周期治理**: 所有 Redis Key 命名与 TTL 集中定义于 [app/core/redis_keys.py](app/core/redis_keys.py)，绑定自动过期；Celery 启用 `task_ignore_result = True`，杜绝元数据在 Redis 中堆积。
- 🔐 **智能 Key 轮询与精细化容灾**:
  - 渠道多 Key 池按北京时间切分日配额随机负载均衡；配额耗尽熔断至北京时间次日零点、QPM 限流短冷却、鉴权失败熔断 24h，**瞬态网络异常 (`requests.RequestException`) 绝不封禁 Key**。
  - 客户端 API Key 支持自定义修改，修改后通过 Redis Pipeline 自动平滑迁移最近 7 天的历史调用统计，监控报表无缝衔接。
  - 全系统日志内置 `mask_secret` 与正则凭证脱敏，禁止明文密钥落盘。
- 🔄 **Celery Beat 动态热重载**:
  - 基于 MongoDB 与 Redis 信号机制自定义 `DynamicMongoScheduler`，全项目统一使用北京时间 (`Asia/Shanghai`)。
  - 管理后台修改 Cron 表达式、启停渠道或 `wait_min`/`wait_max` 防抖延时后，**5 秒内动态热生效，无需重启 Celery Beat 容器或服务**。
- 🛡️ **精细化安全与限流**:
  - 天气接口支持 Header `X-API-Key` 与 Query `key` 双向鉴权、CIDR/IP 白名单、`TRUSTED_PROXIES` 真实 IP 防伪造提取与 QPM 速率限制。
  - 管理后台支持 HS256 JWT 会话签发/主动注销吊销与登录防爆破限流。
- 🎨 **Aetherial Studio 管理后台**:
  - 深色现代美学设计（遵循本地 Lucide 图标与 `prefers-reduced-motion` 无障碍规范）。
  - 提供数据渠道监控、Key 配额与熔断倒计时看板、多源气象同屏比对所、API 交互沙盒以及定时调度可视化编辑。

---

## 🚀 快速开始

### 前提条件

- Docker & Docker Compose（生产推荐）
- 或本地环境：Python 3.11+、MongoDB 4.6+、Redis 5.0+

### 方式 A: Docker / 1Panel 容器化部署 (生产推荐)

```bash
# 1. 克隆代码仓库并配置环境变量
git clone https://github.com/HuFakai/WeatherAggregator.git
cd WeatherAggregator
cp .env.example .env
# 编辑 .env 文件，设置数据库连接与强 ADMIN_LOGIN_KEY / ADMIN_TOKEN_SECRET

# 2. 构建并启动所有服务 (weather_app + weather_worker + weather_beat)
docker compose up -d --build

# 3. 访问服务与检查状态
docker compose ps
# Web API 接口文档: http://localhost:18050/docs
# 统一管理后台:     http://localhost:18050/admin
```

**1Panel / 宿主机数据库网络说明与常用运维命令**：
- `docker-compose.yml` 已配置 `extra_hosts: - "host.docker.internal:host-gateway"`。若 MongoDB/Redis 运行在宿主机，请确保其配置允许 Docker 网段访问（`bind 0.0.0.0` 且防火墙放行）并在 `.env` 保持 `host.docker.internal`。
- 若数据库运行在 1Panel 独立容器内且未映射宿主机端口，可将本项目服务接入 `1panel-network` 外部网络并直接填写容器名作为 `MONGO_HOST` / `REDIS_HOST`。
- **常用运维命令**：
  ```bash
  docker compose logs -f app                 # 查看 Web 实时日志 (worker / beat 同理)
  docker compose restart                     # 重启全部服务 (修改调度规则无需重启 beat)
  docker compose down && docker compose up -d --build  # 更新代码后重建启动
  ```
- 日志由 Loguru 按日自动轮转并依照 `LOG_RETENTION` 自动清理，无需手动 cron 清理脚本。

### 方式 B: 本地开发运行 (3 终端)

```bash
# 安装运行及测试依赖
pip install -r requirements.txt -r requirements-dev.txt
```

在项目根目录分别开启 3 个终端启动服务：

```bash
# 终端 1: Web 服务 (API 文档 http://127.0.0.1:18050/docs · 管理后台 http://127.0.0.1:18050/admin)
uvicorn app.main:app --reload --host 0.0.0.0 --port 18050

# 终端 2: Celery Worker (执行抓取任务)
celery -A app.celery_app worker -l info

# 终端 3: Celery Beat (DynamicMongoScheduler 动态定时调度)
celery -A app.celery_app beat -l info
```

---

## 📖 API 接口规范

### 1. 健康探针
- `GET /health`: 轻量存活探针（Liveness），返回 `{"status": "ok"}`。
- `GET /health/ready`: 依赖就绪探针（Readiness），检测 MongoDB 与 Redis 连通性（正常返回 `200`，降级返回 `503`）。

### 2. 对外天气聚合接口
同时支持 **Path 路径传参** 与 **Query 查询传参** 两种规范，响应模型为 `WeatherRecord`（参见 [app/models/weather.py](app/models/weather.py)）。

- **认证方式**: Header `X-API-Key: ck_xxxxxxxx`（推荐）或 Query `?key=ck_xxxxxxxx`
- **端点 1 (Path 传参)**: `GET /api/v1/weather/{city}`
- **端点 2 (Query 传参)**: `GET /api/v1/weather?city={city}`

```bash
# 使用城市名称 (Path + Query Key)
curl "http://localhost:18050/api/v1/weather/北京?key=your_client_key"

# 使用城市名称 (Query + Header Key)
curl -H "X-API-Key: your_client_key" "http://localhost:18050/api/v1/weather?city=北京"

# 使用城市 Adcode (如 110100)
curl "http://localhost:18050/api/v1/weather/110100?key=your_client_key"
```

<details>
<summary>点击展开天气聚合响应 JSON 示例</summary>

```json
{
  "_id": "110100",
  "city_name": "北京",
  "last_updated_at": "2026-09-18T22:15:00.123456+08:00",
  "sources": {
    "hefeng": [
      {
        "date": "2026-09-18",
        "temp_high": 26,
        "temp_low": 16,
        "weather_day": "晴",
        "weather_night": "多云",
        "humidity": 45,
        "wind_direction": "南风",
        "wind_scale": "1-2级",
        "aqi": 55,
        "aqi_level": "良",
        "lifestyle": [
          {
            "title": "紫外线指数",
            "level": "中等",
            "desc": "涂擦SPF大于15、PA+防晒护肤品。"
          }
        ]
      }
    ],
    "yiketianqi": [ ... ],
    "baidu": [ ... ]
  }
}
```

</details>

### 3. 管理后台接口 (`/api/v1/admin`)
除 `/login` 与 `/logout` 外，其余接口均需携带 `Authorization: Bearer <token>`、`X-Admin-Token` 或 `X-Admin-Key`：

| 方法与路径 | 用途说明 |
|---|---|
| `POST /api/v1/admin/login` · `GET /session` · `POST /logout` | 管理员登录签发 HS256 JWT（含 IP 防爆破）、会话校验与吊销注销 |
| `GET/POST/PUT/DELETE /api/v1/admin/keys` | 客户端密钥 CRUD（`PUT` 支持自定义 `new_key` 并平滑迁移 7 日统计及 CIDR 白名单校验） |
| `GET /api/v1/admin/channels` | 获取渠道配置、Key 池 3 日统计、熔断倒计时与调度规则 |
| `PUT /api/v1/admin/channels/{channel}/schedule` | 修改 Cron（支持逗号/换行多表达式）、启停及 `wait_min`/`wait_max` 并触发 Beat 5 秒内热重载 |
| `POST/DELETE /api/v1/admin/channels/{channel}/keys` | 增删第三方渠道 Key（删除时同步清理 Redis 统计与熔断） |
| `PUT /api/v1/admin/channels/{channel}/keys/status` | 启用/禁用指定渠道 Key (`active` / `disabled`) |
| `DELETE /api/v1/admin/channels/{channel}/keys/invalid` | 手动解除指定渠道 Key 的 Redis 熔断标记 |
| `POST /api/v1/admin/channels/{channel}/update` | 异步触发单个渠道的全量城市采集任务 |
| `GET /api/v1/admin/insights/cities` · `GET .../insights/weather` | 获取多源比对所城市摘要及实况/多日温差比对报文 |

---

## 🛠️ 技术栈、数据模型与治理速查

### 技术栈
- **Web 核心**: FastAPI 0.104+ + AnyIO (`to_thread.run_sync` 桥接同步 DB/Redis I/O)
- **数据校验**: Pydantic V2（`model_dump` 与 `ConfigDict`）
- **分布式调度**: Celery 5.3+ + 自定义 `DynamicMongoScheduler`
- **存储与缓存**: MongoDB 4.6+ & Redis 5.0+
- **日志**: Loguru（按日轮转 + 敏感凭证脱敏）

### MongoDB 集合与 Pydantic V2 模型对应
| 集合名 | 模型定义 | 说明与特殊字段 |
|---|---|---|
| `cities` | [app/models/city.py](app/models/city.py) (`CityDocument`) | `_id`/`adcode`/`name`/`is_active`/`mappings.{channel}` |
| `channel_configs` | [app/models/channel.py](app/models/channel.py) (`ChannelConfigDocument`) | `_id`/`cron`/`wait_min`/`wait_max`/`keys_pool`；复合 Key 格式：和风 `API_HOST\|API_KEY`、易客 `appid\|appsecret`、百度 `ak\|sk` |
| `client_keys` | [app/models/client_key.py](app/models/client_key.py) (`ClientKey`) | `key`/`name`/`qpm_limit`/`ip_whitelist_enabled`/`ip_whitelist` |
| `weather_records` | [app/models/weather.py](app/models/weather.py) (`WeatherRecord`) | 按 `sources.{channel}` 与 `channel_updated_at.{channel}` 渠道隔离原子写入 |

### Redis Key 与生命周期治理 ([app/core/redis_keys.py](app/core/redis_keys.py))
| Key 模式 | 用途 | TTL / 保留策略 |
|---|---|---|
| `stats:usage:{channel}:{date}` | 渠道 Key 每日调用计数 (Hash) | `259200s` (3 天) |
| `weather:invalid:{channel}:{key}` | 渠道 Key 熔断标记 | `86400s` 或至北京时间次日零点 |
| `usage:client:{key}:{date}` | 客户端 Key 每日统计 | 7 天（改 Key 时自动迁移剩余 TTL） |
| `cache:client_key:{key}` | 客户端 Key 鉴权短期缓存 | `KEY_CACHE_TTL_SECONDS` (默认 `60s`) |
| `rate_limit:client:{key}:{minute}` | 客户端 QPM 滑动窗口计数 | `65s` |
| `weather:lock:fetch:{city_id}` | 实时聚合 Singleflight 防击穿锁 | `SINGLEFLIGHT_LOCK_TTL_SECONDS` (默认 `15s`) |
| `weather:task:lock:{channel}:{adcode}` | Celery 采集任务防重锁 | `60s` |
| `weather:beat:reload_flag` | Celery Beat 动态调度热重载信号 | 持久信号键 |
| `admin:session:{jti}` · `admin:session:revoked:{jti}` · `admin:login:fail:{ip}` | 管理员 JWT 会话、吊销列表与登录防爆破 | 随会话或登录窗口过期 |

---

## 📂 项目结构说明

```text
WeatherAggregator/
├── app/
│   ├── api/
│   │   └── v1/
│   │       └── endpoints/
│   │           ├── admin.py        # 管理后台 API (JWT 会话、密钥、调度、多源比对)
│   │           └── weather.py      # 天气对外聚合 API (Path/Query 双向路由)
│   ├── core/
│   │   ├── config.py               # 环境变量配置与生产安全校验
│   │   ├── db.py                   # MongoDB 与 Redis 单例直连及索引管理
│   │   ├── key_manager.py          # 三方数据源 Key 池管理 (带 TTL 生命周期)
│   │   ├── client_key_manager.py   # 客户端 Key 鉴权/缓存/限流/平滑修改迁移
│   │   ├── city_manager.py         # 城市库元数据与映射解析
│   │   ├── redis_keys.py           # Redis Key 命名与 TTL 单一事实源
│   │   ├── security.py             # HS256 JWT、防爆破限流、CIDR 校验与日志脱敏
│   │   ├── timezone.py             # 全项目北京时间 (Asia/Shanghai) 校准工具
│   │   └── logger.py               # Loguru 结构化日志与敏感凭证脱敏
│   ├── models/
│   │   ├── weather.py              # Pydantic V2 天气核心数据模型
│   │   ├── client_key.py           # 客户端密钥模型
│   │   ├── channel.py              # 渠道配置与 Key 池校验模型
│   │   └── city.py                 # 城市基础信息与映射模型
│   ├── services/
│   │   └── weather_service.py      # 并发聚合、Singleflight 防击穿与比对报文构建
│   ├── worker/
│   │   ├── fetchers/               # 数据抓取器工厂模块
│   │   │   ├── registry.py         # FetcherRegistry 工厂类 (含契约校验)
│   │   │   ├── base.py             # 抓取器抽象基类 (连接池与复合 Key 解析)
│   │   │   ├── hefeng.py           # 和风天气抓取器
│   │   │   ├── yike.py             # 易客天气抓取器
│   │   │   └── baidu.py            # 百度地图天气抓取器
│   │   ├── scheduler.py            # DynamicMongoScheduler 动态调度器
│   │   └── tasks.py                # Celery 采集与非阻塞 countdown 分发任务
│   ├── static/                     # 管理后台静态资源 (Aetherial Studio CSS / JS / 本地 Lucide)
│   ├── templates/                  # 后台 HTML 视图
│   ├── celery_app.py               # Celery 应用配置与调度器挂载
│   └── main.py                     # FastAPI 应用入口与健康探针
├── scripts/
│   └── check_invariants.py         # 架构不变量与代码规范静态检查脚本
├── tests/
│   ├── test_optimizations.py       # 核心业务与架构优化综合测试
│   ├── test_cron_schedule.py       # 调度器规则解析单元测试
│   ├── test_upgrade_features.py    # 安全鉴权、抓取器容错与并发测试
│   ├── test_admin_integration.py   # 管理后台与健康探针端到端集成测试
│   └── test_repo_invariants.py     # 仓库不变量与契约测试
├── .github/workflows/ci.yml        # GitHub Actions 自动化验证流水线
├── docker-compose.yml              # 生产级多服务容器编排
├── Dockerfile                      # 服务镜像定义
├── pyproject.toml                  # Python 版本与项目元数据
└── requirements.txt                # 纯净运行依赖
```

---

## ⚙️ 环境配置说明 (.env)

系统全面采用数据库直连机制，完整配置模板见 [.env.example](.env.example)：

```ini
APP_ENV=production
WEB_PORT=18050

# MongoDB 直连配置
MONGO_HOST=127.0.0.1
MONGO_PORT=27017
MONGO_USER=root
MONGO_PASS=your_mongo_password
MONGO_DB=weather_aggregator
AUTH_DB=admin

# Redis 直连配置
REDIS_HOST=127.0.0.1
REDIS_PORT=6379
REDIS_PASS=your_redis_password

# 日志配置
LOG_LEVEL=INFO
LOG_RETENTION=7 days

# 管理后台登录超级密钥与会话配置 (生产环境 ADMIN_LOGIN_KEY 必须至少 8 位且非默认弱口令)
ADMIN_LOGIN_KEY=your_secure_admin_key_here
ADMIN_TOKEN_SECRET=your_random_hmac_secret_here
ADMIN_SESSION_TTL_SECONDS=86400

# 受信任反向代理列表 (逗号分隔 IP 或 CIDR)
TRUSTED_PROXIES=127.0.0.1,::1
```

---

## 🔧 开发者扩展与质量验证

### 如何新增一个天气数据源？

1. 在 `app/worker/fetchers/` 目录下新建抓取器文件（如 `caiyun.py`）。
2. 继承 `BaseFetcher`（复用 `self.session` 连接池，勿直接调用 `requests.get`）、声明匹配 `CHANNEL_NAME` 并添加 `@FetcherRegistry.register("渠道唯一标识")`：

```python
from app.worker.fetchers.base import BaseFetcher
from app.worker.fetchers.registry import FetcherRegistry
from app.models.weather import StandardDailyWeather

@FetcherRegistry.register("caiyun")
class CaiyunFetcher(BaseFetcher):
    CHANNEL_NAME = "caiyun"

    def fetch(self, city_id: str) -> dict:
        # 调用 self.session.get(...) 获取原始数据；区分配额/鉴权错误与瞬态网络异常
        ...

    def normalize(self, raw_data: dict) -> list[StandardDailyWeather]:
        # 将原始数据清洗为统一 StandardDailyWeather 模型列表
        ...
```

3. 在 `app/worker/fetchers/__init__.py` 中导入并导出该类即可（已由 `scripts/check_invariants.py` 自动校验注册与导入完整性）。

### 运行检查与测试套件

```bash
# 运行静态不变量检查与全量 pytest 测试套件 (CI 同款命令)
.venv/bin/python scripts/check_invariants.py && .venv/bin/pytest -q

# 本地服务已启动时，也可运行端到端实时验证脚本
.venv/bin/python tests/verify_core_features.py
```

---

## 📄 许可证

本项目基于 [MIT License](LICENSE) 开源。
