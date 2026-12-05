from __future__ import annotations

import ast
import importlib
import inspect
import pathlib
import re
import shutil
import subprocess
import sys
from typing import List

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

EMOJI_PATTERN = re.compile(r"[\U0001F300-\U0001FAFF]")
EXTERNAL_CDN_PATTERN = re.compile(r"""<(?:script|link)\b[^>]*(?:src|href)\s*=\s*["']https?://""", re.IGNORECASE)
IMG_TAG_PATTERN = re.compile(r"<img\b[^>]*>", re.IGNORECASE)


def _iter_py_files(base_dir: pathlib.Path) -> List[pathlib.Path]:
    return sorted(p for p in base_dir.rglob("*.py") if "__pycache__" not in p.parts)


def check_fetchers(root: pathlib.Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    fetchers_dir = root / "app" / "worker" / "fetchers"
    init_file = fetchers_dir / "__init__.py"
    if not init_file.exists():
        return ["缺少 app/worker/fetchers/__init__.py"]

    init_text = init_file.read_text(encoding="utf-8")

    # 动态加载模块包并检查注册与导出
    importlib.import_module("app.worker.fetchers")
    from app.worker.fetchers.base import BaseFetcher
    from app.worker.fetchers.registry import FetcherRegistry

    registered_classes = {
        ch: FetcherRegistry.get_fetcher_class(ch) for ch in FetcherRegistry.list_supported_channels()
    }
    registered_by_cls = {cls: ch for ch, cls in registered_classes.items() if cls is not None}

    for py_file in sorted(fetchers_dir.glob("*.py")):
        if py_file.name in {"__init__.py", "base.py", "registry.py"}:
            continue
        mod_name = f"app.worker.fetchers.{py_file.stem}"
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))

        # 禁止直接调用 requests.get/post/put/delete/request，必须复用 self.session
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "requests"
                and node.func.attr in {"get", "post", "put", "delete", "patch", "request"}
            ):
                errors.append(
                    f"{py_file.relative_to(root)}:{node.lineno} 禁止直接调用 requests.{node.func.attr}，请使用 self.session"
                )

        if py_file.stem not in init_text and mod_name not in init_text:
            errors.append(f"app/worker/fetchers/__init__.py 未导入抓取器模块 {mod_name}")

        module = importlib.import_module(mod_name)
        concrete_subclasses = [
            obj
            for _, obj in inspect.getmembers(module, inspect.isclass)
            if obj.__module__ == mod_name and issubclass(obj, BaseFetcher) and obj is not BaseFetcher
        ]
        if not concrete_subclasses:
            errors.append(f"{py_file.relative_to(root)} 未定义 BaseFetcher 子类")
            continue

        for cls in concrete_subclasses:
            if cls not in registered_by_cls:
                errors.append(f"{cls.__name__} 未使用 @FetcherRegistry.register(...) 注册")
            channel_attr = getattr(cls, "CHANNEL_NAME", None)
            if not channel_attr:
                errors.append(f"{cls.__name__} 缺少 CHANNEL_NAME 类属性")
            elif cls in registered_by_cls and registered_by_cls[cls] != channel_attr:
                errors.append(
                    f"{cls.__name__}.CHANNEL_NAME ({channel_attr}) 与注册名 ({registered_by_cls[cls]}) 不一致"
                )

    return errors


