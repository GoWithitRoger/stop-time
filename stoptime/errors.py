"""Error types shared by the collector, the data-source interface and the CLI."""

from __future__ import annotations

from typing import Optional


class StopTimeError(RuntimeError):
    """A sanitized failure the command line can show to the user as-is."""


class DataSourceError(StopTimeError):
    """A failed read from the bus data source.

    ``status`` is an HTTP-style status code when the source has one, or ``None``
    for a failure with no response (network down, timeout). The collector uses
    it only to decide whether to retry: see :func:`is_retryable_source_error`.
    Adapters should raise this, with a message that carries no account details.
    """

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def is_retryable_source_error(exc: BaseException) -> bool:
    """True for failures worth retrying: no status, 408, 425, 429 or 5xx."""
    status = getattr(exc, "status", None)
    return status is None or status in (408, 425, 429) or (
        isinstance(status, int) and status >= 500
    )
