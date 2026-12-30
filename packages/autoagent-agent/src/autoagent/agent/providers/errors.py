"""Exception hierarchy for LLM provider execution and protocol boundaries."""


class ProviderError(Exception):
    """Base exception for all provider failures."""


class ProviderNetworkError(ProviderError):
    """Network connection or transport read failure."""


class ProviderTimeoutError(ProviderNetworkError):
    """HTTP request or stream timeout."""


class ProviderAPIError(ProviderError):
    """Remote provider HTTP error status or API-level failure."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.request_id = request_id


class ProviderProtocolError(ProviderError):
    """Malformed HTTP JSON, SSE encoding, or protocol payload failure."""
