import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


@pytest.fixture(autouse=True)
def cache_limpio(monkeypatch):
    """Cada test parte sin caché y sin Redis."""
    from cache import redis_cache
    monkeypatch.setattr(redis_cache, "_redis_unavailable", True)
    redis_cache._memoria.clear()
