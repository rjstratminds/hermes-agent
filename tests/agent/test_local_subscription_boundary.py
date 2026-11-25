"""Local subscription-only billing and broker identity contracts on the upstream runtime."""
from types import SimpleNamespace

import pytest

from hermes_cli import runtime_provider as runtime
from agent import auxiliary_client, process_bootstrap
from agent.credential_pool import PooledCredential, CredentialPool
from agent.xai_subscription import XAISubscriptionError


@pytest.fixture
def policy(monkeypatch):
    config = {"security": {"subscription_oauth_only_providers": ["openai", "anthropic", "xai"]},
              "model": {"provider": "openai-codex", "default": "gpt-6.2"}}
    monkeypatch.setattr(runtime, "load_config", lambda: config)
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: config)
    return config


@pytest.mark.parametrize("model,provider", [("gpt-6.2", "openrouter"), ("claude-opus-4-7", "anthropic"), ("grok-4.5", "xai")])
def test_primary_and_auxiliary_refuse_paid_routes(policy, model, provider):
    with pytest.raises(runtime.AuthError, match="restricted to subscription"):
        runtime.resolve_runtime_provider(requested=provider, target_model=model)
    with pytest.raises(RuntimeError, match="restricted to subscription"):
        auxiliary_client.resolve_provider_client(provider, model)


@pytest.mark.parametrize("override", [{"explicit_api_key": "test-key"}, {"explicit_base_url": "https://foreign.example/v1"}])
def test_subscription_explicit_override_fails_before_credentials(policy, override):
    with pytest.raises(runtime.AuthError, match="restricted to subscription"):
        runtime.resolve_runtime_provider(requested="openai-codex", target_model="gpt-6.2", **override)
    with pytest.raises(RuntimeError, match="forbids explicit"):
        auxiliary_client.resolve_provider_client("openai-codex", "gpt-6.2", **override)


def test_auto_auth_failure_never_runs_fallback(policy, monkeypatch):
    def refuse(provider, *args):
        assert provider == "openai-codex"
        raise runtime.AuthError("subscription unavailable", provider=provider)
    monkeypatch.setattr(runtime, "_ladder_rungs", refuse)
    with pytest.raises(runtime.AuthError, match="subscription unavailable"):
        runtime.resolve_runtime_provider(requested="auto", target_model="gpt-6.2")


def test_paid_xai_transport_rejected_before_sdk_or_network():
    with pytest.raises(XAISubscriptionError, match="paid_api_origin_forbidden"):
        process_bootstrap.build_keepalive_http_client("https://api.x.ai/v1")


def test_onecli_reference_is_not_a_refreshable_bearer(monkeypatch):
    entry = PooledCredential.from_dict("openai-codex", {"id": "codex-a", "source": "manual:onecli", "auth_type": "oauth", "access_token": "", "credential_ref": "codex-a", "onecli_proxy_url": "http://codex-a@127.0.0.1:10256"})
    assert entry.runtime_api_key == "onecli-managed-codex-a"
    assert entry.onecli_proxy_url == "http://codex-a@127.0.0.1:10256"
    assert not CredentialPool._entry_needs_refresh(SimpleNamespace(), entry)
    monkeypatch.setattr("agent.credential_pool.load_pool", lambda provider: SimpleNamespace(entries=lambda: [entry]))
    assert process_bootstrap.onecli_proxy_for_key(entry.runtime_api_key, "https://chatgpt.com/backend-api/codex") == entry.onecli_proxy_url
    monkeypatch.setattr("agent.credential_pool.load_pool", lambda provider: SimpleNamespace(entries=lambda: [entry, entry]))
    with pytest.raises(RuntimeError, match="unique profile-scoped"):
        process_bootstrap.onecli_proxy_for_key(entry.runtime_api_key, "https://chatgpt.com/backend-api/codex")


@pytest.mark.asyncio
async def test_claude_async_facade_preserves_caller_context(monkeypatch):
    from contextvars import ContextVar
    from agent.claude_agent_sdk_client import ClaudeAgentSDKClient, AsyncClaudeAgentSDKClient
    owner = ContextVar("test_claude_owner", default="foreign")
    client = ClaudeAgentSDKClient()
    monkeypatch.setattr(client, "_create_chat_completion", lambda **kwargs: (owner.get(), kwargs["model"]))
    token = owner.set("requester-a")
    try:
        async_client, model = auxiliary_client._to_async_client(client, "claude-opus-4-7")
        assert isinstance(async_client, AsyncClaudeAgentSDKClient)
        assert await async_client.chat.completions.create(model=model) == ("requester-a", "claude-opus-4-7")
        await async_client.close()
        assert client.is_closed
    finally:
        owner.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
