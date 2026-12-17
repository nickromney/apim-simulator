"""context.GraphQL: what a field resolver's policies read about the field they resolve."""

from __future__ import annotations

import json
from typing import Any

from app.apim_expr_runtime import NULL_TOKEN, _parse_json


class GraphQLValues:
    """context.GraphQL.Arguments or Parent: JSON by name, and a name that is not there fails."""

    def __init__(self, type_name: str, values: dict[str, Any]) -> None:
        self._type_name = type_name
        # A plain dict: the object a JSON text becomes answers null for a name it does not have.
        self._values: dict[str, Any] = dict(_parse_json(json.dumps(values)))

    def __getitem__(self, name: str) -> Any:
        value = self._values[name]
        return NULL_TOKEN if value is None else value

    def __str__(self) -> str:
        return f"Microsoft.WindowsAzure.ApiManagement.Proxy.Gateway.Context.{self._type_name}"
