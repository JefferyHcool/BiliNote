"""HTTP 中间件：可选的访问令牌校验。

单独成模块，让 `app/utils/security.py` 保持无 Web 框架依赖（可被下载器、
校验器等纯逻辑模块直接复用，也方便单测单独加载）。

启用方式：设置 BACKEND_TOKEN 环境变量，或写入 config/.backend_token。
未配置时中间件直接放行，行为与升级前完全一致。
"""
from starlette.responses import JSONResponse

from app.utils.security import (
    PUBLIC_API_PATHS,
    TOKEN_HEADER,
    token_matches,
)


async def token_guard(request, call_next):
    path = request.url.path
    if (
        not path.startswith("/api")
        or path in PUBLIC_API_PATHS
        or request.method == "OPTIONS"
    ):
        return await call_next(request)

    if not token_matches(request.headers.get(TOKEN_HEADER, "")):
        return JSONResponse(
            status_code=401,
            content={"code": 401, "msg": "unauthorized", "data": None},
            headers={"WWW-Authenticate": TOKEN_HEADER},
        )
    return await call_next(request)
