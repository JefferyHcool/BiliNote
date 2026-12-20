import asyncio
import os
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.staticfiles import StaticFiles
from dotenv import load_dotenv

from app.db.init_db import init_db
from app.db.provider_dao import seed_default_providers
from app.exceptions.exception_handlers import register_exception_handlers
from app.utils.logger import get_logger
from app.middleware import token_guard
from app.utils.security import get_backend_token
from app import create_app
from app.services.transcriber_config_manager import TranscriberConfigManager
from events import register_handler
from ffmpeg_helper import ensure_ffmpeg_or_raise

logger = get_logger(__name__)
load_dotenv()

# 读取 .env 中的路径
static_path = os.getenv('STATIC', '/static')
out_dir = os.getenv('OUT_DIR', './static/screenshots')

# 自动创建本地目录（static 和 static/screenshots）
static_dir = "static"
uploads_dir = "uploads"
if not os.path.exists(static_dir):
    os.makedirs(static_dir)
if not os.path.exists(uploads_dir):
    os.makedirs(uploads_dir)

if not os.path.exists(out_dir):
    os.makedirs(out_dir)

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动序列拆成 5 步、每步独立日志 + 异常时打明确的 [startup N/5 FAILED] 标记。
    # 目的：用户 docker logs 一眼能看出后端死在哪一步，避免「容器一直重启但看不出原因」。
    try:
        logger.info("[startup 1/5] register_handler() — 注册事件处理器")
        register_handler()

        logger.info("[startup 2/5] init_db() — 初始化 SQLite 数据库")
        init_db()

        logger.info("[startup 3/5] TranscriberConfigManager — 读取转写器配置")
        # 转写器不再在启动时强制初始化，而是在首次生成笔记时按需创建。
        # 如果配置了不可用的类型（如 mlx-whisper 未安装），会在使用时报错而非静默回退。
        _cfg = TranscriberConfigManager().get_config()
        logger.info(
            f"           当前转写器: type={_cfg['transcriber_type']}, "
            f"model_size={_cfg['whisper_model_size']}"
        )

        logger.info("[startup 4/5] seed_default_providers() — 初始化默认 LLM 供应商")
        seed_default_providers()

        # 把已配置的代理 export 到环境变量，让 huggingface_hub（whisper 模型下载）
        # 也能走代理——含转写时的按需下载（issue #417）。
        from app.services.proxy_config_manager import ProxyConfigManager
        _proxy = ProxyConfigManager().apply_to_env()
        if _proxy:
            logger.info(f"           已应用全局代理到环境变量: {_proxy}")

        # 中间产物（音频/视频/帧/截图）按 TTL 清理，避免长期运行把磁盘吃满。
        # RETENTION_DAYS=0 可关闭。
        from app.utils.retention import cleanup_expired_artifacts
        cleanup_expired_artifacts()

        logger.info("[startup 5/5] 启动完成，等待请求")
    except Exception:
        logger.exception("[startup FAILED] 后端启动期异常，详见堆栈；容器会退出并由 restart 策略决定是否重试")
        raise

    # 后台周期清理：只在启动时清一次的话，容器连续跑几个月磁盘照样会被吃满。
    # RETENTION_INTERVAL_HOURS=0 可关闭（退化为只在启动清理）。
    cleanup_task = None
    interval_hours = 0
    try:
        interval_hours = float(os.getenv("RETENTION_INTERVAL_HOURS", "24"))
    except (TypeError, ValueError):
        interval_hours = 24.0
    if interval_hours > 0:
        async def _retention_loop():
            while True:
                await asyncio.sleep(interval_hours * 3600)
                try:
                    from app.utils.retention import cleanup_expired_artifacts
                    # 清理是同步文件 IO，放线程池，别阻塞事件循环
                    await run_in_threadpool(cleanup_expired_artifacts)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("周期清理中间产物失败（忽略，继续下一轮）")

        cleanup_task = asyncio.create_task(_retention_loop())
        logger.info("已启动后台清理任务，间隔 %.1f 小时", interval_hours)

    yield

    # 关闭阶段：停掉后台清理 + 释放 image_proxy 连接池
    if cleanup_task is not None:
        cleanup_task.cancel()
        try:
            await cleanup_task
        except (asyncio.CancelledError, Exception):
            pass
    try:
        from app.routers.note import close_proxy_client
        await close_proxy_client()
    except Exception:
        logger.debug("关闭 image_proxy 连接池失败（忽略）")


