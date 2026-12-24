"""Regression tests for single-flight `_reuse` caching and parallel cast lookups in `app.people`."""

from __future__ import annotations

import concurrent.futures
import threading
import time

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import jobs, people


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def test_reuse_single_flight_deduplicates_concurrent_callers_and_retries_after_failure(engine):
    people.forget()
    calls = 0
    started = threading.Event()
    release = threading.Event()

    def slow_make() -> str:
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=5.0)
        return f"val-{calls}"

    def worker() -> str:
        with Session(engine) as s:
            return str(people._reuse(s, "single-flight-test", "k1", slow_make))  # pyright: ignore[reportPrivateUsage]

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(worker) for _ in range(4)]
        assert started.wait(timeout=5.0)
        time.sleep(0.05)
        release.set()
        results = [f.result(timeout=5.0) for f in futs]

    assert calls == 1
    assert results == ["val-1"] * 4

    # A failing producer is NOT cached, so a subsequent call retries cleanly
    attempts = 0

    def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient error")
        return "recovered"

    with Session(engine) as s:
        with pytest.raises(RuntimeError, match="transient error"):
            people._reuse(s, "flaky-test", "k2", flaky)  # pyright: ignore[reportPrivateUsage]
        assert people._reuse(s, "flaky-test", "k2", flaky) == "recovered"  # pyright: ignore[reportPrivateUsage]
    assert attempts == 2

    # forget() clears cached values so the next call refreshes
    people.forget()
    with Session(engine) as s:
        assert people._reuse(s, "single-flight-test", "k1", lambda: "fresh") == "fresh"  # pyright: ignore[reportPrivateUsage]
