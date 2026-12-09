"""Lightweight unified error hierarchy for provider execution and protocol adapters."""


class ProviderError(Exception):
    """Base error for provider network, HTTP, protocol, and capability failures."""

    def __init__(
        self,
        message: str,
        *,
        provider_id: str | None = None,
        protocol: str | None = None,
        status_code: int | None = None,
        request_id: str | None = None,
        error_code: str | None = None,
        error_type: str | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.provider_id = provider_id
        self.protocol = protocol
        self.status_code = status_code
        self.request_id = request_id
        self.error_code = error_code
        self.error_type = error_type
        self.retryable = retryable


class ProviderNetworkError(ProviderError):
    """Transport or connectivity failure communicating with a provider."""

    def __init__(
        self,
        message: str,
        *,
        provider_id: str | None = None,
        protocol: str | None = None,
        request_id: str | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(
            message,
            provider_id=provider_id,
            protocol=protocol,
            request_id=request_id,
            retryable=retryable,
        )


class ProviderTimeoutError(ProviderNetworkError):
    """HTTP client timeout while connecting, sending, or reading from a provider."""


class ProviderAPIError(ProviderError):
    """Remote HTTP or stream-level error reported by the provider API."""


class ProviderProtocolError(ProviderError):
    """Malformed, incomplete, or unexpected response or SSE stream from the provider."""


class ProviderUnsupportedError(ProviderError):
    """Request contains a feature or payload not expressible by the target protocol."""
