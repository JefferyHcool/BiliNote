"""MLX Whisper selection contract tests without loading the MLX runtime."""
import importlib.util
import pathlib
import sys
import types

import pytest


ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "app" / "transcriber" / "mlx_whisper_transcriber.py"


class _Logger:
    def info(self, *_args, **_kwargs):
        pass

    def warning(self, *_args, **_kwargs):
        pass


def _stub(monkeypatch, name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, name, module)


def _load_mlx_module(monkeypatch, model_dir):
    _stub(monkeypatch, "mlx_whisper")
    _stub(monkeypatch, "huggingface_hub", snapshot_download=lambda *_args, **_kwargs: None)
    _stub(monkeypatch, "app")
    _stub(monkeypatch, "app.decorators")
    _stub(monkeypatch, "app.decorators.timeit", timeit=lambda func: func)
    _stub(monkeypatch, "app.models")
    _stub(monkeypatch, "app.models.transcriber_model", TranscriptSegment=object, TranscriptResult=object)
    _stub(monkeypatch, "app.transcriber")
    _stub(monkeypatch, "app.transcriber.base", Transcriber=object)
    _stub(monkeypatch, "app.utils")
    _stub(monkeypatch, "app.utils.logger", get_logger=lambda _name: _Logger())
    _stub(monkeypatch, "app.utils.path_helper", get_model_dir=lambda _name: str(model_dir))
    _stub(monkeypatch, "events", transcription_finished=None)

    spec = importlib.util.spec_from_file_location("mlx_whisper_transcriber_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("env_value", [None, "fast-whisper"])
def test_ui_selection_does_not_require_env_var(monkeypatch, tmp_path, env_value):
    """The choice saved in the UI never reaches TRANSCRIBER_TYPE."""
    mlx = _load_mlx_module(monkeypatch, tmp_path)
    monkeypatch.setattr(mlx.platform, "system", lambda: "Darwin")
    if env_value is None:
        monkeypatch.delenv("TRANSCRIBER_TYPE", raising=False)
    else:
        monkeypatch.setenv("TRANSCRIBER_TYPE", env_value)

    transcriber = mlx.MLXWhisperTranscriber(model_size="base")

    assert transcriber.model_name == "mlx-community/whisper-base-mlx"


def test_non_apple_platform_is_still_rejected(monkeypatch, tmp_path):
    mlx = _load_mlx_module(monkeypatch, tmp_path)
    monkeypatch.setattr(mlx.platform, "system", lambda: "Linux")

    with pytest.raises(RuntimeError):
        mlx.MLXWhisperTranscriber(model_size="base")