app = create_app(lifespan=lifespan)


class StaticAwareGZipMiddleware(GZipMiddleware):
    """压缩 JSON/文本响应，跳过图片等已压缩的静态二进制资源。"""

    _SKIP_PREFIXES = ("/static", "/uploads")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path", "").startswith(self._SKIP_PREFIXES):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


# 允许的源：本地 web 端 + Tauri 桌面端 + 浏览器扩展（chrome/edge/firefox）
# 用 regex 是因为 chrome-extension://<id> 的 id 在每次开发版加载时不固定。
# 如果要锁死到自家扩展，设置环境变量 CHROME_EXTENSION_IDS=aaa...,bbb...
# Tauri 2 不同平台 webview origin 不一样，必须全列：
#   - macOS:   tauri://localhost  （自定义协议）
#   - Windows: https://tauri.localhost  （Edge WebView2）
#   - Linux:   http://tauri.localhost   （WebKitGTK）
def _build_cors_origin_regex() -> str:
    pinned = [i.strip() for i in os.getenv("CHROME_EXTENSION_IDS", "").split(",") if i.strip()]
    if pinned:
        # Chrome 扩展 ID 固定 32 位，字符集 a-p
        ext_pattern = "|".join(f"chrome-extension://{i.lower()}" for i in pinned)
        chrome_part = rf"^({ext_pattern})$"
    else:
        chrome_part = r"^chrome-extension://[a-p]{32}$"
    return (
        chrome_part
        + r"|^moz-extension://[0-9a-f-]{36}$"
        + r"|^http://(localhost|127\.0\.0\.1)(:\d+)?$"
        + r"|^https://(localhost|127\.0\.0\.1)(:\d+)?$"
        + r"|^tauri://localhost$"
        + r"|^https?://tauri\.localhost$"
    )


CORS_ORIGIN_REGEX = _build_cors_origin_regex()

# 令牌中间件先注册（内层），CORS 最后注册（外层）：保证 401 响应也带 CORS 头，
# 且预检 OPTIONS 不被拦截。
app.middleware("http")(token_guard)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=CORS_ORIGIN_REGEX,
    # 不再允许跨源携带凭证：本服务没有 Cookie 会话，放开只会放大 CSRF/越权面。
    # 需要认证时用 X-Bili-Token 头（见 app/utils/security.py）。
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    # 不启用 credentials 时放开自定义头是安全的，省得以后加头就要改这里
    allow_headers=["*"],
)
app.add_middleware(StaticAwareGZipMiddleware, minimum_size=1000)
register_exception_handlers(app)
app.mount(static_path, StaticFiles(directory=static_dir), name="static")
app.mount("/uploads", StaticFiles(directory=uploads_dir), name="uploads")


if __name__ == "__main__":
    port = int(os.getenv("BACKEND_PORT", "8483"))
    # 默认只监听回环：本地桌面/网页端够用，避免同网段任何人直连后端读密钥。
    # Docker/对外部署在 .env 里显式设 BACKEND_HOST=0.0.0.0。
    # 用 `or` 兜底：docker-compose 传入空串时不能把 host 设成 ""（uvicorn 会报错），
    # 空值一律按安全默认的 127.0.0.1 处理。
    host = (os.getenv("BACKEND_HOST") or "").strip() or "127.0.0.1"

    token = get_backend_token()
    exposed = host not in ("127.0.0.1", "localhost", "::1")
    if token:
        logger.info("已启用访问令牌校验（X-Bili-Token）")
    elif exposed:
        strict = os.getenv("BACKEND_STRICT_TOKEN", "false").strip().lower() in ("1", "true", "yes", "on")
        warning = (
            f"后端正在监听 {host}（非回环地址）但没有配置 BACKEND_TOKEN！"
            "任何能访问该端口的人都可以：读取明文下载 Cookie（SESSDATA 等价于账号密码）、"
            "读取所有 LLM 供应商配置、触发任意本机文件转码。"
            "请在 .env 里设置 BACKEND_TOKEN，或把 BACKEND_HOST 改回 127.0.0.1。"
        )
        if strict:
            logger.error(warning + " BACKEND_STRICT_TOKEN=true，拒绝启动。")
            raise SystemExit(1)
        logger.warning("⚠️ " + warning)
    else:
        logger.info("未配置 BACKEND_TOKEN：仅建议在回环地址监听时使用")

    logger.info(f"Starting server on {host}:{port}")
    uvicorn.run(app, host=host, port=port, reload=False)
