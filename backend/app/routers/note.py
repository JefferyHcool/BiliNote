# app/routers/note.py
import asyncio
import json
import os
import uuid
from dataclasses import asdict
from typing import Optional
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, HTTPException, Request, UploadFile, File
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator
from starlette.concurrency import run_in_threadpool

from app.enmus.exception import NoteErrorEnum
from app.enmus.note_enums import DownloadQuality
from app.exceptions.note import NoteError
from app.services.note import NoteGenerator, logger
from app.services.task_serial_executor import task_serial_executor
from app.utils.response import ResponseWrapper as R
from app.utils.security import (
    UnsafeUrlError,
    allow_local_absolute_paths,
    assert_http_url,
    assert_peer_allowed,
    public_error,
    require_task_id,
    safe_filename,
    safe_path,
)
from app.utils.url_parser import extract_video_id, normalize_video_url
from app.validators.video_url_validator import (
    LOCAL_PLATFORM,
    SUPPORTED_PLATFORM_NAMES,
    is_supported_video_url,
)
from app.enmus.task_status_enums import TaskStatus

router = APIRouter()


class RecordRequest(BaseModel):
    video_id: str = Field(max_length=200)
    platform: str = Field(max_length=32)
    # 可选：直接按 task_id 删（前端已知 task_id 时更精确，
    # 同一个 video_id 可能对应多次生成的历史任务）
    task_id: Optional[str] = Field(default=None, max_length=64)


class VideoRequest(BaseModel):
    video_url: str = Field(max_length=2048)
    platform: str = Field(max_length=32)
    quality: DownloadQuality
    screenshot: Optional[bool] = False
    link: Optional[bool] = False
    model_name: str = Field(max_length=200)
    provider_id: str = Field(max_length=200)
    task_id: Optional[str] = None
    format: Optional[list] = Field(default_factory=list, max_length=10)
    style: Optional[str] = Field(default=None, max_length=200)
    extras: Optional[str] = Field(default=None, max_length=4000)
    video_understanding: Optional[bool] = False
    video_interval: Optional[int] = Field(default=0, ge=0, le=120)
    grid_size: Optional[list] = Field(default_factory=list, max_length=4)
    # 客户端（如浏览器插件）已经在用户浏览器里抓到字幕，直接传给后端复用，
    # 跳过 download_subtitles 和音频转写。形如：
    #   {"language": "zh", "full_text": "...", "segments": [{"start","end","text"}, ...]}
    prefetched_transcript: Optional[dict] = None

    @model_validator(mode="before")
    @classmethod
    def normalize_url(cls, data):
        # 稍后再看/收藏夹/带追踪参数的 B 站链接先规范化成标准 /video/BVxxx 形式，
        # 后续校验和 yt-dlp 下载拿到的都是干净链接
        if isinstance(data, dict) and data.get("platform") == "bilibili" and data.get("video_url"):
            data["video_url"] = normalize_video_url(str(data["video_url"]))
        return data

    @model_validator(mode="after")
    def validate_platform_and_url(self):
        """平台与链接强绑定：拒绝「平台 A + 平台 B 链接」以及私网/元数据地址。"""
        if self.platform not in SUPPORTED_PLATFORM_NAMES:
            raise NoteError(code=NoteErrorEnum.PLATFORM_NOT_SUPPORTED.code,
                            message=NoteErrorEnum.PLATFORM_NOT_SUPPORTED.message)

        url = str(self.video_url or "").strip()
        if not url:
            raise NoteError(code=400, message="视频链接不能为空")

        if self.platform == LOCAL_PLATFORM:
            # 本地视频只接受上传目录下的相对路径；绝对路径需显式开启
            # ALLOW_LOCAL_ABSOLUTE_PATHS（判定统一走 app/utils/security.py，
            # 与 downloaders/local_downloader.py 共用，避免两处默认值不一致）
            normalized = url.replace("\\", "/")
            if ".." in normalized:
                raise NoteError(code=400, message="本地文件路径不合法")
            if not (normalized.startswith("/uploads/") or normalized.startswith("uploads/")):
                if allow_local_absolute_paths() and os.path.isabs(url):
                    return self
                raise NoteError(code=400, message="本地视频请先上传，仅支持上传目录下的文件")
            return self

        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise NoteError(code=400, message="视频链接必须以 http/https 开头")
        if not is_supported_video_url(url, self.platform):
            raise NoteError(code=NoteErrorEnum.PLATFORM_NOT_SUPPORTED.code,
                            message=NoteErrorEnum.PLATFORM_NOT_SUPPORTED.message)
        return self


