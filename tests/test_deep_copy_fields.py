"""The deep copy of a configuration model copies the parts pydantic keeps beside the field values.

`_FastDeepCopyModel.__deepcopy__` skips the call through `copy.deepcopy` for a missing `__pydantic_extra__`
and copies `__pydantic_fields_set__` with `set.copy`. These tests hold it to pydantic's own copy for models
that carry extra fields and private attributes, which the configuration models in app/config.py do not.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, PrivateAttr

from app.config import _FastDeepCopyModel


class _Inner(_FastDeepCopyModel):
    values: list[str] = []


class _Carrier(_FastDeepCopyModel):
    model_config = ConfigDict(extra="allow")

    name: str
    inner: _Inner | None = None
    _secret: list[str] = PrivateAttr(default_factory=list)


def _carrier() -> _Carrier:
    carrier = _Carrier(name="n", inner=_Inner(values=["a"]), loose=["x", {"y": 1}])
    carrier._secret.append("s")
    return carrier


def test_extra_fields_private_attributes_and_fields_set_match_pydantic(monkeypatch: pytest.MonkeyPatch) -> None:
    source = _carrier()
    fast = source.__deepcopy__({})
    with monkeypatch.context() as patch:
        patch.setattr(_Carrier, "__deepcopy__", BaseModel.__deepcopy__)
        patch.setattr(_Inner, "__deepcopy__", BaseModel.__deepcopy__)
        reference = source.model_copy(deep=True)
    assert fast == reference == source
    assert fast.model_fields_set == reference.model_fields_set == source.model_fields_set
    assert fast.__pydantic_extra__ == reference.__pydantic_extra__
    assert fast._secret == reference._secret == ["s"]
    assert list(fast.__dict__) == list(reference.__dict__)


def test_a_copy_shares_no_mutable_part_with_its_source() -> None:
    source = _carrier()
    copied = source.__deepcopy__({})
    assert copied.__pydantic_fields_set__ is not source.__pydantic_fields_set__
    assert copied.__pydantic_extra__ is not source.__pydantic_extra__
    assert copied.__pydantic_extra__["loose"] is not source.__pydantic_extra__["loose"]
    assert copied._secret is not source._secret
    assert copied.inner is not source.inner
    copied.__pydantic_fields_set__.add("zzz")
    copied.__pydantic_extra__["loose"].append("added")
    copied._secret.append("added")
    copied.inner.values.append("added")
    assert "zzz" not in source.model_fields_set
    assert source.__pydantic_extra__["loose"] == ["x", {"y": 1}]
    assert source._secret == ["s"]
    assert source.inner.values == ["a"]


def test_a_model_without_extra_fields_copies_to_one_without() -> None:
    plain: Any = _Inner(values=["a"])
    copied = plain.__deepcopy__({})
    assert plain.__pydantic_extra__ is None and copied.__pydantic_extra__ is None
    assert copied.__pydantic_fields_set__ == plain.__pydantic_fields_set__
    assert copied.__pydantic_fields_set__ is not plain.__pydantic_fields_set__
