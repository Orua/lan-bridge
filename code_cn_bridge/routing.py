"""Explicit model routing for native Codex and custom providers."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Literal


RouteKind = Literal["native_codex", "custom"]


def is_chat_to_responses_mapping(entry: dict[str, Any] | None) -> bool:
    """Return true only for an explicitly configured WorkBuddy bridge route."""
    if not isinstance(entry, dict) or not entry.get("enabled", True):
        return False
    inbound = str(entry.get("inbound_protocol") or "").strip().lower()
    upstream = str(
        entry.get("upstream_protocol")
        or entry.get("wire_api")
        or entry.get("protocol")
        or ""
    ).strip().lower()
    return inbound == "chat_completions" and upstream in {"responses", "openai-responses"}


@dataclass(frozen=True)
class Route:
    kind: RouteKind
    requested_model: str
    target_model: str
    provider: str = ""
    adapter: str = ""
    auth_mode: Literal["host_login", "provider_key"] = "provider_key"
    metadata: dict[str, Any] = field(default_factory=dict)


def _native_models(config) -> dict[str, dict[str, Any]]:
    configured = getattr(config, "native_models", {})
    if isinstance(configured, list):
        return {
            str(item): {"display_name": str(item)}
            for item in configured
            if str(item).strip()
        }
    if isinstance(configured, dict):
        return {
            str(slug): (dict(value) if isinstance(value, dict) else {})
            for slug, value in configured.items()
            if str(slug).strip()
            and (not isinstance(value, dict) or value.get("enabled", True))
        }
    return {}


def _is_native_mapping(entry: dict[str, Any]) -> bool:
    return (
        entry.get("route_kind") == "native_codex"
        or entry.get("kind") == "native_codex"
        or entry.get("provider") == "native_codex"
        or entry.get("adapter") == "native_codex"
    )


def resolve_route(config, model: str) -> Route:
    requested = str(model or "").strip()
    resolver = getattr(config, "redirected_model", None)
    effective = resolver(requested) if callable(resolver) else requested
    if not effective:
        return Route("custom", requested, requested, provider="unknown")
    route = _resolve_route(config, effective)
    return replace(route, requested_model=requested, metadata={
        **route.metadata, "effective_alias": effective,
    })


def _resolve_route(config, model: str) -> Route:
    """Resolve a request without conflating native Codex with OpenAI-compatible APIs."""
    requested = str(model or "").strip()
    slot_resolver = getattr(config, "resolve_slot_model", None)
    slot_route = slot_resolver(requested) if callable(slot_resolver) else None
    if slot_route is not None:
        provider, target = slot_route
        provider_info = getattr(config, "providers", {}).get(provider, {})
        metadata = {"slot_alias": True}
        mapped = getattr(config, "model_mapping", {}).get(requested)
        if isinstance(mapped, dict):
            metadata.update(mapped)
            metadata["slot_alias"] = True
        return Route(
            kind="custom",
            requested_model=requested,
            target_model=target,
            provider=provider,
            adapter=str(provider_info.get("adapter") or "openai"),
            auth_mode="provider_key",
            metadata=metadata,
        )

    entry = getattr(config, "model_mapping", {}).get(requested)
    if isinstance(entry, dict) and entry.get("enabled", True):
        target = str(entry.get("upstream_model") or entry.get("target") or requested)
        if _is_native_mapping(entry):
            return Route(
                kind="native_codex",
                requested_model=requested,
                target_model=target,
                provider="native_codex",
                adapter="native_codex",
                auth_mode="host_login",
                metadata=dict(entry),
            )

        provider = str(entry.get("provider") or "")
        if not provider:
            provider, target = config.resolve_model(requested)
        provider_info = getattr(config, "providers", {}).get(provider, {})
        return Route(
            kind="custom",
            requested_model=requested,
            target_model=target,
            provider=provider,
            adapter=str(provider_info.get("adapter") or entry.get("adapter") or "openai"),
            auth_mode="provider_key",
            metadata=dict(entry),
        )

    native = _native_models(config)
    if requested in native:
        metadata = native[requested]
        return Route(
            kind="native_codex",
            requested_model=requested,
            target_model=str(metadata.get("upstream_model") or metadata.get("target") or requested),
            provider="native_codex",
            adapter="native_codex",
            auth_mode="host_login",
            metadata=metadata,
        )

    provider, target = config.resolve_model(requested)
    if provider == "unknown" and requested and requested != "unknown":
        # A bridge key may request a newly released native model by its ID.
        # Explicitly disabled aliases retain their configured denial behavior.
        native_entry = getattr(config, "native_models", {}).get(requested)
        if not isinstance(entry, dict) and not isinstance(native_entry, dict):
            return Route(
                kind="native_codex",
                requested_model=requested,
                target_model=requested,
                provider="native_codex",
                adapter="native_codex",
                auth_mode="host_login",
            )
    provider_info = getattr(config, "providers", {}).get(provider, {})
    return Route(
        kind="custom",
        requested_model=requested,
        target_model=target,
        provider=provider,
        adapter=str(provider_info.get("adapter") or "openai"),
        auth_mode="provider_key",
        metadata=dict(entry) if isinstance(entry, dict) else {},
    )