NOTE_OUTPUT_DIR = os.getenv("NOTE_OUTPUT_DIR", "note_results")
UPLOAD_DIR = os.getenv("UPLOAD_DIR", "uploads")
# 上传视频上限，默认 10GB（本地自用；nginx 侧 client_max_body_size 需同步，见 nginx/*.conf）
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(10 * 1024 * 1024 * 1024)))
ALLOWED_UPLOAD_EXT = {
    ".mp4", ".mkv", ".flv", ".mov", ".webm", ".m4v", ".avi", ".wmv", ".mpg", ".mpeg",
    ".ts", ".m2ts", ".rmvb", ".3gp",
    ".m4a", ".mp3", ".wav", ".aac", ".opus", ".flac", ".ogg", ".wma", ".aiff",
}
UPLOAD_CHUNK_BYTES = 1024 * 1024
# 并发上传上限：MAX_UPLOAD_BYTES 默认 10GB，不限并发的话几个并发上传就能把磁盘
# 打满，而且上传是同步落盘，会一直占着 Starlette 线程池的线程。
UPLOAD_MAX_CONCURRENCY = max(1, int(os.getenv("UPLOAD_MAX_CONCURRENCY", "3")))
_upload_slots = asyncio.Semaphore(UPLOAD_MAX_CONCURRENCY)

MAX_PREFETCHED_SEGMENTS = 20000
MAX_PREFETCHED_TEXT_CHARS = 8 * 1024 * 1024

MAX_PROXY_IMAGE_BYTES = int(os.getenv("MAX_PROXY_IMAGE_BYTES", str(8 * 1024 * 1024)))

# 进程级复用 httpx.AsyncClient：历史实现每个请求 new 一个 client，等于每张图都
# 重新建连接 + 完整 TLS 握手。一篇带几十张图的笔记就是几十次握手，且连接池
# 完全没起到作用。这里按「每次请求一个 client」的代价换成单例复用。
_PROXY_CLIENT: Optional[httpx.AsyncClient] = None
_PROXY_CLIENT_LOCK = asyncio.Lock()


async def _get_proxy_client() -> httpx.AsyncClient:
    global _PROXY_CLIENT
    if _PROXY_CLIENT is None:
        async with _PROXY_CLIENT_LOCK:
            if _PROXY_CLIENT is None:
                _PROXY_CLIENT = httpx.AsyncClient(
                    timeout=httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=5.0),
                    follow_redirects=False,
                    limits=httpx.Limits(max_keepalive_connections=16, max_connections=32),
                )
    return _PROXY_CLIENT


async def close_proxy_client() -> None:
    """供 lifespan 关闭阶段调用，释放连接池。"""
    global _PROXY_CLIENT
    if _PROXY_CLIENT is not None:
        await _PROXY_CLIENT.aclose()
        _PROXY_CLIENT = None


def _task_path(task_id: str, suffix: str):
    """按 task_id 拼出输出目录内的文件路径；非法 task_id 直接抛 ValueError。"""
    return safe_path(NOTE_OUTPUT_DIR, f"{require_task_id(task_id)}{suffix}")


def _referer_for(host: str) -> str:
    """按来源主机给出一个能过防盗链的 Referer。

    平台图床用平台主页；其他图床退回自身 origin —— 有些站只校验 Referer 存在，
    空 Referer 会被直接 403。
    """
    host = (host or "").lower()
    if host.endswith(("hdslb.com", "bilivideo.com", "bilibili.com")):
        return "https://www.bilibili.com/"
    if host.endswith(("douyinpic.com", "douyin.com", "iesdouyin.com", "byteimg.com")):
        return "https://www.douyin.com/"
    if host.endswith(("ytimg.com", "ggpht.com", "youtube.com")):
        return "https://www.youtube.com/"
    if host.endswith(("kuaishou.com", "gifshow.com", "kwimgs.com", "chenzhongtech.com")):
        return "https://www.kuaishou.com/"
    return f"https://{host}/" if host else ""


def save_note_to_file(task_id: str, note):
    target = _task_path(task_id, ".json")
    os.makedirs(NOTE_OUTPUT_DIR, exist_ok=True)
    with open(target, "w", encoding="utf-8") as f:
        json.dump(asdict(note), f, ensure_ascii=False, indent=2)


