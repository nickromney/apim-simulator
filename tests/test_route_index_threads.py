"""Threads resolving against more route lists than the index cache holds must not break it.

The cache evicts its oldest entry when it is full. Two threads that both found it full
used to delete the same key (KeyError), or one iterated the dict while another inserted
into it (RuntimeError: dictionary changed size during iteration), and the exception came
out of `resolve_route` into a request.
"""

from __future__ import annotations

import sys
import threading

import pytest

import app.proxy as proxy
from app.config import RouteConfig


@pytest.fixture
def fast_thread_switching():
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        yield
    finally:
        sys.setswitchinterval(previous)


def _route_lists(count: int) -> list[list[RouteConfig]]:
    return [[RouteConfig(name=f"r{i}", path_prefix=f"/p{i}", upstream_base_url="http://b")] for i in range(count)]


def test_more_route_lists_than_the_cache_holds_can_be_indexed_from_threads(fast_thread_switching) -> None:
    lists = _route_lists(proxy._ROUTE_INDEX_CACHE_SIZE * 3)
    errors: list[BaseException] = []

    def work(worker: int) -> None:
        try:
            for step in range(1500):
                routes = lists[(worker * 7 + step) % len(lists)]
                index = proxy._route_index(routes)
                assert index.routes is routes
                assert index.is_current(routes)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(worker,)) for worker in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(proxy._route_indexes) <= proxy._ROUTE_INDEX_CACHE_SIZE


def test_the_cache_is_still_bounded_and_keeps_the_newest_lists() -> None:
    lists = _route_lists(proxy._ROUTE_INDEX_CACHE_SIZE + 3)
    for routes in lists:
        proxy._route_index(routes)

    assert len(proxy._route_indexes) <= proxy._ROUTE_INDEX_CACHE_SIZE
    assert id(lists[-1]) in proxy._route_indexes
    assert id(lists[0]) not in proxy._route_indexes
    # A hit hands back the stored index; an evicted list is rebuilt, not an error.
    assert proxy._route_index(lists[-1]) is proxy._route_indexes[id(lists[-1])]
    assert proxy._route_index(lists[0]).routes is lists[0]
