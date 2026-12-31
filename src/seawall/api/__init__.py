"""API exports."""

from typing import TYPE_CHECKING, Any

from seawall.api.errors import SeawallApiError
from seawall.api.provider import ProviderInfo, auth_status, detect_provider
from seawall.api.usage import UsageSnapshot

if TYPE_CHECKING:  # pragma: no cover
    from seawall.api.anthropic_client import AnthropicApiClient
    from seawall.api.openai_client import OpenAICompatibleClient

__all__ = [
    "AnthropicApiClient",
    "OpenAICompatibleClient",
    "SeawallApiError",
    "ProviderInfo",
    "UsageSnapshot",
    "auth_status",
    "detect_provider",
]


def __getattr__(name: str) -> Any:
    """Load a client when it is asked for (see seawall.api.client)."""
    if name == "AnthropicApiClient":
        from seawall.api.anthropic_client import AnthropicApiClient

        return AnthropicApiClient
    if name == "OpenAICompatibleClient":
        from seawall.api.openai_client import OpenAICompatibleClient

        return OpenAICompatibleClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
