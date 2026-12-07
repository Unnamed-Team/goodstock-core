from fastapi import FastAPI
from pydantic.json_schema import models_json_schema

from src.gen.contracts import CatalogContract, WsEnvelope, WsInboundTelemetry

CANONICAL_PATH_ORDER: tuple[str, ...] = (
    "/api/health",
    "/api/products",
    "/api/products/{sku_id}",
    "/api/catalog",
    "/api/products/{sku_id}/image",
    "/api/media/products",
    "/api/media/products/{workspace_id}/{filename}",
    "/api/inventory",
    "/api/tasks",
    "/api/alerts",
    "/api/metrics",
    "/api/scene/anchors",
    "/api/misplaced",
    "/api/carts",
    "/api/events",
    "/api/orders/checkout",
    "/api/orders/substitute",
    "/api/alerts/{alert_id}/review",
    "/api/tasks/{sku_id}/dispatch",
    "/api/tasks/{sku_id}/cancel-dispatch",
    "/api/scenarios/{scenario_id}/reset",
    "/api/scenarios/{scenario_id}/simulate-rush",
    "/api/metrics/history",
    "/api/settings",
    "/api/session",
    "/api/mcp/config",
    "/api/mcp/token",
    "/api/workspaces",
)


def attach_contract_schemas(app: FastAPI) -> None:
    schema = app.openapi()
    paths = schema.get("paths")
    if isinstance(paths, dict):
        ordered_paths: dict[str, object] = {}
        for path in CANONICAL_PATH_ORDER:
            if path in paths:
                ordered_paths[path] = paths[path]
        for path, item in paths.items():
            if path not in ordered_paths:
                ordered_paths[path] = item
        schema["paths"] = ordered_paths

    _, extra_top = models_json_schema(
        [
            (WsEnvelope, "validation"),
            (WsInboundTelemetry, "validation"),
            (CatalogContract, "validation"),
        ],
        ref_template="#/components/schemas/{model}",
    )
    extra_defs = extra_top.get("$defs", {})
    components = schema.setdefault("components", {})
    if isinstance(components, dict):
        comp_schemas = components.setdefault("schemas", {})
        if isinstance(comp_schemas, dict) and isinstance(extra_defs, dict):
            for name, def_schema in extra_defs.items():
                comp_schemas.setdefault(name, def_schema)
            components["schemas"] = dict(sorted(comp_schemas.items()))