def check_timezone_usage(root: pathlib.Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    app_dir = root / "app"
    tz_file = (app_dir / "core" / "timezone.py").resolve()

    for py_file in _iter_py_files(app_dir):
        if py_file.resolve() == tz_file:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            attr = node.func.attr
            owner = node.func.value
            owner_name = owner.id if isinstance(owner, ast.Name) else (owner.attr if isinstance(owner, ast.Attribute) else None)
            if owner_name == "datetime" and attr == "utcnow":
                errors.append(f"{py_file.relative_to(root)}:{node.lineno} 禁止调用 datetime.utcnow()，请使用 app.core.timezone")
            elif owner_name == "datetime" and attr == "now" and not node.args and not node.keywords:
                errors.append(f"{py_file.relative_to(root)}:{node.lineno} 禁止调用无时区 datetime.now()，请使用 get_beijing_now()")
            elif owner_name == "date" and attr == "today":
                errors.append(f"{py_file.relative_to(root)}:{node.lineno} 禁止调用 date.today()，请使用 get_beijing_date()")
    return errors


def check_non_blocking_async(root: pathlib.Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    targets = [root / "app" / "worker" / "tasks.py"] + _iter_py_files(root / "app" / "api")

    for py_file in targets:
        if not py_file.exists():
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        if py_file.name == "tasks.py":
            for node in ast.walk(tree):
                if _is_time_sleep_call(node):
                    errors.append(f"{py_file.relative_to(root)}:{node.lineno} 禁止在 Celery 任务中使用 time.sleep，请使用 countdown")
        else:
            for node in ast.walk(tree):
                if isinstance(node, ast.AsyncFunctionDef):
                    for child in ast.walk(node):
                        if _is_time_sleep_call(child):
                            errors.append(
                                f"{py_file.relative_to(root)}:{child.lineno} 禁止在 async def {node.name} 中调用 time.sleep"
                            )
    return errors


def _is_time_sleep_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "time"
        and node.func.attr == "sleep"
    )


def check_redis_key_conventions(root: pathlib.Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    stale_prefixes = ("weather:stats:", "weather:rate:")
    for py_file in _iter_py_files(root / "app"):
        text = py_file.read_text(encoding="utf-8")
        for prefix in stale_prefixes:
            if prefix in text:
                errors.append(f"{py_file.relative_to(root)} 包含已废弃 Redis 前缀 '{prefix}'")
    return errors


def check_pydantic_v2_conventions(root: pathlib.Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    for py_file in _iter_py_files(root / "app" / "models"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "Config":
                errors.append(f"{py_file.relative_to(root)}:{node.lineno} 禁止使用 Pydantic V1 class Config，请改用 model_config = ConfigDict(...)")

    for py_file in _iter_py_files(root / "app"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "dict":
                if not node.args and not node.keywords:
                    errors.append(f"{py_file.relative_to(root)}:{node.lineno} 疑似调用 Pydantic V1 .dict()，请改用 .model_dump()")
    return errors


def check_deploy_and_env_consistency(root: pathlib.Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    from app.core.config import Settings

    env_example = root / ".env.example"
    if not env_example.exists():
        errors.append("缺少 .env.example")
    else:
        settings_fields = set(Settings.model_fields.keys())
        for idx, line in enumerate(env_example.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key = stripped.split("=", 1)[0].strip()
            if key not in settings_fields:
                errors.append(f".env.example:{idx} 变量 '{key}' 未在 app/core/config.py Settings 中声明")

    dockerfile = root / "Dockerfile"
    if dockerfile.exists():
        df_text = dockerfile.read_text(encoding="utf-8")
        for token in ("TZ=Asia/Shanghai", "18050", "/health"):
            if token not in df_text:
                errors.append(f"Dockerfile 缺少关键配置 '{token}'")
    else:
        errors.append("缺少 Dockerfile")

    compose_file = root / "docker-compose.yml"
    if compose_file.exists():
        dc_text = compose_file.read_text(encoding="utf-8")
        for token in ("TZ=Asia/Shanghai", "18050", "/health", "host.docker.internal:host-gateway"):
            if token not in dc_text:
                errors.append(f"docker-compose.yml 缺少关键配置 '{token}'")
    else:
        errors.append("缺少 docker-compose.yml")

    return errors


def check_ui_invariants(root: pathlib.Path = REPO_ROOT) -> List[str]:
    errors: List[str] = []
    html_file = root / "app" / "templates" / "admin.html"
    css_file = root / "app" / "static" / "css" / "admin.css"
    js_file = root / "app" / "static" / "js" / "admin.js"

    if html_file.exists():
        html_text = html_file.read_text(encoding="utf-8")
        for idx, line in enumerate(html_text.splitlines(), start=1):
            if EMOJI_PATTERN.search(line):
                errors.append(f"app/templates/admin.html:{idx} 包含 UI Emoji，请改用 Lucide SVG 图标")
        if EXTERNAL_CDN_PATTERN.search(html_text):
            errors.append("app/templates/admin.html 禁止引用外部 HTTP/HTTPS CDN 资源")
        for match in IMG_TAG_PATTERN.finditer(html_text):
            tag = match.group(0)
            if not re.search(r"\balt\s*=", tag, re.IGNORECASE):
                errors.append(f"app/templates/admin.html <img> 标签缺少 alt 属性: {tag[:60]}")
    else:
        errors.append("缺少 app/templates/admin.html")

    if css_file.exists():
        css_text = css_file.read_text(encoding="utf-8")
        if "@media (prefers-reduced-motion: reduce)" not in css_text:
            errors.append("app/static/css/admin.css 缺少 @media (prefers-reduced-motion: reduce)")
    else:
        errors.append("缺少 app/static/css/admin.css")

    if js_file.exists():
        js_text = js_file.read_text(encoding="utf-8")
        for idx, line in enumerate(js_text.splitlines(), start=1):
            if EMOJI_PATTERN.search(line):
                errors.append(f"app/static/js/admin.js:{idx} 包含 UI Emoji，请改用 Lucide SVG 图标")
        node_bin = shutil.which("node")
        if node_bin:
            proc = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True)
            if proc.returncode != 0:
                errors.append(f"app/static/js/admin.js JS 语法检查失败: {proc.stderr.strip()}")
    else:
        errors.append("缺少 app/static/js/admin.js")

    return errors


def check_log_secret_redaction(root: pathlib.Path = REPO_ROOT) -> List[str]:
    """禁止 logger.* 直接打印明文密钥变量或未脱敏的抓取器异常对象"""
    errors: List[str] = []
    sensitive_names = {
        "key",
        "key_str",
        "new_key",
        "ak",
        "sk",
        "secret",
        "appsecret",
        "token",
        "x_admin_key",
        "x_admin_token",
        "ADMIN_LOGIN_KEY",
        "ADMIN_TOKEN_SECRET",
    }
    safe_wrappers = {"mask_secret", "redact_url_secrets"}

    for py_file in _iter_py_files(root / "app"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        is_fetcher = "fetchers" in py_file.parts
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "logger"
                and node.func.attr in {"debug", "info", "warning", "error", "critical", "exception"}
            ):
                continue

            for arg in list(node.args) + [kw.value for kw in node.keywords]:
                _scan_logger_expr_for_secrets(
                    arg, py_file, root, sensitive_names, safe_wrappers, is_fetcher, errors
                )
    return errors


def _scan_logger_expr_for_secrets(
    expr: ast.AST,
    py_file: pathlib.Path,
    root: pathlib.Path,
    sensitive_names: set[str],
    safe_wrappers: set[str],
    is_fetcher: bool,
    errors: List[str],
) -> None:
    if isinstance(expr, ast.Call):
        func_name = expr.func.id if isinstance(expr.func, ast.Name) else None
        if func_name in safe_wrappers:
            return
    if isinstance(expr, ast.FormattedValue):
        val = expr.value
        if isinstance(val, ast.Call) and isinstance(val.func, ast.Name) and val.func.id in safe_wrappers:
            return
        if isinstance(val, ast.Name):
            if val.id in sensitive_names:
                errors.append(
                    f"{py_file.relative_to(root)}:{val.lineno} 日志直接输出敏感变量 '{val.id}'，请使用 mask_secret()"
                )
                return
            if is_fetcher and val.id in {"exc", "err", "e"}:
                errors.append(
                    f"{py_file.relative_to(root)}:{val.lineno} 抓取器日志直接输出异常 '{val.id}'，请使用 redact_url_secrets()"
                )
                return
    for child in ast.iter_child_nodes(expr):
        _scan_logger_expr_for_secrets(
            child, py_file, root, sensitive_names, safe_wrappers, is_fetcher, errors
        )


def check_unique_routes_and_definitions(root: pathlib.Path = REPO_ROOT) -> List[str]:
    """禁止同模块重名顶层函数/类定义，并禁止 FastAPI 重复注册同一 (METHOD, path)"""
    errors: List[str] = []
    for py_file in _iter_py_files(root / "app"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        seen_top: dict[str, int] = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name in seen_top:
                    errors.append(
                        f"{py_file.relative_to(root)}:{node.lineno} 重复定义 '{node.name}' (首次定义于第 {seen_top[node.name]} 行)"
                    )
                else:
                    seen_top[node.name] = node.lineno

    from app.main import app

    route_counts: dict[tuple[str, str], int] = {}
    for route in app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None) or set()
        for method in methods:
            key = (method, path)
            route_counts[key] = route_counts.get(key, 0) + 1
    for (method, path), count in sorted(route_counts.items()):
        if count > 1:
            errors.append(f"FastAPI 路由重复注册 {count} 次: {method} {path}")
    return errors


def check_null_safe_dict_iteration(root: pathlib.Path = REPO_ROOT) -> List[str]:
    """禁止 `for x in d.get(k, [])` 写法（当字段值为 None 时会抛出 TypeError），应写 `d.get(k) or []`"""
    errors: List[str] = []
    for py_file in _iter_py_files(root / "app"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.For)
                and isinstance(node.iter, ast.Call)
                and isinstance(node.iter.func, ast.Attribute)
                and node.iter.func.attr == "get"
                and len(node.iter.args) >= 2
            ):
                errors.append(
                    f"{py_file.relative_to(root)}:{node.lineno} 禁止直接迭代 `.get(..., default)`，请改为 `.get(...) or []`"
                )
    return errors


def _max_nesting_depth(node: ast.AST, depth: int = 0) -> int:
    next_depth = depth + (
        1
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith))
        else 0
    )
    return max([next_depth] + [_max_nesting_depth(child, next_depth) for child in ast.iter_child_nodes(node)])


def check_fetcher_complexity(root: pathlib.Path = REPO_ROOT) -> List[str]:
    """限制抓取器单方法行数 (<= 100) 与控制流嵌套深度 (<= 5)"""
    errors: List[str] = []
    fetchers_dir = root / "app" / "worker" / "fetchers"
    for py_file in sorted(fetchers_dir.glob("*.py")):
        if py_file.name in {"__init__.py", "base.py", "registry.py"}:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                line_count = (node.end_lineno or node.lineno) - node.lineno + 1
                depth = _max_nesting_depth(node)
                if line_count > 100:
                    errors.append(
                        f"{py_file.relative_to(root)}:{node.lineno} 方法 {node.name} 过长 ({line_count} 行 > 100)"
                    )
                if depth > 5:
                    errors.append(
                        f"{py_file.relative_to(root)}:{node.lineno} 方法 {node.name} 嵌套过深 ({depth} 层 > 5)"
                    )
    return errors


def run_all_checks(root: pathlib.Path = REPO_ROOT) -> List[str]:
    checks = [
        check_fetchers,
        check_timezone_usage,
        check_non_blocking_async,
        check_redis_key_conventions,
        check_pydantic_v2_conventions,
        check_deploy_and_env_consistency,
        check_ui_invariants,
        check_log_secret_redaction,
        check_unique_routes_and_definitions,
        check_null_safe_dict_iteration,
        check_fetcher_complexity,
    ]
    all_errors: List[str] = []
    for fn in checks:
        all_errors.extend(fn(root))
    return all_errors


def main() -> int:
    errors = run_all_checks(REPO_ROOT)
    if errors:
        print("Repository invariant checks FAILED:", file=sys.stderr)
        for err in errors:
            print(f" - {err}", file=sys.stderr)
        return 1
    print("All repository invariant checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
