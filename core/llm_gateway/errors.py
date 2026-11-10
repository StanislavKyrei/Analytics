"""Exceptions of the LLM gateway."""


class LLMError(Exception):
    """The LLM call failed (no key, network, retries exhausted, API error)."""


class LLMBadResponse(LLMError):
    """The model answered, but the answer is unusable (e.g. invalid JSON). Usage is recorded."""


class BudgetExceeded(LLMError):
    """Monthly budget does not allow this call until the next month."""


class PeakHoursDeferred(LLMError):
    """Backfill call is not allowed during peak hours; retry later."""


class LLMRejected(LLMError):
    """The API rejected the request (HTTP 4xx except 401/403/429). Not retried."""


class LLMAuthError(LLMError):
    """The API key was not accepted (HTTP 401/403). Not retried; the message has no API text."""
