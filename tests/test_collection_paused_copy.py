"""A deep copy of the configuration runs with the cyclic collector paused, and puts it back as it found it."""

from __future__ import annotations

import gc

from app.config import GatewayConfig, collection_paused


def test_the_collector_is_off_during_the_copy_and_on_after() -> None:
    seen: list[bool] = []
    original = GatewayConfig.__mro__[1].__deepcopy__

    def spy(self, memo=None):
        seen.append(gc.isenabled())
        return original(self, memo)

    GatewayConfig.__mro__[1].__deepcopy__ = spy  # type: ignore[method-assign]
    try:
        assert gc.isenabled()
        copy = GatewayConfig().model_copy(deep=True)
    finally:
        GatewayConfig.__mro__[1].__deepcopy__ = original  # type: ignore[method-assign]
    assert seen[0] is False, "the first model copied runs with collection paused"
    assert gc.isenabled()
    assert copy == GatewayConfig()


def test_a_caller_that_had_it_off_keeps_it_off() -> None:
    gc.disable()
    try:
        with collection_paused():
            assert not gc.isenabled()
        assert not gc.isenabled()
    finally:
        gc.enable()


def test_it_is_put_back_when_the_copy_raises() -> None:
    try:
        with collection_paused():
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert gc.isenabled()