async def test_subscription_transport_keeps_guard_on_shared_pool(monkeypatch, async_mode):
    from agent.xai_subscription import protect_client_kwargs
    monkeypatch.setattr("agent.xai_subscription.check_containment", lambda: None)
    client = process_bootstrap.build_keepalive_http_client("https://cli-chat-proxy.grok.com/v1", async_mode=async_mode)
    try:
        assert client.event_hooks["request"]
        assert not client.follow_redirects
        protect_client_kwargs({"base_url": "https://cli-chat-proxy.grok.com/v1", "http_client": client})
        assert client.event_hooks["request"]
    finally:
        if async_mode:
            await client.aclose()
        else:
            client.close()


def test_onecli_trust_failure_cannot_fall_back_to_direct_transport(monkeypatch):
    def refuse(proxy):
        raise RuntimeError("missing local trust anchor")
    monkeypatch.setattr(process_bootstrap, "_onecli_ca_bundle", refuse)
    with pytest.raises(RuntimeError, match="missing local trust anchor"):
        process_bootstrap.build_keepalive_http_client("https://chatgpt.com/backend-api/codex", proxy_url="http://codex-a@127.0.0.1:10256")


def test_x_search_retains_selected_proxy_and_subscription_headers(monkeypatch):
    import json
    from tools import x_search_tool as search
    calls=[]
    proxy="http://grok-fixture@127.0.0.1:10256"
    monkeypatch.setattr(search,"_resolve_xai_bearer",lambda: ("fixture-token","https://cli-chat-proxy.grok.com/v1","xai-oauth",proxy))
    monkeypatch.setattr(search,"_load_x_search_config",lambda: {"model":"grok-fixture"})
    def verify(token,*,proxy_url):
        assert token=="fixture-token" and proxy_url==proxy
        return {"x-userid":"fixture-user"}
    monkeypatch.setattr("agent.xai_subscription.verify_subscription",verify)
    monkeypatch.setattr("agent.xai_subscription.proxy_kwargs",lambda selected: {"proxy":selected})
    class Transport:
        def __init__(self,**kwargs):
            assert kwargs["proxy"]==proxy and kwargs["follow_redirects"] is False
        def __enter__(self):return self
        def __exit__(self,*args):return None
        def post(self,url,**kwargs):
            calls.append((url,kwargs))
            return SimpleNamespace(raise_for_status=lambda:None,json=lambda:{"output":[],"citations":[]})
    monkeypatch.setattr("httpx.Client",Transport)
    result=json.loads(search.x_search_tool("fixture query"))
    assert result["success"]
    assert len(calls)==1
    assert calls[0][0]=="https://cli-chat-proxy.grok.com/v1/responses"
    assert calls[0][1]["headers"]["x-userid"]=="fixture-user"
    assert calls[0][1]["headers"]["x-grok-model-override"]=="grok-fixture"


@pytest.mark.asyncio
async def test_claude_cancellation_joins_owned_provider_thread(monkeypatch):
    import asyncio
    import threading
    from agent.claude_agent_sdk_client import ClaudeAgentSDKClient, AsyncClaudeAgentSDKClient
    started=threading.Event();release=threading.Event();finished=threading.Event()
    client=ClaudeAgentSDKClient()
    def provider(**kwargs):
        started.set()
        release.wait()
        finished.set()
        return "discarded after cancellation"
    monkeypatch.setattr(client,"_create_chat_completion",provider)
    pending=asyncio.create_task(AsyncClaudeAgentSDKClient(client).chat.completions.create(model="claude-fixture"))
    try:
        await asyncio.to_thread(started.wait)
        for _ in range(2):
            pending.cancel()
            barrier=asyncio.Event()
            asyncio.get_running_loop().call_soon(barrier.set)
            await barrier.wait()
            assert not pending.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):await pending
        assert finished.is_set()
    finally:
        release.set()
        if not pending.done():
            try:await pending
            except asyncio.CancelledError:pass
