"""安全工具：访问令牌、路径约束、URL/SSRF 校验、错误信息脱敏、密钥掩码。

集中放在一处，供路由器与下载器复用，便于审计与单测。
"""
from __future__ import annotations

import hmac
import ipaddress
import os
import re
import socket
import threading
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# 1) 可选访问令牌
#
# 桌面端/扩展默认不需要令牌（后端只监听 127.0.0.1）。一旦通过 BACKEND_TOKEN
# 环境变量或 config/.backend_token 文件配置了令牌，所有 /api 请求必须带
# `X-Bili-Token` 头，否则 401。这样「对外暴露后端」的部署也能立刻加上认证，
# 而无需改动客户端（未配置时行为不变）。
# ---------------------------------------------------------------------------
TOKEN_HEADER = "x-bili-token"
TOKEN_FILE = Path(os.getenv("BACKEND_TOKEN_FILE", "config/.backend_token"))
# 存活探测类路径不校验令牌：容器 healthcheck、桌面端 ready-probe 依赖它们
PUBLIC_API_PATHS = frozenset({"/api/sys_check", "/api/sys_health"})

# 文件令牌按 (mtime, size) 缓存：token_guard 会在**每个** /api 请求上调用
# token_matches()，历史实现每次都 exists() + read_text()，前端 3s 轮询 + 扩展
# 轮询叠加起来就是持续的同步文件 IO，而且跑在 async 中间件里会阻塞事件循环。
# 保留 stat（微秒级）用于感知令牌轮换，把 open/read/close 降到「变更时才做」。
_TOKEN_FILE_LOCK = threading.Lock()
_TOKEN_FILE_CACHE: Optional[tuple[tuple[int, int], Optional[str]]] = None


def _read_token_file() -> Optional[str]:
    global _TOKEN_FILE_CACHE
    try:
        st = TOKEN_FILE.stat()
    except OSError:
        with _TOKEN_FILE_LOCK:
            _TOKEN_FILE_CACHE = None
        return None

    signature = (st.st_mtime_ns, st.st_size)
    with _TOKEN_FILE_LOCK:
        cached = _TOKEN_FILE_CACHE
    if cached is not None and cached[0] == signature:
        return cached[1]

    try:
        token = TOKEN_FILE.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None

    with _TOKEN_FILE_LOCK:
        _TOKEN_FILE_CACHE = (signature, token)
    return token


def get_backend_token() -> Optional[str]:
    """返回当前生效的访问令牌；未配置时返回 None（表示不启用鉴权）。"""
    env_token = os.getenv("BACKEND_TOKEN", "").strip()
    if env_token:
        return env_token
    return _read_token_file()


def token_matches(supplied: str) -> bool:
    expected = get_backend_token()
    if not expected:
        return True
    supplied = supplied or ""
    return bool(supplied) and hmac.compare_digest(supplied, expected)


# ---------------------------------------------------------------------------
# 1.1) 本地绝对路径开关
#
# 单一实现，router 入参校验与 downloader 兜底共用。历史上两处各自读环境变量
# 且默认值相反（router=false / downloader=true），只要有一处漏设就等于放行
# 「任意本机文件读取 → ffmpeg 转码 → 内容进 LLM」。
# 默认 false：对外暴露时不需要额外配置就是安全的；桌面端想拖绝对路径需显式开启。
# ---------------------------------------------------------------------------
def allow_local_absolute_paths() -> bool:
    return os.getenv("ALLOW_LOCAL_ABSOLUTE_PATHS", "false").strip().lower() in (
        "1", "true", "yes", "on",
    )


# ---------------------------------------------------------------------------
# 2) 路径约束
# ---------------------------------------------------------------------------
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_UNSAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]")


def is_safe_task_id(task_id: object) -> bool:
    """task_id 由后端 uuid4() 生成，任何非 UUID 形态一律视为非法输入。"""
    return isinstance(task_id, str) and bool(UUID_RE.match(task_id))


def require_task_id(task_id: object) -> str:
    if not is_safe_task_id(task_id):
        raise ValueError("非法的 task_id（必须是 UUID）")
    return str(task_id)


def safe_path(base: str | os.PathLike, name: str) -> Path:
    """把 name 拼到 base 下，并确保结果仍在 base 内（阻断 ../ 与绝对路径）。"""
    base_path = Path(base).resolve()
    target = (base_path / str(name)).resolve()
    if target != base_path and base_path not in target.parents:
        raise ValueError(f"路径越界: {name}")
    return target


def safe_filename(name: Optional[str], fallback: str = "file") -> str:
    """把客户端文件名压成安全字符集（不含路径分隔符）。"""
    raw = os.path.basename(str(name or "").replace("\\", "/")).strip()
    cleaned = _UNSAFE_FILENAME_RE.sub("_", raw)
    cleaned = cleaned.strip("._")
    return cleaned or fallback


# ---------------------------------------------------------------------------
# 3) URL / SSRF 校验
# ---------------------------------------------------------------------------
class UnsafeUrlError(ValueError):
    """URL 不可信（协议、主机或解析地址不符合要求）。"""


# 云厂商元数据与链路本地地址：永远不允许访问
BLOCKED_IP_NETS: tuple[ipaddress._BaseNetwork, ...] = (
    ipaddress.ip_network("169.254.0.0/16"),      # link-local / AWS-GCP 元数据
    ipaddress.ip_network("100.100.100.200/32"),   # 阿里云元数据
    ipaddress.ip_network("fd00:ec2::254/128"),    # AWS IPv6 元数据
)
BLOCKED_HOSTS = frozenset({"metadata.google.internal", "instance-data", "metadata"})


