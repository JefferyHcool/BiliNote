"""CUDA detection tests: CTranslate2 first, torch as fallback, no hard torch dependency."""
import importlib.util
import pathlib
import sys
import types


ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "app" / "utils" / "env_checker.py"


def _load_env_checker(monkeypatch, *, ctranslate2_count=None, torch=None):
    """Load env_checker with fake ctranslate2 / torch modules.

    ``ctranslate2_count=None`` simulates ctranslate2 not installed (None in sys.modules);
    ``torch=None`` simulates torch not installed.
    """
    if ctranslate2_count is None:
        monkeypatch.setitem(sys.modules, "ctranslate2", None)
    else:
        fake_ct2 = types.ModuleType("ctranslate2")
        fake_ct2.get_cuda_device_count = lambda: ctranslate2_count
        monkeypatch.setitem(sys.modules, "ctranslate2", fake_ct2)

    monkeypatch.setitem(sys.modules, "torch", torch)

    spec = importlib.util.spec_from_file_location("env_checker_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _fake_torch(*, cuda_available=True, device_count=1, cuda_version="12.4", gpu_name="RTX Test"):
    torch = types.ModuleType("torch")
    cuda = types.SimpleNamespace(
        is_available=lambda: cuda_available,
        device_count=lambda: device_count,
        get_device_name=lambda _index: gpu_name,
    )
    torch.cuda = cuda
    torch.version = types.SimpleNamespace(cuda=cuda_version)
    return torch


def test_ctranslate2_detects_cuda_without_torch(monkeypatch):
    """Desktop build case: no torch, but CTranslate2 reports a CUDA device."""
    module = _load_env_checker(monkeypatch, ctranslate2_count=1, torch=None)
    monkeypatch.setattr(
        module,
        "_run_nvidia_smi",
        lambda args=None, timeout=5: (
            "NVIDIA GeForce RTX 4070 Laptop GPU"
            if args
            else "| NVIDIA-SMI 572.83   Driver Version: 572.83   CUDA Version: 12.8 |"
        ),
    )

    assert module.get_cuda_device_count() == 1
    assert module.is_cuda_available() is True
    assert module.is_torch_installed() is False
    assert module.get_cuda_info() == {
        "available": True,
        "torch_installed": False,
        "version": "12.8",
        "gpu_name": "NVIDIA GeForce RTX 4070 Laptop GPU",
    }


def test_torch_fallback_when_ctranslate2_unavailable(monkeypatch):
    module = _load_env_checker(
        monkeypatch, ctranslate2_count=None, torch=_fake_torch(cuda_available=True)
    )

    assert module.get_cuda_device_count() == 1
    assert module.is_cuda_available() is True
    assert module.is_torch_installed() is True
    assert module.get_cuda_info() == {
        "available": True,
        "torch_installed": True,
        "version": "12.4",
        "gpu_name": "RTX Test",
    }


def test_no_cuda_available(monkeypatch):
    module = _load_env_checker(
        monkeypatch,
        ctranslate2_count=0,
        torch=_fake_torch(cuda_available=False),
    )

    assert module.get_cuda_device_count() == 0
    assert module.is_cuda_available() is False
    assert module.get_cuda_info() == {
        "available": False,
        "torch_installed": True,
        "version": None,
        "gpu_name": None,
    }


def test_nvidia_smi_parsing_and_failures(monkeypatch):
    module = _load_env_checker(monkeypatch, ctranslate2_count=None, torch=None)

    monkeypatch.setattr(
        module.subprocess,
        "check_output",
        lambda cmd, **kwargs: (
            b"GeForce RTX 4090\n"
            if "--query-gpu=name" in cmd
            else b"CUDA Version: 12.8\n"
        ),
    )
    assert module.get_gpu_name_from_smi() == "GeForce RTX 4090"
    assert module.get_cuda_version_from_smi() == "12.8"

    def _raise(*_args, **_kwargs):
        raise FileNotFoundError("nvidia-smi not found")

    monkeypatch.setattr(module.subprocess, "check_output", _raise)
    assert module.get_gpu_name_from_smi() is None
    assert module.get_cuda_version_from_smi() is None
