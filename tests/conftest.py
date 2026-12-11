from __future__ import annotations

import pytest

from eka_core import llm as _llm_mod


@pytest.fixture(autouse=True)
def _reset_shared_llm_pacer():
    _llm_mod._SHARED_PACERS.clear()
    _llm_mod._WARNED_KEY_LOCKS.clear()
    yield
    _llm_mod._SHARED_PACERS.clear()
    _llm_mod._WARNED_KEY_LOCKS.clear()
