"""Fail-closed routing policy for first-party subscription OAuth models."""

from __future__ import annotations

from typing import Any, Mapping, Optional


_FAMILY_ALIASES = {
    "anthropic": "anthropic",
    "claude": "anthropic",
    "openai": "openai",
    "chatgpt": "openai",
    "codex": "openai",
    "xai": "xai",
    "x-ai": "xai",
    "grok": "xai",
}

_SUBSCRIPTION_PROVIDERS = {
    "anthropic": "claude-agent-sdk",
    "openai": "openai-codex",
    "xai": "xai-oauth",
}


def model_subscription_family(model: str) -> Optional[str]:
    """Return the first-party subscription family for a proprietary model ID."""
    value = str(model or "").strip().lower()
    if not value:
        return None

    namespace, separator, bare = value.partition("/")
    if separator:
        namespaced_family = _FAMILY_ALIASES.get(namespace)
        if namespaced_family:
            if namespaced_family == "openai" and bare.startswith("gpt-oss"):
                return None
            return namespaced_family
        value = bare

    if value.startswith("claude-"):
        return "anthropic"
    if value.startswith("grok-"):
        return "xai"
    # GPT-OSS is an open-weight family intentionally served by many providers;
    # it is not a ChatGPT subscription model.
    if value.startswith("gpt-") and not value.startswith("gpt-oss"):
        return "openai"
    if value.startswith("codex-"):
        return "openai"
    if value in {"o1", "o3", "o4"} or value.startswith(("o1-", "o3-", "o4-")):
        return "openai"
    return None


def oauth_only_families(config: Optional[Mapping[str, Any]] = None) -> frozenset[str]:
    """Read and normalize ``security.subscription_oauth_only_providers``."""
    if config is None:
        from hermes_cli.config import load_config

        config = load_config()
    security = config.get("security") if isinstance(config, Mapping) else None
    raw = security.get("subscription_oauth_only_providers") if isinstance(security, Mapping) else None
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(
        normalized
        for item in raw
        if (normalized := _FAMILY_ALIASES.get(str(item or "").strip().lower()))
    )


def required_subscription_provider(
    model: str,
    config: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """Return the only permitted provider when the model family is protected."""
    family = model_subscription_family(model)
    if family and family in oauth_only_families(config):
        return _SUBSCRIPTION_PROVIDERS[family]
    return None


def subscription_route_error(model: str, provider: str, required: str) -> str:
    """Return a stable user-facing explanation for a blocked billing route."""
    return (
        f"Model '{model}' is restricted to subscription OAuth and must use "
        f"provider '{required}'; provider '{provider}' could use separate API "
        "billing or a third-party relay. Authenticate the subscription provider "
        "and retry."
    )
