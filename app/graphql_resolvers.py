"""Local schema-driven GraphQL APIs and independent HTTP field resolvers."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.graphql_resolver_policy import resolver_root

_LOG = logging.getLogger("apim-simulator")


class GraphQLResolverConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    type_name: str
    field_name: str
    description: str | None = None
    policies_xml: str


class GraphQLApiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_document: str = Field(max_length=1048576)
    resolvers: dict[str, GraphQLResolverConfig] = Field(default_factory=dict)


def validate_graphql_api(graphql_api: GraphQLApiConfig, cfg: Any) -> None:
    """Refuses what the service refuses at save. It takes a schema with other faults, and the calls fail."""
    from app.graphql_data_source import resolver_policy
    from app.graphql_schema import parsed_schema

    if parsed_schema(graphql_api.schema_document) is None:
        raise ValueError("The GraphQL schema cannot be parsed")
    places = [(item.type_name.casefold(), item.field_name.casefold()) for item in graphql_api.resolvers.values()]
    if len(places) != len(set(places)):
        raise ValueError("Resolver with the same Type and Field already exists in the current API.")
    for resolver in graphql_api.resolvers.values():
        resolver_root(resolver.policies_xml)
        for section in ("inbound", "backend", "outbound"):
            resolver_policy(resolver.policies_xml, section, cfg)


def _require_description(resolver: GraphQLResolverConfig) -> None:
    """The service refuses a save without one. A configuration file may leave it out."""
    if resolver.description is None:
        raise HTTPException(status_code=400, detail="API GraphQL resolver description is required and cannot be null.")


def build_graphql_management_router(*, require_management_plane: Callable[[], Any]) -> APIRouter:  # noqa: C901 - route declarations; see docs/complexity.md
    from app.config import OperationConfig
    from app.security import require_management_access

    router = APIRouter()

    def api_config(request: Request, api_id: str) -> tuple[Any, Any]:
        require_management_access(request)
        cfg = request.app.state.gateway_config.model_copy(deep=True)
        api = cfg.apis.get(api_id)
        if api is None:
            raise HTTPException(status_code=404, detail="API not found")
        return cfg, api

    def persist(cfg: Any) -> None:
        try:
            require_management_plane().persist_or_apply_config(cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.put("/apim/management/apis/{api_id}/graphql")
    async def import_schema(request: Request, api_id: str, body: GraphQLApiConfig) -> dict[str, Any]:
        from app.graphql_schema import parsed_schema

        cfg, api = api_config(request, api_id)
        if api.graphql is not None and parsed_schema(body.schema_document) is None:
            # The service answers 200 and keeps the schema it has.
            _LOG.warning("graphql schema of %s cannot be parsed, so the one it had stays", api_id)
            return api.graphql.model_dump(mode="json")
        if api.graphql is not None and "resolvers" not in body.model_fields_set:
            body = body.model_copy(update={"resolvers": api.graphql.resolvers})
        for resolver in body.resolvers.values() if "resolvers" in body.model_fields_set else ():
            _require_description(resolver)
        api.graphql = body
        api.operations = {"graphql": OperationConfig(name="GraphQL", method="POST", url_template="/")}
        persist(cfg)
        return body.model_dump(mode="json")

    @router.get("/apim/management/apis/{api_id}/graphql")
    async def get_schema(request: Request, api_id: str) -> dict[str, Any]:
        _, api = api_config(request, api_id)
        if api.graphql is None:
            raise HTTPException(status_code=404, detail="GraphQL schema not found")
        return api.graphql.model_dump(mode="json")

    @router.get("/apim/management/apis/{api_id}/resolvers")
    async def list_resolvers(request: Request, api_id: str) -> list[dict[str, Any]]:
        from app.graphql_schema import load_schema

        _, api = api_config(request, api_id)
        if api.graphql is None:
            raise HTTPException(status_code=404, detail="GraphQL schema not found")
        schema = load_schema(api.graphql.schema_document).schema
        return [
            {
                "id": id,
                **resolver.model_dump(mode="json"),
                "linked": resolver.field_name in getattr(schema.get_type(resolver.type_name), "fields", {}),
            }
            for id, resolver in api.graphql.resolvers.items()
        ]

    @router.put("/apim/management/apis/{api_id}/resolvers/{resolver_id}")
    async def put_resolver(
        request: Request, api_id: str, resolver_id: str, body: GraphQLResolverConfig
    ) -> dict[str, Any]:
        cfg, api = api_config(request, api_id)
        if api.graphql is None:
            raise HTTPException(status_code=400, detail="Import a GraphQL schema before creating resolvers")
        _require_description(body)
        api.graphql.resolvers[resolver_id] = body
        persist(cfg)
        return {"id": resolver_id, **body.model_dump(mode="json")}

    @router.delete("/apim/management/apis/{api_id}/resolvers/{resolver_id}")
    async def delete_resolver(request: Request, api_id: str, resolver_id: str) -> dict[str, Any]:
        cfg, api = api_config(request, api_id)
        if api.graphql is None or resolver_id not in api.graphql.resolvers:
            raise HTTPException(status_code=404, detail="GraphQL resolver not found")
        del api.graphql.resolvers[resolver_id]
        persist(cfg)
        return {"deleted": True, "id": resolver_id}

    return router
