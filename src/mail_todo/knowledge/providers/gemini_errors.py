"""Dependency-free classification of retryable Gemini errors."""


def is_gemini_quota_error(exc: Exception) -> bool:
    text = str(exc).casefold()
    return any(
        marker in text
        for marker in (
            "429",
            "quota",
            "rate limit",
            "rate_limit",
            "resource exhausted",
            "resource_exhausted",
        )
    )


def is_gemini_transient_error(exc: Exception) -> bool:
    text = str(exc).casefold()
    return any(
        marker in text
        for marker in (
            "500",
            "503",
            "504",
            "deadline",
            "timeout",
            "unavailable",
            "connection error",
            "connection reset",
            "connection refused",
            "remotedisconnected",
        )
    )
