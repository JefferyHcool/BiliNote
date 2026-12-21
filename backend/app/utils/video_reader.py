import base64
import hashlib
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
import ffmpeg
from PIL import Image, ImageDraw, ImageFont

from app.utils.logger import get_logger
from app.utils.path_helper import get_app_dir

try:
    from ffmpeg_helper import resolve_ffmpeg_executable
except ImportError:
    resolve_ffmpeg_executable = None

logger = get_logger(__name__)


class VideoReader:
    # 感知去重使用 32x32 dHash（1024 bit）。8x8 dHash 无法区分同一模板、只有文字不同的 PPT 页，
    # 16x16 下仍有换页距离只有 3 的情况；32x32 下同一页相邻帧约 0~2，换页约 30 以上。
    DHASH_SIZE = 32
    DHASH_BITS = DHASH_SIZE * DHASH_SIZE
    _hwaccel_lock = threading.Lock()
    _hwaccel_available: bool | None = None

    def __init__(self,
                 video_path: str,
                 grid_size=(3, 3),
                 frame_interval=2,
                 dedupe_enabled=True,
                 unit_width=960,
                 unit_height=540,
                 save_quality=90,
                 font_path="fonts/arial.ttf",
                 frame_dir=None,
                 grid_dir=None,
                 smart_sampling=False,
                 scene_threshold=0.3,
                 dhash_threshold: int | str | None = None):
        """初始化视频抽帧器。

        Args:
            frame_interval: 固定抽帧间隔（秒）。默认采用固定间隔以保持与已有调用方行为兼容。
            dedupe_enabled: 是否对相邻帧去重。默认按文件内容（MD5）精确去重，与旧版本行为一致。
            smart_sampling: 是否启用基于 ffmpeg 场景检测的智能抽帧；默认关闭（False），
                避免覆盖调用方设置的 frame_interval。开启后会先检测场景切点（相邻切点最小间隔为
                max(1, frame_interval // 2)）；未检出切点、检测失败，或切点采样明显覆盖不足（只有 1 个
                采样点、少于按时长估算的最少采样数、或仅 2 个采样点且尾部大段空白）时，自动回退到
                frame_interval 固定抽帧。
            scene_threshold: 场景检测阈值（0~1），仅在 smart_sampling=True 时生效。
            dhash_threshold: 设置后改用 1024 bit 感知哈希（dHash）去重，汉明距离不超过该值的相邻帧
                视为重复并丢弃。未传入时读取环境变量 VIDEO_DHASH_THRESHOLD；两者都没有时使用精确去重。
                取值必须在 0~1024 之间，非整数、负数或超过 1024 时告警并回退精确去重。
                实测同一页 PPT 的相邻帧距离约 0~2，同模板换页约 30 以上、逐条出现要点约 20 以上，
                建议取 0~10；数值越大越容易误删内容相近的页面。
        """
        self.video_path = video_path
        self.grid_size = grid_size
        self.frame_interval = max(1, int(frame_interval))
        self.dedupe_enabled = dedupe_enabled
        self.smart_sampling = smart_sampling
        self.scene_threshold = scene_threshold
        self.dhash_threshold = self._resolve_dhash_threshold(dhash_threshold)
        self.unit_width = unit_width
        self.unit_height = unit_height
        self.save_quality = save_quality
        self._hwaccel_disabled = False
        run_id = uuid.uuid4().hex[:12]
        self._owns_frame_dir = not frame_dir
        self._owns_grid_dir = not grid_dir
        self.frame_dir = frame_dir or os.path.join(get_app_dir("output_frames"), run_id)
        self.grid_dir = grid_dir or os.path.join(get_app_dir("grid_output"), run_id)
        logger.info(f"初始化 VideoReader: video={video_path}, frame_dir={self.frame_dir}, grid_dir={self.grid_dir}")
        self.font_path = font_path

    @classmethod
    def _resolve_dhash_threshold(cls, dhash_threshold) -> int | None:
        """返回感知去重阈值；返回 None 表示使用默认的精确（MD5）去重。"""
        if dhash_threshold is None:
            raw = os.getenv("VIDEO_DHASH_THRESHOLD")
            if raw is None or raw.strip() == "":
                return None
            return cls._parse_dhash_threshold(raw, "VIDEO_DHASH_THRESHOLD")
        return cls._parse_dhash_threshold(dhash_threshold, "dhash_threshold")

    @classmethod
    def _parse_dhash_threshold(cls, value, source: str) -> int | None:
        try:
            if isinstance(value, bool):
                raise ValueError("bool is not a valid threshold")
            parsed = value if isinstance(value, int) else int(str(value).strip())
        except (TypeError, ValueError):
            logger.warning(f"{source}={value!r} 不是整数，已忽略，继续使用精确去重")
            return None
        if parsed < 0:
            logger.warning(f"{source}={parsed} 不能为负数，已忽略，继续使用精确去重")
            return None
        if parsed > cls.DHASH_BITS:
            # 不钳到上限：阈值等于 1024 时任意两帧都算重复，首帧之后会被全部删光
            logger.warning(f"{source}={parsed} 超过上限 {cls.DHASH_BITS}，已忽略，继续使用精确去重")
            return None
        return parsed

    def format_time(self, seconds: float) -> str:
        mm = int(seconds // 60)
        ss = int(seconds % 60)
        return f"{mm:02d}_{ss:02d}"

    def extract_time_from_filename(self, filename: str) -> float:
        match = re.search(r"frame_(\d+)_(\d{2})\.jpg", filename)
        if match:
            mm, ss = map(int, match.groups())
            return mm * 60 + ss
        return float('inf')

    @staticmethod
    def _resolve_ffmpeg_bin() -> str:
        if resolve_ffmpeg_executable is not None:
            try:
                return resolve_ffmpeg_executable() or "ffmpeg"
            except Exception:
                return "ffmpeg"
        return "ffmpeg"

    @classmethod
    def _resolve_ffprobe_bin(cls) -> str:
        """优先使用与 ffmpeg 同目录的 ffprobe，兼容 FFMPEG_BIN_PATH 指向不在 PATH 中的目录或文件。"""
        directory = os.path.dirname(cls._resolve_ffmpeg_bin())
        if directory:
            for name in ("ffprobe.exe", "ffprobe"):
                candidate = os.path.join(directory, name)
                if os.path.isfile(candidate):
                    return candidate
        return shutil.which("ffprobe") or "ffprobe"

    @staticmethod
    def _remove_file(path: str) -> None:
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError as exc:
            logger.warning(f"删除临时帧文件失败 ({path}): {exc}")

    @classmethod
    def _reset_hwaccel_cache(cls) -> None:
        with cls._hwaccel_lock:
            cls._hwaccel_available = None

    @classmethod
    def _hwaccel_args(cls) -> list[str]:
        """Windows 优先使用 d3d11va 核显/独显通用硬解（支持 AMD/Intel/NVIDIA），失败时缓存并回退软解。"""
        if sys.platform != "win32":
            return []
        with cls._hwaccel_lock:
            if cls._hwaccel_available is False:
                return []
        return ["-hwaccel", "d3d11va"]

    def _get_hwaccel_args(self) -> list[str]:
        if self._hwaccel_disabled:
            return []
        return self._hwaccel_args()

    def _needs_hwaccel_probe(self) -> bool:
        if self._hwaccel_disabled or sys.platform != "win32":
            return False
        with self._hwaccel_lock:
            return type(self)._hwaccel_available is None

    def _record_hwaccel_result(self, available: bool) -> None:
        if not available:
            self._hwaccel_disabled = True
        cls = type(self)
        with cls._hwaccel_lock:
            if cls._hwaccel_available is None:
                cls._hwaccel_available = available
                if not available:
                    logger.info("硬件解码 d3d11va 不可用，已缓存后续直接使用 CPU 软解")

    def _extract_single_frame(self, ts: int) -> str | None:
        """提取单帧，优先使用硬件解码，失败自动回退 CPU 软解并缓存可用性，返回输出路径或 None。"""
        time_label = self.format_time(ts)
        output_path = os.path.join(self.frame_dir, f"frame_{time_label}.jpg")
        ffmpeg_bin = self._resolve_ffmpeg_bin()
        hw = self._get_hwaccel_args()
        cmd_candidates: list[tuple[bool, list[str]]] = []
        if hw:
            cmd_candidates.append((
                True,
                [ffmpeg_bin, *hw, "-ss", str(ts), "-i", self.video_path, "-frames:v", "1", "-q:v", "2", "-y", output_path,
                 "-hide_banner", "-loglevel", "error"],
            ))
        cmd_candidates.append((
            False,
            [ffmpeg_bin, "-ss", str(ts), "-i", self.video_path, "-frames:v", "1", "-q:v", "2", "-y", output_path,
             "-hide_banner", "-loglevel", "error"],
        ))
        hw_attempted_and_failed = False
        last_error = "ffmpeg 未生成输出文件"
        for is_hw, cmd in cmd_candidates:
            try:
                subprocess.run(cmd, check=True, stderr=subprocess.PIPE, timeout=60)
                if os.path.isfile(output_path) and os.path.getsize(output_path) > 0:
                    if is_hw:
                        self._record_hwaccel_result(True)
                    elif hw_attempted_and_failed:
                        self._record_hwaccel_result(False)
                    return output_path
                last_error = "ffmpeg 未生成输出文件"
            except FileNotFoundError:
                self._remove_file(output_path)
                raise
            except subprocess.CalledProcessError as exc:
                stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
                last_error = stderr.strip()[-300:] or f"ffmpeg 退出码 {exc.returncode}"
            except subprocess.TimeoutExpired:
                last_error = "ffmpeg 执行超时"
            except OSError as exc:
                last_error = str(exc)
            # 失败（含超时被终止）时可能留下半截文件，必须删掉，避免后续拼图读到损坏帧
            self._remove_file(output_path)
            if is_hw:
                hw_attempted_and_failed = True
        logger.warning(f"抽取 {ts}s 处视频帧失败：{last_error}")
        return None

    def _detect_scene_cuts(self) -> list[int]:
        """用 ffmpeg 仅解码关键帧 + 核显硬解 + 320px 缩略图场景检测返回画面突变时间戳。

        优先 Windows d3d11va 硬件解码；若不支持则缓存并自动回退软解；超时或无切点返回空列表由调用方回退固定间隔。
        """
        ffmpeg_bin = self._resolve_ffmpeg_bin()
        hw = self._get_hwaccel_args()
        # 取舍说明：-skip_frame nokey 仅解码关键帧（I 帧）配合 scale=320:-2 做场景突变检测，
        # 可跳过绝大多数 P/B 帧解码，将长视频扫描耗时降低 1~2 个数量级；
        # 代价是在长 GOP（关键帧间隔较大且编码器未在切点插入 IDR 帧）的视频中，
        # 发生在关键帧之间的画面切换可能偏移到下一关键帧或被漏检。
        # 若未检出任何切点，extract_frames 会自动回退到 frame_interval 固定间隔抽帧。
        base_tail = [
            "-skip_frame", "nokey",
            "-i", self.video_path,
            "-vf", f"scale=320:-2,select='gt(scene,{self.scene_threshold})',metadata=print:file=-",
            "-an", "-sn", "-dn", "-f", "null", "-",
        ]
        cmd_candidates: list[tuple[bool, list[str]]] = []
        if hw:
            cmd_candidates.append((True, [ffmpeg_bin, "-hide_banner", "-nostats", *hw, *base_tail]))
        cmd_candidates.append((False, [ffmpeg_bin, "-hide_banner", "-nostats", *base_tail]))

        proc = None
        hw_attempted_and_failed = False
        for is_hw, cmd in cmd_candidates:
            try:
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=180,
                )
                if getattr(res, "returncode", 0) == 0:
                    proc = res
                    if is_hw:
                        self._record_hwaccel_result(True)
                    elif hw_attempted_and_failed:
                        self._record_hwaccel_result(False)
                    break
                if is_hw:
                    hw_attempted_and_failed = True
                    logger.info("硬件加速场景检测不可用，自动回退 CPU 关键帧检测")
                else:
                    stderr = (getattr(res, "stderr", "") or "").strip()[-300:]
                    logger.warning(f"场景检测失败 (exit={getattr(res, 'returncode', '?')}): {stderr}")
            except Exception as exc:
                if is_hw:
                    hw_attempted_and_failed = True
                    logger.warning(f"硬件加速场景检测异常，将尝试回退 CPU 检测：{exc}")
                else:
                    logger.warning(f"场景检测执行异常：{exc}")
                    return []
        if proc is None:
            return []

        stamps = set()
        for line in (proc.stdout or "").splitlines():
            if "pts_time:" not in line:
                continue
            try:
                stamps.add(int(float(line.split("pts_time:")[1].split()[0])))
            except (ValueError, IndexError):
                continue
        return sorted(stamps)

    @staticmethod
    def _plan_scene_timestamps(cuts: list[int], duration: int, max_frames: int, min_gap: int) -> list[int]:
        """把场景切点整理成抽帧计划：始终包含首帧，相邻采样点间隔不小于 min_gap，最多 max_frames 个。"""
        if max_frames <= 0:
            return []
        picked: list[int] = []
        last: int | None = None
        for ts in [0] + sorted(cuts):
            if ts > duration:
                break
            if last is not None and ts - last < min_gap:
                continue
            picked.append(ts)
            last = ts
            if len(picked) >= max_frames:
                break
        return picked

    def _scene_plan_fallback_reason(self, planned: list[int], duration: float, max_frames: int) -> str | None:
        """判断场景切点计划是否覆盖不足；需要回退固定间隔时返回原因，否则返回 None。"""
        if duration < self.frame_interval * 2:
            return None
        if len(planned) <= 1:
            return f"只有 {len(planned)} 个有效采样点"
        # 按时长估算最少采样数：3600s 至少 30 帧，60s 的短视频只要求 2 帧，不误伤页数少的 PPT
        min_expected = max(2, int(duration // max(self.frame_interval * 20, 120)))
        min_expected = min(min_expected, max_frames)
        if len(planned) < min_expected:
            return f"只有 {len(planned)} 个有效采样点，少于按时长估算的最少 {min_expected} 个"
        tail_gap = duration - planned[-1]
        if len(planned) <= 2 and tail_gap > max(self.frame_interval * 10, 60):
            return f"只有 {len(planned)} 个有效采样点且最后 {int(tail_gap)}s 没有采样"
        return None

    @staticmethod
    def _calculate_file_md5(file_path: str) -> str:
        hasher = hashlib.md5()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                hasher.update(chunk)
        return hasher.hexdigest()

    @staticmethod
    def _calculate_dhash(image_path: str, hash_size: int = DHASH_SIZE) -> int:
        """计算差异感知哈希（dHash），默认 32x32 共 1024 bit。"""
        with Image.open(image_path) as img:
            gray = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
            pixels = list(gray.getdata())
        bits = 0
        width = hash_size + 1
        for row in range(hash_size):
            row_start = row * width
            for col in range(hash_size):
                bits = (bits << 1) | (1 if pixels[row_start + col] > pixels[row_start + col + 1] else 0)
        return bits

    def extract_frames(self, max_frames=1000) -> list[str]:

        try:
            os.makedirs(self.frame_dir, exist_ok=True)
            duration = float(ffmpeg.probe(self.video_path, cmd=self._resolve_ffprobe_bin())["format"]["duration"])
            timestamps = None
            if self.smart_sampling:
                cuts = self._detect_scene_cuts()
                if cuts:
                    min_gap = max(1, self.frame_interval // 2)
                    planned = self._plan_scene_timestamps(cuts, int(duration), max_frames, min_gap)
                    fallback_reason = self._scene_plan_fallback_reason(planned, duration, max_frames)
                    if fallback_reason:
                        # 例如长视频只在片头检出一个转场：按切点只能抽到开头几秒，后面整段 0 抽帧，回退固定间隔
                        logger.info(f"场景检测到 {len(cuts)} 个切点但{fallback_reason}，回退固定间隔抽帧")
                    else:
                        timestamps = planned
                        logger.info(f"场景检测到 {len(cuts)} 个切点，计划抽帧 {len(timestamps)} 张")
            if not timestamps:
                timestamps = [i for i in range(0, int(duration), self.frame_interval)][:max(0, max_frames)]
            if not timestamps and duration > 0 and max_frames > 0:
                timestamps = [0]

            if not timestamps:
                return []

            # 并行提取帧：若尚未探测硬件解码可用性，先同步抽首帧缓存结果，避免多线程重复试错
            frame_results: dict[int, str | None] = {}
            remaining_timestamps = timestamps
            if len(timestamps) > 1 and self._needs_hwaccel_probe():
                first_ts = timestamps[0]
                frame_results[first_ts] = self._extract_single_frame(first_ts)
                remaining_timestamps = timestamps[1:]

            if remaining_timestamps:
                max_workers = min(os.cpu_count() or 4, 8, len(remaining_timestamps))
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futures = {pool.submit(self._extract_single_frame, ts): ts for ts in remaining_timestamps}
                    for future in as_completed(futures):
                        ts = futures[future]
                        frame_results[ts] = future.result()

            # 按时间戳顺序整理结果并对相邻帧去重：默认 MD5 精确去重；设置 dhash_threshold 后改用感知去重
            use_dhash = self.dhash_threshold is not None
            image_paths = []
            last_key: int | str | None = None
            for ts in timestamps:
                output_path = frame_results.get(ts)
                if not output_path or not os.path.exists(output_path):
                    continue

                if self.dedupe_enabled:
                    try:
                        if use_dhash:
                            key = self._calculate_dhash(output_path)
                            duplicate = last_key is not None and (key ^ last_key).bit_count() <= self.dhash_threshold
                        else:
                            key = self._calculate_file_md5(output_path)
                            duplicate = key == last_key
                    except Exception as exc:
                        logger.warning(f"帧去重计算失败，丢弃无法读取的帧 ({output_path}): {exc}")
                        self._remove_file(output_path)
                        continue
                    if duplicate:
                        self._remove_file(output_path)
                        continue
                    last_key = key

                image_paths.append(output_path)
            if not image_paths:
                logger.warning(f"计划抽取 {len(timestamps)} 帧，但没有得到任何有效帧：{self.video_path}")
                raise RuntimeError(f"未能从视频中抽取任何有效帧: {self.video_path}")
            return image_paths
        except Exception as e:
            logger.error(f"分割帧发生错误：{str(e)}")
            raise ValueError("视频处理失败") from e

    def group_images(self, image_paths: list[str] | None = None) -> list[list[str]]:
        """按时间顺序分组；传入 extract_frames 的结果时只使用这些有效帧，不传时扫描 frame_dir。"""
        if image_paths is None:
            image_files = [os.path.join(self.frame_dir, f) for f in os.listdir(self.frame_dir) if
                           f.startswith("frame_") and f.endswith(".jpg")]
        else:
            image_files = [p for p in image_paths if os.path.isfile(p)]
        image_files.sort(key=lambda f: self.extract_time_from_filename(os.path.basename(f)))
        group_size = self.grid_size[0] * self.grid_size[1]
        return [image_files[i:i + group_size] for i in range(0, len(image_files), group_size)]

    def concat_images(self, image_paths: list[str], name: str) -> str | None:
        """拼接网格图；跳过无法读取的帧，整组都无法读取时返回 None。"""
        os.makedirs(self.grid_dir, exist_ok=True)
        font = ImageFont.truetype(self.font_path, 48) if os.path.exists(self.font_path) else ImageFont.load_default()
        images = []
        grid_img = None

        try:
            for path in image_paths:
                try:
                    with Image.open(path) as src:
                        img = src.convert("RGB").resize((self.unit_width, self.unit_height), Image.Resampling.LANCZOS)
                except Exception as exc:
                    logger.warning(f"跳过无法读取的帧 ({path}): {exc}")
                    continue
                timestamp = re.search(r"frame_(\d+)_(\d{2})\.jpg", os.path.basename(path))
                time_text = f"{timestamp.group(1)}:{timestamp.group(2)}" if timestamp else ""
                draw = ImageDraw.Draw(img)
                draw.text((10, 10), time_text, fill="yellow", font=font, stroke_width=1, stroke_fill="black")
                images.append(img)

            if not images:
                logger.warning(f"网格 {name} 没有可用的帧，已跳过")
                return None

            cols, rows = self.grid_size
            grid_img = Image.new("RGB", (self.unit_width * cols, self.unit_height * rows), (255, 255, 255))

            for i, img in enumerate(images):
                x = (i % cols) * self.unit_width
                y = (i // cols) * self.unit_height
                grid_img.paste(img, (x, y))

            save_path = os.path.join(self.grid_dir, f"{name}.jpg")
            grid_img.save(save_path, quality=self.save_quality)
            return save_path
        finally:
            if grid_img is not None:
                grid_img.close()
            for img in images:
                img.close()

    def encode_images_to_base64(self, image_paths: list[str]) -> list[str]:
        base64_images = []
        for path in image_paths:
            with open(path, "rb") as img_file:
                encoded_string = base64.b64encode(img_file.read()).decode("utf-8")
                base64_images.append(f"data:image/jpeg;base64,{encoded_string}")
        return base64_images

    def run(self)->list[str]:
        logger.info("开始提取视频帧...")
        try:
            # 每个任务使用独立隔离的 frame_dir / grid_dir，彻底支持多任务并发抽帧不互相清空
            os.makedirs(self.frame_dir, exist_ok=True)
            os.makedirs(self.grid_dir, exist_ok=True)
            # 仅当调用方显式复用外部目录时才清理旧文件；自有隔离目录天然为空
            if not self._owns_frame_dir:
                for file in os.listdir(self.frame_dir):
                    full_path = os.path.join(self.frame_dir, file)
                    if file.startswith("frame_") and os.path.isfile(full_path):
                        os.remove(full_path)
            if not self._owns_grid_dir:
                for file in os.listdir(self.grid_dir):
                    full_path = os.path.join(self.grid_dir, file)
                    if file.startswith("grid_") and os.path.isfile(full_path):
                        os.remove(full_path)

            frame_paths = self.extract_frames()
            logger.info("开始拼接网格图...")
            image_paths = []
            groups = self.group_images(frame_paths)
            for idx, group in enumerate(groups, start=1):
                if not group:
                    continue
                out_path = self.concat_images(group, f"grid_{idx}")
                if out_path:
                    image_paths.append(out_path)

            logger.info("📤 开始编码图像...")
            urls = self.encode_images_to_base64(image_paths)
            return urls
        except Exception as e:
            logger.error(f"发生错误：{str(e)}")
            raise ValueError("视频处理失败") from e
        finally:
            if self._owns_frame_dir and os.path.isdir(self.frame_dir):
                shutil.rmtree(self.frame_dir, ignore_errors=True)
            if self._owns_grid_dir and os.path.isdir(self.grid_dir):
                shutil.rmtree(self.grid_dir, ignore_errors=True)
