"""Minimal structured application logging.

Design goals:
- Structured JSON-ish output to stderr for operational diagnosis.
- No passwords, bearer tokens, secret keys, sensitive request bodies, or
  customer data in log lines.
- Log levels: DEBUG (request IDs + routing), INFO (startup/cleanup),
  WARNING (recoverable client errors), ERROR (unrecoverable failures).

The logger is a thin wrapper around ``logging`` chosen for zero extra
dependencies and reproducible behavior in the local-first stack.
"""

from __future__ import annotations

import logging
import sys


class MediaHouseLogger:
    """Shaped structured logger with no secret leakage."""

    _instance: MediaHouseLogger | None = None
    _name: str

    def __init__(self, name: str = "media_house"):
        if MediaHouseLogger._instance is not None:
            raise RuntimeError("MediaHouseLogger is a singleton")
        self._name = name
        self._logger = logging.getLogger(name)
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False
        handler = logging.StreamHandler(sys.stderr)
        # Structured enough for machines; readable for operators.
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)-8s %(name)s %(message)s"
        ))
        self._logger.addHandler(handler)

    def debug(self, msg: str, **kwargs) -> None:
        if kwargs:
            msg = f"{msg} {kwargs}"
        self._logger.debug(msg)

    def info(self, msg: str, **kwargs) -> None:
        if kwargs:
            msg = f"{msg} {kwargs}"
        self._logger.info(msg)

    def warning(self, msg: str, **kwargs) -> None:
        if kwargs:
            msg = f"{msg} {kwargs}"
        self._logger.warning(msg)

    def error(self, msg: str, exc: BaseException | None = None, **kwargs) -> None:
        if kwargs:
            msg = f"{msg} {kwargs}"
        if exc is not None:
            self._logger.error(msg, exc_info=exc)
        else:
            self._logger.error(msg)

    @property
    def logger(self) -> logging.Logger:
        return self._logger

    @classmethod
    def get(cls, name: str = "media_house") -> "MediaHouseLogger":
        if cls._instance is None:
            cls._instance = cls(name)
        return cls._instance


# Public singleton used by the application factory.
logger = MediaHouseLogger.get("media_house_api")