def _persist_prefetched_transcript(task_id: str, transcript: dict) -> None:
    """把客户端预取的字幕写到 NoteGenerator 期望的转写缓存文件里。

    NoteGenerator.generate 会优先读 <task_id>_transcript.json，命中即跳过 download_subtitles
    与音频转写流程。要求字段：language(可空)/full_text/segments[{start,end,text}]
    """
    segments = transcript.get("segments") or []
    if not isinstance(segments, list):
        raise ValueError("prefetched_transcript.segments 必须是数组")
    if len(segments) > MAX_PREFETCHED_SEGMENTS:
        raise ValueError(f"prefetched_transcript 段落过多（上限 {MAX_PREFETCHED_SEGMENTS}）")

    cleaned_segments = []
    for s in segments:
        text = (s.get("text") or "").strip()
        if not text:
            continue
        cleaned_segments.append({
            "start": float(s.get("start", 0)),
            "end": float(s.get("end", 0)),
            "text": text,
        })
    if not cleaned_segments:
        raise ValueError("prefetched_transcript 没有可用的 segments")

    full_text = transcript.get("full_text") or " ".join(s["text"] for s in cleaned_segments)
    full_text = str(full_text)
    if len(full_text) > MAX_PREFETCHED_TEXT_CHARS:
        raise ValueError("prefetched_transcript 文本超长")

    payload = {
        "language": transcript.get("language") or "zh",
        "full_text": full_text,
        "segments": cleaned_segments,
    }

    target = _task_path(task_id, "_transcript.json")
    os.makedirs(NOTE_OUTPUT_DIR, exist_ok=True)
    with open(target, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    logger.info("已写入客户端预取字幕缓存: %s (%d 段)", target, len(cleaned_segments))


def run_note_task(task_id: str, video_url: str, platform: str, quality: DownloadQuality,
                  link: bool = False, screenshot: bool = False, model_name: str = None, provider_id: str = None,
                  _format: list = None, style: str = None, extras: str = None, video_understanding: bool = False,
                  video_interval=0, grid_size=[]
                  ):

    if not model_name or not provider_id:
        raise NoteError(code=400, message="请选择模型和提供者")

    def _execute_note_task():
        return NoteGenerator().generate(
            video_url=video_url,
            platform=platform,
            quality=quality,
            task_id=task_id,
            model_name=model_name,
            provider_id=provider_id,
            link=link,
            _format=_format,
            style=style,
            extras=extras,
            screenshot=screenshot,
            video_understanding=video_understanding,
            video_interval=video_interval,
            grid_size=grid_size,
        )

    logger.info("任务进入执行队列 (task_id=%s)", task_id)
    # 注意：这里必须直接调用，不能再走 task_serial_executor.run()。
    # run() 会向同一个线程池 submit 并阻塞等待 future；而本函数本身已经跑在
    # 池内的 worker 上，默认 TASK_MAX_WORKERS=1 时唯一 worker 被自己占住，
    # 内层任务永远排不上 → 整个池永久死锁（任务永远停在 PENDING）。
    note = _execute_note_task()
    logger.info("Note generated: %s", task_id)
    if not note or not note.markdown:
        logger.warning("任务 %s 执行失败，跳过保存", task_id)
        return
    save_note_to_file(task_id, note)

    # 自动建立向量索引（用于 AI 问答），失败不影响笔记生成
    try:
        from app.services.vector_store import get_vector_store
        get_vector_store().index_task(task_id)
    except Exception as e:
        logger.warning("向量索引失败（不影响笔记）: %s", e)


def _remove_task_artifacts(task_id: str) -> list[str]:
    """删除一个任务在本地产生的所有文件，返回实际删掉的文件名列表。

    覆盖：结果 JSON、状态文件、转写缓存、音频缓存、markdown 缓存、GPT 断点。
    全部走 safe_path + require_task_id，非法 task_id 直接抛 ValueError。
    """
    removed: list[str] = []
    suffixes = (
        ".json",
        ".status.json",
        "_transcript.json",
        "_audio.json",
        "_markdown.md",
        ".gpt.checkpoint.json",
    )
    for suffix in suffixes:
        try:
            target = _task_path(task_id, suffix)
        except ValueError:
            continue
        if target.exists():
            try:
                target.unlink()
                removed.append(target.name)
            except OSError as e:
                logger.warning("删除任务文件失败 %s: %s", target, e)
    return removed


@router.post('/delete_task')
def delete_task(data: RecordRequest):
    """删除任务：DB 记录 + 本地产物 + 向量索引。

    历史实现是个空壳（`# TODO: 待持久化完成`），却无条件返回「删除成功」——
    前端把任务从列表移除后刷新，数据全部回来。
    """
    try:
        # 1) 收集要删的 task_id
        task_ids: list[str] = []
        if data.task_id:
            try:
                task_ids.append(require_task_id(data.task_id))
            except ValueError:
                return R.error(msg="task_id 非法", code=400)
        else:
            from app.db.video_task_dao import list_task_ids_by_video
            task_ids = list_task_ids_by_video(data.video_id, data.platform)

        if not task_ids:
            return R.success(msg="没有需要删除的任务记录", data={"deleted_tasks": 0})

        # 2) 本地文件 + 向量索引
        removed_files: dict[str, list[str]] = {}
        for task_id in task_ids:
            removed_files[task_id] = _remove_task_artifacts(task_id)
            try:
                from app.services.vector_store import get_vector_store
                get_vector_store().delete_index(task_id)
            except Exception as e:
                logger.warning("删除向量索引失败（忽略）task_id=%s: %s", task_id, e)

        # 3) DB 记录
        from app.db.video_task_dao import delete_task_by_video
        delete_task_by_video(data.video_id, data.platform)

        logger.info(
            "已删除任务: video_id=%s platform=%s task_ids=%s",
            data.video_id, data.platform, task_ids,
        )
        return R.success(
            msg="删除成功",
            data={"deleted_tasks": len(task_ids), "files": removed_files},
        )
    except Exception as e:
        logger.error("delete_task 失败: %s", e, exc_info=True)
        return R.error(msg=public_error(e, '删除失败'), code=500)


@router.post("/upload")
async def upload(file: UploadFile = File(...)):
    """保存上传的视频/音频。

    安全要点（历史上这里是任意路径写文件 + 全量读内存）：
      1. 只接受媒体扩展名；
      2. 文件名由服务端生成，彻底丢弃客户端路径；
      3. 流式落盘并按 MAX_UPLOAD_BYTES 截断，避免大文件把内存打满；
      4. 并发上限（UPLOAD_MAX_CONCURRENCY）：默认单文件上限 10GB，
         不限并发的话几个并发上传就能把磁盘打满。
    """
    ext = os.path.splitext(safe_filename(file.filename, ""))[1].lower()
    if ext not in ALLOWED_UPLOAD_EXT:
        await file.close()
        return R.error(msg=f"不支持的文件类型: {ext or '未知'}", code=400)

    if _upload_slots.locked():
        await file.close()
        logger.warning("上传并发已满（上限 %d），拒绝新上传", UPLOAD_MAX_CONCURRENCY)
        return R.error(msg="当前上传任务过多，请稍后再试", code=429)

    async with _upload_slots:
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        stored_name = f"{uuid.uuid4().hex}{ext}"
        try:
            target = safe_path(UPLOAD_DIR, stored_name)
        except ValueError:
            await file.close()
            return R.error(msg="非法的文件路径", code=400)

        total = 0
        try:
            with open(target, "wb") as f:
                while True:
                    chunk = await file.read(UPLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_UPLOAD_BYTES:
                        f.close()
                        target.unlink(missing_ok=True)
                        return R.error(
                            msg=f"文件过大（上限 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB）",
                            code=413,
                        )
                    f.write(chunk)
        except OSError as e:
            target.unlink(missing_ok=True)
            logger.error("保存上传文件失败: %s", e)
            return R.error(msg="保存文件失败", code=500)
        finally:
            await file.close()

        if total == 0:
            target.unlink(missing_ok=True)
            return R.error(msg="上传的文件为空", code=400)

        logger.info("已保存上传文件: %s (%d bytes)", stored_name, total)
        # 假设你静态目录挂载了 /uploads
        return R.success({"url": f"/uploads/{stored_name}"})


@router.post("/generate_note")
def generate_note(data: VideoRequest):
    try:
        # 就绪门禁：本地转写引擎（fast-whisper / mlx-whisper）必须等模型下载完才能跑视频，
        # 否则任务会卡在首次下载（慢 / OOM / 截断），用户只看到一个静默失败的任务。
        # 客户端已抓好字幕（prefetched_transcript）则不需要转写，跳过检查。
        if not data.prefetched_transcript:
            from app.services.transcriber_config_manager import TranscriberConfigManager
            readiness = TranscriberConfigManager().is_model_ready()
            if not readiness["ready"]:
                logger.warning("拒绝 generate_note：%s", readiness['reason'])
                return R.error(
                    msg=readiness["reason"],
                    code=300102,
                    data={
                        "reason": "transcriber_model_not_ready",
                        "transcriber_type": readiness["transcriber_type"],
                        "model_size": readiness["model_size"],
                        "downloading": readiness["downloading"],
                    },
                )

        video_id = extract_video_id(data.video_url, data.platform)

        if data.task_id:
            # 传了 task_id 说明是重试；必须校验形态，否则可被用来穿越目录
            try:
                task_id = require_task_id(data.task_id)
            except ValueError:
                return R.error(msg="task_id 非法", code=400)
            logger.info("重试模式，复用已有 task_id=%s", task_id)
        else:
            # 正常新建任务
            task_id = str(uuid.uuid4())

        # 统一先写入 PENDING，表示已进入队列等待串行执行
        NoteGenerator()._update_status(task_id, TaskStatus.PENDING)

        # 客户端已经抓好字幕的话，写到转写缓存文件，NoteGenerator 的 cache-hit 逻辑会直接用上
        if data.prefetched_transcript:
            try:
                _persist_prefetched_transcript(task_id, data.prefetched_transcript)
            except Exception as e:
                logger.warning("写入预取字幕失败 (task_id=%s): %s", task_id, e)

        # 交给线程池排队执行：不占用请求线程，也不依赖 BackgroundTasks
        # （后者会让任务线程与外层线程叠加，长任务把线程池吃空后整站 hang）
        task_serial_executor.submit(
            run_note_task, task_id, data.video_url, data.platform, data.quality, data.link,
            data.screenshot, data.model_name, data.provider_id, data.format, data.style,
            data.extras, data.video_understanding, data.video_interval, data.grid_size,
        )
        return R.success({"task_id": task_id})
    except NoteError as e:
        return R.error(msg=e.message, code=e.code)
    except Exception as e:
        logger.error("generate_note 失败: %s", e, exc_info=True)
        return R.error(msg=public_error(e, "提交任务失败"), code=500)


@router.get("/task_status/{task_id}")
def get_task_status(task_id: str):
    try:
        status_path = _task_path(task_id, ".status.json")
        result_path = _task_path(task_id, ".json")
    except ValueError:
        return R.error(msg="task_id 非法", code=400)

    # 优先读状态文件
    if os.path.exists(status_path):
        with open(status_path, "r", encoding="utf-8") as f:
            status_content = json.load(f)

        status = status_content.get("status")
        message = status_content.get("message", "")

        if status == TaskStatus.SUCCESS.value:
            # 成功状态的话，继续读取最终笔记内容
            if os.path.exists(result_path):
                with open(result_path, "r", encoding="utf-8") as rf:
                    result_content = json.load(rf)
                return R.success({
                    "status": status,
                    "result": result_content,
                    "message": message,
                    "task_id": task_id
                })
            else:
                # 理论上不会出现，保险处理
                return R.success({
                    "status": TaskStatus.PENDING.value,
                    "message": "任务完成，但结果文件未找到",
                    "task_id": task_id
                })

        if status == TaskStatus.FAILED.value:
            return R.error(message or "任务失败", code=500)

        # 处理中状态
        return R.success({
            "status": status,
            "message": message,
            "task_id": task_id
        })

    # 没有状态文件，但有结果
    if os.path.exists(result_path):
        with open(result_path, "r", encoding="utf-8") as f:
            result_content = json.load(f)
        return R.success({
            "status": TaskStatus.SUCCESS.value,
            "result": result_content,
            "task_id": task_id
        })

    # 状态文件和结果文件都不存在 = 任务确实不存在（generate_note 返回前一定会先写 PENDING，
    # 所以这里不存在「刚提交还没落盘」的竞态）。以前返回 PENDING 会让前端永远轮询一个死任务。
    return R.success({
        "status": "NOT_FOUND",
        "message": "任务不存在或已被清理",
        "task_id": task_id
    })


@router.get("/image_proxy")
async def image_proxy(request: Request, url: str):
    """代理图床图片（绕过 Referer 限制）。

    本地自用：不限制来源域名（第三方/自建图床都能用），但仍拦私网与云元数据地址——
    这一层是防「浏览器里任意页面 CSRF 调本机接口探测内网」，和自用不冲突。
    另外限制 image/* 与体积上限，避免被当作任意文件下载器。

    三层防护，缺一不可：
      1. 请求前 assert_http_url：协议/凭据/主机名 + 预解析地址判定；
      2. 建连后 assert_peer_allowed：对**实际连接到的对端 IP** 再判一次，
         否则 DNS rebinding 可以让两次解析落在不同地址（校验通过 → 连上 127.0.0.1）；
      3. 不跟随重定向，避免上游 302 到内网地址。
    """
    # assert_http_url 内部做同步 DNS（socket.getaddrinfo），在 async 端点里会阻塞
    # 事件循环；丢到线程池执行。
    try:
        safe_url = await run_in_threadpool(assert_http_url, url, allow_private=False)
    except UnsafeUrlError as e:
        logger.warning("image_proxy 拒绝非法地址: %s (%s)", url, e)
        raise HTTPException(status_code=403, detail="不支持代理该地址")

    host = urlparse(safe_url).hostname or ""
    headers = {
        "Referer": _referer_for(host),
        # 不透传客户端 User-Agent：历史实现把浏览器 UA 原样转发给上游，
        # 既让图床看到真实用户指纹，也方便用伪造 UA 绕过对方的 UA 校验。
        # 固定一个标识，便于图床方识别与限流。
        "User-Agent": "BiliNote-ImageProxy/1.0",
    }

    client = await _get_proxy_client()
    try:
        req = client.build_request("GET", safe_url, headers=headers)
        resp = await client.send(req, stream=True)
    except httpx.HTTPError as e:
        logger.warning("image_proxy 请求失败: %s (%s)", safe_url, e)
        raise HTTPException(status_code=502, detail="图片获取失败")

    async def _abort(status_code: int, detail: str):
        await resp.aclose()
        raise HTTPException(status_code=status_code, detail=detail)

    # 关键：拿真实对端地址复检，封住 DNS rebinding 窗口
    try:
        stream = resp.extensions.get("network_stream")
        server_addr = stream.get_extra_info("server_addr") if stream is not None else None
    except Exception:
        server_addr = None
    if server_addr:
        peer = server_addr[0] if isinstance(server_addr, (tuple, list)) else str(server_addr)
        try:
            assert_peer_allowed(peer, allow_private=False)
        except UnsafeUrlError as e:
            logger.warning("image_proxy 拒绝 rebinding 后的对端地址: %s -> %s (%s)", safe_url, peer, e)
            await _abort(403, "不支持代理该地址")

    if resp.status_code != 200:
        await _abort(resp.status_code, "图片获取失败")

    content_type = resp.headers.get("Content-Type", "")
    if not content_type.lower().startswith("image/"):
        await _abort(415, "目标不是图片资源")

    declared = resp.headers.get("Content-Length")
    if declared and declared.isdigit() and int(declared) > MAX_PROXY_IMAGE_BYTES:
        await _abort(413, "图片过大")

    # 超限必须在「响应头发出之前」判定并关流：StreamingResponse 一旦开始吐字节，
    # 状态码就改不了了。历史实现在生成器里 break，客户端拿到的是 200 + 半张坏图。
    try:
        probe = await resp.aiter_bytes(64 * 1024).__anext__()
    except StopAsyncIteration:
        await _abort(502, "图片内容为空")
    except httpx.HTTPError as e:
        logger.warning("image_proxy 读取响应失败: %s (%s)", safe_url, e)
        await _abort(502, "图片获取失败")

    async def _body():
        total = len(probe)
        try:
            yield probe
            async for chunk in resp.aiter_bytes(64 * 1024):
                total += len(chunk)
                if total > MAX_PROXY_IMAGE_BYTES:
                    # 只能中断连接：状态码已发出，无法再改 413。
                    logger.warning("image_proxy 超过大小上限，已中断连接: %s", safe_url)
                    break
                yield chunk
        finally:
            await resp.aclose()

    return StreamingResponse(
        _body(),
        media_type=content_type,
        headers={
            "Cache-Control": "public, max-age=86400",  # 缓存一天
            "X-Content-Type-Options": "nosniff",
        }
    )
