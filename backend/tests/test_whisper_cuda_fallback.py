"""WhisperTranscriber CUDA -> CPU fallback contract tests (no heavy deps)."""
import importlib.util
import pathlib
import sys
import types

import pytest


ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "app" / "transcriber" / "whisper.py"


class _Logger:
    def info(self, *_args, **_kwargs):
        pass

    def warning(self, *_args, **_kwargs):
        pass

    def error(self, *_args, **_kwargs):
        pass


def _stub(monkeypatch, name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def _load_whisper(monkeypatch, whisper_model_cls, tmp_path, cuda_available=True):
    _stub(monkeypatch, "faster_whisper", WhisperModel=whisper_model_cls)
    _stub(monkeypatch, "app")
    _stub(monkeypatch, "app.decorators")
    _stub(monkeypatch, "app.decorators.timeit", timeit=lambda func: func)
    class _Obj:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    _stub(monkeypatch, "app.models")
    _stub(monkeypatch, "app.models.transcriber_model", TranscriptSegment=_Obj, TranscriptResult=_Obj)
    _stub(monkeypatch, "app.transcriber")
    _stub(monkeypatch, "app.transcriber.base", Transcriber=object)
    _stub(
        monkeypatch,
        "app.transcriber.whisper_models",
        resolve_whisper_model=lambda name: f"repo/{name}",
        is_local_target=lambda _target: False,
        hf_cache_dirname=lambda target: "models--" + target.replace("/", "--"),
    )
    _stub(monkeypatch, "app.utils")
    _stub(monkeypatch, "app.utils.env_checker", is_cuda_available=lambda: cuda_available)
    _stub(monkeypatch, "app.utils.logger", get_logger=lambda _name: _Logger())
    _stub(monkeypatch, "app.utils.path_helper", get_model_dir=lambda _subdir: str(tmp_path))
    _stub(
        monkeypatch,
        "events",
        transcription_finished=types.SimpleNamespace(send=lambda _payload: None),
    )

    spec = importlib.util.spec_from_file_location("whisper_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_cuda_load_failure_falls_back_to_cpu_without_purging_cache(monkeypatch, tmp_path):
    calls = []

    class FakeWhisperModel:
        def __init__(self, model_size_or_path, device, compute_type, download_root):
            calls.append({"device": device, "compute_type": compute_type})
            if device == "cuda":
                raise RuntimeError("cuBLAS/cuDNN not available")

    module = _load_whisper(monkeypatch, FakeWhisperModel, tmp_path, cuda_available=True)
    purged = []
    monkeypatch.setattr(
        module.WhisperTranscriber,
        "_purge_cache",
        staticmethod(lambda model_dir, model_size: purged.append(model_size)),
    )

    transcriber = module.WhisperTranscriber(model_size="small", device="cuda")

    assert transcriber.device == "cpu"
    assert transcriber.compute_type == "int8"
    assert calls == [
        {"device": "cuda", "compute_type": "float16"},
        {"device": "cpu", "compute_type": "int8"},
    ]
    assert purged == []


def test_cpu_load_failure_purges_cache_and_retries(monkeypatch, tmp_path):
    calls = []

    class FakeWhisperModel:
        def __init__(self, model_size_or_path, device, compute_type, download_root):
            calls.append(device)
            if len(calls) == 1:
                raise RuntimeError("cuda init failed")
            if len(calls) == 2:
                raise RuntimeError("corrupted model cache")

    module = _load_whisper(monkeypatch, FakeWhisperModel, tmp_path, cuda_available=True)
    purged = []
    monkeypatch.setattr(
        module.WhisperTranscriber,
        "_purge_cache",
        staticmethod(lambda model_dir, model_size: purged.append(model_size)),
    )

    transcriber = module.WhisperTranscriber(model_size="small", device="cuda")

    assert transcriber.device == "cpu"
    assert calls == ["cuda", "cpu", "cpu"]
    assert purged == ["small"]


def test_is_cuda_uses_detection_result(monkeypatch, tmp_path):
    class FakeWhisperModel:
        def __init__(self, *_args, **_kwargs):
            pass

    module = _load_whisper(monkeypatch, FakeWhisperModel, tmp_path, cuda_available=False)
    assert module.WhisperTranscriber.is_cuda() is False

    module_with_cuda = _load_whisper(monkeypatch, FakeWhisperModel, tmp_path, cuda_available=True)
    assert module_with_cuda.WhisperTranscriber.is_cuda() is True


def test_cuda_transcribe_failure_falls_back_to_cpu(monkeypatch, tmp_path):
    """仅推理阶段才暴露的 CUDA 错误（如缺少 cublas64_12.dll）也要回退 CPU。"""
    calls = []

    class FakeWhisperModel:
        def __init__(self, model_size_or_path, device, compute_type, download_root):
            self.device = device
            calls.append((device, compute_type))

        def transcribe(self, _file_path):
            if self.device == "cuda":
                raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")

            def _segments():
                yield types.SimpleNamespace(start=0.0, end=1.0, text=" 你好 ")

            return _segments(), types.SimpleNamespace(language="zh")

    module = _load_whisper(monkeypatch, FakeWhisperModel, tmp_path, cuda_available=True)
    purged = []
    monkeypatch.setattr(
        module.WhisperTranscriber,
        "_purge_cache",
        staticmethod(lambda model_dir, model_size: purged.append(model_size)),
    )

    transcriber = module.WhisperTranscriber(model_size="small", device="cuda")
    result = transcriber.transcript("dummy.mp3")

    assert transcriber.device == "cpu"
    assert transcriber.compute_type == "int8"
    assert calls == [("cuda", "float16"), ("cpu", "int8")]
    assert purged == []
    assert result.full_text == "你好"
    assert result.language == "zh"
    assert len(result.segments) == 1


def test_cpu_transcribe_failure_raises_instead_of_returning_none(monkeypatch, tmp_path):
    class FakeWhisperModel:
        def __init__(self, model_size_or_path, device, compute_type, download_root):
            pass

        def transcribe(self, _file_path):
            raise RuntimeError("cpu transcribe failed")

    module = _load_whisper(monkeypatch, FakeWhisperModel, tmp_path, cuda_available=False)
    transcriber = module.WhisperTranscriber(model_size="small", device="cpu")

    with pytest.raises(RuntimeError, match="cpu transcribe failed"):
        transcriber.transcript("dummy.mp3")
