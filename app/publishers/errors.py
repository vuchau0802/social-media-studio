import re


class PublishError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class ConfigurationError(ValueError):
    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class UnpublishedConfigurationError(ConfigurationError):
    """The adapter confirms no publication: pre-send failure or auth rejection."""


class RetryablePublishError(PublishError):
    """The provider has definitely rejected the operation or no send occurred."""

    def __init__(
        self, message: str, retry_after_seconds: int = 30,
        *, status_code: int | None = None, failure_kind: str = "provider_rejection",
    ):
        super().__init__(message, status_code=status_code)
        self.retry_after_seconds = retry_after_seconds
        self.failure_kind = failure_kind


class AmbiguousPublishError(PublishError):
    """The operation may have been accepted and requires provider reconciliation."""


def public_error_details(error: Exception) -> str:
    if isinstance(error, (PublishError, ConfigurationError)):
        message = str(error)
    else:
        message = "Unexpected publishing or infrastructure error."

    message = re.sub(r"(?i)Bearer\s+[^\s,;]+", "Bearer [redacted]", message)
    message = re.sub(
        r"(?i)((?:access_token|token|secret|password)\s*[=:]\s*)[^\s,;]+",
        r"\1[redacted]", message,
    )
    status = getattr(error, "status_code", None)
    prefix = f"{type(error).__name__}"
    if status is not None:
        prefix += f" (HTTP {status})"
    return f"{prefix}: {message}"[:500]
