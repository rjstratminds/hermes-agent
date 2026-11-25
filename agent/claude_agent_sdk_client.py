"""OpenAI-compatible facade for Claude subscription inference via Agent SDK.

The SDK owns authentication and reads the user's Claude login itself. Hermes
checks local readiness without copying, persisting, or forwarding OAuth tokens.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from agent.acp_openai_bridge import (
    completion_to_stream_chunks,
    extract_tool_calls_from_text,
    render_tool_bridge_sections,
)


SDK_MARKER_BASE_URL = "acp://claude-agent-sdk"
_DEFAULT_TIMEOUT_SECONDS = 900.0
_NON_SUBSCRIPTION_AUTH_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
)


def _onecli_claude_settings() -> tuple[str, Path, Path] | None:
    """Resolve the non-secret OneCLI Claude route from config.yaml.

    The proxy must be loopback: its local shim holds the OneCLI agent token,
    while the SDK child receives only a placeholder provider token.
    """
    try:
        from hermes_cli.config import load_config_readonly

        config = load_config_readonly()
        onecli = config.get("onecli") if isinstance(config, dict) else None
        claude = onecli.get("claude") if isinstance(onecli, dict) else None
        proxy_url = str(claude.get("proxy_url") or "").strip() if isinstance(claude, dict) else ""
        parsed = urlparse(proxy_url)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
            "127.0.0.1",
            "::1",
            "localhost",
        }:
            return None
        config_dir = Path(
            str(claude.get("config_dir") or "~/.hermes/state/claude-onecli")
        ).expanduser()
        ca_bundle = Path(str(onecli.get("ca_bundle") or "")).expanduser()
        if not ca_bundle.is_file():
            return None
        return proxy_url, config_dir, ca_bundle
    except Exception:
        return None


def _claude_sdk_env() -> dict[str, str]:
    sdk_env = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    sdk_env.update({name: "" for name in _NON_SUBSCRIPTION_AUTH_ENV})
    onecli_settings = _onecli_claude_settings()
    if onecli_settings is not None:
        proxy_url, config_dir, ca_bundle = onecli_settings
        config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        sdk_env.update(
            {
                "CLAUDE_CODE_OAUTH_TOKEN": "onecli-managed-claude",
                "CLAUDE_CONFIG_DIR": str(config_dir),
                "HTTPS_PROXY": proxy_url,
                "HTTP_PROXY": proxy_url,
                "https_proxy": proxy_url,
                "http_proxy": proxy_url,
                "SSL_CERT_FILE": str(ca_bundle),
                "REQUESTS_CA_BUNDLE": str(ca_bundle),
                "NODE_EXTRA_CA_CERTS": str(ca_bundle),
            }
        )
    return sdk_env


def _ensure_sdk() -> None:
    # PM owns the declared claude-agent-sdk extra; readiness never mutates dependencies.
    import claude_agent_sdk


def subscription_auth_status(home: Path | None = None) -> dict[str, Any]:
    """Return non-secret readiness for the Claude-owned subscription profile."""
    try:
        _ensure_sdk()
    except Exception:
        return {
            "installed": False,
            "authenticated": False,
            "backend": "claude_agent_sdk",
        }

    onecli_settings = _onecli_claude_settings()
    if onecli_settings is not None:
        return {
            "installed": True,
            "authenticated": True,
            "backend": "claude_agent_sdk",
            "credential_custodian": "onecli",
        }

    root = home or Path.home()
    credential_path = root / ".claude" / ".credentials.json"
    try:
        payload = json.loads(credential_path.read_text(encoding="utf-8"))
        oauth = payload.get("claudeAiOauth") if isinstance(payload, dict) else None
        authenticated = isinstance(oauth, dict) and any(
            isinstance(oauth.get(key), str) and bool(oauth.get(key))
            for key in ("accessToken", "refreshToken")
        )
        subscription_type = (
            oauth.get("subscriptionType") if isinstance(oauth, dict) else None
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        authenticated = False
        subscription_type = None

    status: dict[str, Any] = {
        "installed": True,
        "authenticated": authenticated,
        "backend": "claude_agent_sdk",
    }
    if isinstance(subscription_type, str) and subscription_type:
        status["subscription_type"] = subscription_type
    return status


def _render_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        text = content.get("text")
        if isinstance(text, str):
            return text.strip()
        return json.dumps(content, ensure_ascii=False)
    if isinstance(content, list):
        rendered: list[str] = []
        for item in content:
            if isinstance(item, str):
                rendered.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                rendered.append(item["text"])
        return "\n".join(rendered).strip()
    return str(content).strip()


def _format_request(
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None,
    tool_choice: Any,
) -> tuple[str, str]:
    system_parts: list[str] = []
    transcript: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "context").strip().lower()
        content = _render_content(message.get("content"))
        if not content:
            continue
        if role == "system":
            system_parts.append(content)
            continue
        label = {
            "user": "User",
            "assistant": "Assistant",
            "tool": "Tool result",
        }.get(role, "Context")
        name = str(message.get("name") or "").strip()
        suffix = f" ({name})" if name else ""
        transcript.append(f"{label}{suffix}:\n{content}")

    bridge = [
        "You are the active Claude subscription backend for Hermes.",
        "Do not use Claude Code's built-in tools. Hermes owns all actions.",
        "If a Hermes tool is needed, emit its call using the exact tool-call contract below.",
    ]
    bridge.extend(render_tool_bridge_sections(tools, tool_choice))
    if transcript:
        bridge.append("Conversation transcript:\n\n" + "\n\n".join(transcript))
    bridge.append("Continue from the latest user request.")
    return "\n\n".join(system_parts), "\n\n".join(bridge)


async def _run_sdk_query(
    prompt: str,
    *,
    system_prompt: str,
    cwd: Path,
    timeout_seconds: float,
    model: str | None,
    effort: str | None,
) -> tuple[str, str, dict[str, Any]]:
    _ensure_sdk()
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ResultMessage,
        TextBlock,
        ThinkingBlock,
        query,
    )

    sdk_env = _claude_sdk_env()
    options = ClaudeAgentOptions(
        tools=[],
        allowed_tools=[],
        disallowed_tools=[],
        system_prompt=system_prompt,
        mcp_servers={},
        strict_mcp_config=True,
        permission_mode="dontAsk",
        max_turns=1,
        model=model,
        cwd=cwd,
        env=sdk_env,
        setting_sources=[],
        skills=[],
        plugins=[],
        effort=effort,
        extra_args={
            "no-session-persistence": None,
            "no-chrome": None,
            "disable-slash-commands": None,
        },
    )

    text_parts: list[str] = []
    thinking_parts: list[str] = []
    usage: dict[str, Any] = {}
    result_text = ""
    async with asyncio.timeout(timeout_seconds):
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        text_parts.append(block.text)
                    elif isinstance(block, ThinkingBlock):
                        thinking_parts.append(block.thinking)
            elif isinstance(message, ResultMessage):
                if message.is_error:
                    details = "; ".join(message.errors or []) or "unknown SDK error"
                    raise RuntimeError(f"Claude Agent SDK returned an error: {details[:2000]}")
                result_text = str(message.result or "")
                usage = dict(message.usage or {})

    text = result_text.strip() or "".join(text_parts).strip()
    if not text:
        raise RuntimeError("Claude Agent SDK returned an empty response")
    return text, "".join(thinking_parts).strip(), usage


def _timeout_seconds(value: Any) -> float:
    if value is None:
        return _DEFAULT_TIMEOUT_SECONDS
    if isinstance(value, (int, float)):
        return float(value)
    candidates = [
        getattr(value, attr, None)
        for attr in ("read", "write", "connect", "pool", "timeout")
    ]
    numeric = [float(item) for item in candidates if isinstance(item, (int, float))]
    return max(numeric) if numeric else _DEFAULT_TIMEOUT_SECONDS


class _Completions:
    def __init__(self, client: ClaudeAgentSDKClient):
        self._client = client

    def create(self, **kwargs: Any) -> Any:
        return self._client._create_chat_completion(**kwargs)


class _Chat:
    def __init__(self, client: ClaudeAgentSDKClient):
        self.completions = _Completions(client)


class ClaudeAgentSDKClient:
    """Minimal OpenAI-client-compatible Claude Agent SDK facade."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: Any = None,
        cwd: str | None = None,
        **_: Any,
    ):
        self.api_key = api_key or "claude-agent-sdk-subscription"
        self.base_url = base_url or SDK_MARKER_BASE_URL
        self.timeout = timeout
        self.cwd = Path(cwd or os.getcwd()).resolve()
        self.chat = _Chat(self)
        self.is_closed = False

    def close(self) -> None:
        self.is_closed = True

    def _create_chat_completion(
        self,
        *,
        model: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        timeout: Any = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        stream: bool = False,
        reasoning_effort: str | None = None,
        **_: Any,
    ) -> Any:
        system_prompt, prompt = _format_request(
            messages or [], tools=tools, tool_choice=tool_choice
        )
        effort = str(reasoning_effort or "").strip().lower() or None
        if effort not in {None, "low", "medium", "high", "xhigh", "max"}:
            effort = None
        response_text, reasoning_text, raw_usage = asyncio.run(
            _run_sdk_query(
                prompt,
                system_prompt=system_prompt,
                cwd=self.cwd,
                timeout_seconds=_timeout_seconds(timeout or self.timeout),
                model=model,
                effort=effort,
            )
        )
        tool_calls, cleaned_text = extract_tool_calls_from_text(response_text)
        input_tokens = int(raw_usage.get("input_tokens") or 0)
        output_tokens = int(raw_usage.get("output_tokens") or 0)
        usage = SimpleNamespace(
            prompt_tokens=input_tokens,
            completion_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            prompt_tokens_details=SimpleNamespace(
                cached_tokens=int(raw_usage.get("cache_read_input_tokens") or 0)
            ),
        )
        message = SimpleNamespace(
            content=cleaned_text,
            tool_calls=tool_calls,
            reasoning=reasoning_text or None,
            reasoning_content=reasoning_text or None,
            reasoning_details=None,
        )
        completion = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=message,
                    finish_reason="tool_calls" if tool_calls else "stop",
                )
            ],
            usage=usage,
            model=model or "claude",
            backend="claude_agent_sdk",
        )
        if stream:
            return completion_to_stream_chunks(completion)
        return completion


class AsyncClaudeAgentSDKClient:
    """Run the synchronous facade off-loop while preserving caller ContextVars."""
    def __init__(self, client: ClaudeAgentSDKClient):
        self._sync = client
        self.api_key = client.api_key
        self.base_url = client.base_url
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        task = asyncio.create_task(asyncio.to_thread(self._sync._create_chat_completion, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # A provider thread remains owned until its SDK timeout/cleanup completes.
            # Never report cancellation complete while the subscription request runs.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()  # consume a failure; the caller's cancellation wins
            raise

    async def close(self):
        self._sync.close()

    aclose = close
