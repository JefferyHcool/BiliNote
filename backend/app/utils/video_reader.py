import base64
import hashlib
import os
import platform
import re
import shutil
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
import ffmpeg
from PIL import Image, ImageDraw, ImageFont

from app.utils.logger import get_logger
from app.utils.path_helper import get_app_dir

logger = get_logger(__name__)
class VideoReader:
    def __init__(self,
                 video_path: str,
                 grid_size=(3, 3),
                 frame_interval=2,
                 dedupe_enabled=True,
                 smart_sampling=True,
                 scene_threshold=0.3,
                 unit_width=960,
                 unit_height=540,
                 save_quality=90,
                 font_path="fonts/arial.ttf",
                 frame_dir=None,
                 grid_dir=None):
        self.video_path = video_path
        self.grid_size = grid_size
        self.frame_interval = frame_interval
        self.dedupe_enabled = dedupe_enabled
        self.smart_sampling = smart_sampling
        self.scene_threshold = scene_threshold
        self.unit_width = unit_width
        self.unit_height = unit_height
        self.save_quality = save_quality
        run_id = uuid.uuid4().hex[:12]
        self._owns_frame_dir = frame_dir is None
        self._owns_grid_dir = grid_dir is None
        self.frame_dir = frame_dir or os.path.join(get_app_dir("output_frames"), run_id)
        self.grid_dir = grid_dir or os.path.join(get_app_dir("grid_output"), run_id)
        logger.info(f"初始化 VideoReader: video={video_path}, frame_dir={self.frame_dir}, grid_dir={self.grid_dir}")
        self.font_path = font_path

    @staticmethod
    def _calculate_file_md5(file_path: str) -> str:
        hasher = hashlib.md5()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                hasher.update(chunk)
        return hasher.hexdigest()

    def format_time(self, seconds: float) -> str:
        mm = int(seconds // 60)
        ss = int(seconds % 60)
        return f"{mm:02d}_{ss:02d}"

    def extract_time_from_filename(self, filename: str) -> float:
        match = re.search(r"frame_(\d{2})_(\d{2})\.jpg", filename)
        if match:
            mm, ss = map(int, match.groups())
            return mm * 60 + ss
        return float('inf')

    @staticmethod
    def _hwaccel_args() -> list[str]:
        """Windows 优先使用 d3d11va 核显/独显通用硬解（支持 AMD/Intel/NVIDIA），失败时调用方自动回退软解。"""
        if platform.system() == "Windows":
            return ["-hwaccel", "d3d11va"]
        return []

    def _extract_single_frame(self, ts: int) -> str | None:
        """提取单帧，优先使用硬件解码，失败自动回退 CPU 软解，返回输出路径或 None。"""
        time_label = self.format_time(ts)
        output_path = os.path.join(self.frame_dir, f"frame_{time_label}.jpg")
        hw = self._hwaccel_args()
        cmd_candidates = []
        if hw:
            cmd_candidates.append(
                ["ffmpeg", *hw, "-ss", str(ts), "-i", self.video_path, "-frames:v", "1", "-q:v", "2", "-y", output_path,
                 "-hide_banner", "-loglevel", "error"]
            )
        cmd_candidates.append(
            ["ffmpeg", "-ss", str(ts), "-i", self.video_path, "-frames:v", "1", "-q:v", "2", "-y", output_path,
             "-hide_banner", "-loglevel", "error"]
        )
        for cmd in cmd_candidates:
            try:
                subprocess.run(cmd, check=True)
                if os.path.exists(output_path):
                    return output_path
            except subprocess.CalledProcessError:
                continue
        return None

    def _detect_scene_cuts(self) -> list[int]:
        """用 ffmpeg 关键帧跳过 + 核显硬解 + 320px 缩略图场景检测返回画面突变时间戳（提速 100x+）。

        优先 Windows d3d11va 硬件解码；若不支持则自动回退软解；超时或无切点返回空列表由调用方回退固定间隔。
        """
        hw = self._hwaccel_args()
        base_tail = [
            "-skip_frame", "nokey",
            "-i", self.video_path,
            "-vf", f"scale=320:-2,select='gt(scene,{self.scene_threshold})',metadata=print:file=-",
            "-an", "-sn", "-dn", "-f", "null", "-",
        ]
        cmd_candidates = []
        if hw:
            cmd_candidates.append(["ffmpeg", "-hide_banner", "-nostats", *hw, *base_tail])
        cmd_candidates.append(["ffmpeg", "-hide_banner", "-nostats", *base_tail])

        proc = None
        for idx, cmd in enumerate(cmd_candidates):
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
                if res.returncode == 0:
                    proc = res
                    break
                if idx == 0 and len(cmd_candidates) > 1:
                    logger.info("硬件加速场景检测不可用，自动回退 CPU 关键帧检测")
            except Exception as exc:
                logger.warning(f"场景检测执行异常：{exc}")
                if idx == len(cmd_candidates) - 1:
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

    @staticmethod
    def _calculate_dhash(image_path: str, hash_size: int = 8) -> int:
        """计算 64-bit 差异感知哈希（dHash），抗真人画中画微小动作干扰。"""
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
            duration = float(ffmpeg.probe(self.video_path)["format"]["duration"])
            timestamps = None
            if self.smart_sampling:
                cuts = self._detect_scene_cuts()
                if cuts:
                    min_gap = max(1, self.frame_interval // 2)
                    timestamps = self._plan_scene_timestamps(cuts, int(duration), max_frames, min_gap)
                    logger.info(f"场景检测到 {len(cuts)} 个切点，计划抽帧 {len(timestamps)} 张")
            if not timestamps:
                timestamps = [i for i in range(0, int(duration), self.frame_interval)][:max_frames]

            # 并行提取帧
            max_workers = min(os.cpu_count() or 4, 8, len(timestamps))
            frame_results: dict[int, str | None] = {}
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = {pool.submit(self._extract_single_frame, ts): ts for ts in timestamps}
                for future in as_completed(futures):
                    ts = futures[future]
                    frame_results[ts] = future.result()

            # 按时间戳顺序整理结果，使用感知哈希（dHash）去重（汉明距离 <= 5 视为同一画面）
            image_paths = []
            last_dhash: int | None = None
            for ts in timestamps:
                output_path = frame_results.get(ts)
                if not output_path or not os.path.exists(output_path):
                    continue

                if self.dedupe_enabled:
                    try:
                        frame_dhash = self._calculate_dhash(output_path)
                        if last_dhash is not None and (frame_dhash ^ last_dhash).bit_count() <= 5:
                            os.remove(output_path)
                            continue
                        last_dhash = frame_dhash
                    except Exception:
                        pass

                image_paths.append(output_path)
            return image_paths
        except Exception as e:
            logger.error(f"分割帧发生错误：{str(e)}")
            raise ValueError("视频处理失败")

    def group_images(self) -> list[list[str]]:
        image_files = [os.path.join(self.frame_dir, f) for f in os.listdir(self.frame_dir) if
                       f.startswith("frame_") and f.endswith(".jpg")]
        image_files.sort(key=lambda f: self.extract_time_from_filename(os.path.basename(f)))
        group_size = self.grid_size[0] * self.grid_size[1]
        return [image_files[i:i + group_size] for i in range(0, len(image_files), group_size)]

    def concat_images(self, image_paths: list[str], name: str) -> str:
        os.makedirs(self.grid_dir, exist_ok=True)
        font = ImageFont.truetype(self.font_path, 48) if os.path.exists(self.font_path) else ImageFont.load_default()
        images = []

        for path in image_paths:
            img = Image.open(path).convert("RGB").resize((self.unit_width, self.unit_height), Image.Resampling.LANCZOS)
            timestamp = re.search(r"frame_(\d{2})_(\d{2})\.jpg", os.path.basename(path))
            time_text = f"{timestamp.group(1)}:{timestamp.group(2)}" if timestamp else ""
            draw = ImageDraw.Draw(img)
            draw.text((10, 10), time_text, fill="yellow", font=font, stroke_width=1, stroke_fill="black")
            images.append(img)

        cols, rows = self.grid_size
        grid_img = Image.new("RGB", (self.unit_width * cols, self.unit_height * rows), (255, 255, 255))

        for i, img in enumerate(images):
            x = (i % cols) * self.unit_width
            y = (i // cols) * self.unit_height
            grid_img.paste(img, (x, y))

        save_path = os.path.join(self.grid_dir, f"{name}.jpg")
        grid_img.save(save_path, quality=self.save_quality)
        return save_path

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
                    if file.startswith("frame_"):
                        os.remove(os.path.join(self.frame_dir, file))
            if not self._owns_grid_dir:
                for file in os.listdir(self.grid_dir):
                    if file.startswith("grid_"):
                        os.remove(os.path.join(self.grid_dir, file))

            self.extract_frames()
            logger.info("开始拼接网格图...")
            image_paths = []
            groups = self.group_images()
            for idx, group in enumerate(groups, start=1):
                if not group:
                    continue
                out_path = self.concat_images(group, f"grid_{idx}")
                image_paths.append(out_path)

            logger.info("📤 开始编码图像...")
            urls = self.encode_images_to_base64(image_paths)
            return urls
        except Exception as e:
            logger.error(f"发生错误：{str(e)}")
            raise ValueError("视频处理失败")
        finally:
            if self._owns_frame_dir and os.path.isdir(self.frame_dir):
                shutil.rmtree(self.frame_dir, ignore_errors=True)
            if self._owns_grid_dir and os.path.isdir(self.grid_dir):
                shutil.rmtree(self.grid_dir, ignore_errors=True)


