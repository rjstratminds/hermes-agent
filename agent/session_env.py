from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator, Optional


_TERMINAL_CWD: ContextVar[Optional[str]] = ContextVar("terminal_cwd", default=None)


def get_terminal_cwd(default: Optional[str] = None) -> Optional[str]:
    cwd = _TERMINAL_CWD.get()
    if cwd:
        return cwd
    env_cwd = os.environ.get("TERMINAL_CWD")
    if env_cwd:
        return env_cwd
    return default


@contextmanager
def push_terminal_cwd(cwd: Optional[str]) -> Iterator[None]:
    token: Token | None = None
    if cwd:
        token = _TERMINAL_CWD.set(cwd)
    try:
        yield
    finally:
        if token is not None:
            _TERMINAL_CWD.reset(token)