def _ip_is_blocked(ip: ipaddress._BaseAddress, allow_private: bool) -> bool:
    """单个 IP 是否应被拒绝。元数据/链路本地地址永远拒绝，不受 allow_private 影响。"""
    if any(ip in net for net in BLOCKED_IP_NETS):
        return True
    if not allow_private and (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
    ):
        return True
    return False


def _host_is_blocked(host: str, allow_private: bool) -> bool:
    host = (host or "").lower().rstrip(".")
    if not host or host in BLOCKED_HOSTS:
        return True

    # 字面量 IP 直接判定，避免多余的 DNS 解析
    try:
        literal = ipaddress.ip_address(host)
        candidates = [literal]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None)
        except (socket.gaierror, UnicodeError):
            # 解析失败不在这里判死，交给后续 HTTP 请求报错
            return False
        candidates = []
        for info in infos:
            try:
                candidates.append(ipaddress.ip_address(info[4][0]))
            except ValueError:
                continue

    for ip in candidates:
        if _ip_is_blocked(ip, allow_private):
            return True
    return False


def assert_peer_allowed(peer_host: str, *, allow_private: bool = False) -> None:
    """校验**实际建立连接的对端地址**。

    assert_http_url 只校验「请求前解析出的地址」，而 httpx 在真正建连时会
    再解析一次 —— 攻击者控制 DNS 记录就能在两次解析之间把 A 记录切到
    127.0.0.1（DNS rebinding），绕过前面的全部校验。这里对连接建立后的真实
    对端 IP 再判一次，才算真正封住这个窗口。

    :param peer_host: 从 network_stream 的 server_addr 取到的对端 IP
    """
    raw = str(peer_host or "").strip()
    if not raw:
        return
    # server_addr 可能带 IPv6 作用域后缀（如 fe80::1%eth0），ip_address 不认
    raw = raw.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        # 不是 IP（走了 HTTP 代理时拿到的是主机名）——流量经代理出去，
        # 不存在「直连本机内网」的 rebinding 风险，直接放行。
        return
    if _ip_is_blocked(ip, allow_private):
        raise UnsafeUrlError(f"实际连接到的对端地址不可访问: {ip}")


def assert_http_url(
    url: str,
    *,
    allow_private: bool = False,
    allow_hosts: Optional[Iterable[str]] = None,
) -> str:
    """校验 http(s) URL 是否可安全请求。

    :param allow_private: 允许私网/回环（本地 LLM 服务需要）；元数据地址永远拒绝
    :param allow_hosts: 主机白名单（含子域），用于图片代理这类固定来源
    """
    raw = str(url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeUrlError("仅允许 http/https 协议")
    if parsed.username or parsed.password:
        raise UnsafeUrlError("URL 不允许携带凭据")
    host = (parsed.hostname or "").lower()
    if not host:
        raise UnsafeUrlError("URL 缺少主机名")

    if allow_hosts:
        allowed = tuple(h.lower() for h in allow_hosts)
        if not any(host == h or host.endswith("." + h) for h in allowed):
            raise UnsafeUrlError(f"主机不在允许列表内: {host}")

    if _host_is_blocked(host, allow_private):
        raise UnsafeUrlError("目标地址不可访问（私网/元数据地址）")
    return raw


# ---------------------------------------------------------------------------
# 4) 错误信息脱敏与密钥掩码
# ---------------------------------------------------------------------------
_DEBUG_ENV_VALUES = frozenset({"dev", "development", "debug", "local"})

# 命中任一条就把原始异常文案换成 fallback，避免把服务器路径/堆栈回给客户端。
# 用正则而不是子串：历史实现里的 "c:\\\\" 在 Python 里是字面 `c:\\`（两个
# 反斜杠），永远匹配不上 Windows 的 `c:\users\...`，等于对 Windows 部署没生效。
_LEAK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"traceback", re.IGNORECASE),
    re.compile(r"\berrno\b", re.IGNORECASE),
    re.compile(r"no such file", re.IGNORECASE),
    re.compile(r"permission denied", re.IGNORECASE),
    re.compile(r"access is denied", re.IGNORECASE),
    # Windows 盘符路径：要求前面不是字母/数字，避免误伤 "https://" 这类 URL
    re.compile(r"(?<![a-z0-9])[a-z]:\\"),
    re.compile(r"\\\\users\\\\", re.IGNORECASE),
    re.compile(r"/home/"),
    re.compile(r"/app/"),
    re.compile(r"/usr/"),
    re.compile(r"/var/"),
    re.compile(r"site-packages", re.IGNORECASE),
)


def is_debug_env() -> bool:
    return os.getenv("ENV", "").strip().lower() in _DEBUG_ENV_VALUES


def public_error(exc: BaseException, fallback: str = "请求处理失败") -> str:
    """把内部异常转成可回传给客户端的文案，生产环境不泄漏路径/堆栈。"""
    message = str(exc) or exc.__class__.__name__
    if is_debug_env():
        return message
    # 业务异常自带可读文案，原始异常则统一兜底
    if any(pattern.search(message) for pattern in _LEAK_PATTERNS):
        return fallback
    return message if len(message) <= 200 else fallback


def mask_secret(value: Optional[str], keep: int = 4) -> str:
    """掩码显示密钥/票据：保留首尾，中间打星。"""
    if not value:
        return ""
    text = str(value)
    if len(text) <= keep * 2:
        return "*" * len(text)
    return f"{text[:keep]}{'*' * (len(text) - keep * 2)}{text[-keep:]}"
