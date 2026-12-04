"""Tests for the field descriptions of the router HTTP API models."""

from __future__ import annotations

import inspect

import pytest
from pydantic import BaseModel

from narwhal.serving import schemas

MODELS = [
    model
    for _, model in inspect.getmembers(schemas, inspect.isclass)
    if issubclass(model, BaseModel) and model.__module__ == schemas.__name__
]


@pytest.mark.parametrize("model", MODELS, ids=[model.__name__ for model in MODELS])
def test_every_field_has_a_description(model):
    assert [
        name for name, field in model.model_fields.items() if not (field.description or "").strip()
    ] == []
