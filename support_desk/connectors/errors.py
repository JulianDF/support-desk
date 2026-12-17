"""Errors raised by connectors."""

from __future__ import annotations


class ConnectorError(Exception):
    """A call to an external system failed.

    `status` is the HTTP status when there is one. The message is short and never
    contains credentials.
    """

    def __init__(self, message: str, status: int | None = None, system: str = "") -> None:
        self.status = status
        self.system = system
        self.message = message
        prefix = f"{system}: " if system else ""
        suffix = f" (HTTP {status})" if status is not None else ""
        super().__init__(f"{prefix}{message}{suffix}")
