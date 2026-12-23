"""环境能力探测：CUDA / PyTorch。

faster-whisper 的 GPU 推理实际由 CTranslate2 执行，因此优先使用 CTranslate2
自带的 CUDA 设备探测；torch 仅作为兜底与信息展示（CUDA 版本、GPU 名称），
不再是 GPU 可用的硬性前提。这样 PyInstaller 打包的桌面版（未安装 torch）
也能识别并使用 NVIDIA GPU。
"""

import re
import subprocess
import sys
from typing import Optional


def _run_nvidia_smi(args: Optional[list] = None, timeout: int = 5) -> str:
    """执行 nvidia-smi 并返回标准输出；任何失败（未安装/超时）返回空字符串。"""
    cmd = ["nvidia-smi"]
    if args:
        cmd.extend(args)
    kwargs = {"stderr": subprocess.DEVNULL, "timeout": timeout}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        output = subprocess.check_output(cmd, **kwargs)
        return output.decode("utf-8", "ignore").strip()
    except Exception:
        return ""


def get_gpu_name_from_smi() -> Optional[str]:
    """从 nvidia-smi 查询第一张 GPU 的名称。"""
    output = _run_nvidia_smi(["--query-gpu=name", "--format=csv,noheader"])
    for line in (output or "").splitlines():
        line = line.strip()
        if line:
            return line
    return None


def get_cuda_version_from_smi() -> Optional[str]:
    """从 nvidia-smi 输出表头解析驱动支持的 CUDA 版本。"""
    output = _run_nvidia_smi([])
    match = re.search(r"CUDA Version:\s*([0-9.]+)", output or "")
    return match.group(1) if match else None


def is_torch_installed() -> bool:
    try:
        import torch  # noqa: F401
        return True
    except Exception:
        return False


def get_cuda_device_count() -> int:
    """返回可用的 CUDA 设备数量。

    优先使用 CTranslate2（fast-whisper 的实际推理后端）；不可用或返回 0 时
    再回退到 torch（兼容源码/容器等已安装 torch 的环境）。
    """
    try:
        import ctranslate2
        count = int(ctranslate2.get_cuda_device_count())
        if count > 0:
            return count
    except Exception:
        pass

    try:
        import torch
        if torch.cuda.is_available():
            return int(torch.cuda.device_count() or 1)
    except Exception:
        pass

    return 0


def is_cuda_available() -> bool:
    return get_cuda_device_count() > 0


def get_cuda_info() -> dict:
    """返回 /deploy_status 使用的 CUDA 状态信息（字段与旧接口保持一致）。"""
    available = is_cuda_available()
    torch_installed = is_torch_installed()
    version = None
    gpu_name = None

    if available:
        try:
            import torch
            if torch.cuda.is_available():
                version = torch.version.cuda
                gpu_name = torch.cuda.get_device_name(0)
        except Exception:
            pass
        if not gpu_name:
            gpu_name = get_gpu_name_from_smi()
        if not version:
            version = get_cuda_version_from_smi()

    return {
        "available": available,
        "torch_installed": torch_installed,
        "version": version,
        "gpu_name": gpu_name,
    }
