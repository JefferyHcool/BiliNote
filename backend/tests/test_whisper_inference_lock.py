import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("faster_whisper")

from app.transcriber.whisper import WhisperTranscriber


def test_whisper_lock_covers_entire_segment_stream():
    transcriber = WhisperTranscriber.__new__(WhisperTranscriber)
    transcriber._inference_lock = threading.RLock()
    lock = threading.Lock()
    active = 0
    peak = 0

    class FakeModel:
        def transcribe(self, file_path):
            def segments():
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.05)
                yield SimpleNamespace(text="hello", start=0, end=1)
                with lock:
                    active -= 1

            return segments(), SimpleNamespace(language="en")

    transcriber.model = FakeModel()
    results = []
    threads = [threading.Thread(target=lambda: results.append(transcriber.transcript("test.wav"))) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=3)
        assert not thread.is_alive()

    assert peak == 1
    assert len(results) == 2
    assert all(result.full_text == "hello" for result in results)
