"""Grok subscription transport and paid-usage boundary (no credential storage)."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
from pathlib import Path
from urllib.parse import urlsplit

SUBSCRIPTION_BASE_URL = "https://cli-chat-proxy.grok.com/v1"
SUBSCRIPTION_ORIGIN = "https://cli-chat-proxy.grok.com"


class XAISubscriptionError(RuntimeError):
    """A request cannot be proven eligible for subscription-only billing."""


def check_containment() -> None:
    # Machine-wide operational stop: profile selection cannot bypass it. File
    # content is intentionally irrelevant; unreadable/invalid markers still stop.
    marker = Path.home() / ".config/hermes/xai-paid-api-contained.json"
    if marker.exists() or marker.is_symlink():
        raise XAISubscriptionError("xai_paid_api_contained")


def validate_subscription_base_url(value: str) -> str:
    candidate = str(value or SUBSCRIPTION_BASE_URL).strip().rstrip("/")
    if candidate != SUBSCRIPTION_BASE_URL:
        raise XAISubscriptionError("xai_subscription_origin_required")
    return SUBSCRIPTION_BASE_URL


def subscription_headers() -> dict[str, str]:
    return {"X-XAI-Token-Auth": "xai-grok-cli",
            "x-authenticateresponse": "authenticate-response"}


def _zero_money(config: dict, key: str) -> bool:
    value = config.get(key)
    if not isinstance(value, dict):
        return False
    scalar = value.get("val", 0)  # proto3 omits a scalar with value zero
    return type(scalar) in (int, float) and math.isfinite(scalar) and scalar == 0


def verify_subscription(access_token: str, *, client=None, proxy_url=None, metadata_only=False) -> dict[str, str]:
    """Read personal eligibility and billing immediately before inference.

    Errors never include response bodies, bearer tokens, or personal data.
    Redirects are disabled to keep bearer custody on the fixed provider origin.
    """
    if not access_token or (access_token.startswith("onecli") and not proxy_url):
        raise XAISubscriptionError("xai_subscription_bearer_required")
    import httpx
    owned = client is None
    if owned:
        client = httpx.Client(timeout=15, follow_redirects=False, trust_env=False,
                              **proxy_kwargs(proxy_url))
    headers = {**subscription_headers(), "Authorization": "Bearer " + access_token}
    try:
        response = client.get(SUBSCRIPTION_BASE_URL + "/user?include=subscription", headers=headers)
        response.raise_for_status()
        user = response.json()
        if not isinstance(user, dict) or not (
            isinstance(user.get("userId"), str) and user["userId"]
            and user.get("principalId") == user["userId"]
            and user.get("principalType") == "User"
            and not user.get("teamId")
            and user.get("hasGrokCodeAccess") is True
            and user.get("subscriptionTier") in {"SuperGrok", "SuperGrokPlus", "SuperGrokHeavy"}
            and not user.get("userBlockedReason")
        ):
            raise XAISubscriptionError("xai_subscription_identity_ineligible")
        headers["x-userid"] = user["userId"]
        response = client.get(SUBSCRIPTION_BASE_URL + "/billing?format=credits", headers=headers)
        response.raise_for_status()
        config = response.json().get("config")
        if not isinstance(config, dict) or config.get("isUnifiedBillingUser") is not True or not all(_zero_money(config, k) for k in
                ("onDemandCap", "onDemandUsed", "prepaidBalance")):
            raise XAISubscriptionError("xai_subscription_paid_usage_not_disabled")
        usage = config.get("creditUsagePercent")
        if type(usage) not in (int, float) or not math.isfinite(usage) or not 0 <= usage < 100:
            raise XAISubscriptionError("xai_subscription_allowance_unavailable")
        period = config.get("currentPeriod") or {}
        now = dt.datetime.now(dt.UTC)
        start = dt.datetime.fromisoformat(period["start"])
        end = dt.datetime.fromisoformat(period["end"])
        if period.get("type") != "USAGE_PERIOD_TYPE_WEEKLY" or not start <= now < end:
            raise XAISubscriptionError("xai_subscription_billing_period_invalid")
        response = client.get(SUBSCRIPTION_BASE_URL + "/auto-topup-rule", headers=headers)
        response.raise_for_status()
        if response.json() != {}:
            raise XAISubscriptionError("xai_subscription_auto_topup_not_disabled")
        if metadata_only:
            return {"status": "ok", "provider": "xai-oauth", "billing_source": "grok_subscription",
                    "subscription_tier": user["subscriptionTier"], "credit_usage_percent": usage,
                    "period_end": period["end"], "on_demand_cap": 0, "on_demand_used": 0,
                    "prepaid_balance": 0, "auto_topup_disabled": True}
        return {"x-userid": user["userId"], **subscription_headers()}
    except XAISubscriptionError:
        raise
    except Exception:
        raise XAISubscriptionError("xai_subscription_verification_failed") from None
    finally:
        if owned:
            client.close()


def guard_request(request, *, proxy_url=None) -> None:
    """Runs for each SDK request, including retries and reused client objects."""
    url = urlsplit(str(request.url))
    if (url.scheme, url.netloc, url.path) != (
        "https", "cli-chat-proxy.grok.com", "/v1/responses"
    ) or url.query or url.fragment or request.method != "POST":
        raise XAISubscriptionError("xai_subscription_responses_only")
    try:
        body = json.loads(request.content)
        model = body["model"]
        if not isinstance(model, str) or not model.startswith("grok-"):
            raise ValueError()
    except Exception:
        raise XAISubscriptionError("xai_subscription_model_required") from None
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        raise XAISubscriptionError("xai_subscription_bearer_required")
    checked = verify_subscription(authorization[7:], proxy_url=proxy_url)
    request.headers.update(checked)
    request.headers["x-grok-model-override"] = model


def request_hooks(base_url: str, *, async_mode: bool = False, proxy_url=None) -> dict:
    host = urlsplit(str(base_url)).hostname or ""
    if host == "api.x.ai" or host.endswith(".x.ai"):
        # No API request is a subscription request, even with an OAuth bearer.
        raise XAISubscriptionError("xai_paid_api_origin_forbidden")
    if host != "cli-chat-proxy.grok.com":
        return {}
    validate_subscription_base_url(base_url)
    if async_mode:
        async def guard_async(request):
            await asyncio.to_thread(guard_request, request, proxy_url=proxy_url)
        return {"request": [guard_async]}
    if proxy_url:
        def guarded(request):
            guard_request(request, proxy_url=proxy_url)
        return {"request": [guarded]}
    return {"request": [guard_request]}


def protect_client_kwargs(kwargs: dict) -> None:
    """Protect caller-supplied transports and recovery snapshots as well."""
    hooks = request_hooks(str(kwargs.get("base_url", "")))
    if not hooks:
        return
    client = kwargs.get("http_client")
    if client is None or not hasattr(client, "event_hooks"):
        raise XAISubscriptionError("xai_subscription_guarded_transport_required")
    import httpx
    hooks = request_hooks(str(kwargs["base_url"]), async_mode=isinstance(client, httpx.AsyncClient),
                          proxy_url=getattr(client, "_hermes_xai_proxy_url", None))
    client.event_hooks["request"] = hooks["request"]
    client.follow_redirects = False


def proxy_kwargs(proxy_url=None) -> dict:
    if not proxy_url:
        return {}
    from agent.process_bootstrap import _onecli_ca_bundle
    return {"proxy": proxy_url, "verify": _onecli_ca_bundle(proxy_url)}


def main() -> int:
    import sys
    if sys.argv[1:] != ["status"]:
        print(json.dumps({"status": "error", "error": "usage: python -m agent.xai_subscription status"}))
        return 2
    try:
        from agent.credential_pool import load_pool
        entry = load_pool("xai-oauth").select()
        if entry is None:
            raise XAISubscriptionError("xai_subscription_credentials_unavailable")
        base = SUBSCRIPTION_BASE_URL if getattr(entry, "source", "") == "manual:onecli" else (getattr(entry, "runtime_base_url", None) or getattr(entry, "base_url", None) or SUBSCRIPTION_BASE_URL)
        validate_subscription_base_url(base)
        result = verify_subscription(entry.runtime_api_key,
            proxy_url=getattr(entry, "onecli_proxy_url", None), metadata_only=True)
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception as exc:
        reason = str(exc) if isinstance(exc, XAISubscriptionError) else "xai_subscription_status_failed"
        print(json.dumps({"status": "error", "error": reason}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
