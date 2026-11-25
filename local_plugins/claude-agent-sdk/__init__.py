"""Claude subscription provider through Anthropic's official Agent SDK."""

from providers import register_provider
from providers.base import ProviderProfile


class ClaudeAgentSDKProfile(ProviderProfile):
    def create_client(self, **client_kwargs):
        from agent.claude_agent_sdk_client import ClaudeAgentSDKClient
        return ClaudeAgentSDKClient(**client_kwargs)

    def build_api_kwargs_extras(
        self, *, reasoning_config: dict | None = None, **context
    ) -> tuple[dict, dict]:
        """Pass Hermes' reasoning depth to the Agent SDK facade."""
        if not isinstance(reasoning_config, dict):
            return {}, {}
        if reasoning_config.get("enabled", True) is False:
            return {}, {}
        effort = str(reasoning_config.get("effort") or "").strip().lower()
        if effort in {"low", "medium", "high", "xhigh", "max"}:
            return {}, {"reasoning_effort": effort}
        return {}, {}

    def fetch_models(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 8.0,
    ) -> list[str] | None:
        return None


register_provider(
    ClaudeAgentSDKProfile(
        name="claude-agent-sdk",
        aliases=("claude-subscription", "claude-sdk"),
        api_mode="chat_completions",
        env_vars=(),
        base_url="acp://claude-agent-sdk",
        auth_type="external_process",
        display_name="Claude Subscription",
        description="Claude models via the official Agent SDK and Claude-owned login",
    )
)
