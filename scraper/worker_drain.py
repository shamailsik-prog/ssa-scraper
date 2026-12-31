"""Tell prefork children that their Celery parent has started a warm shutdown."""
from __future__ import annotations

import os
import tempfile


def _marker(pid: int) -> str:
    return os.path.join(tempfile.gettempdir(), f"ssa-celery-draining-{pid}")


def request_drain() -> None:
    try:
        fd = os.open(_marker(os.getpid()), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
    except OSError:
        pass


def clear_drain() -> None:
    try:
        os.unlink(_marker(os.getpid()))
    except OSError:
        pass


def drain_requested() -> bool:
    return os.path.exists(_marker(os.getppid())) or os.path.exists(_marker(os.getpid()))
