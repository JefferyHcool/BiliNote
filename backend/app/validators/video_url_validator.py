"""视频链接校验：平台与域名的绑定校验。

历史实现用 `"douyin" in url` 这类子串匹配，`https://evil.tld/?douyin` 就能通过，
再把任意主机交给 yt-dlp/httpx 抓取（SSRF）。这里改为「平台 → 允许域名」白名单，
并按平台校验路径特征；平台参数与链接不再解耦。
"""
import re
from typing import Optional
from urllib.parse import urlparse

from pydantic import AnyUrl, BaseModel, model_validator

from app.utils.security import UnsafeUrlError, assert_http_url
from app.utils.url_parser import normalize_video_url

# 平台 → 允许的域名（含子域）。新增平台请同时更新 services/constant.py。
PLATFORM_HOSTS: dict[str, tuple[str, ...]] = {
    "bilibili": ("bilibili.com", "b23.tv"),
    "youtube": ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    "douyin": ("douyin.com", "iesdouyin.com"),
    "tiktok": ("douyin.com", "iesdouyin.com", "tiktok.com"),
    "kuaishou": ("kuaishou.com", "gifshow.com", "chenzhongtech.com"),
}

# 平台 → 路径特征（区分「视频页」与「随便一个页面」）
_PLATFORM_PATH_PATTERNS: dict[str, tuple[str, ...]] = {
    "bilibili": (r"/video/BV[0-9A-Za-z]+", r"^/[\w-]+/?$"),  # 后者用于 b23.tv 短链
    "youtube": (r"/watch", r"/shorts/", r"/embed/", r"^/[\w-]{6,}$"),  # 后者用于 youtu.be/ID
    "douyin": (r"/video/", r"/share/", r"/note/", r"^/[\w-]+/?$"),
    "tiktok": (r"/video/", r"/share/", r"^/[\w-]+/?$"),
    "kuaishou": (r"/short-video/", r"/photo/", r"/f/", r"^/[\w-]+/?$"),
}

LOCAL_PLATFORM = "local"

# 路由层用来提前拒绝不支持平台的请求（避免走到下载器才报错）
SUPPORTED_PLATFORM_NAMES = frozenset({*PLATFORM_HOSTS.keys(), LOCAL_PLATFORM})


def _host_matches(host: str, domains: tuple[str, ...]) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in domains)


def platform_of_url(url: str) -> Optional[str]:
    """反查链接所属平台（用于「平台必须与链接一致」的校验）。"""
    host = (urlparse(str(url)).hostname or "").lower().rstrip(".")
    for platform, domains in PLATFORM_HOSTS.items():
        if _host_matches(host, domains):
            return platform
    return None


def is_supported_video_url(url: str, platform: Optional[str] = None) -> bool:
    """判断链接是否为受支持平台的视频页。

    :param platform: 传入时还要求域名属于该平台，避免「平台 A + 平台 B 链接」的错配
    """
    raw = str(url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")

    if platform:
        domains = PLATFORM_HOSTS.get(platform)
        if not domains or not _host_matches(host, domains):
            return False
        patterns = _PLATFORM_PATH_PATTERNS.get(platform)
        if patterns:
            path = parsed.path or "/"
            if not any(re.search(p, path) for p in patterns):
                return False
        # 平台域名却解析到私网/元数据地址 = 伪造解析，一律拒绝
        try:
            assert_http_url(raw, allow_private=False)
        except UnsafeUrlError:
            return False
        return True

    return any(_host_matches(host, domains) for domains in PLATFORM_HOSTS.values())


class VideoRequest(BaseModel):
    url: AnyUrl
    platform: str

    @model_validator(mode="before")
    @classmethod
    def normalize_url(cls, data):
        if isinstance(data, dict) and data.get("platform") == "bilibili" and data.get("url"):
            data["url"] = normalize_video_url(str(data["url"]))
        return data

    @model_validator(mode="after")
    def validate_video_url(self):
        # 必须带上 platform 一起校验：只验域名会让「平台 A + 平台 B 链接」蒙混过关，
        # 也会放行 /anime/timeline 这类非视频页。
        if self.platform not in SUPPORTED_PLATFORM_NAMES:
            raise ValueError("暂不支持该视频平台")
        if not is_supported_video_url(str(self.url), self.platform):
            raise ValueError("暂不支持该视频平台或链接格式无效")
        return self
