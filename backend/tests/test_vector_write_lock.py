import threading
import time

import pytest

pytest.importorskip("chromadb")

from app.services.vector_store import VectorStoreManager


def test_vector_writes_are_serialized():
    lock = threading.Lock()
    active = 0
    peak = 0

    class SlowVectorStore(VectorStoreManager):
        def __init__(self):
            pass

        def _index_task_locked(self, task_id):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1

    manager = SlowVectorStore()
    threads = [threading.Thread(target=lambda: manager.index_task(f"task-{threading.get_ident()}")) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=3)
        assert not thread.is_alive()
    assert peak == 1
