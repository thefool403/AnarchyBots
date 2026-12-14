"""Guard the benefit of ``tls_context=``: building clients with a shared context must stay far cheaper.

Thresholds are deliberately generous (the measured gap is >100x); this only catches a regression where the
shared context stops being used.
"""

from __future__ import annotations

import ssl
import time

import pytest

from AnarchyBots import AnarchyClient

pytestmark = pytest.mark.performance

TOKEN = "anb_test_0123456789abcdef0123456789abcdef"
N = 8


def _build(n: int, **kwargs: object) -> float:
    started = time.perf_counter()
    clients = [AnarchyClient(TOKEN, **kwargs) for _ in range(n)]  # type: ignore[arg-type]
    elapsed = time.perf_counter() - started
    for client in clients:
        client.close()
    return elapsed


def test_a_shared_context_makes_client_construction_much_cheaper() -> None:
    AnarchyClient(TOKEN).close()  # warm-up: lazy imports, certificate bundle
    private = _build(N)
    ctx = ssl.create_default_context()
    shared = _build(N, tls_context=ctx)
    assert shared < private / 3, (private, shared)
    assert shared < 0.5, shared
